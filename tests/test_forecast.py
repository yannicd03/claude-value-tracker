"""Synthetic, in-memory tests for the live-window forecast."""

from __future__ import annotations

import json
import time
from datetime import datetime

import numpy as np
import pytest

from cltrack import analysis, cli, config, store
from cltrack.analysis import estimate_capacity
from cltrack.forecast import build_forecast, forecast_to_dict, render_lines
from cltrack.model import Estimate


HOUR = 3_600.0
FIVE_HOURS = 5.0 * HOUR
WEEK = 7.0 * 86_400.0

WINDOW_KEYS = {
    "kind", "scope_model", "label", "start_ts", "resets_at", "length_s",
    "points", "last_ts", "last_pct", "elapsed_pct", "hours_left", "avg_rate",
    "recent_rate", "rate_lo", "rate_mid", "rate_hi", "pct_at_reset_lo",
    "pct_at_reset_mid", "pct_at_reset_hi", "cap_ts_lo", "cap_ts_mid",
    "cap_ts_hi", "safe_rate", "verdict", "ghosts", "capacity", "capacity_early",
}
TOP_KEYS = {
    "generated_at", "utc_offset_seconds", "windows", "sampler", "latest_sample_ts",
    "capacity_history",
}
HISTORY_KEYS = {"label", "method", "windows", "rolling"}
HISTORY_WINDOW_KEYS = {
    "start_ts", "end_ts", "c_hat", "p_end", "is_live", "contaminated", "from_rejection",
}
ROLLING_KEYS = {"ts", "value", "ci_lo", "ci_hi", "n", "is_early"}
EARLY_KEYS = {"value", "ci_lo", "ci_hi", "n", "need", "method", "includes_live"}


