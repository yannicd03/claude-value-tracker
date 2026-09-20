import io
import json
import os
import urllib.error

import pytest

from cltrack import gauge, store


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "tracker.sqlite"
    monkeypatch.setenv("CLTRACK_DB", str(path))
    connection = store.connect(path)
    yield connection
    connection.close()


def _live_payload():
    reset = "2026-09-21T18:00:00+00:00"
    weekly_reset = "2026-09-27T00:00:00+00:00"
    null_bucket_keys = [
        "tangelo",
        "iguana_necktie",
        "omelette_promotional",
        "cinder_cove",
        "copper_kite",
        "harbor_lantern",
        "wattle_ember",
        "amber_ladder",
        "juniper_tide",
        "cedar_ember",
        "amber_gauge",
    ]
    payload = {
        "five_hour": {
            "utilization": 16.0,
            "resets_at": reset,
            "limit_dollars": None,
            "used_dollars": None,
            "remaining_dollars": None,
            "locked_reason": None,
        },
        "seven_day": {
            "utilization": 19.0,
            "resets_at": weekly_reset,
            "limit_dollars": None,
            "used_dollars": None,
            "remaining_dollars": None,
            "locked_reason": None,
        },
        "seven_day_oauth_apps": None,
        "seven_day_opus": None,
        "seven_day_sonnet": None,
        "seven_day_cowork": None,
        "seven_day_omelette": None,
        "nimbus_quill": {"utilization": 0.0, "resets_at": weekly_reset},
        "extra_usage": {"is_enabled": False, "monthly_limit": None},
        "spend": {},
        "member_dashboard_available": False,
        "limits": [
            {
                "kind": "session",
                "group": "session",
                "percent": 16,
                "severity": "normal",
                "resets_at": reset,
                "scope": None,
                "is_active": False,
            },
            {
                "kind": "weekly_all",
                "group": "weekly",
                "percent": 19,
                "severity": "normal",
                "resets_at": weekly_reset,
                "scope": None,
                "is_active": False,
            },
            {
                "kind": "weekly_scoped",
                "group": "weekly",
                "percent": 14,
                "severity": "normal",
                "resets_at": weekly_reset,
                "scope": {
                    "model": {"id": None, "display_name": "Fable"},
                    "surface": None,
                },
                "is_active": False,
            },
        ],
        "seven_day_breakdown": {
            "as_of": "2026-09-21T12:00:00+00:00",
            "window_started_at": "2026-09-14T12:00:00+00:00",
            "rows": [
                {"key": "claude_code", "display_name": "Claude Code", "percent": 95},
                {"key": "chat", "display_name": "Chats", "percent": 3},
                {"key": "cowork", "display_name": "Cowork", "percent": 2},
                {"key": "other", "display_name": "Other", "percent": 0},
            ],
        },
    }
    payload.update({key: None for key in null_bucket_keys})
    return payload


def test_parse_shape_a_including_null_buckets_and_timestamps():
    payload = {
        "five_hour": {
            "utilization": 48.0,
            "resets_at": "2026-09-20T18:00:00+00:00",
        },
        "seven_day": {"utilization": 0.0, "resets_at": 1789918800},
        "seven_day_opus": None,
        "seven_day_fable": {
            "utilization": 13.0,
            "resets_at": "2026-09-27T00:00:00.137919+00:00",
        },
        "extra_usage": {"is_enabled": False, "monthly_limit": None},
    }

    result = gauge.parse_usage(payload)

    assert result.unknown_keys == []
    assert [(r.kind, r.scope_model, r.percent) for r in result.readings] == [
        ("five_hour", None, 48.0),
        ("seven_day", None, 0.0),
        ("seven_day", "fable", 13.0),
    ]
    assert result.readings[0].resets_at == store.parse_ts(payload["five_hour"]["resets_at"])
    assert result.readings[1].resets_at == 1789918800.0


def test_parse_live_payload_reconciles_both_shapes_and_suppresses_null_unknowns():
    result = gauge.parse_usage(_live_payload())

    assert [(r.kind, r.scope_model, r.percent) for r in result.readings] == [
        ("five_hour", None, 16.0),
        ("seven_day", None, 19.0),
        ("seven_day", "fable", 14.0),
    ]
    assert result.unknown_keys == ["nimbus_quill"]
    assert [row.percent for row in result.breakdown] == [95.0, 3.0, 2.0, 0.0]
    assert result.breakdown[0].as_of == store.parse_ts(
        "2026-09-21T12:00:00+00:00"
    )


