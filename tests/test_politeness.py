"""Tests for PCS politeness: backoff on 403/429, request spacing, caching."""

from __future__ import annotations

import pytest
from test_cli_main import FakeLiveStatsClient

import pcs_pushover.cli as cli
from pcs_pushover import filters, pcs_http


def _no_notifier(*_a, **_k):
    raise RuntimeError("dry mode")


class StatusResponse:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = "<html></html>"
        self.url = "https://www.procyclingstats.com/"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise pcs_http.requests.HTTPError(str(self.status_code))


def _fake_curl(monkeypatch, responses):
    calls = []

    class FakeCurl:
        @staticmethod
        def get(url, impersonate, timeout):
            calls.append(url)
            return responses.pop(0)

    monkeypatch.setattr(pcs_http, "curl_requests", FakeCurl)
    return calls


def test_403_pauses_all_requests(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(pcs_http.time, "time", lambda: now[0])
    calls = _fake_curl(monkeypatch, [StatusResponse(403), StatusResponse(200)])

    with pytest.raises(pcs_http.PCSBlockedError) as exc:
        pcs_http.fetch_pcs_html("race/x/2025")
    assert exc.value.retry_at == 1000.0 + pcs_http.PCS_BLOCK_BACKOFF_INITIAL
    assert pcs_http.pcs_blocked_until() == exc.value.retry_at

    # While paused, nothing is sent
    now[0] += 60
    with pytest.raises(pcs_http.PCSBlockedError):
        pcs_http.fetch_pcs_html("race/x/2025")
    assert len(calls) == 1

    # After the pause, requests resume
    now[0] = exc.value.retry_at + 1
    html, _ = pcs_http.fetch_pcs_html("race/x/2025")
    assert html == "<html></html>"
    assert len(calls) == 2


def test_backoff_doubles_caps_and_resets(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(pcs_http.time, "time", lambda: now[0])
    responses = [StatusResponse(429) for _ in range(8)] + [StatusResponse(200)]
    _fake_curl(monkeypatch, responses)

    waits = []
    for _ in range(8):
        with pytest.raises(pcs_http.PCSBlockedError) as exc:
            pcs_http.fetch_pcs_html("x")
        waits.append(exc.value.retry_at - now[0])
        now[0] = exc.value.retry_at
    assert waits[0] == pcs_http.PCS_BLOCK_BACKOFF_INITIAL
    assert waits[1] == 2 * pcs_http.PCS_BLOCK_BACKOFF_INITIAL
    assert waits[-1] == pcs_http.PCS_BLOCK_BACKOFF_MAX

    pcs_http.fetch_pcs_html("x")
    assert pcs_http._block_backoff == 0.0


def test_retry_after_header_is_honoured(monkeypatch):
    monkeypatch.setattr(pcs_http.time, "time", lambda: 0.0)
    big = pcs_http.PCS_BLOCK_BACKOFF_INITIAL * 3
    _fake_curl(
        monkeypatch,
        [StatusResponse(429, {"Retry-After": str(big)})],
    )
    with pytest.raises(pcs_http.PCSBlockedError) as exc:
        pcs_http.fetch_pcs_html("x")
    assert exc.value.retry_at == big


def test_retry_after_non_numeric_is_ignored():
    assert (
        pcs_http._retry_after_seconds(StatusResponse(429, {"Retry-After": "x"})) == 0.0
    )
    assert pcs_http._retry_after_seconds(StatusResponse(429)) == 0.0


def test_requests_are_spaced(monkeypatch):
    monkeypatch.setattr(pcs_http, "PCS_MIN_REQUEST_GAP", 3.0)
    monkeypatch.setattr(pcs_http.time, "time", lambda: 100.0)
    slept = []
    monkeypatch.setattr(pcs_http.time, "sleep", slept.append)
    _fake_curl(monkeypatch, [StatusResponse(200), StatusResponse(200)])
    pcs_http.fetch_pcs_html("x")
    pcs_http.fetch_pcs_html("x")
    assert slept == [3.0]


def test_classify_race_skips_network_while_blocked(monkeypatch):
    monkeypatch.setattr(filters, "pcs_blocked_until", lambda: 9e18)

    def boom(*_a, **_k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(filters, "fetch_pcs_html", boom)
    monkeypatch.setattr(filters, "_PCS_Race", boom)
    assert filters.classify_race("race/x/2025") == (None, None)


def test_auto_examines_each_path_once_and_drops_finished(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    p_ok = "race/ok/2025/stage-1/live"
    p_bad = "race/bad/2025/stage-1/live"
    p_unknown = "race/unknown/2025/stage-1/live"
    monkeypatch.setattr(
        cli, "discover_live_race_paths", lambda: [p_ok, p_bad, p_unknown]
    )
    classified = []

    def classify(base):
        classified.append(base)
        if "ok" in base:
            return ("UCI Worldtour", "Men Elite")
        if "bad" in base:
            return ("UCI ProSeries", "Men Elite")
        return (None, None)

    monkeypatch.setattr(cli, "classify_race", classify)
    refreshes = []

    class Client(FakeLiveStatsClient):
        def refresh(self):
            refreshes.append(self._url)
            self.last_html = "<script>var id = 1;</script>"
            finished = sum(p_ok in u for u in refreshes) >= 3
            return {
                "race_status": "finished" if finished else "prerace",
                "finished": 1 if finished else 0,
                "kmtogo": 0.0 if finished else 120.0,
                "sec_since_start": 0,
            }

    monkeypatch.setattr(cli, "LiveStatsClient", Client)
    monkeypatch.setattr(cli, "PushoverNotifier", _no_notifier)
    monkeypatch.setattr(cli, "MIN_DISCOVERY_INTERVAL", 0)

    sleeps = []

    def fake_sleep(_):
        sleeps.append(1)
        if len(sleeps) >= 4:
            raise KeyboardInterrupt()

    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    rc = cli.main(
        ["--auto", "--interval", "1", "--discovery-interval", "0", "--only-men-uwt-wc"]
    )
    assert rc == 0
    # bad race classified once; unknown retried each discovery; ok once
    assert classified.count("race/bad/2025") == 1
    assert classified.count("race/ok/2025") == 1
    assert classified.count("race/unknown/2025") > 1
    # ok race stops being polled after it finishes
    assert sum(p_ok in u for u in refreshes) == 3


def test_single_race_exits_when_finished(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    class Client(FakeLiveStatsClient):
        default_seq = [
            {"race_status": "live", "finished": 0, "kmtogo": 20.0},
            {"race_status": "finished", "finished": 1, "kmtogo": 0.0},
        ]

    monkeypatch.setattr(cli, "LiveStatsClient", Client)
    monkeypatch.setattr(cli, "PushoverNotifier", _no_notifier)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    assert cli.main(["--race", "race/x/2025/stage-1/live"]) == 0


def test_interval_defaults():
    args = cli.build_parser().parse_args([])
    assert args.interval == 300
    assert args.discovery_interval == 1800