def _gauge(
    conn,
    ts: float,
    kind: str,
    percent: float,
    resets_at: float,
    *,
    source: str = "synthetic",
    scope_model: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO gauge_samples
            (ts, kind, scope_model, percent, resets_at, source, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, '{}')
        """,
        (ts, kind, scope_model, percent, resets_at, source),
    )


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def cfg():
    return config.Config(plan=config.PlanCost())


def _steady_five_hour(conn, reset: float, *, n: int = 7) -> float:
    """Samples every 10 min from the window start, +5 points each (30 %/h)."""

    start = reset - FIVE_HOURS
    for index in range(n):
        _gauge(conn, start + index * 600.0, "five_hour", 5.0 * index, reset)
    conn.commit()
    return start + (n - 1) * 600.0


def test_steady_five_hour_window_projects_cap(conn, cfg):
    reset = 1_700_000_000.0
    last_ts = _steady_five_hour(conn, reset)
    now = last_ts + 60.0

    forecast = build_forecast(conn, cfg, now=now)

    assert len(forecast.windows) == 1
    window = forecast.windows[0]
    assert window.label == "5-hour"
    assert window.length_s == FIVE_HOURS
    assert window.last_pct == 30.0
    assert window.avg_rate == pytest.approx(30.0)
    assert window.recent_rate == pytest.approx(30.0)
    assert window.rate_lo == pytest.approx(window.rate_hi)
    # 70 points left at 30 %/h is 2h20m, well inside the 4h left.
    assert window.cap_ts_mid == pytest.approx(last_ts + 70.0 / 30.0 * HOUR)
    assert window.pct_at_reset_mid == pytest.approx(30.0 + 30.0 * 4.0)
    assert window.verdict == "will_cap"
    assert window.elapsed_pct == pytest.approx(100.0 * (now - (reset - FIVE_HOURS)) / FIVE_HOURS)
    assert window.hours_left == pytest.approx((reset - now) / HOUR)
    assert window.safe_rate == pytest.approx(70.0 / 4.0)
    assert window.points[0] == [reset - FIVE_HOURS, 0.0]


def test_slow_five_hour_window_is_ok(conn, cfg):
    reset = 1_700_000_000.0
    start = reset - FIVE_HOURS
    for index in range(7):
        _gauge(conn, start + index * 600.0, "five_hour", 1.0 * index, reset)
    conn.commit()

    window = build_forecast(conn, cfg, now=start + 3_700.0).windows[0]

    assert window.avg_rate == pytest.approx(6.0)
    assert window.cap_ts_mid is None
    assert window.pct_at_reset_hi == pytest.approx(6.0 + 6.0 * 4.0)
    assert window.verdict == "ok"


def test_weekly_burst_widens_the_band(conn, cfg):
    reset = 1_700_000_000.0
    start = reset - WEEK
    # Two quiet days at 0.5 %/h, then a 6 h burst at 4 %/h.
    ts = start
    percent = 0.0
    while ts < start + 48.0 * HOUR:
        _gauge(conn, ts, "seven_day", percent, reset)
        ts += HOUR
        percent += 0.5
    for _ in range(7):
        _gauge(conn, ts, "seven_day", percent, reset)
        ts += HOUR
        percent += 4.0
    conn.commit()

    window = build_forecast(conn, cfg, now=ts).windows[0]

    assert window.label == "Weekly"
    assert window.length_s == WEEK
    assert window.recent_rate > window.avg_rate
    assert window.rate_lo == pytest.approx(window.avg_rate)
    assert window.rate_hi == pytest.approx(window.recent_rate)
    assert window.rate_lo < window.rate_mid < window.rate_hi
    assert window.pct_at_reset_lo < window.pct_at_reset_mid < window.pct_at_reset_hi


def test_single_sample_has_no_projection(conn, cfg):
    reset = 1_700_000_000.0
    start = reset - FIVE_HOURS
    _gauge(conn, start + 10.0, "five_hour", 3.0, reset)
    conn.commit()

    window = build_forecast(conn, cfg, now=start + 20.0).windows[0]

    assert window.avg_rate is None
    assert window.recent_rate is None
    for name in (
        "rate_lo", "rate_mid", "rate_hi",
        "pct_at_reset_lo", "pct_at_reset_mid", "pct_at_reset_hi",
        "cap_ts_lo", "cap_ts_mid", "cap_ts_hi", "verdict",
    ):
        assert getattr(window, name) is None, name
    assert "no rate yet" in render_lines(build_forecast(conn, cfg, now=start + 20.0))


def test_full_window_is_capped(conn, cfg):
    reset = 1_700_000_000.0
    start = reset - FIVE_HOURS
    _gauge(conn, start + HOUR, "five_hour", 60.0, reset)
    _gauge(conn, start + 2.0 * HOUR, "five_hour", 100.0, reset)
    conn.commit()

    window = build_forecast(conn, cfg, now=start + 2.0 * HOUR + 60.0).windows[0]

    assert window.verdict == "capped"
    assert window.safe_rate == 0.0
    assert window.cap_ts_lo == window.cap_ts_mid == window.cap_ts_hi == start + 2.0 * HOUR


def test_ghosts_are_completed_windows_newest_first(conn, cfg):
    reset = 1_700_000_000.0
    for back, top in ((2, 40.0), (1, 80.0)):
        old_reset = reset - back * FIVE_HOURS
        old_start = old_reset - FIVE_HOURS
        _gauge(conn, old_start + HOUR, "five_hour", top / 2.0, old_reset)
        _gauge(conn, old_start + 4.0 * HOUR, "five_hour", top, old_reset)
    # A rejection-only window is not a usable ghost.
    _gauge(conn, reset - 3.0 * FIVE_HOURS - HOUR, "five_hour", 100.0,
           reset - 3.0 * FIVE_HOURS, source="rejection")
    _gauge(conn, reset - 3.0 * FIVE_HOURS - 0.5 * HOUR, "five_hour", 100.0,
           reset - 3.0 * FIVE_HOURS, source="rejection")
    last_ts = _steady_five_hour(conn, reset)

    window = build_forecast(conn, cfg, now=last_ts + 60.0).windows[0]

    assert [ghost.p_end for ghost in window.ghosts] == [80.0, 40.0]
    assert window.ghosts[0].resets_at == reset - FIVE_HOURS
    for ghost in window.ghosts:
        assert all(0.0 <= frac <= 1.0 for frac, _ in ghost.points)
    assert window.ghosts[0].points == [[0.2, 40.0], [0.8, 80.0]]

    limited = build_forecast(conn, cfg, now=last_ts + 60.0, history=1).windows[0]
    assert [ghost.p_end for ghost in limited.ghosts] == [80.0]


def test_scoped_weekly_window_is_labelled(conn, cfg):
    reset = 1_700_000_000.0
    start = reset - WEEK
    _gauge(conn, start + HOUR, "seven_day", 2.0, reset)
    _gauge(conn, start + HOUR, "seven_day", 1.0, reset, scope_model="fable")
    _gauge(conn, start + 4.0 * HOUR, "five_hour", 5.0, start + 5.0 * HOUR)
    conn.commit()

    forecast = build_forecast(conn, cfg, now=start + 4.0 * HOUR + 60.0)

    assert [window.label for window in forecast.windows] == [
        "5-hour", "Weekly", "Weekly · fable",
    ]
    assert forecast.windows[2].scope_model == "fable"


def test_forecast_dict_contract(conn, cfg):
    reset = 1_700_000_000.0
    last_ts = _steady_five_hour(conn, reset)
    now = last_ts + 60.0

    payload = forecast_to_dict(build_forecast(conn, cfg, now=now, with_capacity=True))

    assert set(payload) == TOP_KEYS
    expected_offset = datetime.fromtimestamp(now).astimezone().utcoffset().total_seconds()
    assert payload["utc_offset_seconds"] == int(expected_offset)
    assert isinstance(payload["utc_offset_seconds"], int)
    assert payload["latest_sample_ts"] == last_ts
    assert set(payload["sampler"]) == {"last_success", "is_healthy", "consecutive_failures"}
    window = payload["windows"][0]
    assert set(window) == WINDOW_KEYS
    assert window["length_s"] == FIVE_HOURS
    # estimate_capacity judges completeness by wall-clock time, so only the
    # shape is pinned here.
    insufficient = window["capacity"]["insufficient"]
    assert set(insufficient) == {"have", "need", "reason"}
    assert insufficient["need"] == 12
    json.dumps(payload)

    without = forecast_to_dict(build_forecast(conn, cfg, now=now))
    assert without["windows"][0]["capacity"] is None
    assert without["windows"][0]["capacity_early"] is None
    assert without["capacity_history"] is None


def test_empty_store_has_no_windows(conn, cfg):
    forecast = build_forecast(conn, cfg, now=1_700_000_000.0)

    assert forecast.windows == []
    assert forecast.latest_sample_ts is None
    assert render_lines(forecast) == "no live windows\n"


def _set_test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "db.sqlite"))
    monkeypatch.setenv("CLTRACK_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("CLTRACK_CONFIG", str(tmp_path / "missing-config.toml"))


def test_cli_forecast_json(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    seeded = store.connect(tmp_path / "db.sqlite")
    try:
        _gauge(seeded, 2_000.0, "five_hour", 10.0, 4_000_000_000.0)
        seeded.commit()
    finally:
        seeded.close()

    assert cli.main(["forecast", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "windows" in payload
    assert set(payload["windows"][0]) == WINDOW_KEYS

    assert cli.main(["forecast"]) == 0
    assert capsys.readouterr().out.startswith("5-hour: 10% used")


def test_cli_forecast_empty_store(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)

    assert cli.main(["forecast"]) == 0
    assert capsys.readouterr().out == "no live windows\n"


def test_capacity_failure_degrades_to_null(conn, cfg, monkeypatch):
    from cltrack import analysis

    def unpriced(_conn):
        raise ValueError("no price entry")

    monkeypatch.setattr(analysis, "_LedgerIndex", unpriced)
    reset = 1_700_000_000.0
    last_ts = _steady_five_hour(conn, reset)

    forecast = build_forecast(conn, cfg, now=last_ts + 60.0, with_capacity=True)

    assert forecast.windows[0].capacity is None
    assert forecast.windows[0].verdict == "will_cap"


# --- capacity history and early estimate ----------------------------------


def _request(conn, request_id: str, ts: float, dollars: float) -> None:
    """One claude-sonnet-5 request costing ``dollars`` at list price ($2/M input)."""

    conn.execute(
        """
        INSERT INTO requests (
            request_id, message_id, ts, model, session_id, project,
            is_sidechain, is_subagent, input, cache_write_5m,
            cache_write_1h, cache_read, output, service_tier, speed,
            effort, cc_version, src_file
        ) VALUES (?, ?, ?, 'claude-sonnet-5', 'session', 'demo', 0, 0, ?,
                  0, 0, 0, 0, NULL, NULL, NULL, NULL, 'synthetic.jsonl')
        """,
        (request_id, f"message-{request_id}", ts, round(dollars / 2.0 * 1_000_000.0)),
    )


def _caps(n: int) -> list[float]:
    # Distinct, unsorted per-window capacities so medians and quantiles of
    # different trailing sets differ.
    return [100.0 + 37.0 * ((index * 7) % 11) + index for index in range(n)]


def _seed_capacity(
    conn,
    *,
    n_completed: int,
    kind: str = "five_hour",
    p_end: float = 40.0,
    live_pct: float | None = None,
    live_cap: float = 500.0,
    live_last_offset: float = 1_200.0,
    shares: list[float] | None = None,
) -> dict[str, float]:
    """Completed windows back to back before a live window, priced from ``_caps``.

    Timestamps are anchored on the wall clock because estimate_capacity
    judges completeness against ``time.time()``.
    """

    length = FIVE_HOURS if kind == "five_hour" else WEEK
    now = float(int(time.time()))
    live_start = now - length / 2.0
    caps = _caps(n_completed)
    for index in range(n_completed):
        reset = live_start - (n_completed - 1 - index) * length
        start = reset - length
        _gauge(conn, start + 100.0, kind, p_end - 1.0, reset)
        _gauge(conn, start + 200.0, kind, p_end, reset)
        share = shares[index] if shares is not None else 1.0
        _request(conn, f"{kind}-{index}", start + 150.0, caps[index] * share * p_end / 100.0)
        if shares is not None:
            conn.executemany(
                """
                INSERT INTO usage_breakdown
                    (sample_ts, surface_key, display_name, percent, as_of,
                     window_started_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (start + 200.0, "claude_code", "Claude Code", share * 100.0, reset, start),
                    (start + 200.0, "other", "Other", (1.0 - share) * 100.0, reset, start),
                ],
            )
    live_reset = live_start + length
    last_ts = live_start + live_last_offset
    if live_pct is not None:
        _gauge(conn, live_start + 600.0, kind, live_pct / 2.0, live_reset)
        _gauge(conn, last_ts, kind, live_pct, live_reset)
        _request(conn, f"{kind}-live", live_start + 900.0, live_cap * live_pct / 100.0)
    conn.commit()
    return {"now": now, "live_start": live_start, "last_ts": last_ts, "caps": caps}


