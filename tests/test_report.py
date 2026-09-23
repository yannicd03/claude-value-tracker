from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import unescape

from cltrack import model, report


NOW = 1_790_000_000.0


def _dashboard(
    *, insufficient: bool = False, plan_usd_per_day: float | None = 1.25
) -> model.Dashboard:
    series_start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    model_names = ("claude-sonnet-5", "claude-opus-5", "claude-haiku-5")
    value_days: list[model.DailyValue] = []
    for index in range(40):
        day = series_start + timedelta(days=index)
        if index == 12:
            by_model: dict[str, float] = {}
            delivered_usd = 0.0
            n_requests = 0
        else:
            by_model = {
                model_names[0]: 8.0 + (index % 4),
                model_names[1]: 4.0 + (index % 3),
                model_names[2]: 1.5 + (index % 2) / 2,
            }
            delivered_usd = sum(by_model.values())
            n_requests = 8 + index
        value_days.append(
            model.DailyValue(
                day=day.date().isoformat(),
                start_ts=day.timestamp(),
                delivered_usd=delivered_usd,
                n_requests=n_requests,
                by_model=by_model,
            )
        )

    windows = {
        "five_hour": [
            model.WindowStat(
                kind="five_hour",
                scope_model=None,
                start_ts=value_days[20].start_ts,
                end_ts=value_days[20].start_ts + 5 * 3_600,
                w_usd=18.0,
                p_end=12.0,
                c_hat=150.0,
                n_requests=64,
            ),
            model.WindowStat(
                kind="five_hour",
                scope_model=None,
                start_ts=value_days[24].start_ts,
                end_ts=value_days[24].start_ts + 5 * 3_600,
                w_usd=42.0,
                p_end=100.0,
                c_hat=42.0,
                n_requests=180,
                from_rejection=True,
            ),
        ],
        "seven_day": [
            model.WindowStat(
                kind="seven_day",
                scope_model=None,
                start_ts=value_days[28].start_ts,
                end_ts=value_days[35].start_ts,
                w_usd=96.0,
                p_end=61.0,
                c_hat=157.4,
                n_requests=420,
            ),
        ],
    }

    hourly: list[model.DrainBucket] = []
    for hour in range(24):
        if hour in (2, 19):
            usd_per_percent: model.Maybe = model.Insufficient(
                have=2,
                need=8,
                reason="hourly drain increments",
            )
        else:
            usd_per_percent = model.Estimate(
                0.30 + hour / 100,
                0.22 + hour / 100,
                0.42 + hour / 100,
                n=10 + hour,
                method="pooled increments",
            )
        hourly.append(
            model.DrainBucket(
                label=f"{hour:02d}:00",
                usd_per_percent=usd_per_percent,
                n_increments=2 if hour in (2, 19) else 10 + hour,
                percent_points=4.0 if hour in (2, 19) else 12.0 + hour,
                hour=hour,
            )
        )

    spend_usd = [[0.0 for _ in range(24)] for _ in range(7)]
    spend_requests = [[0 for _ in range(24)] for _ in range(7)]
    for weekday, hour, amount, requests in (
        (0, 9, 38.0, 12),
        (2, 14, 27.5, 8),
        (4, 20, 19.0, 6),
        (1, 10, 11.0, 4),
    ):
        spend_usd[weekday][hour] = amount
        spend_requests[weekday][hour] = requests

    drain = model.DrainProfile(
        kind="five_hour",
        by_hour=hourly,
        peak=model.DrainBucket(
            label="peak",
            usd_per_percent=model.Estimate(
                0.56, 0.44, 0.69, n=26, method="pooled increments"
            ),
            n_increments=26,
            percent_points=118.0,
        ),
        off_peak=model.DrainBucket(
            label="off-peak",
            usd_per_percent=model.Insufficient(
                have=3,
                need=10,
                reason="off-peak drain increments",
            ),
            n_increments=3,
            percent_points=9.0,
        ),
        peak_definition="09:00–17:00 local",
        tz_name="Europe/Berlin",
    )

    capacity = {
        "five_hour": (
            model.Insufficient(have=1, need=12, reason="gauge windows")
            if insufficient
            else model.Estimate(125.0, 100.0, 150.0, n=12, method="bootstrap")
        ),
        "seven_day": model.Estimate(980.0, 800.0, 1_150.0, n=14, method="bootstrap"),
    }
    pace = [
        model.WindowPace(
            kind="five_hour",
            scope_model=None,
            start_ts=NOW - 5 * 3_600,
            resets_at=NOW + 2 * 3_600 + 46 * 60,
            points=[
                model.PacePoint(NOW - 3_600, 22.0, 20.0),
                model.PacePoint(NOW - 1_800, 34.0, 31.0),
                model.PacePoint(NOW, 46.0, 38.0),
            ],
        ),
        model.WindowPace(
            kind="seven_day",
            scope_model=None,
            start_ts=NOW - 7 * 86_400,
            resets_at=NOW + 3 * 86_400 + 10 * 3_600,
            points=[
                model.PacePoint(NOW - 86_400, 18.0, 14.0),
                model.PacePoint(NOW, 62.0, 55.0),
            ],
        ),
        model.WindowPace(
            kind="weekly_scoped",
            scope_model="fable",
            start_ts=NOW - 7 * 86_400,
            resets_at=NOW + 86_400 + 2 * 3_600,
            points=[
                model.PacePoint(NOW - 86_400, 15.0, 18.0),
                model.PacePoint(NOW, 24.0, 31.0),
            ],
        ),
    ]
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
            by_project={"alpha": 197.0, "beta": 45.5, "</script><b>x": 3.0},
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
        ledger_start=value_days[0].start_ts,
        ledger_end=value_days[-1].start_ts + 86_400,
        value_series=model.ValueSeries(
            days=value_days,
            plan_usd_per_day=plan_usd_per_day,
            plan_effective_from=value_days[10].start_ts,
        ),
        windows=windows,
        drain=drain,
        spend_grid=model.SpendGrid(
            usd=spend_usd,
            n_requests=spend_requests,
            start_ts=value_days[0].start_ts,
            end_ts=value_days[-1].start_ts + 86_400,
            tz_name="Europe/Berlin",
        ),
        pace=pace,
    )


