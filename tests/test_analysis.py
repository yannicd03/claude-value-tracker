"""Synthetic, in-memory tests for the read-only analysis layer."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cltrack import config, pricing, store
from cltrack.analysis import (
    build_dashboard,
    build_windows,
    drain_profile,
    detect_drift,
    estimate_capacity,
    fit_weights,
    spend_grid,
    value_series,
    value_report,
    window_pace,
)
from cltrack.model import Estimate, Insufficient


def _request(
    conn,
    request_id: str,
    ts: float,
    *,
    model: str = "claude-sonnet-5",
    project: str | None = "demo",
    tokens: dict[str, int] | None = None,
    cc_version: str | None = None,
) -> None:
    tokens = tokens or {}
    conn.execute(
        """
        INSERT INTO requests (
            request_id, message_id, ts, model, session_id, project,
            is_sidechain, is_subagent, input, cache_write_5m,
            cache_write_1h, cache_read, output, service_tier, speed,
            effort, cc_version, src_file
        ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
        """,
        (
            request_id,
            f"message-{request_id}",
            ts,
            model,
            "session",
            project,
            tokens.get("input", 0),
            tokens.get("cache_write_5m", 0),
            tokens.get("cache_write_1h", 0),
            tokens.get("cache_read", 0),
            tokens.get("output", 0),
            cc_version,
            "synthetic.jsonl",
        ),
    )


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


def _make_cost_windows(
    conn,
    *,
    n_completed: int,
    capacity: float = 100.0,
    kind: str = "five_hour",
    shares: list[float] | None = None,
    versions: tuple[str, str] | None = None,
    with_breakdown: bool = False,
) -> None:
    shares = shares or [1.0] * n_completed
    for index in range(n_completed + 1):
        start = index * 1_000.0
        end = (
            time.time() + 86_400.0
            if index == n_completed
            else (index + 1) * 1_000.0
        )
        p_end = 40.0
        _gauge(conn, start + 100.0, kind, p_end - 1.0, end)
        _gauge(conn, start + 200.0, kind, p_end, end)
        if index >= n_completed:
            continue
        share = shares[index]
        weighted_cost = capacity * share * p_end / 100.0
        input_tokens = int(round(weighted_cost / 2.0 * 1_000_000.0))
        version = None
        if versions is not None:
            version = versions[0] if index < n_completed // 2 else versions[1]
        _request(
            conn,
            f"cost-{kind}-{index}",
            start + 150.0,
            tokens={"input": input_tokens},
            cc_version=version,
        )
        if with_breakdown:
            conn.executemany(
                """
                INSERT INTO usage_breakdown
                    (sample_ts, surface_key, display_name, percent, as_of,
                     window_started_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (start + 200.0, "claude_code", "Claude Code", share * 100.0, end, start),
                    (start + 200.0, "other", "Other", (1.0 - share) * 100.0, end, start),
                ],
            )
    conn.commit()


def _make_weight_windows(conn, *, uniform: bool) -> None:
    vector = pricing.price_vector("claude-sonnet-5")
    for index in range(17):
        start = index * 1_000.0
        end = (index + 1) * 1_000.0
        tokens = {
            "input": 100_000 + index * 7_000,
            "cache_write_5m": 80_000 + (index * 11_000) % 90_000,
            "cache_write_1h": 60_000 + (index * 17_000) % 100_000,
            "cache_read": 50_000 + (index * 23_000) % 80_000,
            "output": 70_000 + (index * 29_000) % 110_000,
        }
        if uniform:
            unit = sum(tokens.values())
            percent = unit / 1_000_000.0 * 100.0 / 1.0
        else:
            weighted = sum(vector[i] * tokens[name] for i, name in enumerate(pricing.TOKEN_CLASSES))
            percent = weighted * 100.0 / 1.0
        _gauge(conn, start + 100.0, "five_hour", percent - 0.1, end)
        _gauge(conn, start + 200.0, "five_hour", percent, end)
        if index < 16:
            _request(conn, f"weight-{uniform}-{index}", start + 150.0, tokens=tokens)
    conn.commit()


