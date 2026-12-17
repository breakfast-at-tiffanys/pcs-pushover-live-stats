import os
import sys

# Ensure project root is on sys.path so tests can import pcs_pushover
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from pcs_pushover import pcs_http  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_pcs_politeness(monkeypatch):
    """Reset the PCS politeness gate and disable request spacing in tests."""
    pcs_http.reset_politeness()
    monkeypatch.setattr(pcs_http, "PCS_MIN_REQUEST_GAP", 0.0)
    yield
    pcs_http.reset_politeness()