def _standalone_numbers(text: str) -> list[str]:
    return re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?(?![A-Za-z])", text)


def _html_heading_region(rendered: str, heading: str) -> str:
    match = re.search(
        rf"<h2\b[^>]*>{re.escape(heading)}</h2>(.*?)(?=<h2\b|</main>|$)",
        rendered,
        re.DOTALL,
    )
    assert match is not None, f"missing HTML heading: {heading}"
    return match.group(1)


def _terminal_section(rendered: str, heading: str) -> str:
    start = rendered.index(heading) + len(heading)
    following = rendered[start:]
    next_heading = re.search(r"\n[A-Z][A-Z ]+\n", following)
    return following if next_heading is None else following[: next_heading.start()]


def _json_data_block(rendered: str) -> tuple[str, dict[str, object]]:
    match = re.search(
        r'<script\b[^>]*\bid="cltrack-data"[^>]*>(.*?)</script>',
        rendered,
        re.DOTALL,
    )
    assert match is not None
    raw = match.group(1)
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return raw, parsed


def test_insufficient_is_literal_and_does_not_borrow_terminal_figures():
    rendered = report.render_terminal(_dashboard(insufficient=True), color=False, width=120)
    lines = [line for line in rendered.splitlines() if "gauge windows" in line]
    assert len(lines) == 1
    assert "insufficient data (n=1, need >= 12) - gauge windows" in lines[0]
    assert _standalone_numbers(lines[0]) == ["1", "12"]


