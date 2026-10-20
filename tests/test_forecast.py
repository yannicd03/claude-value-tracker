"""Synthetic, in-memory tests for the live-window forecast."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from cltrack import cli, config, store
from cltrack.forecast import build_forecast, forecast_to_dict, render_lines


HOUR = 3_600.0
FIVE_HOURS = 5.0 * HOUR
WEEK = 7.0 * 86_400.0

WINDOW_KEYS = {
    "kind", "scope_model", "label", "start_ts", "resets_at", "length_s",
    "points", "last_ts", "last_pct", "elapsed_pct", "hours_left", "avg_rate",
    "recent_rate", "rate_lo", "rate_mid", "rate_hi", "pct_at_reset_lo",
    "pct_at_reset_mid", "pct_at_reset_hi", "cap_ts_lo", "cap_ts_mid",
    "cap_ts_hi", "safe_rate", "verdict", "ghosts", "capacity",
}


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

    assert set(payload) == {
        "generated_at", "utc_offset_seconds", "windows", "sampler", "latest_sample_ts",
    }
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
