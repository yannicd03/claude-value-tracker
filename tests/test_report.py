from __future__ import annotations

import re
from html import unescape

from cltrack import model, report


NOW = 1_790_000_000.0


def _dashboard(*, insufficient: bool = False) -> model.Dashboard:
    capacity = {
        "five_hour": (
            model.Insufficient(have=1, need=12, reason="gauge windows")
            if insufficient
            else model.Estimate(125.0, 100.0, 150.0, n=12, method="bootstrap")
        ),
        "seven_day": model.Estimate(980.0, 800.0, 1_150.0, n=14, method="bootstrap"),
    }
    return model.Dashboard(
        generated_at=NOW,
        now=[
            model.UsageNow(
                kind="five_hour",
                scope_model=None,
                percent=73.2,
                resets_at=NOW + 3_600,
                sampled_at=NOW,
                headroom_usd=model.Estimate(33.75, 25.0, 42.0, n=12),
                burn_usd_per_hour=4.25,
                projected_exhaustion=NOW + 9_000,
            ),
            model.UsageNow(
                kind="seven_day",
                scope_model=None,
                percent=41.0,
                resets_at=NOW + 86_400,
                sampled_at=NOW,
                headroom_usd=model.Estimate(120.0, 100.0, 140.0, n=14),
            ),
        ],
        surfaces=[
            model.SurfaceShare("claude_code", "Claude Code", 72.0),
            model.SurfaceShare("chat", "Chat", 18.0),
            model.SurfaceShare("cowork", "Cowork", 10.0),
        ],
        capacity=capacity,
        weight_fit=model.WeightFit(
            weights={"input": 1.0, "output": 5.0},
            price_ratios={"input": 1.0, "output": 5.0},
            r2=0.94,
            n=18,
            verdict="price-weighted",
        ),
        value=model.ValueReport(
            period_start=NOW - 604_800,
            period_end=NOW,
            delivered_usd=245.50,
            n_requests=2_000,
            by_model={"claude-sonnet-5": 180.0, "claude-opus-5": 65.5},
            by_project={"alpha": 200.0, "beta": 45.5},
            plan_cost=20.0,
            plan_currency="USD",
            plan_cost_usd=20.0,
            realized_multiple=12.275,
            ceiling_usd=model.Estimate(500.0, 400.0, 600.0, n=14),
            utilization_efficiency=0.491,
            pricing_caveat=True,
        ),
        drift=[
            model.DriftPoint(
                kind="seven_day",
                scope_model=None,
                at_ts=NOW - 86_400,
                before=900.0,
                after=980.0,
                delta_pct=8.9,
                confidence=97.0,
                n_before=8,
                n_after=9,
                versions_before=("2.1.1",),
                versions_after=("2.1.1",),
            )
        ],
        health=model.SamplerHealth(
            last_success=NOW,
            last_error_kind=None,
            last_error_detail=None,
            consecutive_failures=0,
            total_samples=18,
            is_healthy=True,
        ),
        ledger_start=NOW - 604_800,
        ledger_end=NOW,
    )


def _standalone_numbers(text: str) -> list[str]:
    return re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?(?![A-Za-z])", text)


def test_insufficient_is_literal_and_does_not_borrow_terminal_figures():
    rendered = report.render_terminal(_dashboard(insufficient=True), color=False, width=120)
    lines = [line for line in rendered.splitlines() if "insufficient data" in line]
    assert len(lines) == 1
    assert "insufficient data (n=1, need >= 12) - gauge windows" in lines[0]
    assert _standalone_numbers(lines[0]) == ["1", "12"]


def test_insufficient_is_literal_in_html_without_neighbouring_figures():
    rendered = report.render_html(_dashboard(insufficient=True))
    assert "insufficient data (n=1, need >= 12) - gauge windows" in rendered
    cell = re.search(r"<td>(insufficient data.*?)</td>", rendered)
    assert cell is not None
    insufficient = unescape(cell.group(1))
    assert _standalone_numbers(insufficient) == ["1", "12"]


def test_fully_populated_dashboard_renders_every_section():
    dashboard = _dashboard()
    terminal = report.render_terminal(dashboard, color=False, width=120)
    for section in (
        "UTILIZATION",
        "SURFACE BREAKDOWN",
        "VALUE",
        "CAPACITY",
        "WEIGHT MODEL",
        "DRIFT",
        "SAMPLER HEALTH",
    ):
        assert section in terminal
    assert "$245.50" in terminal
    assert "CI $100.00-$150.00" in terminal
    assert "Claude Code" in terminal

    rendered = report.render_html(dashboard)
    for section in (
        "Current utilization",
        "Surface breakdown",
        "Value report",
        "Capacity",
        "Weight model",
        "Drift findings",
        "Sampler health",
        "History and breakdown charts",
    ):
        assert section in rendered
    assert "245.50" in rendered
    assert "claude-sonnet-5" in rendered
    assert "alpha" in rendered
    assert rendered.count("<svg") >= 4


def test_html_is_self_contained_and_has_light_dark_rule():
    rendered = report.render_html(_dashboard())
    assert "http://" not in rendered
    assert "https://" not in rendered
    assert "src=" not in rendered
    assert "href=" not in rendered
    assert "prefers-color-scheme" in rendered


def test_color_false_has_no_ansi_escape_sequences():
    rendered = report.render_terminal(_dashboard(), color=False)
    assert "\x1b[" not in rendered
    assert rendered.isascii()


def test_terminal_narrow_width_does_not_crash():
    rendered = report.render_terminal(_dashboard(insufficient=True), color=False, width=40)
    assert "insufficient data" in rendered
    assert rendered


def test_empty_dashboard_is_honest_in_both_renderers():
    dashboard = model.Dashboard(generated_at=NOW)
    terminal = report.render_terminal(dashboard, color=False)
    rendered = report.render_html(dashboard)
    assert "no current utilization samples" in terminal
    assert "No current utilization sample" in rendered
    assert "No capacity estimate" in rendered
