"""Guard the hand-written payload fixture against the real archived payload.

`tests/test_gauge.py::_live_payload` is a reconstruction. Reconstructions
drift: the endpoint is undocumented and can add or rename a bucket at any
time, and a fixture that has silently fallen behind the real response is how a
parser passes its whole suite while being broken against production - which has
already happened three times on this project.

The real payload is archived in `gauge_samples.raw_json`, but it is the user's
own usage data and this repository is public, so it is deliberately NOT checked
in. Instead this test reads the local database when one exists and compares
*structure* - key sets and value types, never the numbers themselves. On a
machine with no database (CI, a fresh clone) it skips, which is the honest
outcome: it cannot verify, so it does not claim to.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from test_gauge import _live_payload


def _archived_payload():
    db = Path(
        os.environ.get("CLTRACK_DB")
        or Path.home() / ".local/share/claude-value-tracker/db.sqlite"
    )
    if not db.exists():
        pytest.skip(f"no local gauge database at {db}; cannot verify fixture fidelity")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT raw_json FROM gauge_samples "
            "WHERE source = 'oauth_usage' AND raw_json IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error as exc:  # pragma: no cover - schema older than v2
        pytest.skip(f"gauge database unreadable: {exc}")
    finally:
        conn.close()
    if row is None:
        pytest.skip("no archived oauth_usage payload recorded yet")
    return json.loads(row[0])


def test_fixture_covers_every_key_the_live_endpoint_returns():
    """A key the endpoint sends but the fixture omits is untested surface."""
    live = _archived_payload()
    missing = sorted(set(live) - set(_live_payload()))
    assert not missing, (
        "the live usage payload has key(s) the test fixture does not model: "
        f"{missing}. The endpoint has changed shape - update _live_payload() "
        "in tests/test_gauge.py before trusting the parser tests."
    )


def test_fixture_invents_no_keys_the_endpoint_does_not_send():
    """A fixture-only key means tests assert against a payload that never occurs."""
    live = _archived_payload()
    invented = sorted(set(_live_payload()) - set(live))
    assert not invented, (
        f"the test fixture models key(s) absent from the live payload: {invented}. "
        "Either the endpoint dropped them or the fixture was guessed."
    )


def test_fixture_preserves_the_type_of_every_shared_key():
    """Types carry the bug. `five_hour: null` and a dict parse very differently."""
    live = _archived_payload()
    fixture = _live_payload()
    mismatched = {
        key: (type(live[key]).__name__, type(fixture[key]).__name__)
        for key in set(live) & set(fixture)
        if type(live[key]) is not type(fixture[key])
    }
    assert not mismatched, f"type drift between live payload and fixture: {mismatched}"


def test_limits_entries_model_every_field_the_endpoint_sends():
    """`limits[]` is the canonical shape; a missed field there is a real gap."""
    live = _archived_payload()
    live_limits = live.get("limits")
    fixture_limits = _live_payload().get("limits")
    if not isinstance(live_limits, list) or not live_limits:
        pytest.skip("live payload carries no limits[] entries")
    assert isinstance(fixture_limits, list) and fixture_limits, (
        "live payload has limits[] but the fixture does not"
    )
    live_fields = {k for item in live_limits if isinstance(item, dict) for k in item}
    fixture_fields = {k for item in fixture_limits if isinstance(item, dict) for k in item}
    missing = sorted(live_fields - fixture_fields)
    assert not missing, f"fixture limits[] entries omit live field(s): {missing}"


def test_breakdown_rows_model_every_field_the_endpoint_sends():
    """The breakdown drives the unbiased capacity estimator (SPEC.md 3.2)."""
    live_bd = _archived_payload().get("seven_day_breakdown")
    fixture_bd = _live_payload().get("seven_day_breakdown")
    if not isinstance(live_bd, dict):
        pytest.skip("live payload carries no seven_day_breakdown")
    assert isinstance(fixture_bd, dict), "live payload has a breakdown; fixture does not"
    missing_top = sorted(set(live_bd) - set(fixture_bd))
    assert not missing_top, f"fixture breakdown omits key(s): {missing_top}"
    live_rows = [r for r in live_bd.get("rows", []) if isinstance(r, dict)]
    fixture_rows = [r for r in fixture_bd.get("rows", []) if isinstance(r, dict)]
    if not live_rows:
        pytest.skip("live breakdown has no rows")
    assert fixture_rows, "live breakdown has rows; fixture breakdown does not"
    missing_row = sorted({k for r in live_rows for k in r} - {k for r in fixture_rows for k in r})
    assert not missing_row, f"fixture breakdown rows omit field(s): {missing_row}"