def _make_drain_group(
    conn,
    base: float,
    *,
    increments: int = 6,
    points_each: float = 2.0,
    dollars_per_point: float = 1.0,
    gap_after: int | None = None,
) -> None:
    reset = base + 5.0 * 3_600.0
    percent = 0.0
    for index in range(increments + 1):
        if index:
            percent += points_each
        offset = index * 600.0
        if gap_after is not None and index > gap_after:
            offset += 5_401.0
        _gauge(conn, base + offset, "five_hour", percent, reset)
        if index:
            request_ts = base + offset - 300.0
            _request(
                conn,
                f"drain-{base}-{index}",
                request_ts,
                tokens={
                    "input": int(
                        round(dollars_per_point * points_each / 2.0 * 1_000_000.0)
                    )
                },
            )
    conn.commit()


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


def test_build_windows_closes_on_reset_change_and_skips_live_tail(conn):
    _gauge(conn, 10.0, "five_hour", 10.0, 100.0)
    _gauge(conn, 50.0, "five_hour", 30.0, 100.0)
    _request(conn, "first", 40.0, tokens={"input": 1_000_000})
    _gauge(conn, 110.0, "five_hour", 20.0, 300.0)
    _gauge(conn, 150.0, "five_hour", 40.0, 300.0)
    _request(conn, "second", 140.0, tokens={"input": 2_000_000})
    _gauge(conn, 210.0, "five_hour", 25.0, time.time() + 3_600.0)
    _request(conn, "tail", 220.0, tokens={"input": 99_000_000})
    conn.commit()

    windows = build_windows(conn, "five_hour")

    assert len(windows) == 2
    assert windows[0].start_ts == pytest.approx(100.0 - 5.0 * 3_600.0)
    assert windows[0].end_ts == pytest.approx(100.0)
    assert windows[0].p_end == pytest.approx(30.0)
    assert windows[0].w_usd == pytest.approx(2.0)
    assert windows[0].n_requests == 1
    assert windows[1].start_ts == pytest.approx(100.0)
    assert windows[1].end_ts == pytest.approx(300.0)
    assert windows[1].w_usd == pytest.approx(4.0)
    assert all(window.end_ts <= time.time() for window in windows)


def test_jittered_resets_at_stay_in_one_window(conn):
    base = 1_700_000_000.0
    reset = base + 5.0 * 3_600.0
    _gauge(conn, base + 100.0, "five_hour", 10.0, reset + 0.483)
    _gauge(conn, base + 200.0, "five_hour", 25.0, reset + 0.360)
    _gauge(conn, base + 300.0, "five_hour", 25.0, reset + 0.064)
    conn.commit()

    windows = build_windows(conn, "five_hour")

    assert len(windows) == 1
    assert windows[0].end_ts == pytest.approx(reset + 0.483)
    assert windows[0].p_end == pytest.approx(25.0)


def test_jittered_resets_at_stay_in_one_live_window(conn):
    base = 1_700_000_000.0
    reset = base + 5.0 * 3_600.0
    _gauge(conn, base + 100.0, "five_hour", 10.0, reset + 0.483)
    _gauge(conn, base + 200.0, "five_hour", 25.0, reset + 0.360)
    _gauge(conn, base + 300.0, "five_hour", 40.0, reset + 0.064)
    conn.commit()

    pace = window_pace(conn, now=base + 1_000.0)

    assert len(pace) == 1
    assert pace[0].kind == "five_hour"
    assert pace[0].resets_at == pytest.approx(reset + 0.483)
    assert [point.percent for point in pace[0].points] == pytest.approx(
        [10.0, 25.0, 40.0]
    )


def test_window_pace_elapsed_percent_is_clamped(conn):
    reset = 1_700_000_000.0
    start = reset - 5.0 * 3_600.0
    _gauge(conn, start, "five_hour", 0.0, reset)
    _gauge(conn, start + 2.5 * 3_600.0, "five_hour", 50.0, reset)
    _gauge(conn, reset, "five_hour", 90.0, reset)
    _gauge(conn, reset + 100.0, "five_hour", 100.0, reset)
    conn.commit()

    pace = window_pace(conn, now=reset - 1.0)

    assert len(pace) == 1
    assert pace[0].start_ts == pytest.approx(start)
    assert [point.elapsed_pct for point in pace[0].points] == pytest.approx(
        [0.0, 50.0, 100.0, 100.0]
    )


