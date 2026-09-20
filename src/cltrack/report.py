"""Terminal and standalone HTML renderers for the value dashboard.

The analysis layer owns all calculations.  This module deliberately only
formats the values in :mod:`cltrack.model`; in particular, it never turns an
``Insufficient`` into a guessed number.
"""

from __future__ import annotations

import dataclasses
import html as html_lib
import math
import shutil
import sys
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .model import (
    Dashboard,
    DriftPoint,
    Estimate,
    Insufficient,
    SamplerHealth,
    SurfaceShare,
    UsageNow,
    ValueReport,
    WeightFit,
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


def render_html(dashboard: Dashboard) -> str:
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
    .insufficient {{ color: var(--warning); font-family: ui-monospace, SFMono-Regular, monospace; overflow-wrap: anywhere; }}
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


def dashboard_to_dict(dashboard: Dashboard) -> dict[str, Any]:
    """Return a JSON-safe representation of a dashboard."""

    value = _jsonable(dashboard)
    return value if isinstance(value, dict) else {"dashboard": value}


def _jsonable(value: Any) -> Any:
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