def _history(conn, cfg, now, kind="five_hour"):
    payload = forecast_to_dict(build_forecast(conn, cfg, now=now, with_capacity=True))
    return payload, payload["capacity_history"][kind]


def test_rolling_starts_at_third_window_and_caps_trailing_set(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=14)
    payload, history = _history(conn, cfg, seeded["now"])

    assert payload["capacity_history"]["seven_day"] is None
    assert history["label"] == "5-hour"
    assert history["method"] == "upper-envelope-q85"
    windows = history["windows"]
    assert len(windows) == 14
    assert [w["c_hat"] for w in windows] == pytest.approx(seeded["caps"])
    assert not any(w["is_live"] for w in windows)

    rolling = history["rolling"]
    assert [point["ts"] for point in rolling] == [w["end_ts"] for w in windows[2:]]
    assert [point["n"] for point in rolling] == [3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 12, 12]
    assert [point["is_early"] for point in rolling] == [True] * 9 + [False] * 3
    caps = seeded["caps"]
    assert rolling[0]["value"] == pytest.approx(float(np.quantile(caps[:3], 0.85)))
    assert rolling[-1]["value"] == pytest.approx(float(np.quantile(caps[-12:], 0.85)))
    assert rolling[-1]["value"] != pytest.approx(float(np.quantile(caps, 0.85)))
    for point in rolling:
        assert point["ci_lo"] <= point["value"] <= point["ci_hi"]


