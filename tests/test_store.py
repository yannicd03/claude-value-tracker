"""Tests for the SQLite store contract (SPEC.md 5.1)."""

from __future__ import annotations

import sqlite3

import pytest

from cltrack import store

REQUEST_COLUMNS = (
    "request_id, message_id, ts, model, session_id, project, is_sidechain, "
    "is_subagent, input, cache_write_5m, cache_write_1h, cache_read, output, "
    "service_tier, speed, effort, cc_version, src_file"
)
INSERT_REQUEST = (
    f"INSERT OR IGNORE INTO requests ({REQUEST_COLUMNS}) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _request_row(request_id="req_1", message_id="msg_1"):
    return (
        request_id, message_id, 1_700_000_000.0, "claude-opus-5", "sess", "proj",
        0, 0, 10, 20, 0, 30, 40, "standard", None, "high", "2.1.278", "a.jsonl",
    )


@pytest.fixture
def conn():
    c = store.connect(":memory:")
    yield c
    c.close()


def test_migrate_is_idempotent(conn):
    store.migrate(conn)
    store.migrate(conn)
    versions = conn.execute("SELECT version FROM schema_version").fetchall()
    assert [v[0] for v in versions] == [store.SCHEMA_VERSION]


def test_expected_tables_exist(conn):
    names = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "requests", "gauge_samples", "rejections", "windows",
        "capacity_estimates", "change_points", "ingest_state", "plan_cost",
        "sampler_health", "sampler_state",
    } <= names


def test_sampler_health_and_state_are_writable(conn):
    """Both exist so a silent sampler outage is detectable and 429 backoff
    survives between hook processes (each hook run is a fresh process)."""
    conn.execute(
        "INSERT INTO sampler_health (ts, ok, error_kind, detail, source) "
        "VALUES (?, ?, ?, ?, ?)",
        (1.0, 0, "UsageRateLimited", "status=429", "oauth_usage"),
    )
    conn.execute(
        "INSERT INTO sampler_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("backoff_until", "123.0"),
    )
    conn.execute(
        "INSERT INTO sampler_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("backoff_until", "456.0"),
    )
    assert conn.execute(
        "SELECT value FROM sampler_state WHERE key='backoff_until'"
    ).fetchone()[0] == "456.0"
    assert conn.execute("SELECT count(*) FROM sampler_health").fetchone()[0] == 1


def test_duplicate_request_is_ignored(conn):
    conn.execute(INSERT_REQUEST, _request_row())
    conn.execute(INSERT_REQUEST, _request_row())
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 1


def test_duplicate_request_without_message_id_is_ignored(conn):
    """Regression: NULL in a rowid table's PK defeats INSERT OR IGNORE.

    SQLite permits NULL in PRIMARY KEY columns of a rowid table, and NULL is
    never equal to NULL, so a nullable `message_id` let a rescan re-insert the
    same request and silently inflate the ledger. Ingest reaches this path when
    a line has no `requestId` and falls back to `uuid`. The column is NOT NULL
    DEFAULT '' so the dedup key holds.
    """
    conn.execute(INSERT_REQUEST, _request_row(message_id=""))
    conn.execute(INSERT_REQUEST, _request_row(message_id=""))
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 1

    # The column rejects NULL. Note that `INSERT OR IGNORE` swallows NOT NULL
    # violations as well as uniqueness ones, so a NULL would be silently
    # *dropped* rather than raising - which is why ingest must coalesce to ''
    # at the source rather than relying on the constraint to shout.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            INSERT_REQUEST.replace("INSERT OR IGNORE", "INSERT"),
            _request_row(message_id=None),
        )
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 1


def test_same_request_id_different_message_id_are_distinct(conn):
    conn.execute(INSERT_REQUEST, _request_row(message_id="msg_1"))
    conn.execute(INSERT_REQUEST, _request_row(message_id="msg_2"))
    assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 2


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-09-20T21:12:53.507Z", 1789938773.507),
        ("2026-09-27T13:00:00+00:00", 1790514000.0),
        (1789869000, 1789869000.0),
        (1789869000.5, 1789869000.5),
        (None, None),
        ("", None),
    ],
)
def test_parse_ts(value, expected):
    result = store.parse_ts(value)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected, abs=1e-3)


def test_parse_ts_assumes_utc_when_naive():
    assert store.parse_ts("2026-09-20T21:12:53") == store.parse_ts(
        "2026-09-20T21:12:53+00:00"
    )


def test_iso_round_trips():
    ts = 1789938773.0
    assert store.parse_ts(store.iso(ts)) == pytest.approx(ts)


def test_default_db_path_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "x.sqlite"))
    assert store.default_db_path() == tmp_path / "x.sqlite"

    monkeypatch.delenv("CLTRACK_DB")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert store.default_db_path() == tmp_path / "claude-value-tracker" / "db.sqlite"


def test_connect_creates_parent_directory(tmp_path):
    target = tmp_path / "nested" / "deeper" / "db.sqlite"
    c = store.connect(target)
    try:
        assert target.exists()
    finally:
        c.close()