def test_parse_shape_a_only_falls_back_without_limits():
    payload = {
        "five_hour": {"utilization": 16.0, "resets_at": "2026-09-21T18:00:00Z"},
        "seven_day": {"utilization": 19.0, "resets_at": "2026-09-27T00:00:00Z"},
        "seven_day_fable": {"utilization": 14.0, "resets_at": 1790467200},
    }

    result = gauge.parse_usage(payload)

    assert [(r.kind, r.scope_model, r.percent) for r in result.readings] == [
        ("five_hour", None, 16.0),
        ("seven_day", None, 19.0),
        ("seven_day", "fable", 14.0),
    ]


def test_reconciliation_prefers_shape_b_and_records_numeric_divergence():
    payload = {
        "five_hour": {
            "utilization": 16.0,
            "resets_at": "2026-09-21T18:00:00Z",
        },
        "limits": [
            {
                "kind": "session",
                "percent": 17,
                "resets_at": "2026-09-21T19:00:00Z",
                "scope": None,
            }
        ],
    }

    result = gauge.parse_usage(payload)

    assert result.readings == [
        gauge.GaugeReading(
            kind="five_hour",
            scope_model=None,
            percent=17.0,
            resets_at=store.parse_ts("2026-09-21T19:00:00Z"),
        )
    ]
    assert len(result.health_details) == 1
    assert "schema_drift five_hour/*" in result.health_details[0]
    assert "percent" in result.health_details[0]
    assert "resets_at" in result.health_details[0]


def test_parse_shape_b_uses_display_name_when_model_id_is_null():
    payload = {
        "limits": [
            {"kind": "session", "percent": 48, "resets_at": "2026-09-20T18:00:00Z", "scope": {}},
            {"kind": "weekly_all", "percent": 15, "resets_at": 1789918800, "scope": {}},
            {
                "kind": "weekly_scoped",
                "percent": 22,
                "resets_at": "2026-09-27T13:00:00+00:00",
                "scope": {"model": {"id": None, "display_name": "Fable"}},
            },
            {
                "kind": "future_window",
                "percent": 99,
                "resets_at": "2026-09-27T13:00:00+00:00",
                "scope": {},
            },
        ],
        "extra_usage": {"is_enabled": False},
        "future_top_level": {},
    }

    result = gauge.parse_usage(payload)

    assert result.unknown_keys == ["future_window", "future_top_level"]
    assert [(r.kind, r.scope_model, r.percent) for r in result.readings] == [
        ("five_hour", None, 48.0),
        ("seven_day", None, 15.0),
        ("seven_day", "fable", 22.0),
    ]
    assert result.readings[2].resets_at == store.parse_ts("2026-09-27T13:00:00+00:00")


def test_unknown_shapes_degrade_to_no_readings():
    result = gauge.parse_usage({"new_bucket": {"value": 10}})

    assert result.readings == []
    assert result.unknown_keys == ["new_bucket"]
    assert gauge.parse_usage(["not an object"]).readings == []


def test_statusline_parser_accepts_full_payload_or_rate_limits_block():
    rate_limits = {
        "seven_day": {
            "utilization": 7.5,
            "resets_at": "2026-09-27T13:00:00+00:00",
        }
    }

    full = gauge.parse_statusline_stdin({"rate_limits": rate_limits, "cost_usd": 0.1})
    direct = gauge.parse_statusline_stdin(rate_limits)

    assert full.readings == direct.readings
    assert full.readings[0].kind == "seven_day"
    assert full.readings[0].percent == 7.5


def test_record_archives_the_same_raw_json_on_every_row(db):
    payload = {
        "five_hour": {"utilization": 48, "resets_at": 1789918800},
        "seven_day": {"utilization": 15, "resets_at": 1789918800},
    }
    readings = gauge.parse_usage(payload).readings

    gauge.record(db, readings, raw_payload=payload, ts=123.0, source="oauth_usage")
    rows = db.execute(
        "SELECT kind, percent, source, raw_json FROM gauge_samples ORDER BY id"
    ).fetchall()

    assert len(rows) == 2
    assert [row["kind"] for row in rows] == ["five_hour", "seven_day"]
    assert [row["percent"] for row in rows] == [48.0, 15.0]
    assert {row["source"] for row in rows} == {"oauth_usage"}
    assert {row["raw_json"] for row in rows} == {json.dumps(payload)}