def test_window_pace_excludes_completed_windows_and_keeps_only_latest_live_window(conn):
    now = 1_800_000_000.0
    _gauge(conn, now - 2_000.0, "five_hour", 10.0, now - 1.0)
    _gauge(conn, now - 1_000.0, "five_hour", 20.0, now + 5.0 * 3_600.0)
    _gauge(conn, now - 500.0, "five_hour", 30.0, now + 5.0 * 3_600.0)
    _gauge(conn, now - 100.0, "seven_day", 40.0, now + 7.0 * 86_400.0)
    _gauge(
        conn,
        now - 50.0,
        "weekly_scoped",
        50.0,
        now + 7.0 * 86_400.0,
        scope_model="opus",
    )
    _gauge(
        conn,
        now - 1_000.0,
        "weekly_scoped",
        60.0,
        now + 7.0 * 86_400.0,
        scope_model="stale",
    )
    _gauge(
        conn,
        now - 25.0,
        "weekly_scoped",
        70.0,
        now - 1.0,
        scope_model="stale",
    )
    conn.commit()

    pace = window_pace(conn, now=now)

    assert [(item.kind, item.scope_model) for item in pace] == [
        ("five_hour", None),
        ("seven_day", None),
        ("weekly_scoped", "opus"),
    ]
    assert len(pace[0].points) == 2
    assert [point.percent for point in pace[0].points] == pytest.approx(
        [20.0, 30.0]
    )


def test_window_start_is_clamped_to_five_hours_after_a_distant_reset(conn):
    base = 1_700_000_000.0
    old_reset = base
    current_reset = base + 7.0 * 86_400.0
    _gauge(conn, base - 100.0, "five_hour", 10.0, old_reset)
    _gauge(conn, base + 7.0 * 86_400.0 - 100.0, "five_hour", 30.0, current_reset)
    conn.commit()

    windows = build_windows(conn, "five_hour")

    current = windows[-1]
    assert current.start_ts == pytest.approx(current_reset - 5.0 * 3_600.0)
    assert current.start_ts > old_reset


def test_window_ledger_stops_at_peak_sample(conn):
    base = 1_700_100_000.0
    reset = base + 5.0 * 3_600.0
    _gauge(conn, base + 100.0, "five_hour", 10.0, reset)
    _request(conn, "before-peak", base + 150.0, tokens={"input": 1_000_000})
    _gauge(conn, base + 200.0, "five_hour", 30.0, reset)
    _request(conn, "after-peak", base + 250.0, tokens={"input": 99_000_000})
    conn.commit()

    window = build_windows(conn, "five_hour")[0]

    assert window.w_usd == pytest.approx(2.0)
    assert window.n_requests == 1
    assert window.c_hat == pytest.approx(2.0 / 0.30)


def test_rejection_peak_marks_window_source(conn):
    base = 1_700_200_000.0
    reset = base + 5.0 * 3_600.0
    _gauge(conn, base + 100.0, "five_hour", 70.0, reset)
    _gauge(
        conn,
        base + 200.0,
        "five_hour",
        100.0,
        reset,
        source="rejection",
    )
    conn.commit()

    window = build_windows(conn, "five_hour")[0]

    assert window.from_rejection is True


def test_completed_past_tail_is_included_but_future_reset_is_live(conn):
    base = 1_700_300_000.0
    _gauge(conn, base + 100.0, "five_hour", 40.0, base + 5.0 * 3_600.0)
    _gauge(
        conn,
        base + 200.0,
        "five_hour",
        20.0,
        time.time() + 86_400.0,
    )
    conn.commit()

    windows = build_windows(conn, "five_hour")

    assert len(windows) == 1
    assert windows[0].end_ts == pytest.approx(base + 5.0 * 3_600.0)


def test_capacity_recovers_known_capacity_with_bootstrap_ci(conn):
    known = 100.0
    _make_cost_windows(conn, n_completed=15, capacity=known)

    estimate = estimate_capacity(conn, "five_hour")

    assert isinstance(estimate, Estimate)
    assert estimate.method == "upper-envelope-q85"
    assert estimate.value == pytest.approx(known, rel=0.01)
    assert estimate.ci_lo <= known <= estimate.ci_hi
    assert estimate.n == 15