def test_fewer_than_three_windows_have_no_rolling_point(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=2)
    _payload, history = _history(conn, cfg, seeded["now"])

    assert len(history["windows"]) == 2
    assert history["rolling"] == []


def test_low_utilization_windows_are_not_usable(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=4, p_end=15.0)
    payload, history = _history(conn, cfg, seeded["now"])

    assert history is None
    assert payload["capacity_history"] == {"five_hour": None, "seven_day": None}


def test_fresh_live_window_is_included(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=4, live_pct=30.0, live_cap=500.0)
    payload, history = _history(conn, cfg, seeded["now"])

    live = history["windows"][-1]
    assert live["is_live"] is True
    assert live["start_ts"] == seeded["live_start"]
    assert live["end_ts"] == seeded["last_ts"]
    assert live["p_end"] == 30.0
    assert live["c_hat"] == pytest.approx(500.0)
    assert len(history["windows"]) == 5
    assert history["rolling"][-1]["ts"] == seeded["last_ts"]
    assert history["rolling"][-1]["n"] == 5

    window = payload["windows"][0]
    assert window["capacity"]["insufficient"]["have"] == 4
    assert window["capacity_early"]["includes_live"] is True
    assert window["capacity_early"]["n"] == 5


def test_live_window_below_twenty_percent_is_excluded(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=4, live_pct=15.0)
    payload, history = _history(conn, cfg, seeded["now"])

    assert len(history["windows"]) == 4
    assert not any(w["is_live"] for w in history["windows"])
    assert payload["windows"][0]["capacity_early"]["includes_live"] is False