def test_record_dedupes_pool_wide_readings_with_null_scope(db):
    reading = gauge.GaugeReading(
        kind="five_hour",
        scope_model=None,
        percent=16.0,
        resets_at=1789918800.0,
    )

    gauge.record(db, [reading], raw_payload={}, ts=123.0, source="oauth_usage")
    gauge.record(db, [reading], raw_payload={}, ts=123.0, source="oauth_usage")

    assert db.execute("SELECT COUNT(*) FROM gauge_samples").fetchone()[0] == 1


def test_sample_persists_usage_breakdown_with_zero_percent(db, monkeypatch):
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "breakdown-token")
    payload = _live_payload()

    result = gauge.sample(
        db,
        min_interval=0,
        now=1000.0,
        fetcher=lambda token: payload,
    )

    assert result is not None
    rows = db.execute(
        """
        SELECT sample_ts, surface_key, display_name, percent, as_of,
               window_started_at
        FROM usage_breakdown
        ORDER BY surface_key
        """
    ).fetchall()
    assert [(row["surface_key"], row["percent"]) for row in rows] == [
        ("chat", 3.0),
        ("claude_code", 95.0),
        ("cowork", 2.0),
        ("other", 0.0),
    ]
    assert {row["sample_ts"] for row in rows} == {1000.0}
    assert rows[0]["as_of"] == store.parse_ts("2026-09-21T12:00:00+00:00")
    assert rows[0]["window_started_at"] == store.parse_ts(
        "2026-09-14T12:00:00+00:00"
    )


def test_sample_min_interval_uses_the_database_and_does_not_refetch(db, monkeypatch, tmp_path):
    token = "env-token-used-only-in-memory"
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", token)
    calls = []
    payload = {"five_hour": {"utilization": 1, "resets_at": 1789918800}}

    def fake_fetcher(received_token):
        calls.append(received_token)
        return payload

    first = gauge.sample(db, now=1000.0, fetcher=fake_fetcher)
    second = gauge.sample(db, now=1020.0, fetcher=fake_fetcher)

    assert first is not None
    assert second is None
    assert calls == [token]

    cache = tmp_path / "misleading-cache"
    cache.write_text("not a source of truth", encoding="utf-8")
    os.utime(cache, (9999999999, 9999999999))


def test_sample_default_min_interval_is_five_minutes_and_env_overrides(
    db, monkeypatch
):
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "interval-token")
    monkeypatch.delenv("CLTRACK_MIN_INTERVAL", raising=False)
    calls = []
    payload = {"five_hour": {"utilization": 1, "resets_at": 1789918800}}

    def fake_fetcher(token):
        calls.append(token)
        return payload

    assert gauge.DEFAULT_MIN_INTERVAL == 300.0
    assert gauge.sample(db, now=1000.0, fetcher=fake_fetcher) is not None
    assert gauge.sample(db, now=1299.0, fetcher=fake_fetcher) is None
    assert gauge.sample(db, now=1300.0, fetcher=fake_fetcher) is not None

    monkeypatch.setenv("CLTRACK_MIN_INTERVAL", "60")
    assert gauge.sample(db, now=1359.0, fetcher=fake_fetcher) is None
    assert gauge.sample(db, now=1360.0, fetcher=fake_fetcher) is not None
    assert len(calls) == 3


def test_sample_persists_rate_limit_backoff_and_skips_fetch_until_deadline(
    db, monkeypatch
):
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "backoff-token")
    calls = []
    payload = {"five_hour": {"utilization": 2, "resets_at": 1789918800}}

    def fake_fetcher(token):
        calls.append(token)
        if len(calls) == 1:
            raise gauge.UsageRateLimited("rate limited", retry_after=120)
        return payload

    with pytest.raises(gauge.UsageRateLimited):
        gauge.sample(db, min_interval=0, now=1000.0, fetcher=fake_fetcher)

    state = db.execute(
        "SELECT key, value FROM sampler_state ORDER BY key"
    ).fetchall()
    assert {row["key"]: float(row["value"]) for row in state} == {
        "oauth_usage_backoff_count": 1.0,
        "oauth_usage_backoff_deadline": 1120.0,
    }

    assert gauge.sample(db, min_interval=0, now=1100.0, fetcher=fake_fetcher) is None
    assert calls == ["backoff-token"]
    assert gauge.sample(db, min_interval=0, now=1120.0, fetcher=fake_fetcher) is not None
    assert calls == ["backoff-token", "backoff-token"]


