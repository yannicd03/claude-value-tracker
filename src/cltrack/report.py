"""Terminal and standalone HTML renderers for the value dashboard.

The analysis layer owns all calculations.  This module deliberately only
formats the values in :mod:`cltrack.model`; in particular, it never turns an
``Insufficient`` into a guessed number.
"""

from __future__ import annotations

import dataclasses
import html as html_lib
import json
import math
import shutil
import sys
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .model import (
    Dashboard,
    DailyValue,
    DrainBucket,
    DrainProfile,
    DriftPoint,
    Estimate,
    Insufficient,
    PacePoint,
    SamplerHealth,
    SpendGrid,
    SurfaceShare,
    UsageNow,
    ValueReport,
    ValueSeries,
    WeightFit,
    WindowStat,
)


_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_CYAN = "\x1b[36m"
_YELLOW = "\x1b[33m"
_GREEN = "\x1b[32m"
_RED = "\x1b[31m"

_KIND_ORDER = {"five_hour": 0, "seven_day": 1, "weekly_scoped": 2}
_KIND_LABELS = {
    "five_hour": "five-hour",
    "seven_day": "weekly",
    "weekly_scoped": "weekly scoped",
}
_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _kind_label(kind: Any) -> str:
    text = str(kind)
    return _KIND_LABELS.get(text, text.replace("_", " "))


def _timestamp(value: Any) -> str:
    """Format an epoch timestamp in local time, retaining its UTC offset."""

    timestamp = _finite(value)
    if timestamp is None:
        return "unknown"
    try:
        local = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return "unknown"
    rendered = local.strftime("%Y-%m-%d %H:%M:%S %z")
    if len(rendered) >= 5 and rendered[-5] in "+-":
        rendered = f"{rendered[:-2]}:{rendered[-2:]}"
    return rendered


def _short_timestamp(value: Any) -> str:
    """A compact timestamp for chart labels, still including the offset."""

    full = _timestamp(value)
    if full == "unknown":
        return full
    return full[:16] + " " + full[-6:]


def _percent(value: Any) -> str:
    number = _finite(value)
    return "unknown" if number is None else f"{number:.1f}%"


def _money(value: Any, currency: str | None = "USD") -> str:
    number = _finite(value)
    if number is None:
        return "unknown"
    code = (currency or "USD").upper()
    symbol = _CURRENCY_SYMBOLS.get(code)
    if symbol is not None:
        return f"{symbol}{number:,.2f}"
    return f"{number:,.2f} {code}"


def _multiple(value: Any) -> str:
    number = _finite(value)
    return "not available" if number is None else f"{number:,.2f}×"


def _estimate_text(
    value: Estimate,
    *,
    formatter: Any = _money,
    suffix: str = "",
) -> str:
    main = formatter(value.value) + suffix
    if value.ci_lo is not None and value.ci_hi is not None:
        interval = f"CI {formatter(value.ci_lo)}–{formatter(value.ci_hi)}"
        return f"{main} ({interval}, n={value.n})"
    return f"{main} (n={value.n})"


def _maybe_text(value: Any, *, formatter: Any = _money, suffix: str = "") -> str:
    if isinstance(value, Insufficient):
        # This is intentionally the model's literal text.  Never add a
        # neighbouring percentage, zero, or other plausible-looking value.
        return str(value)
    if isinstance(value, Estimate):
        return _estimate_text(value, formatter=formatter, suffix=suffix)
    if value is None:
        return "not estimated"
    return str(value)


def _is_tty() -> bool:
    stream = sys.stdout
    isatty = getattr(stream, "isatty", None)
    try:
        return bool(isatty()) if callable(isatty) else bool(isatty)
    except OSError:
        return False


def _terminal_width(width: int | None) -> int:
    if width is not None:
        try:
            return max(20, int(width))
        except (TypeError, ValueError):
            return 80
    try:
        return max(20, shutil.get_terminal_size((80, 24)).columns)
    except OSError:
        return 80


def _wrap_line(text: str, width: int) -> list[str]:
    # An Insufficient is an auditable literal, not prose that can be split or
    # decorated with a neighbouring timestamp/figure.  Keep it intact even at
    # a very narrow terminal width.
    if "insufficient data" in text or len(text) <= width:
        return [text]
    wrapped = textwrap.wrap(
        text,
        width=max(20, width),
        break_long_words=False,
        break_on_hyphens=False,
        subsequent_indent="  ",
    )
    return wrapped or [text]


def _bar(percent: Any, width: int, *, ascii_only: bool) -> str:
    value = _finite(percent)
    if value is None:
        return "[no sample]"
    fill = max(0.0, min(100.0, value))
    cells = max(4, min(32, width - 1))
    filled = int(round(cells * fill / 100.0))
    if ascii_only:
        return "[" + "#" * filled + "-" * (cells - filled) + "]"
    return "[" + "█" * filled + "·" * (cells - filled) + "]"


def _sorted_now(now: Iterable[UsageNow]) -> list[UsageNow]:
    return sorted(
        now,
        key=lambda item: (
            _KIND_ORDER.get(item.kind, 99),
            item.scope_model or "",
            item.sampled_at,
        ),
    )


def _now_line(item: UsageNow, *, width: int, ascii_only: bool) -> list[str]:
    label = _kind_label(item.kind)
    if item.scope_model:
        label += f" ({item.scope_model})"
    bar_width = max(4, width - len(label) - 17)
    first = f"{label:<16} {_percent(item.percent):>7} {_bar(item.percent, bar_width, ascii_only=ascii_only)}"
    details = f"  reset {_timestamp(item.resets_at)}"
    separate_headroom: str | None = None
    if isinstance(item.headroom_usd, Insufficient):
        separate_headroom = f"  headroom {str(item.headroom_usd)}"
    elif item.headroom_usd is not None:
        details += f"; headroom {_maybe_text(item.headroom_usd)}"
    if item.burn_usd_per_hour is not None:
        details += f"; burn {_money(item.burn_usd_per_hour)}/h"
    if item.projected_exhaustion is not None:
        details += f"; exhaustion {_timestamp(item.projected_exhaustion)}"
    details += f"; sampled {_timestamp(item.sampled_at)}"
    lines = [first, *_wrap_line(details, width)]
    if separate_headroom is not None:
        lines.append(separate_headroom)
    return lines


def _section_title(title: str, *, use_color: bool) -> str:
    if not use_color:
        return title
    return f"{_BOLD}{_CYAN}{title}{_RESET}"


def _status_text(healthy: bool, *, use_color: bool) -> str:
    text = "healthy" if healthy else "unhealthy"
    if not use_color:
        return text
    color = _GREEN if healthy else _RED
    return f"{color}{text}{_RESET}"


def _ascii_terminal(text: str) -> str:
    """Replace presentation glyphs when a terminal cannot render color."""

    replacements = {
        "→": "->",
        "←": "<-",
        "–": "-",
        "—": "-",
        "×": "x",
        "²": "2",
        "…": "...",
        "€": "EUR ",
        "£": "GBP ",
        "¥": "JPY ",
        "▁": "#",
        "▂": "#",
        "▃": "#",
        "▄": "#",
        "▅": "#",
        "▆": "#",
        "▇": "#",
        "█": "#",
        "·": ".",
    }
    result: list[str] = []
    for line in text.splitlines():
        # Preserve an Insufficient's exact model text even if a caller put a
        # non-ASCII reason on it.  The uncertainty literal is more important
        # than cosmetic terminal normalization.
        if "insufficient data" in line:
            result.append(line)
            continue
        for source, target in replacements.items():
            line = line.replace(source, target)
        result.append(line)
    return "\n".join(result)


#: Projects listed by name in the terminal view. The reference install has ~90,
#: which buries every other section; the remainder is aggregated rather than
#: dropped, so the column still sums to the reported total. The HTML and JSON
#: views carry every project.
PROJECT_ROWS = 15


