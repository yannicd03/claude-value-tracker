"""Synthetic, in-memory tests for the read-only analysis layer."""

from __future__ import annotations

from pathlib import Path

import pytest

from cltrack import config, pricing, store
from cltrack.analysis import (
    build_dashboard,
    build_windows,
    detect_drift,
    estimate_capacity,
    fit_weights,
    value_report,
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


def _gauge(conn, ts: float, kind: str, percent: float, resets_at: float) -> None:
    conn.execute(
        """
        INSERT INTO gauge_samples
            (ts, kind, scope_model, percent, resets_at, source, raw_json)
        VALUES (?, ?, NULL, ?, ?, 'synthetic', '{}')
        """,
        (ts, kind, percent, resets_at),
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
        end = (index + 1) * 1_000.0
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
            start + 250.0,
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
            _request(conn, f"weight-{uniform}-{index}", start + 250.0, tokens=tokens)
    conn.commit()


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


def test_build_windows_closes_on_reset_change_and_skips_open_tail(conn):
    _gauge(conn, 10.0, "five_hour", 10.0, 100.0)
    _gauge(conn, 50.0, "five_hour", 30.0, 100.0)
    _request(conn, "first", 60.0, tokens={"input": 1_000_000})
    _gauge(conn, 110.0, "five_hour", 20.0, 200.0)
    _gauge(conn, 150.0, "five_hour", 40.0, 200.0)
    _request(conn, "second", 160.0, tokens={"input": 2_000_000})
    _gauge(conn, 210.0, "five_hour", 25.0, 300.0)
    _request(conn, "tail", 220.0, tokens={"input": 99_000_000})
    conn.commit()

    windows = build_windows(conn, "five_hour")

    assert len(windows) == 2
    assert windows[0].start_ts == pytest.approx(10.0)
    assert windows[0].end_ts == pytest.approx(100.0)
    assert windows[0].p_end == pytest.approx(30.0)
    assert windows[0].w_usd == pytest.approx(2.0)
    assert windows[0].n_requests == 1
    assert windows[1].start_ts == pytest.approx(100.0)
    assert windows[1].end_ts == pytest.approx(200.0)
    assert windows[1].w_usd == pytest.approx(4.0)
    assert all(window.end_ts != 300.0 for window in windows)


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
            index * 1_000.0 + 250.0,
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