def test_breakdown_adjustment_removes_contamination_and_beats_fallback(conn):
    known = 100.0
    shares = [0.65 if index % 2 else 0.80 for index in range(15)]
    _make_cost_windows(
        conn,
        n_completed=15,
        capacity=known,
        kind="seven_day",
        shares=shares,
        with_breakdown=True,
    )

    adjusted = estimate_capacity(conn, "seven_day")

    assert isinstance(adjusted, Estimate)
    assert adjusted.method == "breakdown-adjusted-median"
    assert adjusted.value == pytest.approx(known, rel=0.02)

    fallback_conn = store.connect(":memory:")
    try:
        _make_cost_windows(
            fallback_conn,
            n_completed=15,
            capacity=known,
            kind="seven_day",
            shares=shares,
            with_breakdown=False,
        )
        fallback = estimate_capacity(fallback_conn, "seven_day")
    finally:
        fallback_conn.close()
    assert isinstance(fallback, Estimate)
    assert fallback.method == "upper-envelope-q85"
    assert fallback.value < known * 0.9


def test_capacity_feature_detection_without_breakdown_table(conn):
    _make_cost_windows(conn, n_completed=12, capacity=80.0)
    conn.execute("DROP TABLE usage_breakdown")
    conn.commit()

    estimate = estimate_capacity(conn, "five_hour")

    assert isinstance(estimate, Estimate)
    assert estimate.method == "upper-envelope-q85"


def test_capacity_is_insufficient_below_twelve_windows(conn):
    _make_cost_windows(conn, n_completed=11, capacity=100.0)

    estimate = estimate_capacity(conn, "five_hour")

    assert isinstance(estimate, Insufficient)
    assert estimate.have == 11
    assert estimate.need == 12


def test_fit_weights_recovers_price_shape_and_uniform_shape(conn):
    _make_weight_windows(conn, uniform=False)
    fit = fit_weights(conn, "five_hour")

    assert fit.verdict == "price-weighted"
    assert fit.r2 is not None and fit.r2 >= 0.9
    for token_class in pricing.TOKEN_CLASSES:
        assert fit.weights[token_class] == pytest.approx(
            fit.price_ratios[token_class], rel=0.08
        )

    uniform_conn = store.connect(":memory:")
    try:
        _make_weight_windows(uniform_conn, uniform=True)
        uniform_fit = fit_weights(uniform_conn, "five_hour")
    finally:
        uniform_conn.close()
    assert uniform_fit.verdict == "uniform"
    assert all(value == pytest.approx(1.0, rel=0.08) for value in uniform_fit.weights.values())


def test_drift_finds_injected_step_and_surfaces_version_confounding(conn):
    _make_cost_windows(
        conn,
        n_completed=24,
        capacity=100.0,
        versions=("1.0", "2.0"),
    )
    # Rewrite the latter half's ledger to represent a 150-dollar capacity at
    # the same 40% utilization.  The request rows are deliberately kept
    # simple, so the expected step is unambiguous.
    for index in range(12, 24):
        row = conn.execute(
            "SELECT request_id FROM requests WHERE request_id = ?",
            (f"cost-five_hour-{index}",),
        ).fetchone()
        conn.execute("DELETE FROM requests WHERE request_id = ?", (row[0],))
        _request(
            conn,
            f"cost-five_hour-{index}",
            index * 1_000.0 + 150.0,
            tokens={"input": int(150.0 * 0.4 / 2.0 * 1_000_000.0)},
            cc_version="2.0",
        )
    conn.commit()

    points, status = detect_drift(conn, "five_hour")

    assert status is None
    assert points
    point = min(points, key=lambda item: abs(item.n_before - 12))
    assert point.n_before == 12
    assert point.n_after == 12
    assert point.before == pytest.approx(100.0, rel=0.02)
    assert point.after == pytest.approx(150.0, rel=0.02)
    assert point.delta_pct == pytest.approx(50.0, rel=0.05)
    assert point.is_version_confounded is True
    assert point.versions_before == ("1.0",)
    assert point.versions_after == ("2.0",)


def test_clean_capacity_series_has_no_change_point(conn):
    _make_cost_windows(conn, n_completed=24, capacity=100.0)

    points, status = detect_drift(conn, "five_hour")

    assert status is None
    assert points == []