def _breakdown_lines(
    amounts: dict[str, float], width: int, *, limit: int | None
) -> list[str]:
    """Render a name->dollars mapping, largest first, with the tail aggregated.

    Sorted by amount descending because the question a reader brings to this
    section is "where did it go"; an alphabetical list answers that only by
    accident. Ties break on name so output is stable between runs.
    """

    ranked = sorted(amounts.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = ranked if limit is None else ranked[:limit]
    lines: list[str] = []
    for name, amount in shown:
        lines.extend(_wrap_line(f"    {name}: {_money(amount)}", width))
    rest = [] if limit is None else ranked[limit:]
    if rest:
        total = sum(amount for _, amount in rest)
        label = "other project" if len(rest) == 1 else "other projects"
        lines.extend(_wrap_line(f"    ({len(rest)} {label}): {_money(total)}", width))
    return lines


def _value_terminal_lines(value: ValueReport, width: int) -> list[str]:
    lines = [
        f"  period {_timestamp(value.period_start)} → {_timestamp(value.period_end)}",
        f"  delivered {_money(value.delivered_usd)} at list price (n={value.n_requests:,})",
    ]
    if value.plan_cost is None:
        lines.append("  plan cost not configured")
    else:
        plan = _money(value.plan_cost, value.plan_currency)
        if value.plan_cost_usd is not None and (value.plan_currency or "USD").upper() != "USD":
            plan += f" ({_money(value.plan_cost_usd)} equivalent)"
        lines.append(f"  plan cost {plan}")
    lines.append(f"  realized multiple {_multiple(value.realized_multiple)}")
    if value.ceiling_usd is not None:
        lines.append(f"  ceiling {_maybe_text(value.ceiling_usd)}")
    else:
        lines.append("  ceiling not estimated")
    if value.utilization_efficiency is None:
        lines.append("  efficiency not estimated")
    else:
        lines.append(f"  efficiency {_percent(value.utilization_efficiency * 100.0)}")
    if value.pricing_caveat:
        lines.append("  note list-price figures carry the long-context pricing caveat")
    if value.by_model:
        lines.append("  by model:")
        lines.extend(_breakdown_lines(value.by_model, width, limit=None))
    else:
        lines.append("  by model: no data")
    if value.by_project:
        lines.append("  by project:")
        lines.extend(_breakdown_lines(value.by_project, width, limit=PROJECT_ROWS))
    else:
        lines.append("  by project: no data")
    return lines


def _weight_terminal_lines(weight: WeightFit, width: int) -> list[str]:
    need = getattr(weight, "need", 0) or 0
    if weight.r2 is None and need and weight.n < need:
        # Phrased exactly like every other insufficiency in the dashboard, so a
        # reader does not have to learn a second vocabulary for "no answer yet".
        return _wrap_line(
            f"  insufficient data (n={weight.n}, need >= {need}) - one weight "
            "per token class, so fewer windows than classes cannot determine a fit",
            width,
        )
    lines = [
        f"  verdict {weight.verdict}; R² "
        f"{('not available' if weight.r2 is None else f'{weight.r2:.3f}')}; n={weight.n}",
    ]
    if weight.weights:
        rendered = ", ".join(
            f"{key}={value:.3g}" for key, value in sorted(weight.weights.items())
        )
        lines.extend(_wrap_line(f"  fitted weights: {rendered}", width))
    if weight.price_ratios:
        rendered = ", ".join(
            f"{key}={value:.3g}" for key, value in sorted(weight.price_ratios.items())
        )
        lines.extend(_wrap_line(f"  price ratios: {rendered}", width))
    if not weight.weights and not weight.price_ratios:
        lines.append("  no fitted weights")
    return lines


def _drift_terminal_lines(dashboard: Dashboard, width: int) -> list[str]:
    if dashboard.drift:
        lines: list[str] = []
        for point in dashboard.drift:
            scope = f" ({point.scope_model})" if point.scope_model else ""
            confidence = (
                "unknown" if point.confidence is None else f"{point.confidence:.1f}%"
            )
            line = (
                f"  {_kind_label(point.kind)}{scope} at {_timestamp(point.at_ts)}: "
                f"{_money(point.before)} → {_money(point.after)} "
                f"({point.delta_pct:+.1f}%, confidence {confidence}; "
                f"n={point.n_before}+{point.n_after})"
            )
            if point.is_version_confounded:
                line += "; version-confounded"
            lines.extend(_wrap_line(line, width))
        return lines
    if dashboard.drift_status is not None:
        # Keep the Insufficient text together and do not put a window number
        # beside it.  This makes it impossible to mistake it for a finding.
        return [f"  {str(dashboard.drift_status)}"]
    return ["  insufficient data: no drift finding yet"]


def _health_terminal_lines(health: SamplerHealth | None, width: int) -> list[str]:
    if health is None:
        return ["  no sampler samples recorded"]
    status = _status_text(health.is_healthy, use_color=False)
    last_success = _timestamp(health.last_success)
    line = (
        f"  {status}; last success {last_success}; "
        f"failures {health.consecutive_failures}; samples {health.total_samples}"
    )
    lines = _wrap_line(line, width)
    if health.last_error_kind:
        detail = health.last_error_kind
        if health.last_error_detail:
            detail += f": {health.last_error_detail}"
        lines.extend(_wrap_line(f"  last error {detail}", width))
    if health.unknown_keys:
        lines.extend(_wrap_line(
            f"  unknown response keys: {', '.join(health.unknown_keys)}",
            width,
        ))
    return lines


_VALUE_BLOCKS = " ▁▂▃▄▅▆▇█"


def _value_over_time_terminal_lines(
    series: ValueSeries | None,
    *,
    width: int,
    ascii_only: bool,
) -> list[str]:
    if series is None or not series.days:
        return ["  no value-over-time data available"]

    days = list(series.days[-30:])
    values = [_finite(day.delivered_usd) or 0.0 for day in days]
    maximum = max(values, default=0.0)
    if maximum <= 0:
        maximum = 1.0
    rows: list[str] = []
    for row in range(8, 0, -1):
        label = _money(maximum) if row == 8 else ""
        cells: list[str] = []
        for value in values:
            height = max(0.0, min(8.0, value / maximum * 8.0))
            full = int(height)
            fraction = height - full
            if full >= row:
                cell = "#" if ascii_only else "█"
            elif full == row - 1 and fraction > 0:
                if ascii_only:
                    cell = "#"
                else:
                    cell = _VALUE_BLOCKS[max(1, min(8, int(round(fraction * 8))))]
            else:
                cell = "." if ascii_only else " "
            cells.append(cell)
        rows.append(f"  {label:>10} |{''.join(cells)}")
    rows.append(f"  {'':>10} +{'-' * len(days)}")
    first = days[0].day
    last = days[-1].day
    rows.append(f"  {'':>10}  {first} to {last}")
    rows.append(
        f"  last 7 days {_money(sum(values[-7:]))}; "
        f"last 30 days {_money(sum(values))}; "
        f"all time {_money(sum(_finite(day.delivered_usd) or 0.0 for day in series.days))}"
    )
    return rows


def _all_windows(dashboard: Dashboard) -> list[WindowStat]:
    windows: list[WindowStat] = []
    for values in dashboard.windows.values():
        windows.extend(item for item in values if isinstance(item, WindowStat))
    return windows


def _limit_windows_terminal_lines(dashboard: Dashboard, width: int) -> list[str]:
    windows = sorted(_all_windows(dashboard), key=lambda item: item.end_ts, reverse=True)[:8]
    if not windows:
        return ["  no completed windows yet"]
    lines: list[str] = []
    for window in windows:
        scope = f" ({window.scope_model})" if window.scope_model else ""
        capacity = "not estimated" if window.c_hat is None else _money(window.c_hat)
        source = " [hit limit]" if window.from_rejection else ""
        line = (
            f"  {_kind_label(window.kind)}{scope}; end {_timestamp(window.end_ts)}; "
            f"spent {_money(window.w_usd)}; peak {_percent(window.p_end)}; "
            f"implied capacity {capacity}{source}"
        )
        lines.extend(_wrap_line(line, width))
    return lines


def _hourly_spend_totals(grid: SpendGrid | None) -> list[float]:
    if grid is None:
        return []
    return [
        sum(_finite(row[hour]) or 0.0 for row in grid.usd if len(row) > hour)
        for hour in range(24)
    ]


def _time_of_day_terminal_lines(dashboard: Dashboard, width: int) -> list[str]:
    profile = dashboard.drain
    lines: list[str] = []
    if profile is None:
        lines.append("  no time-of-day drain profile available")
    else:
        definition = profile.peak_definition or "peak hours"
        peak = "not estimated" if profile.peak is None else _maybe_text(profile.peak.usd_per_percent)
        off_peak = "not estimated" if profile.off_peak is None else _maybe_text(profile.off_peak.usd_per_percent)
        lines.append(f"  peak ({definition}): {peak}")
        lines.append(f"  off-peak: {off_peak}")
    totals = _hourly_spend_totals(dashboard.spend_grid)
    if not totals or not any(totals):
        lines.append("  busiest hours: no spend grid yet")
    else:
        ranked = sorted(enumerate(totals), key=lambda item: (-item[1], item[0]))[:3]
        lines.append(
            "  busiest hours: "
            + ", ".join(f"{hour:02d}:00 {_money(amount)}" for hour, amount in ranked)
        )
    return [part for line in lines for part in _wrap_line(line, width)]


def _compact_number(value: Any) -> str:
    number = _finite(value)
    if number is None:
        return "unknown"
    rounded = round(number)
    if math.isclose(number, rounded, abs_tol=0.05):
        return str(int(rounded))
    return f"{number:.1f}"


def _duration_until(when: Any, now: Any) -> str:
    reset = _finite(when)
    current = _finite(now)
    if reset is None or current is None:
        return "unknown"
    seconds = max(0, int(reset - current))
    if seconds < 60:
        return "now"
    minutes = seconds // 60
    days, remainder = divmod(minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _pace_label(kind: Any, scope_model: Any = None) -> str:
    labels = {
        "five_hour": "5-hour",
        "seven_day": "Weekly",
        "weekly_scoped": "Weekly",
    }
    label = f"{labels.get(str(kind), _kind_label(kind).capitalize())} pace"
    if scope_model:
        label += f" ({scope_model})"
    return label


def _limit_trend_label(kind: Any, scope_model: Any = None) -> str:
    labels = {
        "five_hour": "5-hour",
        "seven_day": "Weekly",
        "weekly_scoped": "Weekly",
    }
    label = f"{labels.get(str(kind), _kind_label(kind).capitalize())} limit trend"
    if scope_model:
        label += f" ({scope_model})"
    return label


def _pace_chart_points(pace: Any) -> list[dict[str, float]]:
    points: list[dict[str, float]] = []
    for point in getattr(pace, "points", ()) or ():
        ts = _finite(getattr(point, "ts", None))
        percent = _finite(getattr(point, "percent", None))
        elapsed = _finite(getattr(point, "elapsed_pct", None))
        if ts is None or percent is None or elapsed is None:
            continue
        points.append({
            "ts": ts,
            "percent": percent,
            "elapsed_pct": elapsed,
            "deviation": percent - elapsed,
        })
    return sorted(points, key=lambda item: (item["elapsed_pct"], item["ts"]))


def _pace_summary(point: Mapping[str, Any]) -> str:
    used = _compact_number(point.get("percent"))
    elapsed = _compact_number(point.get("elapsed_pct"))
    deviation = _finite(point.get("deviation"))
    if deviation is None or math.isclose(deviation, 0.0, abs_tol=0.05):
        pace_text = "on pace"
    elif deviation > 0:
        pace_text = f"{_compact_number(deviation)} pts ahead of pace"
    else:
        pace_text = f"{_compact_number(abs(deviation))} pts behind pace"
    return f"{used}% used, {elapsed}% of window elapsed - {pace_text}"


def _pace_terminal_lines(dashboard: Dashboard, width: int) -> list[str]:
    lines: list[str] = []
    for pace in dashboard.pace:
        points = _pace_chart_points(pace)
        if points:
            point = points[-1]
            deviation = _finite(point.get("deviation"))
            if deviation is None or math.isclose(deviation, 0.0, abs_tol=0.05):
                pace_text = "on pace"
            elif deviation > 0:
                pace_text = f"+{_compact_number(deviation)} pts ahead"
            else:
                pace_text = f"-{_compact_number(abs(deviation))} pts behind"
            summary = (
                f"{_compact_number(point.get('percent'))}% used / "
                f"{_compact_number(point.get('elapsed_pct'))}% elapsed, {pace_text}"
            )
            reset = _duration_until(pace.resets_at, dashboard.generated_at)
            lines.extend(_wrap_line(
                f"  {_pace_label(pace.kind, pace.scope_model)}: "
                f"{summary}, resets in {reset}",
                width,
            ))
        else:
            lines.extend(_wrap_line(
                f"  {_pace_label(pace.kind, pace.scope_model)}: no pace samples",
                width,
            ))
    return lines


def _limit_trend_terminal_lines(dashboard: Dashboard, width: int) -> list[str]:
    lines: list[str] = []
    for spec in _limit_trend_specs(dashboard):
        if isinstance(spec["capacity"], Insufficient):
            # The capacity section already prints this literal once. Do not
            # duplicate it beside a trend label that could make it look like
            # a second numeric result.
            continue
        latest = spec["points"][-1]
        deviation = _finite(latest.get("deviation_pct"))
        if deviation is None:
            continue
        sign = "+" if deviation >= 0 else "-"
        detail = f"{sign}{_compact_number(abs(deviation))}% vs baseline"
        count = len(spec["points"])
        suffix = "window" if count == 1 else "windows"
        lines.extend(_wrap_line(
            f"  {spec['label']}: latest {detail}, {count} {suffix}",
            width,
        ))
    return lines


def render_terminal(
    dashboard: Dashboard,
    *,
    width: int | None = None,
    color: bool = True,
) -> str:
    """Render a compact dashboard for a terminal or a redirected stream."""

    terminal_width = _terminal_width(width)
    use_color = bool(color and _is_tty())
    ascii_only = not use_color
    lines: list[str] = [
        _section_title("CLAUDE VALUE", use_color=use_color),
        f"generated {_timestamp(dashboard.generated_at)}",
    ]

    if dashboard.pace:
        lines.append(_section_title("\nUSAGE PACE", use_color=use_color))
        lines.extend(_pace_terminal_lines(dashboard, terminal_width))

    lines.append(_section_title("\nUTILIZATION", use_color=use_color))
    current = _sorted_now(dashboard.now)
    if current:
        for item in current:
            lines.extend(_now_line(item, width=terminal_width, ascii_only=ascii_only))
    else:
        lines.append("  no current utilization samples")

    lines.append(_section_title("\nSURFACE BREAKDOWN", use_color=use_color))
    if dashboard.surfaces:
        for surface in sorted(dashboard.surfaces, key=lambda item: item.percent, reverse=True):
            lines.extend(_wrap_line(
                f"  {surface.display_name}: {_percent(surface.percent)}",
                terminal_width,
            ))
    else:
        lines.append("  no surface breakdown available")

    lines.append(_section_title("\nVALUE", use_color=use_color))
    if dashboard.value is None:
        lines.append("  no value report available")
    else:
        lines.extend(_value_terminal_lines(dashboard.value, terminal_width))

    lines.append(_section_title("\nVALUE OVER TIME", use_color=use_color))
    lines.extend(_value_over_time_terminal_lines(
        dashboard.value_series,
        width=terminal_width,
        ascii_only=ascii_only,
    ))

    lines.append(_section_title("\nLIMIT WINDOWS", use_color=use_color))
    lines.extend(_limit_windows_terminal_lines(dashboard, terminal_width))

    limit_trend_lines = _limit_trend_terminal_lines(dashboard, terminal_width)
    if limit_trend_lines:
        lines.append(_section_title("\nLIMIT TREND", use_color=use_color))
        lines.extend(limit_trend_lines)

    lines.append(_section_title("\nTIME OF DAY", use_color=use_color))
    lines.extend(_time_of_day_terminal_lines(dashboard, terminal_width))

    lines.append(_section_title("\nCAPACITY", use_color=use_color))
    if dashboard.capacity:
        for kind, estimate in sorted(
            dashboard.capacity.items(),
            key=lambda item: (_KIND_ORDER.get(item[0], 99), item[0]),
        ):
            # The kind label contains no numeric window shorthand, so an
            # insufficient line has no neighbouring real figure to confuse it.
            lines.extend(_wrap_line(
                f"  {_kind_label(kind)}: {_maybe_text(estimate)}",
                terminal_width,
            ))
    else:
        lines.append("  insufficient data: no capacity estimate yet")

    lines.append(_section_title("\nWEIGHT MODEL", use_color=use_color))
    if dashboard.weight_fit is None:
        lines.append("  no weight fit yet")
    else:
        lines.extend(_weight_terminal_lines(dashboard.weight_fit, terminal_width))

    lines.append(_section_title("\nDRIFT", use_color=use_color))
    lines.extend(_drift_terminal_lines(dashboard, terminal_width))

    lines.append(_section_title("\nSAMPLER HEALTH", use_color=use_color))
    lines.extend(_health_terminal_lines(dashboard.health, terminal_width))
    rendered = "\n".join(lines)
    if ascii_only:
        rendered = _ascii_terminal(rendered)
    return rendered + "\n"


def _html_escape(value: Any) -> str:
    # ``>`` is safe in HTML text and leaving it literal preserves model text
    # such as ``need >= 12`` exactly in the standalone document.
    return html_lib.escape(str(value), quote=True).replace("&gt;", ">")


def _html_maybe(value: Any) -> str:
    return _html_escape(_maybe_text(value))


def _html_table_rows(rows: Iterable[tuple[Any, ...]]) -> str:
    rendered: list[str] = []
    for row in rows:
        rendered.append("<tr>" + "".join(f"<td>{_html_escape(cell)}</td>" for cell in row) + "</tr>")
    return "".join(rendered)


def _point_value(point: Any, names: Sequence[str], default: Any = None) -> Any:
    if isinstance(point, Mapping):
        for name in names:
            if name in point:
                return point[name]
        return default
    for name in names:
        if hasattr(point, name):
            return getattr(point, name)
    return default


def _as_sequence(value: Any) -> list[Any] | None:
    if isinstance(value, (str, bytes, bytearray)) or value is None:
        return None
    if isinstance(value, Sequence):
        return list(value)
    if isinstance(value, Iterable) and not isinstance(value, Mapping):
        try:
            return list(value)
        except TypeError:
            return None
    return None


def _history_points(
    source: Any,
    *,
    value_names: Sequence[str],
    default_label: str = "",
) -> list[dict[str, Any]]:
    """Normalize a few harmless history shapes for forward-compatible charts."""

    if source is None:
        return []
    points: list[dict[str, Any]] = []
    if isinstance(source, Mapping):
        direct_value = _point_value(source, value_names)
        if direct_value is not None:
            source = [source]
        else:
            for label, values in source.items():
                sequence = _as_sequence(values)
                if sequence is None:
                    continue
                for point in sequence:
                    value = _point_value(point, value_names)
                    if value is None and isinstance(point, (int, float)):
                        value = point
                    if value is None:
                        continue
                    points.append({
                        "label": str(_point_value(point, ("label", "kind"), label)),
                        "value": value,
                        "at": _point_value(point, ("at_ts", "as_of", "ts", "sampled_at", "timestamp")),
                        "lo": _point_value(point, ("ci_lo", "low", "lo")),
                        "hi": _point_value(point, ("ci_hi", "high", "hi")),
                    })
            return points
    sequence = _as_sequence(source)
    if sequence is None:
        return points
    for index, point in enumerate(sequence):
        value = _point_value(point, value_names)
        if value is None and isinstance(point, (int, float)):
            value = point
        if value is None:
            continue
        label = _point_value(point, ("label", "kind", "scope_model", "model", "project"), None)
        if label is None:
            label = default_label or f"point {index + 1}"
        points.append({
            "label": str(label),
            "value": value,
            "at": _point_value(point, ("at_ts", "as_of", "ts", "sampled_at", "timestamp")),
            "lo": _point_value(point, ("ci_lo", "low", "lo")),
            "hi": _point_value(point, ("ci_hi", "high", "hi")),
        })
    return points


def _utilization_points(dashboard: Dashboard) -> list[dict[str, Any]]:
    for name in ("utilization_series", "utilization_history", "usage_series"):
        source = getattr(dashboard, name, None)
        if source is not None:
            points = _history_points(source, value_names=("percent", "value", "utilization"))
            if points:
                return points
    points: list[dict[str, Any]] = []
    for item in _sorted_now(dashboard.now):
        label = _kind_label(item.kind)
        if item.scope_model:
            label += f" ({item.scope_model})"
        points.append({"label": label, "value": item.percent, "at": item.sampled_at})
    return points


def _capacity_points(dashboard: Dashboard) -> list[dict[str, Any]]:
    for name in ("capacity_series", "capacity_history", "capacity_estimates_history"):
        source = getattr(dashboard, name, None)
        if source is not None:
            points = _history_points(source, value_names=("value", "c_hat", "capacity"))
            if points:
                return points
    points: list[dict[str, Any]] = []
    for kind, estimate in sorted(dashboard.capacity.items()):
        if not isinstance(estimate, Estimate):
            continue
        points.append({
            "label": _kind_label(kind),
            "value": estimate.value,
            "lo": estimate.ci_lo,
            "hi": estimate.ci_hi,
        })
    return points


def _svg_number(value: Any) -> str:
    number = _finite(value)
    if number is None:
        return "0"
    return f"{number:.3f}".rstrip("0").rstrip(".")


def _svg_label(value: Any, limit: int = 18) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _svg_bar_chart(title: str, points: Sequence[Mapping[str, Any]], *, percent: bool = False) -> str:
    if not points:
        return ""
    width = 640.0
    height = 240.0
    left, right, top, bottom = 48.0, 18.0, 28.0, 48.0
    plot_width = width - left - right
    plot_height = height - top - bottom
    values = [_finite(point.get("value")) or 0.0 for point in points]
    upper_values = values[:]
    for point in points:
        upper_values.extend(
            value for value in (_finite(point.get("hi")), _finite(point.get("lo")))
            if value is not None
        )
    max_value = max(upper_values + ([100.0] if percent else [1.0]))
    if max_value <= 0:
        max_value = 1.0
    slot = plot_width / max(1, len(points))
    bar_width = min(70.0, slot * 0.62)
    parts = [
        f'<svg class="chart" role="img" aria-label="{_html_escape(title)}" viewBox="0 0 640 240">',
        f'<text class="chart-title" x="{_svg_number(left)}" y="18">{_html_escape(title)}</text>',
        f'<line class="axis" x1="{_svg_number(left)}" y1="{_svg_number(top + plot_height)}" x2="{_svg_number(width - right)}" y2="{_svg_number(top + plot_height)}" />',
    ]
    for index, point in enumerate(points):
        value = values[index]
        x = left + slot * index + (slot - bar_width) / 2.0
        bar_height = plot_height * max(0.0, value) / max_value
        y = top + plot_height - bar_height
        parts.append(
            f'<rect class="bar" x="{_svg_number(x)}" y="{_svg_number(y)}" width="{_svg_number(bar_width)}" height="{_svg_number(bar_height)}" rx="3" />'
        )
        label = _svg_label(point.get("label", ""))
        parts.append(
            f'<text class="axis-label" text-anchor="middle" x="{_svg_number(x + bar_width / 2)}" y="{_svg_number(height - 26)}">{_html_escape(label)}</text>'
        )
        parts.append(
            f'<text class="value-label" text-anchor="middle" x="{_svg_number(x + bar_width / 2)}" y="{_svg_number(max(24.0, y - 5))}">{_html_escape(_percent(value) if percent else _money(value))}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _svg_capacity_chart(title: str, points: Sequence[Mapping[str, Any]]) -> str:
    if not points:
        return ""
    width = 640.0
    height = 240.0
    left, right, top, bottom = 48.0, 18.0, 28.0, 48.0
    plot_width = width - left - right
    plot_height = height - top - bottom
    values = [_finite(point.get("value")) or 0.0 for point in points]
    upper_values = values[:]
    for point in points:
        upper_values.extend(
            value for value in (_finite(point.get("hi")), _finite(point.get("lo")))
            if value is not None
        )
    max_value = max(upper_values + [1.0])
    if max_value <= 0:
        max_value = 1.0
    slot = plot_width / max(1, len(points))

    def y(value: float) -> float:
        return top + plot_height - plot_height * max(0.0, value) / max_value

    parts = [
        f'<svg class="chart" role="img" aria-label="{_html_escape(title)}" viewBox="0 0 640 240">',
        f'<text class="chart-title" x="{_svg_number(left)}" y="18">{_html_escape(title)}</text>',
        f'<line class="axis" x1="{_svg_number(left)}" y1="{_svg_number(top + plot_height)}" x2="{_svg_number(width - right)}" y2="{_svg_number(top + plot_height)}" />',
    ]
    for index, point in enumerate(points):
        x = left + slot * index + slot / 2.0
        value = values[index]
        lo = _finite(point.get("lo"))
        hi = _finite(point.get("hi"))
        if lo is not None and hi is not None:
            parts.append(
                f'<line class="ci" x1="{_svg_number(x)}" y1="{_svg_number(y(hi))}" x2="{_svg_number(x)}" y2="{_svg_number(y(lo))}" />'
            )
            parts.append(
                f'<line class="ci" x1="{_svg_number(x - 8)}" y1="{_svg_number(y(hi))}" x2="{_svg_number(x + 8)}" y2="{_svg_number(y(hi))}" />'
            )
            parts.append(
                f'<line class="ci" x1="{_svg_number(x - 8)}" y1="{_svg_number(y(lo))}" x2="{_svg_number(x + 8)}" y2="{_svg_number(y(lo))}" />'
            )
        parts.append(f'<circle class="point" cx="{_svg_number(x)}" cy="{_svg_number(y(value))}" r="5" />')
        parts.append(
            f'<text class="axis-label" text-anchor="middle" x="{_svg_number(x)}" y="{_svg_number(height - 26)}">{_html_escape(_svg_label(point.get("label", "")))}</text>'
        )
        parts.append(
            f'<text class="value-label" text-anchor="middle" x="{_svg_number(x)}" y="{_svg_number(max(24.0, y(value) - 8))}">{_html_escape(_money(value))}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _html_utilization(dashboard: Dashboard) -> str:
    points = _utilization_points(dashboard)
    if not points:
        return "<p class=\"muted\">No utilization history is available yet.</p>"
    return _svg_bar_chart("Utilization", points, percent=True)


def _html_capacity(dashboard: Dashboard) -> str:
    points = _capacity_points(dashboard)
    if not points:
        return "<p class=\"muted\">No capacity estimate history is available yet.</p>"
    return _svg_capacity_chart("Capacity estimates with confidence intervals", points)


def _html_value_chart(title: str, values: Mapping[str, float]) -> str:
    points = [
        {"label": key, "value": value}
        for key, value in sorted(values.items(), key=lambda item: item[1], reverse=True)
    ]
    return _svg_bar_chart(title, points)


def _html_surfaces(surfaces: Sequence[SurfaceShare]) -> str:
    if not surfaces:
        return "<p class=\"muted\">No surface breakdown is available.</p>"
    rows = _html_table_rows(
        (surface.display_name, _percent(surface.percent))
        for surface in sorted(surfaces, key=lambda item: item.percent, reverse=True)
    )
    return '<table><thead><tr><th>Surface</th><th>Share</th></tr></thead><tbody>' + rows + "</tbody></table>"


def _html_value(value: ValueReport | None) -> str:
    if value is None:
        return "<p class=\"muted\">No value report is available yet.</p>"
    rows: list[tuple[Any, ...]] = [
        ("Period", f"{_timestamp(value.period_start)} → {_timestamp(value.period_end)}"),
        ("Delivered at list price", _money(value.delivered_usd)),
        ("Requests", f"{value.n_requests:,}"),
        ("Plan cost", "not configured" if value.plan_cost is None else _money(value.plan_cost, value.plan_currency)),
        ("Realized multiple", _multiple(value.realized_multiple)),
        ("Theoretical ceiling", "not estimated" if value.ceiling_usd is None else _maybe_text(value.ceiling_usd)),
        ("Utilization efficiency", "not estimated" if value.utilization_efficiency is None else _percent(value.utilization_efficiency * 100.0)),
    ]
    if value.plan_cost_usd is not None and (value.plan_currency or "USD").upper() != "USD":
        rows.append(("Plan cost in USD", _money(value.plan_cost_usd)))
    if value.pricing_caveat:
        rows.append(("Pricing note", "Long-context list pricing is not confirmed."))
    table = '<table><tbody>' + _html_table_rows(rows) + "</tbody></table>"
    model = (
        _html_value_chart("Value by model", value.by_model)
        if value.by_model
        else '<p class="muted">No value-by-model data is available.</p>'
    )
    project = (
        _html_value_chart("Value by project", value.by_project)
        if value.by_project
        else '<p class="muted">No value-by-project data is available.</p>'
    )
    return table + '<div class="chart-grid">' + model + project + "</div>"


def _html_capacity_table(dashboard: Dashboard) -> str:
    if not dashboard.capacity:
        return "<p class=\"muted\">No capacity estimate is available yet.</p>"
    rows = _html_table_rows(
        (_kind_label(kind), _maybe_text(estimate))
        for kind, estimate in sorted(dashboard.capacity.items(), key=lambda item: item[0])
    )
    return '<table><thead><tr><th>Window</th><th>Estimate</th></tr></thead><tbody>' + rows + "</tbody></table>"


def _html_weight(weight: WeightFit | None) -> str:
    if weight is None:
        return "<p class=\"muted\">No weight fit is available yet.</p>"
    r2 = "not available" if weight.r2 is None else f"{weight.r2:.3f}"
    bits = [f"<p>Verdict: <strong>{_html_escape(weight.verdict)}</strong>; R² {r2}; n={weight.n}</p>"]
    if weight.weights:
        bits.append("<p>Fitted weights: " + _html_escape(", ".join(
            f"{key}={value:.3g}" for key, value in sorted(weight.weights.items())
        )) + "</p>")
    if weight.price_ratios:
        bits.append("<p>Price ratios: " + _html_escape(", ".join(
            f"{key}={value:.3g}" for key, value in sorted(weight.price_ratios.items())
        )) + "</p>")
    return "".join(bits)


def _html_drift(dashboard: Dashboard) -> str:
    if dashboard.drift:
        rows = []
        for point in dashboard.drift:
            confidence = "unknown" if point.confidence is None else f"{point.confidence:.1f}%"
            detail = (
                f"{_money(point.before)} → {_money(point.after)} "
                f"({point.delta_pct:+.1f}%, confidence {confidence}; "
                f"n={point.n_before}+{point.n_after})"
            )
            if point.is_version_confounded:
                detail += "; version-confounded"
            rows.append((_kind_label(point.kind), _timestamp(point.at_ts), detail))
        return '<table><thead><tr><th>Window</th><th>Detected</th><th>Finding</th></tr></thead><tbody>' + _html_table_rows(rows) + "</tbody></table>"
    if dashboard.drift_status is not None:
        return f'<p class="insufficient">{_html_escape(dashboard.drift_status)}</p>'
    return "<p class=\"muted\">No drift finding is available yet.</p>"


def _html_health(health: SamplerHealth | None) -> str:
    if health is None:
        return "<p class=\"muted\">No sampler samples are recorded yet.</p>"
    status = "healthy" if health.is_healthy else "unhealthy"
    rows: list[tuple[Any, ...]] = [
        ("Status", status),
        ("Last success", _timestamp(health.last_success)),
        ("Consecutive failures", health.consecutive_failures),
        ("Total samples", health.total_samples),
    ]
    if health.last_error_kind:
        detail = health.last_error_kind
        if health.last_error_detail:
            detail += f": {health.last_error_detail}"
        rows.append(("Last error", detail))
    if health.unknown_keys:
        rows.append(("Unknown response keys", ", ".join(health.unknown_keys)))
    return '<table><tbody>' + _html_table_rows(rows) + "</tbody></table>"


def _local_day(value: Any) -> str | None:
    timestamp = _finite(value)
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _html_table(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> str:
    head = "<tr>" + "".join(f"<th>{_html_escape(cell)}</th>" for cell in headers) + "</tr>"
    body = _html_table_rows(tuple(row) for row in rows)
    return f'<table><thead>{head}</thead><tbody>{body}</tbody></table>'


def _html_details_table(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> str:
    return '<details class="table-view"><summary>Table view</summary>' + _html_table(headers, rows) + "</details>"


def _project_chart_values(values: Mapping[str, float], limit: int = 10) -> dict[str, float]:
    ranked = sorted(values.items(), key=lambda item: (-item[1], item[0]))
    chart_values = dict(ranked[:limit])
    rest = ranked[limit:]
    if rest:
        chart_values[f"Other ({len(rest)} projects)"] = sum(amount for _, amount in rest)
    return chart_values


def _json_script_data(dashboard: Dashboard) -> str:
    """Serialize dashboard data without allowing JSON to terminate its script."""

    payload = dashboard_to_dict(dashboard)
    value_payload = payload.get("value")
    if dashboard.value is not None and isinstance(value_payload, dict):
        value_payload["by_project"] = _project_chart_values(dashboard.value.by_project)
    payload = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    for source, escaped in (
        ("&", r"\u0026"),
        ("<", r"\u003c"),
        (">", r"\u003e"),
        ("\u2028", r"\u2028"),
        ("\u2029", r"\u2029"),
    ):
        payload = payload.replace(source, escaped)
    return payload


def _coverage_text(dashboard: Dashboard) -> tuple[str, str]:
    series = dashboard.value_series
    if series is not None and series.days:
        ledger_since = series.days[0].day
    else:
        ledger_since = _local_day(dashboard.ledger_start) or "no ledger data yet"
    starts = [
        window.start_ts
        for window in _all_windows(dashboard)
        if _finite(window.start_ts) is not None
    ]
    gauge_since = _short_timestamp(min(starts)) if starts else "no completed windows yet"
    return ledger_since, gauge_since


def _plan_cost_for_day(day: DailyValue, series: ValueSeries) -> float:
    rate = _finite(series.plan_usd_per_day)
    if rate is None:
        return 0.0
    effective = _finite(series.plan_effective_from)
    if effective is not None and day.start_ts < effective:
        return 0.0
    return rate


def _value_series_stats(series: ValueSeries) -> dict[str, Any]:
    days = list(series.days)
    values = [_finite(day.delivered_usd) or 0.0 for day in days]
    last7 = values[-7:]
    last30_days = days[-30:]
    last30_values = values[-30:]
    best = max(days, key=lambda day: (_finite(day.delivered_usd) or 0.0, day.day), default=None)
    costs = [_plan_cost_for_day(day, series) for day in days]
    cumulative: list[float] = []
    cumulative_cost: list[float] = []
    running = 0.0
    running_cost = 0.0
    for value, cost in zip(values, costs):
        running += value
        running_cost += cost
        cumulative.append(running)
        cumulative_cost.append(running_cost)
    last30_cost = sum(costs[-30:])
    multiple = None
    if _finite(series.plan_usd_per_day) is not None and last30_cost > 0:
        multiple = sum(last30_values) / last30_cost
    return {
        "days": days,
        "values": values,
        "costs": costs,
        "cumulative": cumulative,
        "cumulative_cost": cumulative_cost,
        "total": sum(values),
        "last7": sum(last7),
        "last30": sum(last30_values),
        "last30_cost": last30_cost,
        "multiple": multiple,
        "best": best,
    }


def _html_value_over_time(dashboard: Dashboard) -> str:
    series = dashboard.value_series
    if series is None or not series.days:
        return '<p class="empty">No value-over-time data is available yet.</p>'
    stats = _value_series_stats(series)
    first_day = series.days[0].day
    best = stats["best"]
    best_text = "not available" if best is None else f"{best.day} · {_money(best.delivered_usd)}"
    value = dashboard.value
    if series.plan_usd_per_day is None:
        currency = value.plan_currency if value is not None and value.plan_currency else "an unknown currency"
        plan_note = (
            "Plan-cost comparison hidden: the plan is billed in "
            f"{currency} and no usd_per_unit rate is configured in config.toml."
        )
        multiple_tile = '<span class="stat-label">Plan-cost comparison</span><span class="muted">' + _html_escape(plan_note) + "</span>"
    else:
        multiple_tile = (
            '<span class="stat-label">Multiple, last 30 days</span>'
            f'<span class="stat-value">{_html_escape(_multiple(stats["multiple"]))}</span>'
        )
        plan_note = ""
    rows: list[tuple[Any, ...]] = []
    for day, cumulative, cumulative_cost in zip(
        stats["days"], stats["cumulative"], stats["cumulative_cost"]
    ):
        plan_value: Any = _money(cumulative_cost) if series.plan_usd_per_day is not None else "not configured"
        rows.append((
            day.day,
            f"{day.n_requests:,}",
            _money(day.delivered_usd),
            _money(cumulative),
            plan_value,
        ))
    models = _html_details_table(
        ("Day", "Requests", "Delivered", "Cumulative", "Cumulative plan cost"),
        rows,
    )
    model_totals: dict[str, float] = {}
    for day in stats["days"]:
        for name, amount in day.by_model.items():
            model_totals[name] = model_totals.get(name, 0.0) + (_finite(amount) or 0.0)
    top_models = [
        name for name, _ in sorted(model_totals.items(), key=lambda item: (-item[1], item[0]))[:4]
    ]
    has_other = any(
        max(
            0.0,
            (_finite(day.delivered_usd) or 0.0)
            - sum(_finite(day.by_model.get(name)) or 0.0 for name in top_models),
        ) > 0.005
        for day in stats["days"]
    )
    daily_headers: list[Any] = ["Day", *top_models]
    if has_other or not top_models:
        daily_headers.append("Other")
    daily_headers.append("Day total")
    daily_rows: list[tuple[Any, ...]] = []
    for day in stats["days"]:
        by_model = [day.by_model.get(name, 0.0) for name in top_models]
        other = max(0.0, (_finite(day.delivered_usd) or 0.0) - sum(_finite(amount) or 0.0 for amount in by_model))
        cells: list[Any] = [day.day, *[_money(amount) for amount in by_model]]
        if has_other or not top_models:
            cells.append(_money(other))
        cells.append(_money(day.delivered_usd))
        daily_rows.append(tuple(cells))
    daily_table = _html_details_table(daily_headers, daily_rows)
    return f"""
      <div class="hero">
        <div class="hero-value">{_html_escape(_money(stats["total"]))}</div>
        <div class="hero-subtitle">since {_html_escape(first_day)}, at API list prices</div>
      </div>
      <div class="stat-grid value-stats">
        <div class="stat"><span class="stat-label">Last 7 days</span><span class="stat-value">{_html_escape(_money(stats["last7"]))}</span></div>
        <div class="stat"><span class="stat-label">Last 30 days</span><span class="stat-value">{_html_escape(_money(stats["last30"]))}</span></div>
        <div class="stat"><span class="stat-label">Best day</span><span class="stat-value">{_html_escape(best_text)}</span></div>
        <div class="stat">{multiple_tile}</div>
      </div>
      <div class="range-row" role="group" aria-label="Value chart range">
        <button type="button" data-range="7">7d</button>
        <button type="button" data-range="30">30d</button>
        <button type="button" data-range="90">90d</button>
        <button type="button" data-range="all" class="selected">All</button>
      </div>
      <div class="chart-stack">
        <div class="chart-panel">
          <h3>Cumulative delivered value</h3>
          <svg class="js-chart" data-chart="value-cumulative" role="img" aria-label="Cumulative delivered value"></svg>
          {('<div class="legend" data-legend="cumulative" data-plan-label="Prorated plan cost" data-plan-end-label="Plan cost"></div>' if series.plan_usd_per_day is not None else '')}
          {models}
        </div>
        <div class="chart-panel">
          <h3>Daily value by model</h3>
          <svg class="js-chart" data-chart="value-daily" role="img" aria-label="Daily delivered value by model"></svg>
          <div class="legend" data-legend="daily"></div>
          {daily_table}
        </div>
      </div>
    """


def _window_group_key(key: str, window: WindowStat) -> str:
    kind = window.kind or key
    if kind == "weekly_scoped" and window.scope_model:
        return f"{kind}|{window.scope_model}"
    return kind


def _window_group_label(group_key: str, windows: Sequence[WindowStat]) -> str:
    kind = windows[0].kind if windows else group_key.split("|", 1)[0]
    label = _kind_label(kind)
    scope = windows[0].scope_model if windows else None
    if scope:
        label += f" ({scope})"
    return label


def _window_groups(dashboard: Dashboard) -> list[tuple[str, list[WindowStat]]]:
    grouped: dict[str, list[WindowStat]] = {}
    for key, values in dashboard.windows.items():
        for window in values:
            if isinstance(window, WindowStat):
                grouped.setdefault(_window_group_key(str(key), window), []).append(window)
    return sorted(
        ((key, sorted(values, key=lambda item: item.end_ts)) for key, values in grouped.items()),
        key=lambda item: (_KIND_ORDER.get(item[1][0].kind if item[1] else item[0], 99), item[0]),
    )


def _window_capacity(dashboard: Dashboard, key: str, windows: Sequence[WindowStat]) -> Any:
    if key in dashboard.capacity:
        return dashboard.capacity[key]
    kind = windows[0].kind if windows else key.split("|", 1)[0]
    scope = windows[0].scope_model if windows else None
    candidates = [kind]
    if scope:
        candidates = [f"{kind}|{scope}", f"{kind}:{scope}", f"{kind} ({scope})", kind]
    for candidate in candidates:
        if candidate in dashboard.capacity:
            return dashboard.capacity[candidate]
    return None


def _window_capacity_text(capacity: Any) -> str:
    return "not estimated" if capacity is None else _maybe_text(capacity)


def _limit_trend_specs(dashboard: Dashboard) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for group_index, (key, windows) in enumerate(_window_groups(dashboard)):
        capacity = _window_capacity(dashboard, key, windows)
        if not isinstance(capacity, (Estimate, Insufficient)):
            continue
        baseline = _finite(capacity.value) if isinstance(capacity, Estimate) else None
        if isinstance(capacity, Estimate) and (baseline is None or baseline == 0):
            continue
        points: list[dict[str, float]] = []
        for window in windows:
            p_end = _finite(window.p_end)
            c_hat = _finite(window.c_hat)
            end_ts = _finite(window.end_ts)
            if c_hat is None or end_ts is None:
                continue
            if isinstance(capacity, Estimate) and (p_end is None or p_end < 20):
                continue
            points.append({
                "ts": end_ts,
                "deviation_pct": (c_hat / baseline - 1.0) * 100.0 if baseline is not None else 0.0,
            })
        if not points:
            continue
        first = windows[0] if windows else None
        specs.append({
            "group_index": group_index,
            "kind": first.kind if first is not None else key,
            "scope_model": first.scope_model if first is not None else None,
            "label": _limit_trend_label(
                first.kind if first is not None else key,
                first.scope_model if first is not None else None,
            ),
            "capacity": capacity,
            "points": points,
        })
    return specs


def _pace_icon() -> str:
    return (
        '<svg class="pace-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M3 17.5 8.2 12l3.5 3 5.2-7 4.1 3.2" />'
        '<path d="M17 8h3.8v3.8" />'
        "</svg>"
    )


def _html_pace_cards(dashboard: Dashboard) -> str:
    cards: list[str] = []
    for index, pace in enumerate(dashboard.pace):
        label = _pace_label(pace.kind, pace.scope_model)
        points = _pace_chart_points(pace)
        summary = (
            _pace_summary(points[-1])
            if points
            else "No pace samples are available yet."
        )
        cards.append(f"""
          <article class="pace-card" data-card-kind="pace">
            <div class="pace-card-header">
              <div class="pace-card-title">{_pace_icon()}<h3>{_html_escape(label)}</h3></div>
              <span class="pace-meta">{_html_escape(_duration_until(pace.resets_at, dashboard.generated_at))}</span>
            </div>
            <svg class="pace-chart" data-chart="pace" data-pace-index="{index}" role="img" aria-label="{_html_escape(label)} chart" viewBox="0 0 760 228"></svg>
            <p class="pace-summary">{_html_escape(summary)}</p>
          </article>
        """)

    for spec in _limit_trend_specs(dashboard):
        label = str(spec["label"])
        points = spec["points"]
        capacity = spec["capacity"]
        chart = (
            f'<svg class="pace-chart" data-chart="limit-trend" '
            f'data-window-group="{spec["group_index"]}" role="img" '
            f'aria-label="{_html_escape(label)} chart" viewBox="0 0 760 228"></svg>'
        )
        caption = (
            f'<p class="pace-insufficient">{_html_escape(str(capacity))}</p>'
            if isinstance(capacity, Insufficient)
            else ""
        )
        cards.append(f"""
          <article class="pace-card" data-card-kind="limit-trend">
            <div class="pace-card-header">
              <div class="pace-card-title">{_pace_icon()}<h3>{_html_escape(label)}</h3></div>
              <span class="pace-meta">{len(points)} windows</span>
            </div>
            {chart}
            {caption}
          </article>
        """)

    if not cards:
        return ""
    return '<div class="pace-card-grid" aria-label="Usage pace and limit trends">' + "".join(cards) + "</div>"


def _html_limits(dashboard: Dashboard) -> str:
    groups = _window_groups(dashboard)
    if not groups:
        return '<p class="empty">No completed limit windows yet.</p>'
    charts: list[str] = []
    for index, (key, windows) in enumerate(groups):
        label = _window_group_label(key, windows)
        capacity = _window_capacity(dashboard, key, windows)
        rows = []
        for window in windows:
            rows.append((
                _short_timestamp(window.start_ts),
                _short_timestamp(window.end_ts),
                _money(window.w_usd),
                _percent(window.p_end),
                "not estimated" if window.c_hat is None else _money(window.c_hat),
                "hit the limit" if window.from_rejection else "gauge history",
            ))
        table = _html_details_table(
            ("Start", "End", "Spent", "Peak", "Implied capacity", "Source"),
            rows,
        )
        capacity_markup = (
            f'<p class="capacity-label">Capacity: {_html_escape(_window_capacity_text(capacity))}</p>'
            if not isinstance(capacity, Insufficient)
            else f'<p class="insufficient capacity-label">{_html_escape(str(capacity))}</p>'
        )
        charts.append(f"""
          <div class="chart-panel window-chart-panel">
            <h3>{_html_escape(label)}</h3>
            {capacity_markup}
            <svg class="js-chart" data-chart="window" data-window-group="{index}" role="img" aria-label="Limit window capacity for {_html_escape(label)}"></svg>
            {table}
          </div>
        """)
    return f"""
      <p>Each dot is one completed limit window: the list-price dollars you spent in it divided by the share of the limit it used. If the limit is cut, the dots move down.</p>
      <div class="legend static-legend"><span><i class="legend-mark dot-mark"></i>regular window</span><span><i class="legend-mark hollow-mark"></i>under 20% used - noisy</span><span><i class="legend-mark diamond-mark"></i>hit the limit</span></div>
      <div class="chart-stack window-chart-grid">{"".join(charts)}</div>
      <p class="muted">Comparisons before the first window are impossible: the gauge is not recorded retroactively.</p>
    """


def _html_drain_bucket(bucket: DrainBucket | None) -> str:
    if bucket is None:
        return "not estimated"
    return _maybe_text(bucket.usd_per_percent)


def _html_drain(dashboard: Dashboard) -> str:
    profile = dashboard.drain
    if profile is None:
        return '<p class="empty">No time-of-day drain profile is available yet.</p>'
    definition = profile.peak_definition or "peak hours"
    def tile(label: str, bucket: DrainBucket | None) -> str:
        amount = _html_escape(_html_drain_bucket(bucket))
        detail = "not estimated" if bucket is None else f"n={bucket.n_increments} increments · {bucket.percent_points:.1f} percentage points"
        return f'<div class="stat"><span class="stat-label">{_html_escape(label)}</span><span class="stat-value">{amount}</span><span class="stat-label">{_html_escape(detail)}</span></div>'
    rows = []
    if profile.peak is not None:
        rows.append((
            "Peak",
            _html_drain_bucket(profile.peak),
            profile.peak.n_increments,
            f"{profile.peak.percent_points:.1f}",
        ))
    if profile.off_peak is not None:
        rows.append((
            "Off-peak",
            _html_drain_bucket(profile.off_peak),
            profile.off_peak.n_increments,
            f"{profile.off_peak.percent_points:.1f}",
        ))
    for bucket in profile.by_hour:
        hour = bucket.hour if bucket.hour is not None else len(rows)
        rows.append((
            f"{int(hour):02d}:00",
            _html_drain_bucket(bucket),
            bucket.n_increments,
            f"{bucket.percent_points:.1f}",
        ))
    table = _html_details_table(("Hour", "$/%", "Increments", "Percentage points"), rows)
    return f"""
      <div class="stat-grid">
        {tile("Peak", profile.peak)}
        {tile("Off-peak", profile.off_peak)}
      </div>
      <p class="caption">Peak definition: {_html_escape(definition)}. Anthropic said it removed peak-hour throttling for Pro and Max on 2026-05-06; this measures whether it still shows on your account. Higher = more inference per percent of the limit = a better time to work.</p>
      <div class="chart-panel">
        <svg class="js-chart" data-chart="drain" role="img" aria-label="Dollars of list-price inference per limit percentage point by local hour"></svg>
        {table}
      </div>
      <p class="muted">Bias note: chat / Cowork usage raises the gauge without ledger dollars, which pushes $/% down.</p>
      <h3>Surface shares</h3>
      {_html_surfaces(dashboard.surfaces)}
    """


def _spend_grid_rows(grid: SpendGrid) -> list[tuple[Any, ...]]:
    weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    rows: list[tuple[Any, ...]] = []
    for index, weekday in enumerate(weekdays):
        values = grid.usd[index] if index < len(grid.usd) else []
        counts = grid.n_requests[index] if index < len(grid.n_requests) else []
        cells: list[Any] = [weekday]
        for hour in range(24):
            amount = _finite(values[hour]) if hour < len(values) else 0.0
            count = counts[hour] if hour < len(counts) else 0
            cells.append(f"{_money(amount or 0.0)} (n={count})")
        rows.append(tuple(cells))
    return rows


def _spend_top_hours(grid: SpendGrid) -> str:
    weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    ranked: list[tuple[float, int, int]] = []
    for weekday, row in enumerate(grid.usd[:7]):
        for hour, amount in enumerate(row[:24]):
            ranked.append((_finite(amount) or 0.0, weekday, hour))
    ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
    nonzero = [item for item in ranked if item[0] > 0][:3]
    if not nonzero:
        return "no spend recorded"
    return ", ".join(f"{weekdays[day]} {hour:02d}:00 {_money(amount)}" for amount, day, hour in nonzero)


def _html_spend_grid(dashboard: Dashboard) -> str:
    grid = dashboard.spend_grid
    if grid is None or not grid.usd:
        return '<p class="empty">No spend heatmap data is available yet.</p>'
    headers = ["Weekday", *[f"{hour:02d}" for hour in range(24)]]
    table = _html_details_table(headers, _spend_grid_rows(grid))
    return f"""
      <div class="chart-panel heatmap-panel">
        <svg class="js-chart" data-chart="spend-grid" role="img" aria-label="Spend heatmap by weekday and local hour"></svg>
        {table}
      </div>
      <p><strong>Top 3 hours by spend:</strong> {_html_escape(_spend_top_hours(grid))}</p>
    """


def _html_value_detail(dashboard: Dashboard) -> str:
    value = dashboard.value
    if value is None:
        return '<p class="empty">No value report is available yet.</p>'
    rows: list[tuple[Any, ...]] = [
        ("Period", f"{_timestamp(value.period_start)} → {_timestamp(value.period_end)}"),
        ("Delivered at list price", _money(value.delivered_usd)),
        ("Requests", f"{value.n_requests:,}"),
        ("Plan cost", "not configured" if value.plan_cost is None else _money(value.plan_cost, value.plan_currency)),
        ("Realized multiple", _multiple(value.realized_multiple)),
        ("Theoretical ceiling", "not estimated" if value.ceiling_usd is None else _maybe_text(value.ceiling_usd)),
        ("Utilization efficiency", "not estimated" if value.utilization_efficiency is None else _percent(value.utilization_efficiency * 100.0)),
    ]
    if value.plan_cost_usd is not None and (value.plan_currency or "USD").upper() != "USD":
        rows.append(("Plan cost in USD", _money(value.plan_cost_usd)))
    if value.pricing_caveat:
        rows.append(("Pricing note", "Long-context list pricing is not confirmed."))
    model_rows = [
        (name, _money(amount))
        for name, amount in sorted(value.by_model.items(), key=lambda item: (-item[1], item[0]))
    ]
    project_rows = [
        (name, _money(amount))
        for name, amount in sorted(value.by_project.items(), key=lambda item: (-item[1], item[0]))
    ]
    model_chart = "" if not value.by_model else f"""
      <div class="chart-panel">
        <h3>Value by model</h3>
        <svg class="js-chart" data-chart="value-category" data-value-map="model" role="img" aria-label="Value by model"></svg>
        {_html_details_table(("Model", "Value"), model_rows)}
      </div>
    """
    project_chart = "" if not value.by_project else f"""
      <div class="chart-panel">
        <h3>Value by project</h3>
        <svg class="js-chart" data-chart="value-category" data-value-map="project" role="img" aria-label="Value by project"></svg>
        {_html_details_table(("Project", "Value"), project_rows)}
      </div>
    """
    return '<div class="summary-table">' + _html_table(("Field", "Value"), rows) + "</div>" + f"""
      <div class="chart-stack detail-chart-grid">{model_chart}{project_chart}</div>
    """


_HTML_CSS = r"""
    :root {
      color-scheme: light;
      --page: #f9f9f7;
      --surface: #fcfcfb;
      --ink: #0b0b0b;
      --secondary: #52514e;
      --muted: #898781;
      --grid: #e1e0d9;
      --baseline: #c3c2b7;
      --border: rgba(11,11,11,.10);
      --cat-1: #2a78d6;
      --cat-2: #eb6834;
      --cat-3: #1baf7a;
      --cat-4: #eda100;
      --cat-5: #e87ba4;
      --pace-red: #e34948;
      --pace-green: #1baf7a;
      --warning: #9a6700;
      --heat-1: #cde2fb;
      --heat-2: #9ec5f4;
      --heat-3: #6da7ec;
      --heat-4: #3987e5;
      --heat-5: #256abf;
      --heat-6: #184f95;
      --heat-7: #0d366b;
      --heat-zero: #f0efec;
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) {
        color-scheme: dark;
        --page: #0d0d0d;
        --surface: #1a1a19;
        --ink: #ffffff;
        --secondary: #c3c2b7;
        --muted: #898781;
        --grid: #2c2c2a;
        --baseline: #383835;
        --border: rgba(255,255,255,.10);
        --cat-1: #3987e5;
        --cat-2: #d95926;
        --cat-3: #199e70;
        --cat-4: #c98500;
        --cat-5: #d55181;
        --pace-red: #e66767;
        --pace-green: #199e70;
        --warning: #f2c66d;
        --heat-1: #cde2fb;
        --heat-2: #9ec5f4;
        --heat-3: #6da7ec;
        --heat-4: #3987e5;
        --heat-5: #256abf;
        --heat-6: #184f95;
        --heat-7: #0d366b;
        --heat-zero: #2c2c2a;
      }
    }
    :root[data-theme="dark"] {
      color-scheme: dark;
      --page: #0d0d0d;
      --surface: #1a1a19;
      --ink: #ffffff;
      --secondary: #c3c2b7;
      --muted: #898781;
      --grid: #2c2c2a;
      --baseline: #383835;
      --border: rgba(255,255,255,.10);
      --cat-1: #3987e5;
      --cat-2: #d95926;
      --cat-3: #199e70;
      --cat-4: #c98500;
      --cat-5: #d55181;
      --pace-red: #e66767;
      --pace-green: #199e70;
      --warning: #f2c66d;
      --heat-1: #cde2fb;
      --heat-2: #9ec5f4;
      --heat-3: #6da7ec;
      --heat-4: #3987e5;
      --heat-5: #256abf;
      --heat-6: #184f95;
      --heat-7: #0d366b;
      --heat-zero: #2c2c2a;
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) .pace-card { background: linear-gradient(160deg, #1b2230, #1a1a19); }
    }
    :root[data-theme="dark"] .pace-card { background: linear-gradient(160deg, #1b2230, #1a1a19); }
    * { box-sizing: border-box; }
    html { background: var(--page); }
    body {
      margin: 0;
      background: var(--page);
      color: var(--ink);
      font: 15px/1.5 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-variant-numeric: proportional-nums;
      overflow-x: hidden;
    }
    main, header, footer { width: min(1100px, calc(100% - 32px)); margin: 0 auto; }
    header { padding: 30px 0 16px; }
    h1 { margin: 0; font-size: clamp(1.8rem, 5vw, 2.8rem); letter-spacing: -.03em; }
    h2 { margin: 0 0 15px; font-size: 1.12rem; letter-spacing: -.01em; }
    h3 { margin: 0 0 10px; font-size: .96rem; }
    p { margin: 9px 0; }
    .meta, .muted, .caption { color: var(--muted); }
    .coverage { margin-top: 5px; color: var(--secondary); }
    section { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin: 16px 0; overflow: hidden; }
    .hero { padding: 8px 0 12px; }
    .hero-value { font-size: clamp(48px, 10vw, 82px); line-height: .98; letter-spacing: -.065em; font-weight: 700; }
    .hero-subtitle { color: var(--secondary); margin-top: 7px; }
    .stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }
    .stat { border: 1px solid var(--border); border-radius: 9px; padding: 11px; min-width: 0; }
    .stat-label { display: block; color: var(--muted); font-size: .79rem; line-height: 1.35; }
    .stat-value { display: block; margin-top: 3px; font-size: 1.06rem; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
    .plan-note { max-width: 780px; }
    .range-row { display: flex; flex-wrap: wrap; gap: 6px; margin: 18px 0 10px; }
    button { border: 1px solid var(--border); background: transparent; color: var(--secondary); border-radius: 999px; padding: 5px 11px; font: inherit; cursor: pointer; }
    button:hover, button:focus-visible, button.selected { color: var(--ink); border-color: var(--secondary); background: var(--grid); outline: none; }
    .pace-card-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); gap: 12px; margin: 0 0 16px; }
    .pace-card { min-width: 0; padding: 14px 15px 12px; border: 1px solid var(--border); border-radius: 16px; background: linear-gradient(160deg, #eef4ff, #fcfcfb); box-shadow: 0 5px 18px rgba(22, 42, 74, .08); overflow: hidden; }
    .pace-card-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; min-width: 0; }
    .pace-card-title { display: flex; align-items: center; gap: 7px; min-width: 0; }
    .pace-card-title h3 { margin: 0; min-width: 0; overflow-wrap: anywhere; font-size: .96rem; }
    .pace-icon { flex: 0 0 auto; width: 19px; height: 19px; fill: none; stroke: var(--secondary); stroke-linecap: round; stroke-linejoin: round; stroke-width: 1.7; }
    .pace-meta { flex: 0 0 auto; color: var(--muted); font-size: .78rem; line-height: 1.35; text-align: right; }
    .pace-chart { display: block; width: 100%; height: 228px; min-height: 0; margin-top: 4px; overflow: visible; }
    .pace-gridline { stroke: var(--grid); stroke-width: 1; opacity: .62; }
    .pace-zero { stroke: var(--baseline); stroke-width: 1.15; }
    .pace-axis-label { fill: var(--ink); font-size: 11px; }
    .pace-axis-tick { stroke-width: 2; stroke-linecap: round; }
    .pace-x-label { fill: var(--muted); font-size: 10px; }
    .pace-crosshair { stroke: var(--secondary); stroke-width: 1; stroke-dasharray: 3 3; opacity: .8; }
    .pace-positive-line, .pace-negative-line, .limit-positive-line, .limit-negative-line { fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
    .pace-positive-line { stroke: var(--pace-red); }
    .pace-negative-line { stroke: var(--pace-green); }
    .limit-positive-line { stroke: var(--pace-green); }
    .limit-negative-line { stroke: var(--pace-red); }
    .pace-positive-area, .pace-negative-area, .limit-positive-area, .limit-negative-area { stroke: none; opacity: .12; }
    .pace-positive-area { fill: var(--pace-red); }
    .pace-negative-area { fill: var(--pace-green); }
    .limit-positive-area { fill: var(--pace-green); }
    .limit-negative-area { fill: var(--pace-red); }
    .pace-overlay { fill: transparent; cursor: crosshair; }
    .pace-end-dot { stroke: var(--surface); stroke-width: 2; }
    .pace-summary { margin: 0; color: var(--secondary); font-size: .81rem; line-height: 1.35; }
    .pace-insufficient { margin: 6px 0 1px; color: var(--warning); font-size: .85rem; font-family: inherit; overflow-wrap: anywhere; }
    .chart-stack { display: grid; gap: 13px; margin-top: 13px; }
    .detail-chart-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 330px), 1fr)); }
    .chart-panel { min-width: 0; border: 1px solid var(--border); border-radius: 9px; padding: 12px; overflow: hidden; }
    .js-chart { display: block; width: 100%; height: 300px; min-height: 220px; overflow: visible; }
    .heatmap-panel .js-chart { height: 315px; }
    .window-chart-panel .js-chart { height: 310px; }
    .chart-title, .axis-label, .value-label, .chart-end-label, .drift-label { fill: var(--ink); font-size: 11px; }
    .axis-label { fill: var(--muted); }
    .chart-end-label { font-size: 12px; font-weight: 650; }
    .gridline { stroke: var(--grid); stroke-width: 1; }
    .baseline { stroke: var(--baseline); stroke-width: 1; }
    .value-line, .plan-line { fill: none; stroke-width: 2px; stroke-linecap: round; stroke-linejoin: round; }
    .value-line { stroke: var(--cat-1); }
    .plan-line { stroke: var(--secondary); }
    .value-area { fill: var(--cat-1); opacity: .10; }
    .bar-segment { stroke: var(--surface); stroke-width: 2; }
    .series-0 { fill: var(--cat-1); }
    .series-1 { fill: var(--cat-2); }
    .series-2 { fill: var(--cat-3); }
    .series-3 { fill: var(--cat-4); }
    .series-4 { fill: var(--cat-5); }
    .ci-whisker { stroke: var(--cat-1); stroke-width: 2; stroke-linecap: round; }
    .capacity-band { fill: var(--cat-1); opacity: .09; }
    .capacity-line { stroke: var(--cat-1); stroke-width: 1.5; stroke-dasharray: 4 4; }
    .window-point { fill: var(--cat-1); stroke: var(--surface); stroke-width: 2; }
    .window-point.noisy { fill: var(--surface); stroke: var(--cat-1); opacity: 1; }
    .limit-neutral-line { fill: none; stroke: var(--cat-1); stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
    .drift-marker { stroke: var(--secondary); stroke-width: 1; opacity: .8; }
    .drift-label { fill: var(--secondary); font-size: 10px; }
    .drain-empty { fill: none; stroke: var(--muted); stroke-width: 1.5; stroke-dasharray: 2 2; stroke-linecap: round; }
    .heat-cell { stroke: var(--surface); stroke-width: 2; }
    .category-bar { fill: var(--cat-1); stroke: var(--surface); stroke-width: 2; }
    .legend { display: flex; flex-wrap: wrap; gap: 8px 15px; margin: 3px 0 5px; color: var(--secondary); font-size: .82rem; }
    .legend span { display: inline-flex; align-items: center; gap: 5px; }
    .legend-mark, .legend-swatch { display: inline-block; width: 10px; height: 10px; border-radius: 3px; background: var(--cat-1); }
    .dot-mark { border-radius: 50%; }
    .hollow-mark { background: transparent; border: 1px solid var(--muted); border-radius: 50%; }
    .diamond-mark { transform: rotate(45deg); border-radius: 1px; }
    .capacity-label { color: var(--secondary); font-size: .84rem; margin: -3px 0 7px; }
    .insufficient { color: var(--warning); font-size: .85rem; font-family: inherit; overflow-wrap: anywhere; }
    .empty { color: var(--muted); }
    .table-view { margin-top: 9px; }
    .table-view summary { color: var(--secondary); cursor: pointer; font-size: .84rem; }
    table { border-collapse: collapse; width: 100%; max-width: 100%; }
    th, td { border-bottom: 1px solid var(--grid); padding: 7px 6px; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
    th { color: var(--muted); font-size: .78rem; font-weight: 600; }
    td { font-variant-numeric: tabular-nums; }
    .heatmap-panel .table-view { overflow-x: auto; }
    .heatmap-panel table { min-width: 720px; font-size: .72rem; }
    .summary-table { overflow-x: auto; }
    .summary-table table { max-width: 100%; }
    .tooltip { position: fixed; z-index: 20; max-width: min(290px, calc(100vw - 16px)); padding: 9px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--ink); box-shadow: 0 8px 30px rgba(0,0,0,.15); pointer-events: none; }
    .tooltip[hidden] { display: none; }
    .tooltip-row { display: grid; grid-template-columns: auto 1fr; gap: 7px; margin: 2px 0; }
    .tooltip-primary { font-weight: 700; }
    .tooltip-series { color: var(--secondary); }
    .tooltip-key { color: var(--muted); font-size: .78rem; text-align: right; }
    footer { color: var(--muted); font-size: .81rem; padding: 3px 0 28px; }
    .namespace-source { display: none; }
    @media (max-width: 520px) {
      main, header, footer { width: min(100% - 20px, 1100px); }
      section { padding: 14px; border-radius: 9px; }
      .chart-panel { padding: 8px; }
      .js-chart { height: 260px; }
      .heatmap-panel .js-chart, .window-chart-panel .js-chart { height: 285px; }
      .pace-card-grid { grid-template-columns: 1fr; }
      .pace-card { padding: 12px; }
      .pace-chart { height: 214px; }
      th, td { padding: 6px 3px; }
    }
"""


_HTML_JS = r"""
(() => {
  const dataNode = document.getElementById("cltrack-data");
  if (!dataNode) return;
  let data;
  try {
    data = JSON.parse(dataNode.textContent || "{}");
  } catch (error) {
    return;
  }

  const namespaceSource = document.querySelector("svg");
  const svgNamespace = namespaceSource
    ? namespaceSource.namespaceURI
    : document.createElement("svg").namespaceURI;
  const tooltip = document.querySelector(".tooltip");
  const margin = { left: 64, right: 20, top: 22, bottom: 42 };
  const width = 760;
  const height = 300;
  const paceMargin = { left: 54, right: 16, top: 22, bottom: 30 };
  const paceHeight = 228;
  let trendChartId = 0;

  function svgElement(name, attributes, parent) {
    const node = document.createElementNS(svgNamespace, name);
    Object.entries(attributes || {}).forEach(([key, value]) => {
      node.setAttribute(key, String(value));
    });
    if (parent) parent.appendChild(node);
    return node;
  }

  function svgText(parent, value, attributes) {
    const node = svgElement("text", attributes, parent);
    node.textContent = String(value);
    return node;
  }

  function clearSvg(svg, chartHeight = height) {
    svg.replaceChildren();
    svg.dataset.chartHeight = String(chartHeight);
    const renderedWidth = svg.getBoundingClientRect().width;
    const chartWidth = renderedWidth > 0 ? renderedWidth : width;
    svg.dataset.chartWidth = String(chartWidth);
    svg.style.height = `${chartHeight}px`;
    svg.setAttribute("viewBox", `0 0 ${chartWidth} ${chartHeight}`);
    return chartWidth;
  }

  function finite(value) {
    if (value === null || value === undefined || value === "") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  function money(value) {
    const number = finite(value);
    if (number === null) return "not estimated";
    return "$" + number.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function moneyTick(value, step) {
    const number = finite(value);
    if (number === null) return "not estimated";
    const digits = step >= 1 ? 0 : 2;
    return "$" + number.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function percent(value) {
    const number = finite(value);
    return number === null ? "unknown" : number.toFixed(1) + "%";
  }

  function dateText(value) {
    const number = finite(value);
    if (number === null) return "unknown";
    return new Date(number * 1000).toLocaleString(undefined, {
      year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
    });
  }

  function niceStep(maximum) {
    const raw = Math.max(maximum, 1) / 5;
    const power = Math.pow(10, Math.floor(Math.log10(raw)));
    const unit = raw / power;
    const rounded = unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 5 ? 5 : 10;
    return rounded * power;
  }

  function yAxis(svg, chartWidth, maximum, format, chartHeight = height) {
    const plotWidth = chartWidth - margin.left - margin.right;
    const plotHeight = chartHeight - margin.top - margin.bottom;
    const step = niceStep(maximum);
    const topValue = Math.max(step, Math.ceil(Math.max(maximum, 0) / step) * step);
    const tickFormat = format === money ? value => moneyTick(value, step) : format;
    for (let value = 0; value <= topValue + step / 2; value += step) {
      const y = margin.top + plotHeight - (value / topValue) * plotHeight;
      svgElement("line", {
        class: value === 0 ? "baseline" : "gridline",
        x1: margin.left, y1: y, x2: chartWidth - margin.right, y2: y
      }, svg);
      svgText(svg, tickFormat(value), {
        class: "axis-label", x: margin.left - 8, y: y + 4, "text-anchor": "end"
      });
    }
    return {
      topValue,
      plotWidth,
      plotHeight,
      y: value => margin.top + plotHeight - (value / topValue) * plotHeight
    };
  }

  function xPosition(index, count, chartWidth, plotWidth = chartWidth - margin.left - margin.right) {
    return count <= 1
      ? margin.left + plotWidth / 2
      : margin.left + (index / (count - 1)) * plotWidth;
  }

  function addDateLabels(svg, chartWidth, first, last, chartHeight = height) {
    if (first) svgText(svg, first, { class: "axis-label", x: margin.left, y: chartHeight - 13 });
    if (last && last !== first) svgText(svg, last, {
      class: "axis-label", x: chartWidth - margin.right, y: chartHeight - 13, "text-anchor": "end"
    });
  }

  function polylinePath(points) {
    if (!points.length) return "";
    return points.map((point, index) => `${index ? "L" : "M"} ${point.x} ${point.y}`).join(" ");
  }

  function areaPath(points, baseline) {
    if (!points.length) return "";
    if (points.length === 1) {
      return `M ${points[0].x} ${baseline} L ${points[0].x} ${points[0].y} L ${points[0].x} ${baseline} Z`;
    }
    const line = polylinePath(points).replace(/^M /, "L ");
    return `M ${points[0].x} ${baseline} ${line} L ${points[points.length - 1].x} ${baseline} Z`;
  }

  function trendNumber(value) {
    const number = finite(value);
    if (number === null) return "unknown";
    return Number.isInteger(number) ? String(number) : number.toFixed(1);
  }

  function signedTrendNumber(value, suffix) {
    const number = finite(value);
    if (number === null) return "unknown";
    const sign = number >= 0 ? "+" : "-";
    return `${sign}${trendNumber(Math.abs(number))}${suffix}`;
  }

  function renderTrend(svg, points, options) {
    const chartWidth = clearSvg(svg, paceHeight);
    if (!points.length) {
      svgText(svg, "No data", { class: "pace-x-label", x: chartWidth / 2, y: paceHeight / 2, "text-anchor": "middle" });
      return;
    }
    const plotWidth = chartWidth - paceMargin.left - paceMargin.right;
    const plotHeight = paceHeight - paceMargin.top - paceMargin.bottom;
    const baseline = paceMargin.top + plotHeight / 2;
    const maxAbs = Math.max(30, ...points.map(point => Math.abs(point.deviation)));
    const range = Math.max(30, Math.ceil(maxAbs / 10) * 10);
    const xValues = points.map(point => point.xValue);
    const minX = options.xMode === "time" ? Math.min(...xValues) : 0;
    const maxX = options.xMode === "time" ? Math.max(...xValues) : 100;
    const xSpan = Math.max(maxX - minX, 1);
    const xFor = value => paceMargin.left + (maxX === minX ? 0.5 : (value - minX) / xSpan) * plotWidth;
    const yFor = value => baseline - (value / range) * (plotHeight / 2);
    const curvePoints = points.map(point => ({ x: xFor(point.xValue), y: yFor(point.deviation) }));
    const positiveColor = options.limit ? "var(--pace-green)" : "var(--pace-red)";
    const negativeColor = options.limit ? "var(--pace-red)" : "var(--pace-green)";
    const linePath = polylinePath(curvePoints);
    const fillPath = areaPath(curvePoints, baseline);
    const prefix = options.limit ? "limit" : "pace";

    [0, 25, 50, 75, 100].forEach(value => {
      const x = paceMargin.left + (value / 100) * plotWidth;
      svgElement("line", {
        class: "pace-gridline", x1: x, x2: x, y1: paceMargin.top, y2: paceMargin.top + plotHeight
      }, svg);
    });
    svgElement("line", {
      class: "pace-zero", x1: paceMargin.left, x2: chartWidth - paceMargin.right, y1: baseline, y2: baseline
    }, svg);
    svgText(svg, `+${trendNumber(range)}%`, {
      class: "pace-axis-label", x: paceMargin.left - 8, y: paceMargin.top + 4, "text-anchor": "end"
    });
    svgText(svg, "0", {
      class: "pace-axis-label", x: paceMargin.left - 8, y: baseline + 4, "text-anchor": "end"
    });
    svgText(svg, `-${trendNumber(range)}%`, {
      class: "pace-axis-label", x: paceMargin.left - 8, y: paceMargin.top + plotHeight + 4, "text-anchor": "end"
    });
    [[paceMargin.top, positiveColor], [baseline, "var(--baseline)"], [paceMargin.top + plotHeight, negativeColor]].forEach(([y, color]) => {
      const tick = svgElement("line", {
        class: "pace-axis-tick", x1: paceMargin.left - 5, x2: paceMargin.left, y1: y, y2: y
      }, svg);
      tick.style.stroke = color;
    });
    svgText(svg, options.xStart, {
      class: "pace-x-label", x: paceMargin.left, y: paceHeight - 8
    });
    if (options.xEnd && options.xEnd !== options.xStart) {
      svgText(svg, options.xEnd, {
        class: "pace-x-label", x: chartWidth - paceMargin.right, y: paceHeight - 8, "text-anchor": "end"
      });
    }

    const defs = svgElement("defs", {}, svg);
    const chartId = trendChartId;
    trendChartId += 1;
    const aboveId = `${prefix}-above-${chartId}`;
    const belowId = `${prefix}-below-${chartId}`;
    const aboveClip = svgElement("clipPath", { id: aboveId }, defs);
    svgElement("rect", {
      x: paceMargin.left, y: paceMargin.top, width: plotWidth, height: baseline - paceMargin.top
    }, aboveClip);
    const belowClip = svgElement("clipPath", { id: belowId }, defs);
    svgElement("rect", {
      x: paceMargin.left, y: baseline, width: plotWidth, height: paceMargin.top + plotHeight - baseline
    }, belowClip);
    svgElement("path", { class: `${prefix}-positive-area`, d: fillPath, "clip-path": `url(#${aboveId})` }, svg);
    svgElement("path", { class: `${prefix}-negative-area`, d: fillPath, "clip-path": `url(#${belowId})` }, svg);
    svgElement("path", { class: `${prefix}-positive-line`, d: linePath, "clip-path": `url(#${aboveId})` }, svg);
    svgElement("path", { class: `${prefix}-negative-line`, d: linePath, "clip-path": `url(#${belowId})` }, svg);
    const last = curvePoints[curvePoints.length - 1];
    const endDot = svgElement("circle", {
      class: "pace-end-dot", cx: last.x, cy: last.y, r: 4
    }, svg);
    endDot.style.fill = points[points.length - 1].deviation >= 0 ? positiveColor : negativeColor;

    const crosshair = svgElement("line", {
      class: "pace-crosshair", y1: paceMargin.top, y2: paceMargin.top + plotHeight, visibility: "hidden"
    }, svg);
    const overlay = svgElement("rect", {
      class: "pace-overlay", x: paceMargin.left, y: paceMargin.top, width: plotWidth, height: plotHeight
    }, svg);
    overlay.setAttribute("tabindex", "0");
    const nearest = event => {
      const box = svg.getBoundingClientRect();
      const relative = Math.max(0, Math.min(1, (event.clientX - box.left) / Math.max(box.width, 1)));
      const target = minX + relative * xSpan;
      return points.reduce((bestIndex, point, index) => {
        const bestDistance = Math.abs(points[bestIndex].xValue - target);
        const distance = Math.abs(point.xValue - target);
        return distance < bestDistance ? index : bestIndex;
      }, 0);
    };
    const show = (index, clientX, clientY) => {
      const point = points[index];
      const x = xFor(point.xValue);
      crosshair.setAttribute("x1", x);
      crosshair.setAttribute("x2", x);
      crosshair.setAttribute("visibility", "visible");
      const items = options.limit
        ? [
            { value: dateText(point.ts), series: "time", key: "window end" },
            { value: signedTrendNumber(point.deviation, "%"), series: "deviation", key: "vs baseline" }
          ]
        : [
            { value: dateText(point.ts), series: "time", key: "sample" },
            { value: percent(point.percent), series: "used", key: "used" },
            { value: percent(point.elapsed_pct), series: "elapsed", key: "of window" },
            { value: signedTrendNumber(point.deviation, " pts"), series: "deviation", key: "pace" }
          ];
      showTooltipAt(clientX, clientY, items);
    };
    overlay.addEventListener("pointerenter", event => show(nearest(event), event.clientX, event.clientY));
    overlay.addEventListener("pointermove", event => show(nearest(event), event.clientX, event.clientY));
    overlay.addEventListener("pointerleave", () => { crosshair.setAttribute("visibility", "hidden"); hideTooltip(); });
    overlay.addEventListener("focus", () => {
      const box = svg.getBoundingClientRect();
      show(points.length - 1, box.left + box.width, box.top);
    });
    overlay.addEventListener("blur", () => { crosshair.setAttribute("visibility", "hidden"); hideTooltip(); });
  }

  function renderPace(svg) {
    const source = (data.pace || [])[Number(svg.getAttribute("data-pace-index"))];
    const points = (source && source.points || []).map(point => {
      const used = finite(point.percent);
      const elapsed = finite(point.elapsed_pct);
      if (used === null || elapsed === null || finite(point.ts) === null) return null;
      return {
        ts: finite(point.ts), percent: used, elapsed_pct: elapsed,
        deviation: finite(point.deviation) ?? used - elapsed,
        xValue: Math.max(0, Math.min(100, elapsed))
      };
    }).filter(Boolean).sort((left, right) => left.xValue - right.xValue || left.ts - right.ts);
    renderTrend(svg, points, { xMode: "elapsed", xStart: "0%", xEnd: "100%", limit: false });
  }

  function renderInsufficientLimitTrend(svg, group) {
    const chartWidth = clearSvg(svg, paceHeight);
    const windows = [...(group && group.windows || [])]
      .sort((left, right) => (finite(left.end_ts) ?? 0) - (finite(right.end_ts) ?? 0));
    const points = windows.map(window => {
      const end = finite(window.end_ts);
      const capacityValue = finite(window.c_hat);
      if (end === null || capacityValue === null) return null;
      return { window, ts: end, value: capacityValue };
    }).filter(Boolean);
    if (!points.length) {
      svgText(svg, "No data", { class: "pace-x-label", x: chartWidth / 2, y: paceHeight / 2, "text-anchor": "middle" });
      return;
    }
    const axis = yAxis(svg, chartWidth, Math.max(...points.map(point => point.value), 1), money, paceHeight);
    const minTime = Math.min(...points.map(point => point.ts));
    const maxTime = Math.max(...points.map(point => point.ts));
    const timeSpan = Math.max(maxTime - minTime, 1);
    const xForTime = value => paceMargin.left + ((value - minTime) / timeSpan) * (chartWidth - paceMargin.left - paceMargin.right);
    const linePoints = points.map(point => ({ x: xForTime(point.ts), y: axis.y(point.value) }));
    svgElement("path", { class: "limit-neutral-line", d: polylinePath(linePoints) }, svg);
    points.forEach(point => {
      const { window } = point;
      const x = xForTime(point.ts);
      const y = axis.y(point.value);
      const pEnd = finite(window.p_end);
      const noisyClass = pEnd !== null && pEnd < 20 ? " noisy" : "";
      let marker;
      if (window.from_rejection) {
        marker = svgElement("path", { class: `window-point${noisyClass}`, d: `M ${x} ${y - 6} L ${x + 6} ${y} L ${x} ${y + 6} L ${x - 6} ${y} Z` }, svg);
      } else {
        marker = svgElement("circle", {
          class: `window-point${noisyClass}`,
          cx: x, cy: y, r: 5
        }, svg);
      }
      bindTooltip(marker, () => [
        { value: money(window.c_hat), series: kindLabel(group.kind), key: "implied capacity" },
        { value: `${dateText(window.start_ts)} - ${dateText(window.end_ts)}`, series: "window", key: "start-end" },
        { value: money(window.w_usd), series: "spent", key: "spent" },
        { value: percent(window.p_end), series: "peak", key: "peak" },
        { value: window.from_rejection ? "hit the limit" : "gauge history", series: "source", key: "source" }
      ]);
    });
    addDateLabels(svg, chartWidth, dateText(points[0].ts), dateText(points[points.length - 1].ts), paceHeight);
  }

  function renderLimitTrend(svg) {
    const group = windowGroups()[Number(svg.getAttribute("data-window-group"))];
    const capacity = groupCapacity(group || {});
    if (capacity && Object.prototype.hasOwnProperty.call(capacity, "have")) {
      renderInsufficientLimitTrend(svg, group);
      return;
    }
    const baseline = estimate(capacity);
    if (!group || !baseline || finite(baseline.value) === null || baseline.value === 0) {
      renderTrend(svg, [], { xMode: "time", xStart: "", xEnd: "", limit: true });
      return;
    }
    const points = (group.windows || []).map(window => {
      const end = finite(window.end_ts);
      const peak = finite(window.p_end);
      const capacityValue = finite(window.c_hat);
      if (end === null || peak === null || peak < 20 || capacityValue === null) return null;
      return {
        ts: end,
        deviation: (capacityValue / baseline.value - 1) * 100,
        xValue: end
      };
    }).filter(Boolean).sort((left, right) => left.xValue - right.xValue);
    renderTrend(svg, points, {
      xMode: "time",
      xStart: points.length ? dateText(points[0].ts) : "",
      xEnd: points.length ? dateText(points[points.length - 1].ts) : "",
      limit: true
    });
  }

  function tooltipItems(items) {
    if (!tooltip) return;
    tooltip.replaceChildren();
    items.forEach(item => {
      const row = document.createElement("div");
      row.className = "tooltip-row";
      const primary = document.createElement("span");
      primary.className = "tooltip-primary";
      primary.textContent = String(item.value ?? "");
      const series = document.createElement("span");
      series.className = "tooltip-series";
      series.textContent = String(item.series ?? "");
      const key = document.createElement("span");
      key.className = "tooltip-key";
      key.textContent = String(item.key ?? "");
      row.append(primary, series, key);
      tooltip.appendChild(row);
    });
  }

  function showTooltipAt(x, y, items) {
    if (!tooltip) return;
    tooltipItems(items);
    tooltip.hidden = false;
    tooltip.style.left = "0px";
    tooltip.style.top = "0px";
    const box = tooltip.getBoundingClientRect();
    const left = Math.max(8, Math.min(x + 14, window.innerWidth - box.width - 8));
    const top = Math.max(8, Math.min(y + 14, window.innerHeight - box.height - 8));
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
  }

  function hideTooltip() {
    if (tooltip) tooltip.hidden = true;
  }

  function bindTooltip(node, getItems) {
    node.setAttribute("tabindex", "0");
    const pointer = event => showTooltipAt(event.clientX, event.clientY, getItems());
    node.addEventListener("pointerenter", pointer);
    node.addEventListener("pointermove", pointer);
    node.addEventListener("pointerleave", hideTooltip);
    node.addEventListener("focus", () => {
      const box = node.getBoundingClientRect();
      showTooltipAt(box.left, box.top, getItems());
    });
    node.addEventListener("blur", hideTooltip);
  }

  function estimate(value) {
    return value && Object.prototype.hasOwnProperty.call(value, "value") ? value : null;
  }

  function insufficient(value) {
    if (!value || !Object.prototype.hasOwnProperty.call(value, "have")) return "not estimated";
    const reason = value.reason ? ` - ${value.reason}` : "";
    return `insufficient data (n=${value.have}, need >= ${value.need})${reason}`;
  }

  function estimateText(value) {
    const item = estimate(value);
    if (!item) return insufficient(value);
    const interval = item.ci_lo !== null && item.ci_hi !== null
      ? ` (CI ${money(item.ci_lo)}-${money(item.ci_hi)}, n=${item.n})`
      : ` (n=${item.n})`;
    return money(item.value) + interval;
  }

  function setLegend(node, entries) {
    if (!node) return;
    node.replaceChildren();
    if (entries.length < 2) return;
    entries.forEach((entry, index) => {
      const item = document.createElement("span");
      const swatch = document.createElement("i");
      swatch.className = "legend-swatch";
      swatch.style.background = entry.color || `var(--cat-${index + 1})`;
      const label = document.createTextNode(String(entry.label));
      item.append(swatch, label);
      node.appendChild(item);
    });
  }

  function selectedDays(days) {
    const active = document.querySelector("button[data-range].selected");
    const range = active ? active.getAttribute("data-range") : "all";
    if (range === "all") return days;
    return days.slice(-Number(range));
  }

  function dayCost(day, series) {
    const rate = finite(series.plan_usd_per_day);
    if (rate === null) return 0;
    const effective = finite(series.plan_effective_from);
    return effective !== null && finite(day.start_ts) < effective ? 0 : rate;
  }

  function renderCumulative(svg) {
    const series = data.value_series;
    const chartWidth = clearSvg(svg);
    if (!series || !series.days || !series.days.length) {
      svgText(svg, "No data", { class: "axis-label", x: chartWidth / 2, y: height / 2, "text-anchor": "middle" });
      return;
    }
    const days = selectedDays(series.days);
    let cumulative = 0;
    let planCumulative = 0;
    const points = days.map(day => {
      cumulative += finite(day.delivered_usd) || 0;
      planCumulative += dayCost(day, series);
      return { day, value: cumulative, plan: planCumulative };
    });
    const hasPlan = finite(series.plan_usd_per_day) !== null;
    const maximum = Math.max(...points.map(point => point.value), ...(hasPlan ? points.map(point => point.plan) : [0]));
    const axis = yAxis(svg, chartWidth, maximum, money);
    const valuePoints = points.map((point, index) => `${xPosition(index, points.length, chartWidth)},${axis.y(point.value)}`);
    const area = `M ${xPosition(0, points.length, chartWidth)} ${margin.top + axis.plotHeight} L ${valuePoints.join(" L ")} L ${xPosition(points.length - 1, points.length, chartWidth)} ${margin.top + axis.plotHeight} Z`;
    svgElement("path", { class: "value-area", d: area }, svg);
    svgElement("path", { class: "value-line", d: `M ${valuePoints.join(" L ")}` }, svg);
    const last = points[points.length - 1];
    svgText(svg, "Value", { class: "chart-end-label", x: chartWidth - margin.right, y: axis.y(last.value) - 8, "text-anchor": "end" });
    const legend = svg.parentElement.querySelector('[data-legend="cumulative"]');
    if (hasPlan) {
      const planPoints = points.map((point, index) => `${xPosition(index, points.length, chartWidth)},${axis.y(point.plan)}`);
      svgElement("path", { class: "plan-line", d: `M ${planPoints.join(" L ")}` }, svg);
      const planEndLabel = legend ? legend.dataset.planEndLabel : "";
      if (planEndLabel) {
        svgText(svg, planEndLabel, { class: "chart-end-label", x: chartWidth - margin.right, y: axis.y(last.plan) + 16, "text-anchor": "end" });
      }
      setLegend(legend, [
        { label: "Delivered value", color: "var(--cat-1)" },
        { label: legend ? legend.dataset.planLabel : "", color: "var(--secondary)" }
      ]);
    } else {
      setLegend(legend, []);
    }
    addDateLabels(svg, chartWidth, points[0].day.day, points[points.length - 1].day.day);
    const crosshair = svgElement("line", { class: "baseline", y1: margin.top, y2: margin.top + axis.plotHeight, visibility: "hidden" }, svg);
    const overlay = svgElement("rect", {
      x: margin.left, y: margin.top, width: axis.plotWidth, height: axis.plotHeight, fill: "transparent"
    }, svg);
    const nearest = event => {
      const box = svg.getBoundingClientRect();
      const relative = Math.max(0, Math.min(1, (event.clientX - box.left) / box.width));
      return Math.max(0, Math.min(points.length - 1, Math.round(relative * (points.length - 1))));
    };
    const show = (index, clientX, clientY) => {
      const point = points[index];
      const x = xPosition(index, points.length, chartWidth);
      crosshair.setAttribute("x1", x);
      crosshair.setAttribute("x2", x);
      crosshair.setAttribute("visibility", "visible");
      const items = [
        { value: money(point.day.delivered_usd), series: "Value that day", key: point.day.day },
        { value: money(point.value), series: "Cumulative value", key: "cumulative" }
      ];
      if (hasPlan) items.push({ value: money(point.plan), series: "Cumulative plan cost", key: "cumulative" });
      showTooltipAt(clientX, clientY, items);
    };
    overlay.addEventListener("pointermove", event => show(nearest(event), event.clientX, event.clientY));
    overlay.addEventListener("pointerleave", () => { crosshair.setAttribute("visibility", "hidden"); hideTooltip(); });
    overlay.setAttribute("tabindex", "0");
    overlay.addEventListener("focus", () => show(0, svg.getBoundingClientRect().left, svg.getBoundingClientRect().top));
    overlay.addEventListener("blur", () => { crosshair.setAttribute("visibility", "hidden"); hideTooltip(); });
  }

  function globalModelOrder(days) {
    const totals = {};
    days.forEach(day => Object.entries(day.by_model || {}).forEach(([name, value]) => {
      totals[name] = (totals[name] || 0) + (finite(value) || 0);
    }));
    return Object.keys(totals).sort((left, right) => totals[right] - totals[left] || left.localeCompare(right)).slice(0, 4);
  }

  function renderDaily(svg) {
    const series = data.value_series;
    const chartWidth = clearSvg(svg);
    if (!series || !series.days || !series.days.length) {
      svgText(svg, "No data", { class: "axis-label", x: chartWidth / 2, y: height / 2, "text-anchor": "middle" });
      return;
    }
    const allDays = series.days;
    const days = selectedDays(allDays);
    const models = globalModelOrder(allDays);
    const hasOther = allDays.some(day => {
      const known = models.reduce((sum, name) => sum + (finite((day.by_model || {})[name]) || 0), 0);
      return (finite(day.delivered_usd) || 0) - known > 0.005;
    });
    const names = hasOther || !models.length ? [...models, "Other"] : models;
    const axis = yAxis(svg, chartWidth, Math.max(...days.map(day => finite(day.delivered_usd) || 0)), money);
    const slot = axis.plotWidth / Math.max(days.length, 1);
    const barWidth = Math.min(24, slot * .72);
    const legend = svg.parentElement.querySelector('[data-legend="daily"]');
    setLegend(legend, names.map((name, index) => ({ label: name, color: `var(--cat-${index + 1})` })));
    days.forEach((day, dayIndex) => {
      const x = margin.left + slot * dayIndex + (slot - barWidth) / 2;
      const values = names.map(name => {
        if (name !== "Other") return Math.max(0, finite((day.by_model || {})[name]) || 0);
        const known = models.reduce((sum, model) => sum + (finite((day.by_model || {})[model]) || 0), 0);
        return Math.max(0, (finite(day.delivered_usd) || 0) - known);
      });
      const topIndex = values.reduce((last, value, index) => value > 0 ? index : last, -1);
      let baseline = margin.top + axis.plotHeight;
      values.forEach((value, seriesIndex) => {
        if (value <= 0) return;
        const barHeight = axis.plotHeight * value / axis.topValue;
        const y = baseline - barHeight;
        const bar = svgElement("rect", {
          class: `bar-segment series-${seriesIndex}`, x, y, width: barWidth, height: barHeight,
          rx: seriesIndex === topIndex ? 4 : 0
        }, svg);
        bindTooltip(bar, () => [
          ...names.map((name, index) => ({ value: money(values[index]), series: name, key: day.day })),
          { value: money(values.reduce((sum, item) => sum + item, 0)), series: "Day total", key: day.day }
        ]);
        baseline = y;
      });
    });
    addDateLabels(svg, chartWidth, days[0].day, days[days.length - 1].day);
  }

  function kindLabel(kind) {
    return ({ five_hour: "five-hour", seven_day: "weekly", weekly_scoped: "weekly scoped" })[kind] || String(kind || "window").replaceAll("_", " ");
  }

  function windowGroups() {
    const groups = new Map();
    Object.entries(data.windows || {}).forEach(([key, values]) => (values || []).forEach(window => {
      const kind = window.kind || key;
      const groupKey = kind === "weekly_scoped" && window.scope_model ? `${kind}|${window.scope_model}` : kind;
      if (!groups.has(groupKey)) groups.set(groupKey, { key: groupKey, kind, scope: window.scope_model, windows: [] });
      groups.get(groupKey).windows.push(window);
    }));
    return Array.from(groups.values()).sort((left, right) => {
      const order = { five_hour: 0, seven_day: 1, weekly_scoped: 2 };
      return (order[left.kind] ?? 99) - (order[right.kind] ?? 99) || left.key.localeCompare(right.key);
    });
  }

  function groupCapacity(group) {
    const candidates = [];
    if (group.scope) candidates.push(`${group.kind}|${group.scope}`, `${group.kind}:${group.scope}`, `${group.kind} (${group.scope})`);
    candidates.push(group.kind, group.key);
    for (const key of candidates) if (data.capacity && data.capacity[key]) return data.capacity[key];
    return null;
  }

  function renderWindow(svg, group) {
    const chartWidth = clearSvg(svg, 310);
    const windows = [...group.windows].sort((left, right) => left.end_ts - right.end_ts);
    const capacity = groupCapacity(group);
    const values = windows.map(item => finite(item.c_hat)).filter(value => value !== null);
    const cap = estimate(capacity);
    if (cap) values.push(finite(cap.ci_hi), finite(cap.value));
    const axis = yAxis(svg, chartWidth, Math.max(...values.filter(value => value !== null), 1), money, 310);
    const timeValues = windows.map(item => finite(item.end_ts)).filter(value => value !== null);
    const minTime = timeValues.length ? Math.min(...timeValues) : 0;
    const maxTime = timeValues.length ? Math.max(...timeValues) : 1;
    const timeSpan = Math.max(maxTime - minTime, 1);
    const xForTime = value => margin.left + ((value - minTime) / timeSpan) * axis.plotWidth;
    if (cap) {
      const lo = finite(cap.ci_lo) ?? finite(cap.value) ?? 0;
      const hi = finite(cap.ci_hi) ?? finite(cap.value) ?? 0;
      svgElement("rect", { class: "capacity-band", x: margin.left, y: axis.y(hi), width: axis.plotWidth, height: Math.max(1, axis.y(lo) - axis.y(hi)) }, svg);
      svgElement("line", { class: "capacity-line", x1: margin.left, x2: chartWidth - margin.right, y1: axis.y(cap.value), y2: axis.y(cap.value) }, svg);
      svgText(svg, "Estimate", { class: "chart-end-label", x: margin.left + 5, y: axis.y(cap.value) - 7 });
    }
    const matchedDrift = (data.drift || []).filter(point => point.kind === group.kind && (!group.scope || point.scope_model === group.scope));
    matchedDrift.forEach(point => {
      const x = xForTime(finite(point.at_ts) ?? minTime);
      svgElement("line", { class: "drift-marker", x1: x, x2: x, y1: margin.top, y2: margin.top + axis.plotHeight }, svg);
      svgText(svg, "drift", { class: "drift-label", x: x + 3, y: margin.top + 12, transform: `rotate(-65 ${x + 3} ${margin.top + 12})` });
    });
    windows.forEach(window => {
      const value = finite(window.c_hat);
      if (value === null) return;
      const x = xForTime(finite(window.end_ts) ?? minTime);
      const y = axis.y(value);
      const pEnd = finite(window.p_end);
      const noisyClass = pEnd !== null && pEnd < 20 ? " noisy" : "";
      let marker;
      if (window.from_rejection) {
        marker = svgElement("path", { class: `window-point${noisyClass}`, d: `M ${x} ${y - 6} L ${x + 6} ${y} L ${x} ${y + 6} L ${x - 6} ${y} Z` }, svg);
      } else {
        marker = svgElement("circle", { class: `window-point${noisyClass}`, cx: x, cy: y, r: 5 }, svg);
      }
      bindTooltip(marker, () => [
        { value: money(window.c_hat), series: kindLabel(group.kind), key: "implied capacity" },
        { value: `${dateText(window.start_ts)} - ${dateText(window.end_ts)}`, series: "window", key: "start-end" },
        { value: money(window.w_usd), series: "spent", key: "spent" },
        { value: percent(window.p_end), series: "peak", key: "peak" },
        { value: window.from_rejection ? "hit the limit" : "gauge history", series: "source", key: "source" }
      ]);
    });
    if (windows.length) addDateLabels(svg, chartWidth, dateText(windows[0].end_ts), dateText(windows[windows.length - 1].end_ts), 310);
  }

  function renderDrain(svg) {
    const chartWidth = clearSvg(svg);
    const profile = data.drain;
    if (!profile || !profile.by_hour || !profile.by_hour.length) {
      svgText(svg, "No hourly buckets", { class: "axis-label", x: chartWidth / 2, y: height / 2, "text-anchor": "middle" });
      return;
    }
    const buckets = Array.from({ length: 24 }, (_, index) => profile.by_hour[index] || null);
    const values = buckets.flatMap(bucket => {
      if (!bucket) return [];
      const item = estimate(bucket.usd_per_percent);
      return item ? [finite(item.value), finite(item.ci_hi)] : [];
    }).filter(value => value !== null);
    const domainMax = Math.max(1, ...values);
    const axis = yAxis(svg, chartWidth, domainMax, money);
    const slot = axis.plotWidth / 24;
    const barWidth = Math.min(24, slot * .70);
    buckets.forEach((bucket, index) => {
      const hour = bucket && bucket.hour !== null && bucket.hour !== undefined ? bucket.hour : index;
      const x = margin.left + slot * index + (slot - barWidth) / 2;
      const item = bucket ? estimate(bucket.usd_per_percent) : null;
      if (item && finite(item.value) !== null) {
        const value = finite(item.value);
        const bar = svgElement("rect", { class: "bar-segment series-0", x, y: axis.y(value), width: barWidth, height: Math.max(1, margin.top + axis.plotHeight - axis.y(value)), rx: 4 }, svg);
        const lo = finite(item.ci_lo);
        const hi = finite(item.ci_hi);
        if (lo !== null && hi !== null) {
          const center = x + barWidth / 2;
          svgElement("line", { class: "ci-whisker", x1: center, x2: center, y1: axis.y(hi), y2: axis.y(lo) }, svg);
          svgElement("line", { class: "ci-whisker", x1: center - 5, x2: center + 5, y1: axis.y(hi), y2: axis.y(hi) }, svg);
          svgElement("line", { class: "ci-whisker", x1: center - 5, x2: center + 5, y1: axis.y(lo), y2: axis.y(lo) }, svg);
        }
        bindTooltip(bar, () => [
          { value: money(item.value), series: "$/%", key: `${String(hour).padStart(2, "0")}:00` },
          { value: lo !== null && hi !== null ? `CI ${money(lo)}-${money(hi)}` : "CI not available", series: "confidence interval", key: "CI" },
          { value: `${bucket.n_increments}`, series: "increments", key: "n" }
        ]);
      } else {
        const baseline = margin.top + axis.plotHeight;
        const center = x + barWidth / 2;
        const stubHalfWidth = 3;
        const empty = svgElement("line", {
          class: "drain-empty", x1: center - stubHalfWidth, x2: center + stubHalfWidth,
          y1: baseline, y2: baseline
        }, svg);
        bindTooltip(empty, () => [{ value: bucket ? insufficient(bucket.usd_per_percent) : "not estimated", series: "$/%", key: `${String(hour).padStart(2, "0")}:00` }]);
      }
      if (index % 2 === 0) svgText(svg, String(hour).padStart(2, "0"), { class: "axis-label", x: x + barWidth / 2, y: height - 13, "text-anchor": "middle" });
    });
  }

  function renderSpendGrid(svg) {
    const chartWidth = clearSvg(svg, 315);
    const grid = data.spend_grid;
    if (!grid || !grid.usd || !grid.usd.length) {
      svgText(svg, "No heatmap data", { class: "axis-label", x: chartWidth / 2, y: 150, "text-anchor": "middle" });
      return;
    }
    const rowLabelWidth = 42;
    const left = 49;
    const top = 35;
    const plotWidth = chartWidth - left - 12;
    const plotHeight = 220;
    const slotWidth = plotWidth / 24;
    const slotHeight = plotHeight / 7;
    const amounts = grid.usd.flatMap(row => row.map(value => finite(value) || 0));
    const maximum = Math.max(...amounts, 0);
    const weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    for (let row = 0; row < 7; row += 1) {
      svgText(svg, weekdays[row], { class: "axis-label", x: rowLabelWidth, y: top + row * slotHeight + slotHeight / 2 + 4, "text-anchor": "end" });
      for (let hour = 0; hour < 24; hour += 1) {
        const amount = finite((grid.usd[row] || [])[hour]) || 0;
        const count = ((grid.n_requests || [])[row] || [])[hour] || 0;
        const x = left + hour * slotWidth;
        const y = top + row * slotHeight;
        const level = maximum > 0 && amount > 0 ? Math.max(1, Math.ceil(amount / maximum * 7)) : 0;
        const cell = svgElement("rect", { class: "heat-cell", x: x + 1, y: y + 1, width: Math.max(1, slotWidth - 2), height: Math.max(1, slotHeight - 2), rx: 2 }, svg);
        cell.style.fill = level ? `var(--heat-${level})` : "var(--heat-zero)";
        bindTooltip(cell, () => [{ value: money(amount), series: `${weekdays[row]} ${String(hour).padStart(2, "0")}:00`, key: `requests ${count}` }]);
        if (row === 6) svgText(svg, String(hour).padStart(2, "0"), { class: "axis-label", x: x + slotWidth / 2, y: top + plotHeight + 18, "text-anchor": "middle" });
      }
    }
  }

  function renderCategory(svg) {
    const kind = svg.getAttribute("data-value-map");
    const values = data.value && (kind === "project" ? data.value.by_project : data.value.by_model);
    // The aggregated tail is not a peer of the named rows, so it always sorts last.
    const isOther = name => name.startsWith("Other (");
    const entries = Object.entries(values || {}).sort((left, right) =>
      isOther(left[0]) - isOther(right[0]) || right[1] - left[1] || left[0].localeCompare(right[0]));
    const chartHeight = Math.max(height, entries.length * 26 + 20);
    const chartWidth = clearSvg(svg, chartHeight);
    if (!entries.length) {
      svgText(svg, "No data", { class: "axis-label", x: chartWidth / 2, y: chartHeight / 2, "text-anchor": "middle" });
      return;
    }
    const categoryMargin = { left: 132, right: 68, top: 10, bottom: 10 };
    const plotWidth = Math.max(1, chartWidth - categoryMargin.left - categoryMargin.right);
    const plotHeight = chartHeight - categoryMargin.top - categoryMargin.bottom;
    const topValue = Math.max(1, ...entries.map(entry => finite(entry[1]) || 0));
    const rowHeight = plotHeight / entries.length;
    entries.forEach(([name, raw], index) => {
      const value = finite(raw) || 0;
      const barHeight = Math.min(20, rowHeight * .70);
      const y = categoryMargin.top + index * rowHeight + (rowHeight - barHeight) / 2;
      const barWidth = plotWidth * value / topValue;
      const bar = svgElement("rect", { class: "category-bar", x: categoryMargin.left, y, width: barWidth, height: barHeight, rx: 4 }, svg);
      bindTooltip(bar, () => [{ value: money(value), series: name, key: kind }]);
      svgText(svg, name, { class: "axis-label", x: categoryMargin.left - 8, y: y + barHeight / 2 + 4, "text-anchor": "end" });
      svgText(svg, money(value), { class: "chart-end-label", x: categoryMargin.left + barWidth + 6, y: y + barHeight / 2 + 4 });
    });
  }

  function renderAll() {
    document.querySelectorAll('[data-chart="pace"]').forEach(renderPace);
    document.querySelectorAll('[data-chart="limit-trend"]').forEach(renderLimitTrend);
    document.querySelectorAll('[data-chart="value-cumulative"]').forEach(renderCumulative);
    document.querySelectorAll('[data-chart="value-daily"]').forEach(renderDaily);
    const groups = windowGroups();
    document.querySelectorAll('[data-chart="window"]').forEach(svg => {
      const group = groups[Number(svg.getAttribute("data-window-group"))];
      if (group) renderWindow(svg, group);
    });
    document.querySelectorAll('[data-chart="drain"]').forEach(renderDrain);
    document.querySelectorAll('[data-chart="spend-grid"]').forEach(renderSpendGrid);
    document.querySelectorAll('[data-chart="value-category"]').forEach(renderCategory);
  }

  document.querySelectorAll("button[data-range]").forEach(button => {
    button.addEventListener("click", () => {
      document.querySelectorAll("button[data-range]").forEach(item => item.classList.remove("selected"));
      button.classList.add("selected");
      renderAll();
    });
  });
  let resizeTimer;
  window.addEventListener("resize", () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(renderAll, 100);
  });
  renderAll();
})();
"""


def _legacy_render_html(dashboard: Dashboard) -> str:
    """Render one self-contained HTML document with inline charts and styles."""

    utilization = _html_utilization(dashboard)
    capacity_chart = _html_capacity(dashboard)
    html_document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Claude value dashboard</title>
  <style>
    :root {{
      color-scheme: light;
      --bg: #f7f8fb;
      --panel: #ffffff;
      --text: #1d2433;
      --muted: #667085;
      --line: #d8dee9;
      --accent: #3867d6;
      --accent-soft: #dce6ff;
      --warning: #9a6700;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        color-scheme: dark;
        --bg: #11151d;
        --panel: #1a202b;
        --text: #eef2f7;
        --muted: #a9b4c3;
        --line: #354052;
        --accent: #8eafff;
        --accent-soft: #27385f;
        --warning: #f2c66d;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: var(--bg); color: var(--text); font: 15px/1.5 system-ui, -apple-system, sans-serif; }}
    main, header {{ width: min(1100px, calc(100% - 32px)); margin: 0 auto; }}
    header {{ padding: 28px 0 12px; }}
    h1 {{ margin: 0; font-size: clamp(1.5rem, 5vw, 2.2rem); }}
    h2 {{ margin: 0 0 14px; font-size: 1.05rem; }}
    h3 {{ font-size: .95rem; margin: 18px 0 8px; }}
    p {{ margin: 8px 0; }}
    .meta, .muted {{ color: var(--muted); }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 320px), 1fr)); gap: 16px; }}
    section {{ background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 18px; margin: 16px 0; overflow: hidden; }}
    .stat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }}
    .stat {{ border: 1px solid var(--line); border-radius: 8px; padding: 10px; }}
    .stat-label {{ display: block; color: var(--muted); font-size: .82rem; }}
    .stat-value {{ display: block; font-size: 1.05rem; overflow-wrap: anywhere; }}
    .meter {{ height: 8px; background: var(--accent-soft); border-radius: 999px; overflow: hidden; margin: 7px 0 3px; }}
    .meter-fill {{ height: 100%; background: var(--accent); border-radius: inherit; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border-bottom: 1px solid var(--line); padding: 8px 6px; text-align: left; vertical-align: top; overflow-wrap: anywhere; }}
    th {{ color: var(--muted); font-size: .82rem; font-weight: 600; }}
    .insufficient {{ color: var(--warning); font-size: .85rem; font-family: inherit; overflow-wrap: anywhere; }}
    .chart-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); gap: 12px; margin-top: 16px; }}
    .chart {{ display: block; width: 100%; min-height: 190px; overflow: visible; }}
    .chart-title {{ fill: var(--text); font-size: 14px; font-weight: 650; }}
    .axis {{ stroke: var(--line); stroke-width: 1; }}
    .axis-label {{ fill: var(--muted); font-size: 11px; }}
    .value-label {{ fill: var(--text); font-size: 11px; }}
    .bar {{ fill: var(--accent); }}
    .point {{ fill: var(--accent); stroke: var(--panel); stroke-width: 2; }}
    .ci {{ stroke: var(--accent); stroke-width: 2; }}
    footer {{ color: var(--muted); font-size: .82rem; padding: 4px 0 28px; }}
    @media (max-width: 520px) {{
      main, header {{ width: min(100% - 20px, 1100px); }}
      section {{ padding: 13px; border-radius: 9px; }}
      th, td {{ padding: 7px 3px; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>Claude value dashboard</h1>
    <p class="meta">Generated {_html_escape(_timestamp(dashboard.generated_at))}. This is the dedicated value view, separate from Claude Code's usage view.</p>
  </header>
  <main>
    <section>
      <h2>Current utilization</h2>
      <div class="grid">
        {_html_current_utilization(dashboard)}
      </div>
    </section>
    <section>
      <h2>Surface breakdown</h2>
      {_html_surfaces(dashboard.surfaces)}
    </section>
    <section>
      <h2>Value report</h2>
      {_html_value(dashboard.value)}
    </section>
    <section>
      <h2>Capacity</h2>
      {_html_capacity_table(dashboard)}
      <h3>Weight model</h3>
      {_html_weight(dashboard.weight_fit)}
    </section>
    <section>
      <h2>Drift findings</h2>
      {_html_drift(dashboard)}
    </section>
    <section>
      <h2>Sampler health</h2>
      {_html_health(dashboard.health)}
    </section>
    <section>
      <h2>History and breakdown charts</h2>
      <div class="chart-grid">
        {utilization}
        {capacity_chart}
      </div>
    </section>
  </main>
  <footer>All timestamps use the viewer's local time and include the UTC offset. Missing estimates are shown explicitly.</footer>
</body>
</html>
"""
    return html_document


def _html_current_utilization(dashboard: Dashboard) -> str:
    current = _sorted_now(dashboard.now)
    if not current:
        return '<p class="muted">No current utilization sample is available yet.</p>'
    cards: list[str] = []
    for item in current:
        label = _kind_label(item.kind)
        if item.scope_model:
            label += f" ({item.scope_model})"
        percent = _finite(item.percent)
        fill = 0.0 if percent is None else max(0.0, min(100.0, percent))
        details = [f"Reset: {_timestamp(item.resets_at)}"]
        headroom = item.headroom_usd
        if headroom is not None and not isinstance(headroom, Insufficient):
            details.append(f"Headroom: {_maybe_text(headroom)}")
        if item.burn_usd_per_hour is not None:
            details.append(f"Burn: {_money(item.burn_usd_per_hour)}/h")
        if item.projected_exhaustion is not None:
            details.append(f"Exhaustion: {_timestamp(item.projected_exhaustion)}")
        headroom_html = (
            f'<span class="insufficient">Headroom: {_html_escape(headroom)}</span>'
            if isinstance(headroom, Insufficient)
            else ""
        )
        card = (
            '<div class="stat">'
            f'<span class="stat-label">{_html_escape(label)}</span>'
            f'<span class="stat-value">{_html_escape(_percent(item.percent))}</span>'
            f'<div class="meter"><div class="meter-fill" style="width:{_svg_number(fill)}%"></div></div>'
            f'<span class="stat-label">{_html_escape("; ".join(details))}</span>'
            f"{headroom_html}"
            "</div>"
        )
        cards.append(card)
    return "".join(cards)


def render_html(dashboard: Dashboard) -> str:
    """Render the self-contained value dashboard and its accessible tables."""

    ledger_since, gauge_since = _coverage_text(dashboard)
    data = _json_script_data(dashboard)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Claude value</title>
  <style>{_HTML_CSS}</style>
</head>
<body>
  <header>
    <h1>Claude value</h1>
    <p class="meta">Generated {_html_escape(_timestamp(dashboard.generated_at))}</p>
    <p class="coverage">Ledger since {_html_escape(ledger_since)}; gauge history since {_html_escape(gauge_since)}.</p>
  </header>
  <main>
    {_html_pace_cards(dashboard)}
    <section>
      <h2>Is it worth it?</h2>
      {_html_value_over_time(dashboard)}
    </section>
    <section>
      <h2>Are the limits being cut?</h2>
      {_html_limits(dashboard)}
    </section>
    <section>
      <h2>When does the limit drain fastest?</h2>
      {_html_drain(dashboard)}
    </section>
    <section>
      <h2>When do you use it?</h2>
      {_html_spend_grid(dashboard)}
    </section>
    <section>
      <h2>Current utilization</h2>
      <div class="stat-grid">{_html_current_utilization(dashboard)}</div>
    </section>
    <section>
      <h2>Surface breakdown</h2>
      {_html_surfaces(dashboard.surfaces)}
    </section>
    <section>
      <h2>Value report</h2>
      {_html_value_detail(dashboard)}
    </section>
    <section>
      <h2>Capacity</h2>
      {_html_capacity_table(dashboard)}
      <h3>Weight model</h3>
      {_html_weight(dashboard.weight_fit)}
    </section>
    <section>
      <h2>Drift findings</h2>
      {_html_drift(dashboard)}
    </section>
    <section>
      <h2>Sampler health</h2>
      {_html_health(dashboard.health)}
    </section>
  </main>
  <footer>All timestamps use the viewer's local time and include the UTC offset. Missing estimates are shown explicitly.</footer>
  <div class="tooltip" hidden></div>
  <svg class="namespace-source" aria-hidden="true"></svg>
  <script type="application/json" id="cltrack-data">{data}</script>
  <script>{_HTML_JS}</script>
</body>
</html>
"""


def dashboard_to_dict(dashboard: Dashboard) -> dict[str, Any]:
    """Return a JSON-safe representation of a dashboard."""

    value = _jsonable(dashboard)
    return value if isinstance(value, dict) else {"dashboard": value}


def _jsonable(value: Any) -> Any:
    if isinstance(value, PacePoint):
        return {
            "ts": _jsonable(value.ts),
            "percent": _jsonable(value.percent),
            "elapsed_pct": _jsonable(value.elapsed_pct),
            "deviation": _jsonable(value.deviation),
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


__all__ = ["dashboard_to_dict", "render_html", "render_terminal"]
