import fcntl
import importlib.util
import io
import json
import sys
import time
from pathlib import Path

import pytest

from cltrack import gauge, store


HOOK_PATH = Path(__file__).parents[1] / "hooks" / "sample.py"


@pytest.fixture
def hook_module():
    spec = importlib.util.spec_from_file_location("cltrack_sample_hook", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def run_hook(monkeypatch, hook_module, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    return hook_module.main()


def test_hook_exits_zero_on_malformed_stdin(monkeypatch, hook_module, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "tracker.sqlite"))
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json"))

    assert hook_module.main() == 0


def test_hook_exits_zero_when_credentials_are_missing(monkeypatch, hook_module, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "tracker.sqlite"))
    monkeypatch.delenv("CLTRACK_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))

    assert run_hook(monkeypatch, hook_module, {}) == 0


def test_hook_diagnose_prints_status_and_exits_zero(
    monkeypatch, hook_module, tmp_path, capsys
):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "tracker.sqlite"))
    monkeypatch.delenv("CLTRACK_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(sys, "argv", ["sample.py", "--diagnose"])

    assert hook_module.main() == 0

    captured = capsys.readouterr()
    assert "credentials: not found" in captured.err
    assert captured.out == ""


def test_hook_exits_zero_when_fetch_raises(monkeypatch, hook_module, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "tracker.sqlite"))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "hook-token")

    def fail(*args, **kwargs):
        raise gauge.UsageFetchError("offline")

    monkeypatch.setattr(gauge, "fetch_usage", fail)

    assert run_hook(monkeypatch, hook_module, {}) == 0


def test_hook_normal_path_is_silent_and_persists_unknown_keys(
    monkeypatch, hook_module, tmp_path, capsys
):
    db_path = tmp_path / "tracker.sqlite"
    monkeypatch.setenv("CLTRACK_DB", str(db_path))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "hook-unknown-token")
    monkeypatch.setattr(sys, "argv", ["sample.py"])
    oauth_payload = {
        "five_hour": {"utilization": 0.0, "resets_at": 1789918800},
        "tangelo": None,
        "nimbus_quill": {"utilization": 0.0, "resets_at": 1789918800},
    }
    monkeypatch.setattr(gauge, "fetch_usage", lambda token: oauth_payload)

    payload = {
        "rate_limits": {
            "new_statusline_bucket": {"utilization": 0.0},
        }
    }

    assert run_hook(monkeypatch, hook_module, payload) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    conn = store.connect(db_path)
    rows = conn.execute(
        "SELECT source, error_kind, detail FROM sampler_health ORDER BY rowid"
    ).fetchall()
    conn.close()
    assert [(row["source"], row["error_kind"]) for row in rows] == [
        ("statusline", "SchemaDrift"),
        ("oauth_usage", "SchemaDrift"),
    ]
    assert "unknown_keys=new_statusline_bucket" in rows[0]["detail"]
    assert "unknown_keys=nimbus_quill" in rows[1]["detail"]
    assert "tangelo" not in rows[1]["detail"]


def test_hook_returns_zero_for_baseexception(monkeypatch, hook_module, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "tracker.sqlite"))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "baseexception-token")
    monkeypatch.setattr(sys, "argv", ["sample.py"])

    def explode(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(gauge, "fetch_usage", explode)

    assert run_hook(monkeypatch, hook_module, {}) == 0


def test_hook_exits_immediately_when_lock_is_held(monkeypatch, hook_module, tmp_path):
    db_path = tmp_path / "tracker.sqlite"
    lock_path = Path(f"{db_path}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLTRACK_DB", str(db_path))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "held-lock-token")
    called = []

    monkeypatch.setattr(
        gauge,
        "fetch_usage",
        lambda token: called.append(token) or {"five_hour": {"utilization": 1}},
    )
    with lock_path.open("a+") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        assert run_hook(monkeypatch, hook_module, {}) == 0

    assert called == []


def test_hook_records_statusline_before_tolerating_oauth_failure(
    monkeypatch, hook_module, tmp_path
):
    db_path = tmp_path / "tracker.sqlite"
    monkeypatch.setenv("CLTRACK_DB", str(db_path))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "statusline-token")

    def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(gauge, "fetch_usage", fail)
    payload = {
        "rate_limits": {
            "seven_day": {
                "utilization": 11,
                "resets_at": "2026-09-27T13:00:00+00:00",
            }
        },
        "cost_usd": 0,
    }

    assert run_hook(monkeypatch, hook_module, payload) == 0

    conn = store.connect(db_path)
    rows = conn.execute(
        "SELECT source, kind, percent, raw_json FROM gauge_samples"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["source"] == "statusline"
    assert rows[0]["kind"] == "seven_day"
    assert rows[0]["percent"] == 11.0
    assert rows[0]["raw_json"] == json.dumps(payload["rate_limits"])


def test_hook_uses_recent_oauth_sample_and_skips_endpoint_for_statusline(
    monkeypatch, hook_module, tmp_path
):
    db_path = tmp_path / "tracker.sqlite"
    monkeypatch.setenv("CLTRACK_DB", str(db_path))
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "statusline-free-token")
    monkeypatch.delenv("CLTRACK_MIN_INTERVAL", raising=False)

    conn = store.connect(db_path)
    oauth_payload = {
        "five_hour": {"utilization": 10, "resets_at": 1789918800}
    }
    parsed_oauth = gauge.parse_usage(oauth_payload)
    gauge.record(
        conn,
        parsed_oauth.readings,
        raw_payload=oauth_payload,
        ts=time.time(),
        source="oauth_usage",
    )
    conn.close()

    calls = []
    monkeypatch.setattr(
        gauge,
        "fetch_usage",
        lambda token: calls.append(token) or oauth_payload,
    )
    payload = {
        "rate_limits": {
            "seven_day": {
                "utilization": 11,
                "resets_at": "2026-09-27T13:00:00+00:00",
            }
        }
    }

    assert run_hook(monkeypatch, hook_module, payload) == 0
    assert calls == []

    conn = store.connect(db_path)
    rows = conn.execute(
        "SELECT source, kind, percent FROM gauge_samples ORDER BY id"
    ).fetchall()
    conn.close()
    assert [(row["source"], row["kind"], row["percent"]) for row in rows] == [
        ("oauth_usage", "five_hour", 10.0),
        ("statusline", "seven_day", 11.0),
    ]