def test_sample_records_rate_limit_health_as_recoverable(db, monkeypatch):
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "rate-limit-health-token")

    with pytest.raises(gauge.UsageRateLimited):
        gauge.sample(
            db,
            min_interval=0,
            now=1000.0,
            fetcher=lambda token: (_ for _ in ()).throw(
                gauge.UsageRateLimited("status=429")
            ),
        )

    row = db.execute(
        "SELECT ts, ok, error_kind, detail, source FROM sampler_health"
    ).fetchone()
    assert row["ts"] == 1000.0
    assert row["ok"] == 0
    assert row["error_kind"] == "UsageRateLimited"
    assert "status=429" in row["detail"]
    assert row["source"] == "oauth_usage"


def test_rate_limit_backoff_doubles_and_success_resets_state(db, monkeypatch):
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "backoff-sequence-token")
    monkeypatch.setattr(gauge.random, "uniform", lambda lower, upper: 0.0)
    calls = []
    payload = {"seven_day": {"utilization": 3, "resets_at": 1789918800}}

    def fake_fetcher(token):
        calls.append(token)
        if len(calls) < 3:
            raise gauge.UsageRateLimited("rate limited")
        return payload

    with pytest.raises(gauge.UsageRateLimited):
        gauge.sample(db, min_interval=0, now=1000.0, fetcher=fake_fetcher)
    first_deadline = float(
        db.execute(
            "SELECT value FROM sampler_state WHERE key = ?",
            ("oauth_usage_backoff_deadline",),
        ).fetchone()[0]
    )
    assert first_deadline - 1000.0 == 300.0

    second_now = first_deadline + 1.0
    with pytest.raises(gauge.UsageRateLimited):
        gauge.sample(db, min_interval=0, now=second_now, fetcher=fake_fetcher)
    second_deadline = float(
        db.execute(
            "SELECT value FROM sampler_state WHERE key = ?",
            ("oauth_usage_backoff_deadline",),
        ).fetchone()[0]
    )
    assert second_deadline - second_now == 600.0

    assert (
        gauge.sample(db, min_interval=0, now=second_deadline, fetcher=fake_fetcher)
        is not None
    )
    state = db.execute(
        "SELECT key, value FROM sampler_state ORDER BY key"
    ).fetchall()
    assert {row["key"]: float(row["value"]) for row in state} == {
        "oauth_usage_backoff_count": 0.0,
        "oauth_usage_backoff_deadline": 0.0,
    }


def test_sample_gate_reads_db_not_cache_mtime(tmp_path, monkeypatch):
    db_path = tmp_path / "tracker.sqlite"
    connection = store.connect(db_path)
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", "db-gate-token")
    cache = tmp_path / "cache.json"
    cache.write_text("cache", encoding="utf-8")
    os.utime(cache, (9999999999, 9999999999))
    calls = []

    result = gauge.sample(
        connection,
        now=1000.0,
        fetcher=lambda token: calls.append(token)
        or {"seven_day": {"utilization": 2, "resets_at": 1789918800}},
    )

    connection.close()
    assert result is not None
    assert calls == ["db-gate-token"]