def test_value_series_zero_fills_and_splits_raw_models_and_plan_dates(conn):
    day_one = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
    day_three = datetime(2024, 1, 3, tzinfo=timezone.utc).timestamp()
    _request(
        conn,
        "series-sonnet",
        day_one + 3_600.0,
        model="claude-sonnet-5",
        tokens={"input": 1_000_000},
    )
    _request(
        conn,
        "series-opus",
        day_three + 3_600.0,
        model="claude-opus-5",
        tokens={"input": 1_000_000},
    )
    conn.commit()

    cfg = config.Config(
        plan=config.PlanCost(
            amount=100.0,
            currency="USD",
            effective_from="2024-01-02",
        )
    )
    series = value_series(conn, cfg, tz=timezone.utc)

    assert [day.day for day in series.days] == [
        "2024-01-01",
        "2024-01-02",
        "2024-01-03",
    ]
    assert series.days[0].delivered_usd == pytest.approx(2.0)
    assert series.days[0].by_model == {"claude-sonnet-5": pytest.approx(2.0)}
    assert series.days[1].delivered_usd == 0.0
    assert series.days[1].n_requests == 0
    assert series.days[2].by_model == {"claude-opus-5": pytest.approx(5.0)}
    assert series.plan_usd_per_day == pytest.approx(100.0 * 12.0 / 365.25)
    assert series.plan_effective_from == pytest.approx(
        datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp()
    )

    eur_series = value_series(
        conn,
        config.Config(plan=config.PlanCost(amount=100.0, currency="EUR")),
        tz=timezone.utc,
    )
    assert eur_series.plan_usd_per_day is None


def test_drain_profile_pools_known_ratio_and_separates_peak_hours(conn):
    peak_base = datetime(2024, 7, 8, 12, 0, tzinfo=timezone.utc).timestamp()
    off_peak_base = datetime(2024, 7, 8, 20, 0, tzinfo=timezone.utc).timestamp()
    _make_drain_group(conn, peak_base, dollars_per_point=3.0)
    _make_drain_group(conn, off_peak_base, dollars_per_point=1.0)

    profile = drain_profile(conn, tz=timezone.utc)

    assert len(profile.by_hour) == 24
    assert profile.tz_name == "UTC"
    assert profile.peak is not None and profile.off_peak is not None
    assert isinstance(profile.peak.usd_per_percent, Estimate)
    assert isinstance(profile.off_peak.usd_per_percent, Estimate)
    assert profile.peak.usd_per_percent.value == pytest.approx(3.0)
    assert profile.off_peak.usd_per_percent.value == pytest.approx(1.0)
    assert profile.peak.n_increments == 6
    assert profile.off_peak.n_increments == 6
    assert profile.peak_definition == "weekdays 05:00-11:00 America/Los_Angeles"


def test_drain_profile_reports_thresholds_and_drops_long_gaps(conn):
    base = datetime(2024, 7, 8, 12, 0, tzinfo=timezone.utc).timestamp()
    _make_drain_group(conn, base, increments=3)
    profile = drain_profile(conn, tz=timezone.utc)
    short = profile.by_hour[12].usd_per_percent
    assert isinstance(short, Insufficient)
    assert short.have == 3
    assert short.need == 6

    points_conn = store.connect(":memory:")
    try:
        _make_drain_group(points_conn, base, points_each=1.0)
        points_profile = drain_profile(points_conn, tz=timezone.utc)
    finally:
        points_conn.close()
    points_short = points_profile.by_hour[12].usd_per_percent
    assert isinstance(points_short, Insufficient)
    assert points_short.have == pytest.approx(6.0)
    assert points_short.need == pytest.approx(10.0)
    assert "percentage points" in points_short.reason

    gap_conn = store.connect(":memory:")
    try:
        _make_drain_group(gap_conn, base, gap_after=3)
        gap_profile = drain_profile(gap_conn, tz=timezone.utc)
    finally:
        gap_conn.close()
    assert sum(bucket.n_increments for bucket in gap_profile.by_hour) == 5


def test_spend_grid_places_requests_in_local_utc_cells(conn):
    monday = datetime(2024, 1, 1, 13, 0, tzinfo=timezone.utc).timestamp()
    tuesday = datetime(2024, 1, 2, 14, 0, tzinfo=timezone.utc).timestamp()
    _request(conn, "grid-mon", monday, tokens={"input": 1_000_000})
    _request(conn, "grid-tue", tuesday, tokens={"input": 500_000})
    conn.commit()

    grid = spend_grid(conn, tz=timezone.utc)

    assert grid.tz_name == "UTC"
    assert grid.usd[0][13] == pytest.approx(2.0)
    assert grid.n_requests[0][13] == 1
    assert grid.usd[1][14] == pytest.approx(1.0)
    assert grid.n_requests[1][14] == 1
    assert grid.start_ts == pytest.approx(monday)
    assert grid.end_ts == pytest.approx(tuesday)


