"""Live-window utilization forecast: observed trajectory plus projection.

The forecast is read-only and never ingests transcripts, so it stays cheap
enough to be called on every refresh of a status widget.  Rates are in
percentage points per hour; the projection is a lo/mid/hi band spanned by the
whole-window average rate and a trailing least-squares slope, so a burst at
the end of a window widens the band instead of being averaged away.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Sequence

from . import analysis, config
from .model import Estimate, Insufficient


#: Trailing span for the recent-rate fit and the minimum sample span inside it.
_FIVE_HOUR_TRAIL_SECONDS = 60.0 * 60.0
_FIVE_HOUR_MIN_SPAN_SECONDS = 10.0 * 60.0
_WEEKLY_TRAIL_SECONDS = 24.0 * 3600.0
_WEEKLY_MIN_SPAN_SECONDS = 2.0 * 3600.0
_MIN_AVG_SPAN_SECONDS = 60.0
_TIGHT_PERCENT = 90.0

_BASE_LABELS = {"five_hour": "5-hour", "seven_day": "Weekly", "weekly_scoped": "Weekly"}


@dataclass
class Ghost:
    """A completed earlier window, normalised to fractions of its length."""

    start_ts: float
    resets_at: float
    p_end: float
    points: list[list[float]] = field(default_factory=list)


@dataclass
class ForecastWindow:
    kind: str
    scope_model: str | None
    label: str
    start_ts: float
    resets_at: float
    length_s: float
    points: list[list[float]]
    last_ts: float
    last_pct: float
    elapsed_pct: float
    hours_left: float
    avg_rate: float | None
    recent_rate: float | None
    rate_lo: float | None
    rate_mid: float | None
    rate_hi: float | None
    pct_at_reset_lo: float | None
    pct_at_reset_mid: float | None
    pct_at_reset_hi: float | None
    cap_ts_lo: float | None
    cap_ts_mid: float | None
    cap_ts_hi: float | None
    safe_rate: float
    verdict: str | None
    ghosts: list[Ghost] = field(default_factory=list)
    capacity: dict[str, Any] | None = None


@dataclass
class Forecast:
    generated_at: float
    utc_offset_seconds: int
    windows: list[ForecastWindow] = field(default_factory=list)
    sampler: dict[str, Any] | None = None
    latest_sample_ts: float | None = None


def _label(kind: str, scope_model: str | None) -> str:
    base = _BASE_LABELS.get(kind, kind.replace("_", " ").title())
    return f"{base} · {scope_model}" if scope_model else base


def _avg_rate(start_ts: float, last_ts: float, last_pct: float) -> float | None:
    span = last_ts - start_ts
    if span < _MIN_AVG_SPAN_SECONDS:
        return None
    return max(0.0, last_pct / (span / 3600.0))


def _recent_rate(points: Sequence[Sequence[float]], kind: str) -> float | None:
    if kind == "five_hour":
        trail, min_span = _FIVE_HOUR_TRAIL_SECONDS, _FIVE_HOUR_MIN_SPAN_SECONDS
    else:
        trail, min_span = _WEEKLY_TRAIL_SECONDS, _WEEKLY_MIN_SPAN_SECONDS
    last_ts = points[-1][0]
    recent = [point for point in points if point[0] >= last_ts - trail]
    if len(recent) < 2 or recent[-1][0] - recent[0][0] < min_span:
        return None
    # Hours relative to the first sample keep the normal equations well
    # conditioned with epoch-sized timestamps.
    xs = [(point[0] - recent[0][0]) / 3600.0 for point in recent]
    ys = [point[1] for point in recent]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator <= 0:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
    return max(0.0, slope)


def _cap_ts(last_ts: float, last_pct: float, rate: float, resets_at: float) -> float | None:
    if last_pct >= 100.0:
        return last_ts
    if rate <= 0:
        return None
    cap = last_ts + (100.0 - last_pct) / rate * 3600.0
    return cap if cap < resets_at else None


def _capacity_dict(
    conn: sqlite3.Connection,
    kind: str,
    scope_model: str | None,
    ledger: Any,
) -> dict[str, Any] | None:
    try:
        result = analysis.estimate_capacity(conn, kind, scope_model, _ledger=ledger)
    except Exception:
        return None
    if isinstance(result, Estimate):
        return {
            "value": result.value,
            "ci_lo": result.ci_lo,
            "ci_hi": result.ci_hi,
            "n": result.n,
            "method": result.method,
        }
    if isinstance(result, Insufficient):
        return {
            "insufficient": {
                "have": result.have,
                "need": result.need,
                "reason": result.reason,
            }
        }
    return None


def _ghosts(
    groups: Sequence[Any],
    scope_model: str | None,
    length: float,
    now: float,
    history: int,
) -> list[Ghost]:
    completed = [
        group
        for group in groups
        if group.scope_model == scope_model
        and group.resets_at is not None
        and float(group.resets_at) <= now
        and len(group.samples) >= 2
        and not all((sample.source or "").lower() == "rejection" for sample in group.samples)
    ]
    completed.sort(key=lambda group: float(group.resets_at), reverse=True)
    result: list[Ghost] = []
    for group in completed[: max(0, history)]:
        start_ts = float(group.start_ts)
        points = [
            [min(1.0, max(0.0, (sample.ts - start_ts) / length)), sample.percent]
            for sample in sorted(group.samples, key=lambda item: (item.ts, item.row_id))
        ]
        result.append(
            Ghost(
                start_ts=start_ts,
                resets_at=float(group.resets_at),
                p_end=float(group.p_end),
                points=points,
            )
        )
    return result


def _window(
    pace: Any,
    now: float,
    ghosts: list[Ghost],
    capacity: dict[str, Any] | None,
) -> ForecastWindow:
    length = analysis._window_length_seconds(pace.kind)
    points = [[point.ts, point.percent] for point in pace.points]
    last_ts, last_pct = points[-1]
    start_ts = float(pace.start_ts)
    resets_at = float(pace.resets_at)

    avg_rate = _avg_rate(start_ts, last_ts, last_pct)
    recent_rate = _recent_rate(points, pace.kind)
    rates = [rate for rate in (avg_rate, recent_rate) if rate is not None]
    if rates:
        rate_lo, rate_hi = min(rates), max(rates)
        rate_mid = sum(rates) / len(rates)
        hours_to_reset = (resets_at - last_ts) / 3600.0
        pct_lo, pct_mid, pct_hi = (
            last_pct + rate * hours_to_reset for rate in (rate_lo, rate_mid, rate_hi)
        )
        cap_lo, cap_mid, cap_hi = (
            _cap_ts(last_ts, last_pct, rate, resets_at)
            for rate in (rate_lo, rate_mid, rate_hi)
        )
    else:
        rate_lo = rate_mid = rate_hi = None
        pct_lo = pct_mid = pct_hi = None
        cap_lo = cap_mid = cap_hi = None

    if last_pct >= 100.0:
        safe_rate = 0.0
        verdict: str | None = "capped"
    else:
        safe_rate = (100.0 - last_pct) / max((resets_at - last_ts) / 3600.0, 1.0 / 60.0)
        if not rates:
            verdict = None
        elif cap_mid is not None:
            verdict = "will_cap"
        elif pct_hi is not None and pct_hi >= _TIGHT_PERCENT:
            verdict = "tight"
        else:
            verdict = "ok"

    return ForecastWindow(
        kind=pace.kind,
        scope_model=pace.scope_model,
        label=_label(pace.kind, pace.scope_model),
        start_ts=start_ts,
        resets_at=resets_at,
        length_s=length,
        points=points,
        last_ts=last_ts,
        last_pct=last_pct,
        elapsed_pct=min(100.0, max(0.0, 100.0 * (now - start_ts) / length)),
        hours_left=(resets_at - now) / 3600.0,
        avg_rate=avg_rate,
        recent_rate=recent_rate,
        rate_lo=rate_lo,
        rate_mid=rate_mid,
        rate_hi=rate_hi,
        pct_at_reset_lo=pct_lo,
        pct_at_reset_mid=pct_mid,
        pct_at_reset_hi=pct_hi,
        cap_ts_lo=cap_lo,
        cap_ts_mid=cap_mid,
        cap_ts_hi=cap_hi,
        safe_rate=safe_rate,
        verdict=verdict,
        ghosts=ghosts,
        capacity=capacity,
    )


def _utc_offset_seconds(now: float) -> int:
    offset = datetime.fromtimestamp(now).astimezone().utcoffset()
    return int(offset.total_seconds()) if offset is not None else 0


def _sampler(conn: sqlite3.Connection, cfg: config.Config) -> dict[str, Any] | None:
    try:
        health = analysis.sampler_health(conn, cfg.min_interval_seconds)
    except Exception:
        return None
    return {
        "last_success": health.last_success,
        "is_healthy": health.is_healthy,
        "consecutive_failures": health.consecutive_failures,
    }


def build_forecast(
    conn: sqlite3.Connection,
    cfg: config.Config,
    *,
    now: float | None = None,
    history: int = 6,
    with_capacity: bool = False,
) -> Forecast:
    """Project every live limit window to its reset."""

    current_time = time.time() if now is None else float(now)
    paces = [pace for pace in analysis.window_pace(conn, now=current_time) if pace.points]

    groups_by_kind: dict[str, list[Any]] = {}
    ledger: Any = None
    capacity_failed = False
    if with_capacity and paces:
        # Pricing the ledger can raise (e.g. an unpriced model); capacity is
        # optional, so that degrades to null instead of failing the forecast.
        try:
            ledger = analysis._LedgerIndex(conn)
        except Exception:
            capacity_failed = True
    windows: list[ForecastWindow] = []
    for pace in paces:
        if pace.kind not in groups_by_kind:
            groups_by_kind[pace.kind] = analysis._gauge_groups(
                conn, pace.kind, include_live=False, now=current_time
            )
        ghosts = _ghosts(
            groups_by_kind[pace.kind],
            pace.scope_model,
            analysis._window_length_seconds(pace.kind),
            current_time,
            history,
        )
        capacity = (
            _capacity_dict(conn, pace.kind, pace.scope_model, ledger)
            if with_capacity and not capacity_failed
            else None
        )
        windows.append(_window(pace, current_time, ghosts, capacity))

    latest = conn.execute("SELECT MAX(ts) FROM gauge_samples").fetchone()[0]
    return Forecast(
        generated_at=current_time,
        utc_offset_seconds=_utc_offset_seconds(current_time),
        windows=windows,
        sampler=_sampler(conn, cfg),
        latest_sample_ts=float(latest) if latest is not None else None,
    )


def forecast_to_dict(forecast: Forecast) -> dict[str, Any]:
    """Return the JSON contract as plain dicts, lists, numbers and None."""

    return asdict(forecast)


def _clock(ts: float, now: float) -> str:
    moment = datetime.fromtimestamp(ts)
    return moment.strftime("%H:%M") if ts - now < 86_400.0 else moment.strftime("%a %H:%M")


def render_lines(forecast: Forecast) -> str:
    """One human-readable line per live window."""

    if not forecast.windows:
        return "no live windows\n"
    now = forecast.generated_at
    lines = []
    for window in forecast.windows:
        line = (
            f"{window.label}: {window.last_pct:.0f}% used, "
            f"{window.elapsed_pct:.0f}% elapsed, "
        )
        reset = _clock(window.resets_at, now)
        if window.rate_lo is None or window.pct_at_reset_lo is None:
            line += f"no rate yet; resets {reset}"
        else:
            line += (
                f"~{window.rate_lo:.1f}-{window.rate_hi:.1f} %/h -> "
                f"{window.pct_at_reset_lo:.0f}-{window.pct_at_reset_hi:.0f}% "
                f"at reset {reset}"
            )
            if window.cap_ts_mid is not None:
                line += f" (cap ~{_clock(window.cap_ts_mid, now)})"
        if window.verdict == "capped":
            line += " [capped]"
        lines.append(line)
    return "\n".join(lines) + "\n"


__all__ = ["Forecast", "ForecastWindow", "Ghost", "build_forecast", "forecast_to_dict", "render_lines"]
