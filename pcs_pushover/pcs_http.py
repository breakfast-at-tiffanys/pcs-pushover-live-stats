"""HTTP helpers for fetching PCS pages.

These helpers centralize URL normalization and browser-like fetching for
ProCyclingStats pages. PCS live pages are currently protected by Cloudflare,
so a vanilla ``requests`` client can receive a challenge page instead of the
expected HTML.

All requests go through a small politeness gate: requests are spaced at least
``PCS_MIN_REQUEST_GAP`` seconds apart, and when PCS answers 403 or 429 the
module stops contacting PCS entirely for an exponentially growing cool-down
period (see :class:`PCSBlockedError`).
"""

from __future__ import annotations

import time
from importlib import import_module
from typing import Any
from urllib.parse import urljoin

import requests


def _load_curl_requests() -> Any | None:
    """Load the optional ``curl_cffi.requests`` module.

    Returns:
        Any | None: Imported module or ``None`` when unavailable.
    """
    try:
        return import_module("curl_cffi.requests")
    except Exception:  # pragma: no cover - exercised when optional dep missing
        return None


curl_requests: Any | None = _load_curl_requests()

PCS_BASE_URL = "https://www.procyclingstats.com/"
PCS_HTTP_TIMEOUT = 20

# Politeness settings
PCS_MIN_REQUEST_GAP = 3.0
PCS_BLOCK_BACKOFF_INITIAL = 3600.0
PCS_BLOCK_BACKOFF_MAX = 24 * 3600.0
_BLOCK_STATUSES = (403, 429)

_last_request_at = 0.0
_blocked_until = 0.0
_block_backoff = 0.0


class PCSBlockedError(requests.RequestException):
    """Raised when PCS refused us (403/429) and we are cooling down.

    While cooling down no request is sent to PCS at all.

    Attributes:
        retry_at: Epoch seconds after which requests are allowed again.
    """

    def __init__(self, retry_at: float) -> None:
        """Initialize the error.

        Args:
            retry_at: Epoch seconds after which requests are allowed again.
        """
        self.retry_at = retry_at
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
        super().__init__(f"PCS refused access; pausing all requests until {when}")


def pcs_blocked_until() -> float:
    """Return the epoch time until which PCS requests are paused.

    Returns:
        float: Epoch seconds; ``0.0`` or a past time means not paused.
    """
    return _blocked_until


def reset_politeness() -> None:
    """Reset the politeness gate state (mainly for tests)."""
    global _last_request_at, _blocked_until, _block_backoff
    _last_request_at = 0.0
    _blocked_until = 0.0
    _block_backoff = 0.0


def _retry_after_seconds(response: Any) -> float:
    """Parse a numeric ``Retry-After`` header.

    Args:
        response: HTTP response object.

    Returns:
        float: Seconds to wait, or ``0.0`` if absent or not numeric.
    """
    try:
        value = response.headers.get("Retry-After")
        return max(0.0, float(value)) if value is not None else 0.0
    except Exception:
        return 0.0


def _before_request() -> None:
    """Enforce the cool-down and the minimum gap between requests.

    Raises:
        PCSBlockedError: If PCS requests are currently paused.
    """
    global _last_request_at
    now = time.time()
    if now < _blocked_until:
        raise PCSBlockedError(_blocked_until)
    wait = _last_request_at + PCS_MIN_REQUEST_GAP - now
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.time()


def _after_response(response: Any) -> None:
    """Update the cool-down state from a response.

    Args:
        response: HTTP response object.

    Raises:
        PCSBlockedError: If PCS answered with 403 or 429.
    """
    global _blocked_until, _block_backoff
    status = getattr(response, "status_code", 200)
    if status in _BLOCK_STATUSES:
        _block_backoff = min(
            PCS_BLOCK_BACKOFF_MAX,
            _block_backoff * 2 if _block_backoff else PCS_BLOCK_BACKOFF_INITIAL,
        )
        _blocked_until = time.time() + max(
            _block_backoff, _retry_after_seconds(response)
        )
        raise PCSBlockedError(_blocked_until)
    if 200 <= status < 300:
        _block_backoff = 0.0


_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Referer": PCS_BASE_URL,
}


def normalize_pcs_url(url_or_path: str) -> str:
    """Normalize a PCS path or URL to an absolute PCS URL.

    Args:
        url_or_path: Relative PCS path or absolute URL.

    Returns:
        str: Absolute PCS URL.
    """
    if url_or_path.startswith(("http://", "https://")):
        return url_or_path
    return urljoin(PCS_BASE_URL, url_or_path.lstrip("/"))


def fetch_pcs_html(
    url_or_path: str, timeout: int = PCS_HTTP_TIMEOUT
) -> tuple[str, str]:
    """Fetch PCS HTML and return the body plus final URL.

    Args:
        url_or_path: Relative PCS path or absolute URL.
        timeout: Request timeout in seconds.

    Returns:
        tuple[str, str]: Response HTML and final URL after redirects.

    Raises:
        PCSBlockedError: If PCS refused access now or recently (403/429).
        requests.HTTPError: If PCS returns a non-success status code.
        requests.RequestException: If the request fails.
    """
    url = normalize_pcs_url(url_or_path)
    _before_request()
    response: Any
    if curl_requests is not None:
        response = curl_requests.get(url, impersonate="chrome", timeout=timeout)
    else:
        response = requests.get(url, headers=_BROWSER_HEADERS, timeout=timeout)
    _after_response(response)
    response.raise_for_status()
    return response.text, str(response.url)