def test_value_report_arithmetic_and_unknown_non_usd_fx(conn, tmp_path: Path):
    _request(
        conn,
        "value-1",
        100.0,
        model="claude-sonnet-5",
        project="alpha",
        tokens={"input": 1_000_000, "output": 500_000},
    )
    _request(
        conn,
        "value-2",
        200.0,
        model="claude-opus-5",
        project="beta",
        tokens={"input": 500_000},
    )
    conn.commit()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[plan]\namount = 100\ncurrency = 'EUR'\n")
    cfg = config.load(cfg_path)

    report = value_report(conn, 0.0, 300.0, cfg)

    assert report.delivered_usd == pytest.approx(9.5)
    assert report.n_requests == 2
    assert report.by_model["claude-sonnet-5"] == pytest.approx(7.0)
    assert report.by_model["claude-opus-5"] == pytest.approx(2.5)
    assert report.by_project == {"alpha": pytest.approx(7.0), "beta": pytest.approx(2.5)}
    assert report.plan_cost_usd is None
    assert report.realized_multiple is None
    assert report.pricing_caveat is True


def test_dashboard_degrades_cleanly_on_almost_empty_store(conn):
    cfg = config.Config(plan=config.PlanCost())

    dashboard = build_dashboard(conn, cfg)

    assert dashboard.value is not None
    assert dashboard.value.delivered_usd == 0.0
    assert dashboard.now == []
    assert isinstance(dashboard.capacity["five_hour"], Insufficient)
    assert isinstance(dashboard.capacity["seven_day"], Insufficient)
    assert isinstance(dashboard.drift_status, Insufficient)
    assert dashboard.health is not None
    assert dashboard.health.is_healthy is False
    assert dashboard.value_series is not None
    assert dashboard.value_series.days == []
    assert dashboard.windows["five_hour"] == []
    assert dashboard.windows["seven_day"] == []
    assert dashboard.drain is not None
    assert dashboard.spend_grid is not None
    assert dashboard.pace == []


def test_dashboard_with_one_gauge_sample_keeps_value_usable(conn):
    _gauge(conn, 100.0, "five_hour", 24.0, 500.0)
    conn.commit()

    dashboard = build_dashboard(conn, config.Config(plan=config.PlanCost()))

    assert len(dashboard.now) == 1
    assert dashboard.value is not None
    assert dashboard.value.delivered_usd == 0.0
    assert isinstance(dashboard.capacity["five_hour"], Insufficient)
    assert isinstance(dashboard.drift_status, Insufficient)


def test_weight_fit_refuses_an_underdetermined_fit():
    """Fewer windows than free weights must yield no r2 and no weights.

    NNLS happily returns a vector for an underdetermined system - typically a
    degenerate one loading everything onto `input` - and scoring it produces a
    number that reads like a finding. SPEC.md 3.3 makes this fit the project's
    gate for whether the dollar figures mean anything, so a spurious R2 here is
    load-bearing, not cosmetic. Observed live before the gate: `R2 -0.521, n=4`.
    """
    from cltrack import analysis, pricing

    need = len(pricing.TOKEN_CLASSES) * analysis._WINDOWS_PER_WEIGHT
    assert need > len(pricing.TOKEN_CLASSES), (
        "the minimum must exceed the number of free weights, or the fit can "
        "still be underdetermined at exactly the threshold"
    )

    conn = store.connect(":memory:")
    try:
        fit = analysis.fit_weights(conn, "five_hour")
    finally:
        conn.close()

    assert fit.r2 is None, "an underdetermined fit must not report a score"
    assert not fit.weights, "an underdetermined fit must not report weights"
    assert fit.verdict == "undetermined"
    assert fit.need == need
    assert fit.n < fit.need


def test_weight_fit_insufficiency_renders_without_leaking_a_number():
    """The renderer must print the shortfall, never a plausible-looking score."""
    from cltrack import report
    from cltrack.model import WeightFit

    lines = report._weight_terminal_lines(
        WeightFit(n=4, r2=None, need=15, verdict="undetermined"), 100
    )
    text = " ".join(lines)
    assert "insufficient data (n=4, need >= 15)" in text
    assert "R²" not in text and "R2" not in text
    assert "0.5" not in text and "-0." not in text