def test_insufficient_is_literal_in_html_without_neighbouring_figures():
    rendered = report.render_html(_dashboard(insufficient=True))
    needle = "insufficient data (n=1, need >= 12) - gauge windows"
    assert needle in unescape(rendered)
    cells = [
        unescape(cell)
        for cell in re.findall(r"<td(?:\s[^>]*)?>(.*?)</td>", rendered, re.DOTALL)
    ]
    insufficient = next((cell for cell in cells if "gauge windows" in cell), None)
    assert insufficient is not None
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
        "Is it worth it?",
        "Are the limits being cut?",
        "When does the limit drain fastest?",
        "When do you use it?",
        "Current utilization",
        "Surface breakdown",
        "Value report",
        "Capacity",
        "Weight model",
        "Drift findings",
        "Sampler health",
    ):
        assert section in rendered
    assert "History and breakdown charts" not in rendered
    assert "245.50" in rendered
    assert "claude-sonnet-5" in rendered
    assert "alpha" in rendered
    assert rendered.count("<svg") >= 4


def test_pace_and_limit_trend_cards_are_at_the_top_and_renderable():
    dashboard = _dashboard()
    rendered = report.render_html(dashboard)

    for title in (
        "5-hour pace",
        "Weekly pace",
        "Weekly pace (fable)",
        "5-hour limit trend",
        "Weekly limit trend",
    ):
        assert title in rendered
    assert rendered.index("5-hour pace") < rendered.index("Is it worth it?")
    assert "2h 46m" in rendered
    assert "pace-positive-line" in rendered
    assert "pace-negative-line" in rendered
    assert "limit-positive-line" in rendered
    assert "limit-negative-line" in rendered
    assert "clipPath" in rendered
    assert "46% used, 38% of window elapsed - 8 pts ahead of pace" in rendered

    terminal = report.render_terminal(dashboard, color=False, width=120)
    assert "5-hour pace: 46% used / 38% elapsed, +8 pts ahead, resets in 2h 46m" in terminal
    assert "LIMIT TREND" in terminal
    assert "5-hour limit trend: latest" in terminal

    _, data = _json_data_block(rendered)
    assert data["pace"][0]["points"][-1]["deviation"] == 8.0  # type: ignore[index]


def test_inline_chart_renderer_uses_default_aspect_ratio_and_straight_paths():
    rendered = report.render_html(_dashboard())

    assert 'preserveAspectRatio", "none"' not in rendered
    assert "smoothPath" not in rendered
    assert " C " not in rendered


def test_empty_pace_list_has_no_cards_and_does_not_crash():
    dashboard = model.Dashboard(generated_at=NOW)
    rendered = report.render_html(dashboard)
    terminal = report.render_terminal(dashboard, color=False)

    assert 'data-card-kind="pace"' not in rendered
    assert 'data-card-kind="limit-trend"' not in rendered
    assert "USAGE PACE" not in terminal


def test_insufficient_limit_trend_keeps_chart_and_shows_literal_caption():
    dashboard = _dashboard(insufficient=True)
    rendered = report.render_html(dashboard)
    literal = "insufficient data (n=1, need >= 12) - gauge windows"

    assert literal in unescape(rendered)
    card = re.search(
        r'<article class="pace-card" data-card-kind="limit-trend">.*?</article>',
        rendered,
        re.DOTALL,
    )
    assert card is not None
    assert literal in unescape(card.group(0))
    assert 'data-chart="limit-trend"' in card.group(0)
    assert '<p class="pace-insufficient">' in card.group(0)
    _, data = _json_data_block(rendered)
    five_hour_windows = data["windows"]["five_hour"]  # type: ignore[index]
    assert len(five_hour_windows) == 2
    assert all(window["c_hat"] is not None for window in five_hour_windows)


def test_html_has_new_sections_and_escaped_parseable_dashboard_json():
    rendered = report.render_html(_dashboard())
    raw, data = _json_data_block(rendered)

    assert r"\u003c/script\u003e" in raw
    assert "</script><b>x" not in raw
    assert "</script><b>x" not in rendered
    assert data["value"]["by_project"]["</script><b>x"] == 3.0  # type: ignore[index]
    assert len(data["value_series"]["days"]) == 40  # type: ignore[index]
    assert data["windows"]["five_hour"]  # type: ignore[index]
    assert data["drain"]["off_peak"]["usd_per_percent"]["have"] == 3  # type: ignore[index]
    assert len(data["spend_grid"]["usd"]) == 7  # type: ignore[index]


