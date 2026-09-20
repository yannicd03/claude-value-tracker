"""SQLite store. This module is the interface contract every other module codes
against - see SPEC.md 5.1.

Design rules that other modules must honour:

* **No message content, ever.** Only counts, model names, timestamps and
  cwd-derived project slugs. Enforced by tests.
* **Raw gauge responses are archived verbatim** in `gauge_samples.raw_json`.
  The usage endpoint's schema has already changed once; retroactive re-parsing
  must stay possible.
* Timestamps are stored as **epoch seconds (REAL, UTC)**. Transcript ISO-8601
  strings are converted on ingest via `parse_ts`.
* A `sqlite3.Connection` is bound to the thread that created it - never hand one
  to `asyncio.to_thread` or a worker thread; open a new connection instead.
* `sqlite3.Row` membership (`"k" in row`) tests *values*, not keys. Use
  `row.keys()` when you need a key check.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

-- One row per API request observed in a transcript. (SPEC.md 2.1)
CREATE TABLE IF NOT EXISTS requests (
    request_id      TEXT NOT NULL,
    -- NOT NULL with an empty-string default, deliberately: SQLite allows NULL
    -- in a rowid table's PRIMARY KEY columns, and NULL != NULL, so a NULL here
    -- would defeat INSERT OR IGNORE and let every rescan re-insert the row.
    message_id      TEXT NOT NULL DEFAULT '',
    ts              REAL NOT NULL,
    model           TEXT NOT NULL,
    session_id      TEXT,
    project         TEXT,
    is_sidechain    INTEGER NOT NULL DEFAULT 0,
    is_subagent     INTEGER NOT NULL DEFAULT 0,
    input           INTEGER NOT NULL DEFAULT 0,
    cache_write_5m  INTEGER NOT NULL DEFAULT 0,
    cache_write_1h  INTEGER NOT NULL DEFAULT 0,
    cache_read      INTEGER NOT NULL DEFAULT 0,
    output          INTEGER NOT NULL DEFAULT 0,
    service_tier    TEXT,
    speed           TEXT,
    effort          TEXT,
    cc_version      TEXT,
    src_file        TEXT NOT NULL,
    PRIMARY KEY (request_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests (ts);
CREATE INDEX IF NOT EXISTS idx_requests_model_ts ON requests (model, ts);

-- Utilization samples. `raw_json` is the verbatim endpoint response. (SPEC.md 2.2)
CREATE TABLE IF NOT EXISTS gauge_samples (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,          -- five_hour | seven_day | weekly_scoped
    scope_model TEXT,                   -- NULL for pool-wide buckets
    percent     REAL NOT NULL,
    resets_at   REAL,
    source      TEXT NOT NULL,          -- oauth_usage | statusline | rejection
    raw_json    TEXT
);
CREATE INDEX IF NOT EXISTS idx_gauge_ts ON gauge_samples (kind, scope_model, ts);

-- Per-surface attribution of the seven-day shared pool.
CREATE TABLE IF NOT EXISTS usage_breakdown (
    sample_ts        REAL NOT NULL,
    surface_key      TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    percent          REAL NOT NULL,
    as_of            REAL,
    window_started_at REAL,
    UNIQUE (sample_ts, surface_key)
);
CREATE INDEX IF NOT EXISTS idx_usage_breakdown_ts
    ON usage_breakdown (sample_ts, surface_key);

-- Hard 100%-utilization events recovered from transcripts. (SPEC.md 2.4)
CREATE TABLE IF NOT EXISTS rejections (
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    resets_at  REAL,
    src_file   TEXT NOT NULL,
    PRIMARY KEY (ts, kind)
);

-- Derived per-window rollups. (SPEC.md 3.2)
CREATE TABLE IF NOT EXISTS windows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    scope_model  TEXT,
    start_ts     REAL NOT NULL,
    end_ts       REAL NOT NULL,
    w_usd        REAL NOT NULL,         -- price-weighted ledger sum over window
    p_end        REAL NOT NULL,         -- final observed utilization percent
    c_hat        REAL,                  -- w_usd / (p_end/100)
    contaminated INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, scope_model, start_ts)
);

CREATE TABLE IF NOT EXISTS capacity_estimates (
    as_of       REAL NOT NULL,
    kind        TEXT NOT NULL,
    scope_model TEXT,
    c_hat       REAL NOT NULL,
    ci_lo       REAL,
    ci_hi       REAL,
    n           INTEGER NOT NULL,
    method      TEXT NOT NULL,
    r2          REAL
);

CREATE TABLE IF NOT EXISTS change_points (
    detected_at REAL NOT NULL,
    kind        TEXT NOT NULL,
    scope_model TEXT,
    at_ts       REAL NOT NULL,
    before      REAL NOT NULL,
    after       REAL NOT NULL,
    delta_pct   REAL NOT NULL,
    confidence  REAL,
    n_before    INTEGER,
    n_after     INTEGER,
    versions_before TEXT,
    versions_after  TEXT,
    UNIQUE (kind, scope_model, at_ts)
);

-- Incremental ingest bookmarks: transcripts are append-only, so a byte offset
-- is a valid resume point. (SPEC.md 5.1)
CREATE TABLE IF NOT EXISTS ingest_state (
    path        TEXT PRIMARY KEY,
    inode       INTEGER,
    size        INTEGER NOT NULL,
    mtime       REAL NOT NULL,
    byte_offset INTEGER NOT NULL
);

-- Sampler health. The hook must always exit 0 so it can never break a session,
-- which means a broken sampler fails silently - and silence destroys a dataset
-- that cannot be backfilled. Every attempt records its outcome here so
-- `/limits` can say "the sampler has been failing since <date>".
CREATE TABLE IF NOT EXISTS sampler_health (
    ts         REAL NOT NULL,
    ok         INTEGER NOT NULL,
    error_kind TEXT,
    detail     TEXT,
    source     TEXT
);
CREATE INDEX IF NOT EXISTS idx_sampler_health_ts ON sampler_health (ts);

-- Small key/value scratch for sampler state that must survive between hook
-- invocations - notably the backoff deadline after a 429 from the usage
-- endpoint, which rate-limits its own callers.
CREATE TABLE IF NOT EXISTS sampler_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Plan cost, dated, with the FX rate used. (SPEC.md 3.5)
CREATE TABLE IF NOT EXISTS plan_cost (
    effective_from TEXT PRIMARY KEY,    -- ISO date
    plan           TEXT NOT NULL,
    amount         REAL NOT NULL,
    currency       TEXT NOT NULL,
    usd_per_unit   REAL,
    fx_as_of       TEXT
);
"""