def test_resolve_credentials_prefers_env_and_finds_nested_file(tmp_path, monkeypatch):
    env_token = "environment-token"
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", env_token)
    from_env = gauge.resolve_credentials()
    assert from_env.access_token == env_token
    assert from_env.plan is None

    monkeypatch.delenv("CLTRACK_OAUTH_TOKEN")
    home = tmp_path / "home"
    credentials_path = home / ".claude" / ".credentials.json"
    credentials_path.parent.mkdir(parents=True)
    credentials_path.write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": [
                    {"metadata": {"plan": "ignored-before-token"}},
                    {"oauth": {"access_token": "file-token", "tier": "Max 20x"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    from_file = gauge.resolve_credentials()
    assert from_file.access_token == "file-token"
    assert from_file.plan == "Max 20x"


def test_resolve_credentials_uses_canonical_oauth_shape_and_renders_plan(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("CLTRACK_OAUTH_TOKEN", raising=False)
    home = tmp_path / "home"
    credentials_path = home / ".claude" / ".credentials.json"
    credentials_path.parent.mkdir(parents=True)
    credentials_path.write_text(
        json.dumps(
            {
                "unrelated": {"accessToken": "wrong-token"},
                "claudeAiOauth": {
                    "accessToken": "canonical-token",
                    "rateLimitTier": "default_claude_max_20x",
                    "subscriptionType": "max",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    credentials = gauge.resolve_credentials()

    assert credentials.access_token == "canonical-token"
    assert credentials.plan == "Max 20x"


def test_credential_fallback_ignores_unrelated_access_token(tmp_path, monkeypatch):
    monkeypatch.delenv("CLTRACK_OAUTH_TOKEN", raising=False)
    home = tmp_path / "home"
    credentials_path = home / ".claude" / ".credentials.json"
    credentials_path.parent.mkdir(parents=True)
    credentials_path.write_text(
        json.dumps(
            {
                "other_service": {"accessToken": "u" * 64},
                "legacy": {"OAuthDetails": {"access_token": "fallback-token"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    credentials = gauge.resolve_credentials()

    assert credentials.access_token == "fallback-token"


def test_token_is_not_archived_or_exposed_in_fetch_error(db, monkeypatch):
    token = "super-secret-token"
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", token)
    payload = {"five_hour": {"utilization": 3, "resets_at": 1789918800}}

    gauge.sample(db, now=100.0, fetcher=lambda received: payload)
    raw_json = db.execute("SELECT raw_json FROM gauge_samples").fetchone()[0]
    assert token not in raw_json

    cause = OSError(token)

    def fail(*args, **kwargs):
        raise cause

    monkeypatch.setattr(gauge.urllib.request, "urlopen", fail)
    with pytest.raises(gauge.UsageFetchError) as caught:
        gauge.fetch_usage(token)
    assert token not in str(caught.value)
    assert caught.value.__cause__ is cause


def test_fetch_usage_reports_http_status_and_expires_unauthorized_credentials(
    monkeypatch,
):
    token = "http-secret-token"
    body = f"invalid token {token}; please reauthenticate".encode()
    http_error = urllib.error.HTTPError(
        gauge.USAGE_URL,
        401,
        "Unauthorized",
        hdrs=None,
        fp=io.BytesIO(body),
    )

    def fail(*args, **kwargs):
        raise http_error

    monkeypatch.setattr(gauge.urllib.request, "urlopen", fail)

    with pytest.raises(gauge.CredentialsExpired) as caught:
        gauge.fetch_usage(token)

    assert "401" in str(caught.value)
    assert "reauthenticate" in str(caught.value)
    assert token not in str(caught.value)
    assert caught.value.__cause__ is http_error

    class ErrorResponse:
        status = 503

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"upstream unavailable"

    monkeypatch.setattr(gauge.urllib.request, "urlopen", lambda *args, **kwargs: ErrorResponse())
    with pytest.raises(gauge.UsageFetchError) as caught:
        gauge.fetch_usage(token)
    assert "503" in str(caught.value)
    assert "upstream unavailable" in str(caught.value)
    assert token not in str(caught.value)


def test_fetch_usage_raises_usage_rate_limited_for_429_and_reads_retry_after(
    monkeypatch,
):
    http_error = urllib.error.HTTPError(
        gauge.USAGE_URL,
        429,
        "Too Many Requests",
        hdrs={"Retry-After": "900"},
        fp=io.BytesIO(b'{"error":{"type":"rate_limit_error"}}'),
    )
    monkeypatch.setattr(
        gauge.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(http_error),
    )

    with pytest.raises(gauge.UsageRateLimited) as caught:
        gauge.fetch_usage("rate-limit-token")

    assert not isinstance(caught.value, gauge.UsageFetchError)
    assert caught.value.retry_after == 900.0
    assert "status=429" in str(caught.value)


def test_sample_records_health_for_success_failure_and_skips_noop(db, monkeypatch):
    token = "health-secret-token"
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", token)
    payload = {"five_hour": {"utilization": 4, "resets_at": 1789918800}}

    assert gauge.sample(db, now=1000.0, fetcher=lambda received: payload) is not None
    assert gauge.sample(db, now=1020.0, fetcher=lambda received: payload) is None

    def fail(received):
        raise gauge.UsageFetchError(f"request failed for {received}")

    with pytest.raises(gauge.UsageFetchError):
        gauge.sample(db, now=2000.0, fetcher=fail)

    rows = db.execute(
        """
        SELECT ts, ok, error_kind, detail, source
        FROM sampler_health
        ORDER BY ts
        """
    ).fetchall()
    assert len(rows) == 2
    assert (rows[0]["ts"], rows[0]["ok"], rows[0]["error_kind"], rows[0]["detail"], rows[0]["source"]) == (
        1000.0,
        1,
        None,
        None,
        "oauth_usage",
    )
    assert rows[1]["ts"] == 2000.0
    assert rows[1]["ok"] == 0
    assert rows[1]["error_kind"] == "UsageFetchError"
    assert token not in rows[1]["detail"]
    assert rows[1]["source"] == "oauth_usage"


def test_diagnose_reports_credentials_and_sampler_health(db, monkeypatch):
    monkeypatch.setattr(
        gauge,
        "resolve_credentials",
        lambda: gauge.Credentials("diagnose-token", plan="Max 20x"),
    )
    db.execute(
        "INSERT INTO sampler_health (ts, ok, error_kind, detail, source) VALUES (?, ?, ?, ?, ?)",
        (1000.0, 1, None, None, "oauth_usage"),
    )
    db.execute(
        "INSERT INTO sampler_health (ts, ok, error_kind, detail, source) VALUES (?, ?, ?, ?, ?)",
        (1010.0, 0, "UsageFetchError", "offline", "oauth_usage"),
    )
    db.commit()

    status = gauge.diagnose()

    assert "credentials: found" in status
    assert "plan: Max 20x" in status
    assert "last successful sample" in status
    assert "UsageFetchError" in status
    assert "offline" in status
    assert "diagnose-token" not in status


def test_diagnose_describes_rate_limit_as_expected_and_recoverable(db, monkeypatch):
    monkeypatch.setattr(
        gauge,
        "resolve_credentials",
        lambda: gauge.Credentials("diagnose-rate-limit-token", plan="Max 20x"),
    )
    db.execute(
        "INSERT INTO sampler_health (ts, ok, error_kind, detail, source) VALUES (?, ?, ?, ?, ?)",
        (1010.0, 0, "UsageRateLimited", "UsageRateLimited: status=429", "oauth_usage"),
    )
    db.commit()

    status = gauge.diagnose()

    assert "rate limited" in status
    assert "expected, recoverable" in status
    assert "status=429" in status
    assert "diagnose-rate-limit-token" not in status


def test_health_detail_keeps_status_code_when_body_is_long(db, monkeypatch):
    token = "long-body-token"
    monkeypatch.setenv("CLTRACK_OAUTH_TOKEN", token)
    http_error = urllib.error.HTTPError(
        gauge.USAGE_URL,
        503,
        "Service Unavailable",
        hdrs=None,
        fp=io.BytesIO(b"x" * 2000),
    )
    monkeypatch.setattr(
        gauge.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(http_error),
    )

    with pytest.raises(gauge.UsageFetchError):
        gauge.sample(db, min_interval=0, now=1000.0, fetcher=gauge.fetch_usage)

    detail = db.execute("SELECT detail FROM sampler_health").fetchone()[0]
    assert "status=503" in detail
    assert len(detail) <= 500
    assert token not in detail


def test_fetch_usage_sets_required_headers_without_network(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"five_hour": null}'

    def fake_urlopen(request, timeout):
        seen["request"] = request
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr(gauge.urllib.request, "urlopen", fake_urlopen)
    payload = gauge.fetch_usage("header-test-token", timeout=2.5)

    request = seen["request"]
    assert payload == {"five_hour": None}
    assert request.full_url == gauge.USAGE_URL
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer header-test-token"
    assert request.get_header("Anthropic-beta") == gauge.OAUTH_BETA
    assert request.get_header("Accept") == "application/json"
    assert seen["timeout"] == 2.5


def test_fetch_usage_distinguishes_transport_and_bad_payload(monkeypatch):
    monkeypatch.setattr(
        gauge.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )
    with pytest.raises(gauge.UsageFetchError):
        gauge.fetch_usage("transport-test-token")

    class BadResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"not-json"

    monkeypatch.setattr(gauge.urllib.request, "urlopen", lambda *args, **kwargs: BadResponse())
    with pytest.raises(gauge.UsagePayloadError):
        gauge.fetch_usage("payload-test-token")