def test_value_by_project_chart_is_capped_but_table_keeps_all_projects():
    dashboard = _dashboard()
    assert dashboard.value is not None
    projects = {f"project-{index:02d}": float(1000 - index) for index in range(68)}
    dashboard = replace(
        dashboard,
        value=replace(dashboard.value, by_project=projects),
    )

    rendered = report.render_html(dashboard)
    _, data = _json_data_block(rendered)
    chart_projects = data["value"]["by_project"]  # type: ignore[index]

    assert len(chart_projects) == 11
    assert set(chart_projects) == {
        *(f"project-{index:02d}" for index in range(10)),
        "Other (58 projects)",
    }
    assert chart_projects["Other (58 projects)"] == sum(projects.values()) - sum(  # type: ignore[index]
        projects[f"project-{index:02d}"] for index in range(10)
    )

    value_region = _html_heading_region(rendered, "Value report")
    table_projects = set(re.findall(r"<td>(project-\d{2})</td>", value_region))
    assert table_projects == set(projects)


def test_value_over_time_limit_and_time_of_day_terminal_sections():
    rendered = report.render_terminal(_dashboard(), color=False, width=120)
    for section in ("VALUE OVER TIME", "LIMIT WINDOWS", "TIME OF DAY"):
        assert section in rendered
    assert "last 7 days $" in rendered
    assert "last 30 days $" in rendered
    assert "all time $" in rendered
    assert "[hit limit]" in rendered
    assert "busiest hours:" in rendered


def test_insufficient_drain_is_literal_in_html_table_and_terminal():
    dashboard = _dashboard()
    assert dashboard.drain is not None
    assert dashboard.drain.off_peak is not None
    value = dashboard.drain.off_peak.usd_per_percent
    assert isinstance(value, model.Insufficient)
    literal = str(value)

    rendered = report.render_html(dashboard)
    drain_region = _html_heading_region(rendered, "When does the limit drain fastest?")
    table_views = re.findall(r"<details\b.*?</details>", drain_region, re.DOTALL)
    assert any(
        "Table view" in view and literal in unescape(view)
        for view in table_views
    )

    terminal = report.render_terminal(dashboard, color=False, width=120)
    assert literal in terminal


def test_color_false_terminal_is_ascii_and_uses_ascii_value_chart():
    rendered = report.render_terminal(_dashboard(), color=False)
    assert "\x1b[" not in rendered
    assert rendered.isascii()
    assert "#" in rendered
    assert all(glyph not in rendered for glyph in ("▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"))


def test_plan_cost_note_is_shown_only_without_a_usd_daily_rate():
    with_rate = report.render_html(_dashboard(plan_usd_per_day=1.25))
    without_rate = report.render_html(_dashboard(plan_usd_per_day=None))

    assert "Multiple, last 30 days" in with_rate
    assert "Plan-cost comparison hidden" not in with_rate
    assert "Plan-cost comparison hidden" in without_rate
    assert "USD" in without_rate
    assert "Multiple, last 30 days" not in without_rate
    assert re.search(r'<div class="legend" data-legend="cumulative"', with_rate)
    assert "Prorated plan cost" in with_rate
    assert not re.search(r'<div class="legend" data-legend="cumulative"', without_rate)
    assert "Prorated plan cost" not in without_rate
    _, without_data = _json_data_block(without_rate)
    assert without_data["value_series"]["plan_usd_per_day"] is None  # type: ignore[index]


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
    for heading in ("VALUE OVER TIME", "LIMIT WINDOWS", "TIME OF DAY"):
        section = _terminal_section(terminal, heading)
        assert re.search(r"\bno\b", section, re.IGNORECASE)
    assert "no completed windows yet" in terminal
    assert "No current utilization sample" in rendered
    assert "No capacity estimate" in rendered
    for heading in (
        "Is it worth it?",
        "Are the limits being cut?",
        "When does the limit drain fastest?",
        "When do you use it?",
    ):
        region = _html_heading_region(rendered, heading)
        assert re.search(r"\b(?:No|no)\b", unescape(region))