def default_db_path() -> Path:
    env = os.environ.get("CLTRACK_DB")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "claude-value-tracker" / "db.sqlite"


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open (creating if needed) and migrate the store.

    Thread-bound: open a separate connection per thread.
    """
    p = Path(path).expanduser() if path is not None else default_db_path()
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema creation/upgrade."""
    conn.executescript(_SCHEMA)
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    else:
        version = int(row[0])
        if version < SCHEMA_VERSION:
            conn.execute(
                "UPDATE schema_version SET version = ?",
                (SCHEMA_VERSION,),
            )

    # Version 1 did not protect gauge_samples from duplicate pool-wide
    # readings.  Remove only later copies before adding the unique expression
    # index; the lowest id is the original observation.  Run this defensively
    # even when the version marker is already current, so a partially applied
    # upgrade cannot make index creation fail.
    conn.execute(
        """
        DELETE FROM gauge_samples
        WHERE id NOT IN (
            SELECT MIN(id)
            FROM gauge_samples
            GROUP BY ts, kind, COALESCE(scope_model, '')
        )
        """
    )

    # SQLite considers NULL values distinct in a UNIQUE constraint.  The
    # coalesced expression makes the pool-wide NULL scope part of the key.
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_gauge_samples_observation
        ON gauge_samples (ts, kind, COALESCE(scope_model, ''))
        """
    )
    conn.commit()


def parse_ts(value: str | float | int | None) -> float | None:
    """ISO-8601 (transcript) or epoch seconds -> epoch seconds UTC."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