def test_live_window_with_stale_ledger_is_excluded(conn, cfg):
    # Newest request at live_start + 900 s; a last gauge 800 s later is fine,
    # 1100 s later means the ledger is more than 15 min behind.
    fresh = _seed_capacity(conn, n_completed=4, live_pct=30.0, live_last_offset=1_700.0)
    _payload, history = _history(conn, cfg, fresh["now"])
    assert history["windows"][-1]["is_live"] is True

    stale_conn = store.connect(":memory:")
    try:
        stale = _seed_capacity(
            stale_conn, n_completed=4, live_pct=30.0, live_last_offset=2_000.0
        )
        _payload, history = _history(stale_conn, cfg, stale["now"])
        assert len(history["windows"]) == 4
        assert not any(w["is_live"] for w in history["windows"])
    finally:
        stale_conn.close()


def test_capacity_early_for_insufficient_kind(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=5, live_pct=10.0)
    payload, history = _history(conn, cfg, seeded["now"])

    window = payload["windows"][0]
    assert "insufficient" in window["capacity"]
    early = window["capacity_early"]
    assert set(early) == EARLY_KEYS
    last = history["rolling"][-1]
    assert early["value"] == last["value"]
    assert (early["ci_lo"], early["ci_hi"], early["n"]) == (last["ci_lo"], last["ci_hi"], 5)
    assert early["need"] == 12
    assert early["method"] == "upper-envelope-q85 (early)"
    assert early["includes_live"] is False

    text = render_lines(build_forecast(conn, cfg, now=seeded["now"], with_capacity=True))
    assert f" · early ≈ ${early['value']:,.0f} (n=5 of 12)" in text


def test_capacity_early_null_when_main_estimate_exists(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=13, live_pct=10.0)
    payload = forecast_to_dict(
        build_forecast(conn, cfg, now=seeded["now"], with_capacity=True)
    )

    window = payload["windows"][0]
    assert window["capacity"]["n"] == 13
    assert window["capacity_early"] is None
    text = render_lines(build_forecast(conn, cfg, now=seeded["now"], with_capacity=True))
    assert f" · 100% ≈ ${window['capacity']['value']:,.0f} (n=13)" in text


def test_capacity_early_null_for_scoped_windows(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=5, live_pct=10.0)
    live_reset = seeded["live_start"] + FIVE_HOURS
    _gauge(conn, seeded["last_ts"], "five_hour", 30.0, live_reset, scope_model="fable")
    conn.commit()

    payload = forecast_to_dict(
        build_forecast(conn, cfg, now=seeded["now"], with_capacity=True)
    )

    scoped = [w for w in payload["windows"] if w["scope_model"] == "fable"]
    assert len(scoped) == 1
    assert "insufficient" in scoped[0]["capacity"]
    assert scoped[0]["capacity_early"] is None
    pool = next(w for w in payload["windows"] if w["scope_model"] is None)
    assert pool["capacity_early"] is not None


def test_insufficient_without_early_renders_counts(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=2, live_pct=10.0)

    text = render_lines(build_forecast(conn, cfg, now=seeded["now"], with_capacity=True))

    assert " · $ size insufficient (n=2, need 12)" in text


@pytest.mark.parametrize(
    ("kind", "shares", "method"),
    [
        ("five_hour", None, "upper-envelope-q85"),
        ("seven_day", [0.5 + 0.04 * i for i in range(12)], "breakdown-adjusted-median"),
    ],
)
def test_last_rolling_point_matches_estimate_capacity(conn, cfg, kind, shares, method):
    seeded = _seed_capacity(conn, n_completed=12, kind=kind, shares=shares)
    _payload, history = _history(conn, cfg, seeded["now"], kind=kind)

    estimate = estimate_capacity(conn, kind, _ledger=analysis._LedgerIndex(conn))
    assert isinstance(estimate, Estimate)
    assert estimate.method == method
    last = history["rolling"][-1]
    assert last["is_early"] is False
    assert last["n"] == estimate.n == 12
    assert last["value"] == pytest.approx(estimate.value)
    assert last["ci_lo"] == pytest.approx(estimate.ci_lo)
    assert last["ci_hi"] == pytest.approx(estimate.ci_hi)
    assert history["method"] == method
    if shares is not None:
        assert all(w["contaminated"] for w in history["windows"])
        assert [w["c_hat"] for w in history["windows"]] == pytest.approx(seeded["caps"])


def test_capacity_history_json_contract(conn, cfg):
    seeded = _seed_capacity(conn, n_completed=4, live_pct=30.0)
    payload, history = _history(conn, cfg, seeded["now"])

    assert set(payload) == TOP_KEYS
    assert set(payload["capacity_history"]) == {"five_hour", "seven_day"}
    assert set(history) == HISTORY_KEYS
    for entry in history["windows"]:
        assert set(entry) == HISTORY_WINDOW_KEYS
    assert history["rolling"]
    for point in history["rolling"]:
        assert set(point) == ROLLING_KEYS
    for window in payload["windows"]:
        assert set(window) == WINDOW_KEYS
    json.dumps(payload)


def test_cli_forecast_ingest_flag_scans(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(cli.ingest, "scan", lambda conn, roots=None: calls.append(roots))

    assert cli.main(["forecast", "--json"]) == 0
    assert calls == []
    capsys.readouterr()

    assert cli.main(["forecast", "--json", "--capacity", "--ingest"]) == 0
    assert calls == [tmp_path / "projects"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["capacity_history"] == {"five_hour": None, "seven_day": None}
