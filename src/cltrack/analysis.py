"""Read-only analysis of the ledger and utilization gauge series.

The functions in this module deliberately keep the uncertainty attached to an
estimate.  In particular, a missing gauge history is not turned into a
plausible capacity number: callers get :class:`~cltrack.model.Insufficient`
instead.

The optional ``usage_breakdown`` table is intentionally accessed through
feature detection.  Older databases do not have it, and the fallback capacity
estimator remains useful on those databases.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import numpy as np

from . import config, pricing
from .model import (
    DailyValue,
    Dashboard,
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
    WindowPace,
    WindowStat,
)


_MIN_WINDOWS = 12
_MIN_DRIFT_SIDE = 8
#: Observations required per free weight before `fit_weights` reports anything.
#: The design has one weight per token class, so a fit needs more windows than
#: classes even to be determined, and roughly three per parameter before its R2
#: means anything. Below this the NNLS still returns *a* vector - typically a
#: degenerate one that loads everything onto `input` - and scoring it produces a
#: number that looks like a finding and is noise. SPEC.md 3.3 makes this fit the
#: project's gate, so a spurious R2 here is not a cosmetic problem: it would
#: decide whether the dollar figures mean anything.
_WINDOWS_PER_WEIGHT = 3
_BOOTSTRAP_RESAMPLES = 2_000
_BOOTSTRAP_SEED = 20260921
_DEFAULT_INTERVAL_SECONDS = config.DEFAULT_MIN_INTERVAL_SECONDS
_BREAKDOWN_TABLE = "usage_breakdown"
_RESET_TOLERANCE_SECONDS = 120.0
_MIN_DRAIN_INCREMENTS = 6
_MIN_DRAIN_POINTS = 10
_MAX_DRAIN_GAP_SECONDS = 90.0 * 60.0


def _window_length_seconds(kind: str) -> float:
    return 5.0 * 3600.0 if kind == "five_hour" else 7.0 * 86_400.0


@dataclass(frozen=True)
class _GaugeSample:
    row_id: int
    ts: float
    percent: float
    resets_at: float | None
    source: str | None


@dataclass
class _GaugeGroup:
    """A run of gauge samples sharing one reset timestamp."""

    kind: str
    scope_model: str | None
    resets_at: float | None
    first_ts: float
    last_ts: float
    p_end: float
    p_end_ts: float
    p_end_source: str | None
    samples: list[_GaugeSample] = field(default_factory=list)
    start_ts: float = 0.0


@dataclass(frozen=True)
class _BreakdownRecord:
    kind: str | None
    scope_model: str | None
    surface: str
    display_name: str | None
    fraction: float
    ts: float | None = None
    start_ts: float | None = None
    end_ts: float | None = None
    resets_at: float | None = None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _row_dict(row: sqlite3.Row | Sequence[Any], columns: Sequence[str] | None = None) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    if columns is None:
        return {}
    return dict(zip(columns, row, strict=False))


def _lookup(mapping: dict[str, Any], *names: str) -> Any:
    lowered = {key.lower(): value for key, value in mapping.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _normalise_surface(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "claudecode": "claude_code",
        "claude_code_usage": "claude_code",
        "claude": "claude_code",
        "claudeai": "chat",
        "claude_ai": "chat",
        "cowork_app": "cowork",
    }
    return aliases.get(text, text) or None


def _normalise_fraction(value: Any) -> float | None:
    number = _float_or_none(value)
    if number is None or number < 0:
        return None
    # The endpoint and early schema versions have used both 0..1 fractions and
    # 0..100 percentages.  The model stores the former.
    if number > 1.0:
        number /= 100.0
    if number > 1.0 + 1e-9:
        return None
    return min(1.0, max(0.0, number))


def _parse_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _breakdown_record_from_mapping(
    value: dict[str, Any],
    *,
    inherited: dict[str, Any] | None = None,
) -> list[_BreakdownRecord]:
    """Decode one flat row or a JSON-shaped breakdown row.

    The concurrent schema addition has deliberately not been made a hard
    import dependency.  Supporting the common names here lets analysis work
    with both a normalized one-row-per-surface table and a JSON archive.
    """

    base = dict(inherited or {})
    for key in (
        "kind",
        "window_kind",
        "rate_limit_type",
        "scope_model",
        "scope",
        "model",
        "ts",
        "sampled_at",
        "sample_ts",
        "at_ts",
        "start_ts",
        "window_start",
        "window_started_at",
        "window_start_ts",
        "end_ts",
        "window_end",
        "window_end_ts",
        "resets_at",
        "reset_at",
    ):
        if key in value and value[key] is not None:
            base[key] = value[key]

    kind = _lookup(value, "kind", "window_kind", "rate_limit_type")
    if kind is None:
        kind = _lookup(base, "kind", "window_kind", "rate_limit_type")
    scope = _lookup(value, "scope_model", "scope", "model")
    if isinstance(scope, dict):
        scope = _lookup(scope, "model", "display_name", "name")
    if scope is None:
        scope = _lookup(base, "scope_model", "scope", "model")
    if isinstance(scope, dict):
        scope = _lookup(scope, "model", "display_name", "name")
    kind = str(kind) if kind is not None else None
    scope = str(scope) if scope is not None else None

    def inherited_time(*names: str) -> float | None:
        direct = _lookup(value, *names)
        inherited_value = direct if direct is not None else _lookup(base, *names)
        return _float_or_none(inherited_value)

    ts = inherited_time("ts", "sampled_at", "sample_ts", "at_ts")
    start_ts = inherited_time(
        "start_ts", "window_start", "window_started_at", "window_start_ts"
    )
    end_ts = inherited_time("end_ts", "window_end", "window_end_ts")
    resets_at = inherited_time("resets_at", "reset_at")

    surface = _lookup(
        value,
        "surface_key",
        "surface",
        "surface_name",
        "category",
        "key",
        "name",
        "display_name",
    )
    display_name = _lookup(value, "display_name", "surface_name", "name")
    if surface is None:
        surface = (
            "claude_code"
            if _lookup(
                value,
                "claude_code_share",
                "claude_code_percent",
                "claude_code_fraction",
                "share",
                "fraction",
            )
            is not None
            else None
        )
    fraction = _normalise_fraction(
        _lookup(
            value,
            "fraction",
            "share",
            "percent",
            "percentage",
            "value",
            "claude_code_share",
            "claude_code_percent",
            "claude_code_fraction",
        )
    )
    if surface is not None and fraction is not None:
        normalised = _normalise_surface(surface)
        if normalised is not None:
            return [
                _BreakdownRecord(
                    kind=kind,
                    scope_model=scope,
                    surface=normalised,
                    display_name=str(display_name) if display_name is not None else None,
                    fraction=fraction,
                    ts=ts,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    resets_at=resets_at,
                )
            ]

    # A JSON payload may be stored in any of these columns.  Only inspect it
    # after trying the flat shape, so a normal row is not double-counted.
    payload = None
    for name in ("breakdown", "breakdown_json", "raw_json", "payload", "data"):
        payload = _parse_json(_lookup(value, name))
        if payload is not None:
            break
    if payload is None:
        return []

    if isinstance(payload, dict):
        nested = payload.get("seven_day_breakdown", payload.get("breakdown", payload))
    else:
        nested = payload
    records: list[_BreakdownRecord] = []
    if isinstance(nested, dict):
        for nested_surface, nested_value in nested.items():
            if isinstance(nested_value, dict):
                nested_row = dict(nested_value)
                nested_row.setdefault("surface", nested_surface)
            else:
                nested_row = {"surface": nested_surface, "percent": nested_value}
            records.extend(
                _breakdown_record_from_mapping(nested_row, inherited=base)
            )
    elif isinstance(nested, list):
        for item in nested:
            if isinstance(item, dict):
                records.extend(_breakdown_record_from_mapping(item, inherited=base))
    return records


def _load_breakdown_records(conn: sqlite3.Connection) -> list[_BreakdownRecord]:
    if not _table_exists(conn, _BREAKDOWN_TABLE):
        return []
    columns = [
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({_BREAKDOWN_TABLE})")
    ]
    rows = conn.execute(f"SELECT * FROM {_BREAKDOWN_TABLE}").fetchall()
    records: list[_BreakdownRecord] = []
    for row in rows:
        records.extend(_breakdown_record_from_mapping(_row_dict(row, columns)))
    return records


def _scope_equal(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return left is right
    return left.strip().lower() == right.strip().lower()


def _model_matches_scope(model: Any, scope_model: str) -> bool:
    try:
        model_name = pricing.normalise_model(str(model)).lower()
        scope_name = pricing.normalise_model(str(scope_model)).lower()
    except (AttributeError, TypeError):
        return str(model).lower() == str(scope_model).lower()
    return (
        model_name == scope_name
        or scope_name in model_name
        or model_name in scope_name
    )


def _window_scope_matches(
    window_scope: str | None, requested_scope: str | None
) -> bool:
    if requested_scope is None:
        return window_scope is None
    return window_scope is not None and _model_matches_scope(
        window_scope, requested_scope
    )


def _same_number(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left is right
    return math.isclose(left, right, rel_tol=0.0, abs_tol=1e-3)


def _record_covers_window(record: _BreakdownRecord, window: WindowStat) -> bool:
    # The shipped table is populated from the API's seven-day breakdown and
    # has no kind column.  Do not accidentally use those rows to adjust a
    # five-hour estimate.  A future normalized table that supplies ``kind``
    # can still support other buckets explicitly.
    if record.kind is None and (
        window.kind != "seven_day" or window.scope_model is not None
    ):
        return False
    if record.kind is not None:
        # The endpoint calls scoped weekly buckets seven_day; accept the
        # explicit kind, but do not let an unrelated five-hour row leak in.
        if record.kind != window.kind:
            if not (record.kind == "weekly_scoped" and window.kind == "seven_day"):
                return False
    if record.scope_model is None and window.scope_model is not None:
        return False
    if record.scope_model is not None and not _scope_equal(
        record.scope_model, window.scope_model
    ):
        return False
    if record.resets_at is not None and not _same_number(
        record.resets_at, window.end_ts
    ):
        return False
    if record.start_ts is not None and record.start_ts > window.end_ts + 1e-3:
        return False
    if record.end_ts is not None and record.end_ts < window.start_ts - 1e-3:
        return False
    if record.ts is not None and not (
        window.start_ts - 1e-3 <= record.ts <= window.end_ts + 1e-3
    ):
        return False
    return True


def _share_for_window(
    records: Sequence[_BreakdownRecord], window: WindowStat
) -> float | None:
    matching = [record for record in records if _record_covers_window(record, window)]
    if not matching:
        return None

    # Multiple gauge observations can archive the same four percentages.  Use
    # the latest observation for this window rather than summing duplicates.
    def marker(record: _BreakdownRecord) -> tuple[int, float]:
        if record.resets_at is not None:
            return (3, record.resets_at)
        if record.end_ts is not None:
            return (2, record.end_ts)
        if record.start_ts is not None:
            return (1, record.start_ts)
        return (0, record.ts if record.ts is not None else -math.inf)

    latest_marker = max(marker(record) for record in matching)
    chosen = [record for record in matching if marker(record) == latest_marker]
    shares = [record.fraction for record in chosen if record.surface == "claude_code"]
    if not shares:
        return None
    # If a malformed table duplicates a surface, averaging is less likely to
    # manufacture a share above one than summing it.
    return min(1.0, max(0.0, float(np.mean(shares))))


def _grouped_gauge_samples(
    conn: sqlite3.Connection, kind: str
) -> dict[str | None, list[_GaugeGroup]]:
    rows = conn.execute(
        """
        SELECT id, ts, kind, scope_model, percent, resets_at, source
        FROM gauge_samples
        WHERE kind = ?
        ORDER BY scope_model, ts, id
        """,
        (kind,),
    ).fetchall()
    by_scope: dict[str | None, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_scope[row["scope_model"]].append(row)

    grouped: dict[str | None, list[_GaugeGroup]] = {}
    for scope_model, scoped_rows in by_scope.items():
        current: _GaugeGroup | None = None
        scoped_groups: list[_GaugeGroup] = []
        for row in scoped_rows:
            ts = float(row["ts"])
            percent = float(row["percent"])
            resets_at = _float_or_none(row["resets_at"])
            sample = _GaugeSample(
                row_id=int(row["id"]),
                ts=ts,
                percent=percent,
                resets_at=resets_at,
                source=str(row["source"]) if row["source"] is not None else None,
            )
            same_window = (
                current is not None
                and (
                    current.resets_at is None
                    and resets_at is None
                    or current.resets_at is not None
                    and resets_at is not None
                    and abs(current.resets_at - resets_at) <= _RESET_TOLERANCE_SECONDS
                )
            )
            if not same_window:
                if current is not None:
                    scoped_groups.append(current)
                current = _GaugeGroup(
                    kind=kind,
                    scope_model=scope_model,
                    resets_at=resets_at,
                    first_ts=ts,
                    last_ts=ts,
                    p_end=percent,
                    p_end_ts=ts,
                    p_end_source=sample.source,
                    samples=[sample],
                    start_ts=ts,
                )
            else:
                current.last_ts = ts
                current.samples.append(sample)
                if percent > current.p_end or (
                    percent == current.p_end and ts >= current.p_end_ts
                ):
                    current.p_end = percent
                    current.p_end_ts = ts
                    current.p_end_source = sample.source
        if current is not None:
            scoped_groups.append(current)

        grouped[scope_model] = scoped_groups
    return grouped


def _set_group_starts(scoped_groups: Sequence[_GaugeGroup], kind: str) -> None:
    length = _window_length_seconds(kind)
    for index, group in enumerate(scoped_groups):
        if group.resets_at is None:
            group.start_ts = group.first_ts
            continue
        previous_reset = (
            _float_or_none(scoped_groups[index - 1].resets_at)
            if index
            else None
        )
        boundary_start = float(group.resets_at) - length
        group.start_ts = max(
            boundary_start,
            previous_reset if previous_reset is not None else boundary_start,
        )


def _gauge_groups(
    conn: sqlite3.Connection,
    kind: str,
    *,
    include_live: bool = False,
    now: float | None = None,
) -> list[_GaugeGroup]:
    grouped = _grouped_gauge_samples(conn, kind)
    current_time = time.time() if now is None else float(now)
    groups: list[_GaugeGroup] = []
    for scoped_groups in grouped.values():
        _set_group_starts(scoped_groups, kind)
        for group in scoped_groups:
            if group.resets_at is None:
                continue
            if not include_live and float(group.resets_at) > current_time:
                continue
            groups.append(group)

    groups.sort(key=lambda item: (item.start_ts, item.scope_model or ""))
    return groups


class _LedgerIndex:
    """Price the request ledger once and answer interval sums by search.

    The request rows remain available for token/model consumers, while the
    numeric prefix arrays keep the hot per-window paths independent of SQLite
    queries and repeated pricing calls.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.rows = conn.execute(
            """
            SELECT ts, request_id, message_id, model, project, cc_version,
                   input, cache_write_5m, cache_write_1h, cache_read, output
            FROM requests
            ORDER BY ts, request_id, message_id
            """
        ).fetchall()
        self.timestamps = np.asarray(
            [float(row["ts"]) for row in self.rows], dtype=float
        )
        self.models = tuple(str(row["model"]) for row in self.rows)
        self.costs = np.asarray(
            [_request_cost(row) for row in self.rows], dtype=float
        )
        self._cost_prefix = np.concatenate(
            (np.asarray([0.0]), np.cumsum(self.costs, dtype=float))
        )
        self._count_prefix = np.concatenate(
            (np.asarray([0], dtype=np.int64), np.cumsum(
                np.ones(len(self.rows), dtype=np.int64)
            ))
        )
        self._scope_prefixes: dict[
            str, tuple[np.ndarray, np.ndarray]
        ] = {}

    def _prefixes_for_scope(
        self, scope_model: str | None
    ) -> tuple[np.ndarray, np.ndarray]:
        if scope_model is None:
            return self._cost_prefix, self._count_prefix
        cached = self._scope_prefixes.get(scope_model)
        if cached is not None:
            return cached
        matches = np.fromiter(
            (_model_matches_scope(model, scope_model) for model in self.models),
            dtype=bool,
            count=len(self.models),
        )
        cost_prefix = np.concatenate(
            (np.asarray([0.0]), np.cumsum(np.where(matches, self.costs, 0.0)))
        )
        count_prefix = np.concatenate(
            (
                np.asarray([0], dtype=np.int64),
                np.cumsum(matches.astype(np.int64), dtype=np.int64),
            )
        )
        self._scope_prefixes[scope_model] = (cost_prefix, count_prefix)
        return cost_prefix, count_prefix

    def _bounds(
        self,
        start_ts: float,
        end_ts: float,
        *,
        start_inclusive: bool,
        end_inclusive: bool,
    ) -> tuple[int, int]:
        start_side = "left" if start_inclusive else "right"
        end_side = "right" if end_inclusive else "left"
        return (
            int(np.searchsorted(self.timestamps, start_ts, side=start_side)),
            int(np.searchsorted(self.timestamps, end_ts, side=end_side)),
        )

    def dollars_and_count(
        self,
        start_ts: float,
        end_ts: float,
        scope_model: str | None = None,
        *,
        start_inclusive: bool = True,
        end_inclusive: bool = False,
    ) -> tuple[float, int]:
        lo, hi = self._bounds(
            start_ts,
            end_ts,
            start_inclusive=start_inclusive,
            end_inclusive=end_inclusive,
        )
        cost_prefix, count_prefix = self._prefixes_for_scope(scope_model)
        return (
            float(cost_prefix[hi] - cost_prefix[lo]),
            int(count_prefix[hi] - count_prefix[lo]),
        )

    def rows_between(
        self,
        start_ts: float,
        end_ts: float,
        scope_model: str | None = None,
        *,
        start_inclusive: bool = True,
        end_inclusive: bool = False,
    ) -> list[sqlite3.Row]:
        lo, hi = self._bounds(
            start_ts,
            end_ts,
            start_inclusive=start_inclusive,
            end_inclusive=end_inclusive,
        )
        if scope_model is None:
            return list(self.rows[lo:hi])
        return [
            row
            for row, model in zip(self.rows[lo:hi], self.models[lo:hi], strict=False)
            if _model_matches_scope(model, scope_model)
        ]

    def rows_and_costs_between(
        self,
        start_ts: float,
        end_ts: float,
        scope_model: str | None = None,
        *,
        start_inclusive: bool = True,
        end_inclusive: bool = False,
    ) -> list[tuple[sqlite3.Row, float]]:
        lo, hi = self._bounds(
            start_ts,
            end_ts,
            start_inclusive=start_inclusive,
            end_inclusive=end_inclusive,
        )
        if scope_model is None:
            return list(zip(self.rows[lo:hi], self.costs[lo:hi], strict=False))
        return [
            (row, float(cost))
            for row, model, cost in zip(
                self.rows[lo:hi],
                self.models[lo:hi],
                self.costs[lo:hi],
                strict=False,
            )
            if _model_matches_scope(model, scope_model)
        ]


def _request_rows_for_window(
    conn: sqlite3.Connection,
    window: WindowStat,
    *,
    ledger: _LedgerIndex | None = None,
    end_ts: float | None = None,
    start_inclusive: bool = True,
    end_inclusive: bool = False,
) -> list[sqlite3.Row]:
    requested_end = window.end_ts if end_ts is None else float(end_ts)
    if ledger is not None:
        return ledger.rows_between(
            window.start_ts,
            requested_end,
            window.scope_model,
            start_inclusive=start_inclusive,
            end_inclusive=end_inclusive,
        )
    rows = conn.execute(
        """
        SELECT ts, model, project, cc_version,
               input, cache_write_5m, cache_write_1h, cache_read, output
        FROM requests
        WHERE ts >= ? AND ts {end_operator} ?
        ORDER BY ts, request_id, message_id
        """.format(end_operator="<=" if end_inclusive else "<"),
        (window.start_ts, requested_end),
    ).fetchall()
    if not start_inclusive:
        rows = [row for row in rows if float(row["ts"]) > window.start_ts]
    if window.scope_model is None:
        return list(rows)
    scoped: list[sqlite3.Row] = []
    for row in rows:
        if _model_matches_scope(row["model"], window.scope_model):
            scoped.append(row)
    return scoped


def _request_cost(row: sqlite3.Row) -> float:
    tokens = {name: int(row[name] or 0) for name in pricing.TOKEN_CLASSES}
    return pricing.weighted_cost_usd(str(row["model"]), tokens)


def _windows_with_breakdowns(
    conn: sqlite3.Connection,
    kind: str,
    *,
    ledger: _LedgerIndex | None = None,
) -> list[WindowStat]:
    ledger = ledger or _LedgerIndex(conn)
    records = _load_breakdown_records(conn)
    result: list[WindowStat] = []
    for group in _gauge_groups(conn, kind):
        start_ts = group.start_ts
        end_ts = float(group.resets_at if group.resets_at is not None else group.last_ts)
        window = WindowStat(
            kind=group.kind,
            scope_model=group.scope_model,
            start_ts=start_ts,
            end_ts=end_ts,
            w_usd=0.0,
            p_end=group.p_end,
            n_requests=0,
        )
        cost, n_requests = ledger.dollars_and_count(
            start_ts,
            group.p_end_ts,
            group.scope_model,
            end_inclusive=True,
        )
        share = _share_for_window(records, window) if records else None
        p_fraction = window.p_end / 100.0
        c_hat = cost / p_fraction if p_fraction > 0 else None
        if share is not None and p_fraction > 0 and share > 0:
            c_hat = cost / (p_fraction * share)
        result.append(
            WindowStat(
                kind=window.kind,
                scope_model=window.scope_model,
                start_ts=window.start_ts,
                end_ts=window.end_ts,
                w_usd=float(cost),
                p_end=float(window.p_end),
                claude_code_share=share,
                c_hat=float(c_hat) if c_hat is not None else None,
                contaminated=share is not None and share < 1.0 - 1e-9,
                n_requests=n_requests,
                from_rejection=(group.p_end_source or "").lower() == "rejection",
            )
        )
    return result


def _build_windows(
    conn: sqlite3.Connection,
    kind: str,
    *,
    ledger: _LedgerIndex | None = None,
) -> list[WindowStat]:
    return _windows_with_breakdowns(conn, kind, ledger=ledger)


def build_windows(conn: sqlite3.Connection, kind: str) -> list[WindowStat]:
    """Return completed gauge-defined windows for ``kind``.

    A window is complete once its reset boundary is in the past.  A future
    reset is the live tail and is omitted.
    """

    return _build_windows(conn, kind, ledger=_LedgerIndex(conn))


def _bootstrap_ci(
    values: Sequence[float], statistic: str, *, seed: int = _BOOTSTRAP_SEED
) -> tuple[float, float]:
    data = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    samples = rng.integers(0, len(data), size=(_BOOTSTRAP_RESAMPLES, len(data)))
    resampled = data[samples]
    if statistic == "median":
        estimates = np.median(resampled, axis=1)
    else:
        estimates = np.quantile(resampled, 0.85, axis=1)
    return float(np.quantile(estimates, 0.025)), float(np.quantile(estimates, 0.975))


def _capacity_insufficient(have: int, reason: str) -> Insufficient:
    return Insufficient(have=have, need=_MIN_WINDOWS, reason=reason)


def estimate_capacity(
    conn: sqlite3.Connection,
    kind: str,
    scope_model: str | None = None,
    *,
    _ledger: _LedgerIndex | None = None,
) -> Estimate | Insufficient:
    """Estimate a shared-pool capacity from completed windows.

    With attribution, outside-surface usage is measured and removed.  Without
    it, the fallback is intentionally one-sided: unattributed outside usage
    raises utilization without raising the Claude Code ledger, so it biases
    ``W / p`` low and never high; the 0.85 quantile is therefore an upper
    envelope rather than a mean.
    """

    windows = [
        window
        for window in _build_windows(conn, kind, ledger=_ledger)
        if _window_scope_matches(window.scope_model, scope_model)
    ]
    usable = [
        window
        for window in windows
        if window.p_end >= 20.0
        and math.isfinite(window.w_usd)
        and window.p_end > 0
    ]
    if len(usable) < _MIN_WINDOWS:
        return _capacity_insufficient(
            len(usable),
            "at least 12 completed windows with utilization >= 20% are required",
        )

    breakdown_available = _table_exists(conn, _BREAKDOWN_TABLE)
    adjusted = breakdown_available and all(
        window.claude_code_share is not None and window.claude_code_share > 0
        for window in usable
    )

    if adjusted:
        values = [
            window.w_usd / (window.p_end / 100.0) / float(window.claude_code_share)
            for window in usable
        ]
        statistic = "median"
        method = "breakdown-adjusted-median"
    else:
        values = [window.w_usd / (window.p_end / 100.0) for window in usable]
        statistic = "q85"
        method = "upper-envelope-q85"

    values = [value for value in values if math.isfinite(value) and value >= 0]
    if len(values) < _MIN_WINDOWS:
        return _capacity_insufficient(
            len(values),
            "fewer than 12 usable completed windows remain after pricing",
        )
    if statistic == "median":
        point = float(np.median(values))
    else:
        point = float(np.quantile(values, 0.85))
    ci_lo, ci_hi = _bootstrap_ci(values, statistic)
    return Estimate(
        value=point,
        ci_lo=ci_lo,
        ci_hi=ci_hi,
        n=len(values),
        method=method,
    )


def _window_tokens(
    conn: sqlite3.Connection,
    window: WindowStat,
    *,
    ledger: _LedgerIndex | None = None,
    end_ts: float | None = None,
) -> tuple[np.ndarray, list[str]]:
    totals = np.zeros(len(pricing.TOKEN_CLASSES), dtype=float)
    models: list[str] = []
    for row in _request_rows_for_window(
        conn,
        window,
        ledger=ledger,
        end_ts=end_ts,
        end_inclusive=end_ts is not None,
    ):
        models.append(str(row["model"]))
        for index, token_class in enumerate(pricing.TOKEN_CLASSES):
            totals[index] += float(row[token_class] or 0)
    return totals, models


def _nnls(matrix: np.ndarray, target: np.ndarray) -> np.ndarray:
    try:
        from scipy.optimize import nnls as scipy_nnls  # type: ignore

        result, _ = scipy_nnls(matrix, target)
        return np.asarray(result, dtype=float)
    except (ImportError, ModuleNotFoundError):
        pass

    # Projected gradient descent is small, deterministic, and avoids making
    # scipy a runtime dependency.  Column scaling keeps the step size well
    # behaved when token classes differ by orders of magnitude.
    scales = np.linalg.norm(matrix, axis=0)
    scales[scales == 0] = 1.0
    scaled = matrix / scales
    gram = scaled.T @ scaled
    largest = float(np.linalg.norm(gram, 2))
    step = 1.0 / largest if largest > 0 else 1.0
    coefficients = np.zeros(matrix.shape[1], dtype=float)
    for _ in range(20_000):
        gradient = scaled.T @ (scaled @ coefficients - target)
        updated = np.maximum(0.0, coefficients - step * gradient)
        if np.max(np.abs(updated - coefficients)) <= 1e-11 * (1.0 + np.max(np.abs(coefficients))):
            coefficients = updated
            break
        coefficients = updated
    return coefficients / scales


def _r2(actual: np.ndarray, predicted: np.ndarray) -> float:
    if actual.size == 0:
        return float("nan")
    centred = actual - float(np.mean(actual))
    total = float(centred @ centred)
    if total <= 1e-12:
        return 1.0 if np.allclose(actual, predicted) else 0.0
    residual = actual - predicted
    return 1.0 - float(residual @ residual) / total


def _representative_model(models_by_window: Sequence[Sequence[str]]) -> str | None:
    counts: dict[str, int] = defaultdict(int)
    for models in models_by_window:
        for model in models:
            counts[model] += 1
    if not counts:
        return None
    return max(counts, key=lambda model: (counts[model], model))


def fit_weights(
    conn: sqlite3.Connection,
    kind: str,
    *,
    _ledger: _LedgerIndex | None = None,
) -> WeightFit:
    """Fit the five token-class weights against completed windows."""

    windows = _build_windows(conn, kind, ledger=_ledger)
    peak_timestamps = {
        (group.scope_model, group.start_ts, float(group.resets_at)): group.p_end_ts
        for group in _gauge_groups(conn, kind)
        if group.resets_at is not None
    }
    rows: list[tuple[np.ndarray, float]] = []
    models_by_window: list[list[str]] = []
    for window in windows:
        peak_ts = peak_timestamps.get(
            (window.scope_model, window.start_ts, window.end_ts)
        )
        tokens, models = _window_tokens(
            conn,
            window,
            ledger=_ledger,
            end_ts=peak_ts,
        )
        if float(np.sum(tokens)) <= 0 or not math.isfinite(window.p_end):
            continue
        rows.append((tokens, float(window.p_end)))
        models_by_window.append(models)

    n = len(rows)
    n_weights = len(pricing.TOKEN_CLASSES)
    min_windows = n_weights * _WINDOWS_PER_WEIGHT
    if n < min_windows:
        # Deliberately no weights and no r2: an underdetermined fit is not a
        # weak answer, it is not an answer. Reporting its score would put an
        # unearned number next to the honest `insufficient data` lines the rest
        # of the dashboard prints.
        return WeightFit(n=n, r2=None, need=min_windows, verdict="undetermined")

    matrix = np.vstack([row[0] for row in rows])
    target = np.asarray([row[1] for row in rows], dtype=float)
    representative = _representative_model(models_by_window)
    if representative is None:
        return WeightFit(n=n, verdict="undetermined")
    try:
        vector = np.asarray(pricing.price_vector(representative), dtype=float)
    except pricing.UnknownModelError:
        return WeightFit(n=n, verdict="undetermined")

    # The raw token design is the requested five-free-weight model.  A mixed
    # model ledger is still useful as a diagnostic, but its single global
    # weight vector should not be over-interpreted; the representative model
    # supplies the comparison prior below.
    if n >= 20:
        test_indices = np.arange(n)[np.arange(n) % 5 == 0]
        train_indices = np.setdiff1d(np.arange(n), test_indices)
        fitted = _nnls(matrix[train_indices], target[train_indices])
        r2 = _r2(target[test_indices], matrix[test_indices] @ fitted)
        # ``WeightFit`` has no method field; the deterministic split is kept
        # here as the held-out definition of r2, while smaller samples use the
        # in-sample score below.
    else:
        fitted = _nnls(matrix, target)
        r2 = _r2(target, matrix @ fitted)

    input_weight = float(fitted[0])
    if input_weight <= 0 or not math.isfinite(input_weight):
        return WeightFit(
            weights={name: float(value) for name, value in zip(pricing.TOKEN_CLASSES, fitted)},
            price_ratios={},
            r2=float(r2),
            n=n,
            verdict="undetermined",
        )
    weights_vector = fitted / input_weight
    price_ratios_vector = vector / vector[0] if vector[0] > 0 else vector
    weights = {
        name: float(value)
        for name, value in zip(pricing.TOKEN_CLASSES, weights_vector)
    }
    price_ratios = {
        name: float(value)
        for name, value in zip(pricing.TOKEN_CLASSES, price_ratios_vector)
    }

    verdict = "undetermined"
    observed = np.any(matrix > 0, axis=0)
    if n >= 8 and math.isfinite(r2) and r2 >= 0.9 and bool(np.all(observed)):
        fitted_norm = weights_vector
        uniform_distance = float(np.max(np.abs(fitted_norm - 1.0)))
        price_distance = float(
            np.max(np.abs(fitted_norm - price_ratios_vector) / np.maximum(price_ratios_vector, 1e-9))
        )
        if price_distance <= 0.25:
            verdict = "price-weighted"
        elif uniform_distance <= 0.20:
            verdict = "uniform"
        else:
            verdict = "other"

    return WeightFit(
        weights=weights,
        price_ratios=price_ratios,
        r2=float(r2),
        n=n,
        verdict=verdict,
    )


def _versions_for_range(
    conn: sqlite3.Connection,
    start_ts: float,
    end_ts: float,
    scope_model: str | None,
) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT model, cc_version FROM requests WHERE ts >= ? AND ts < ? ORDER BY ts, request_id, message_id",
        (start_ts, end_ts),
    ).fetchall()
    versions: set[str] = set()
    for row in rows:
        if scope_model is not None and not _model_matches_scope(
            row["model"], scope_model
        ):
            continue
        version = row["cc_version"]
        if version is not None and str(version).strip():
            versions.add(str(version).strip())
    return tuple(sorted(versions))


def _best_change(values: Sequence[float], minimum: int = _MIN_DRIFT_SIDE) -> tuple[int, float, float, float] | None:
    if len(values) < minimum * 2:
        return None
    array = np.asarray(values, dtype=float)
    best: tuple[int, float, float, float] | None = None
    best_score = -math.inf
    best_gain = -math.inf
    overall_mean = float(np.mean(array))
    overall_sse = float(np.sum((array - overall_mean) ** 2))
    for split in range(minimum, len(array) - minimum + 1):
        before = array[:split]
        after = array[split:]
        before_level = float(np.median(before))
        after_level = float(np.median(after))
        effect = abs(after_level - before_level)
        scale_before = float(np.std(before, ddof=1)) if len(before) > 1 else 0.0
        scale_after = float(np.std(after, ddof=1)) if len(after) > 1 else 0.0
        standard_error = math.sqrt(
            scale_before * scale_before / len(before)
            + scale_after * scale_after / len(after)
        )
        if standard_error <= 1e-12:
            confidence = 1.0 if effect > 1e-9 else 0.0
            score = math.inf if effect > 1e-9 else 0.0
        else:
            z = effect / standard_error
            confidence = math.erf(z / math.sqrt(2.0))
            score = z
        relative = effect / max(abs((before_level + after_level) / 2.0), 1e-9)
        # A small, statistically significant difference is not useful drift
        # when utilization is quantized.  Require a visible level change too.
        if relative < 0.08 or confidence < 0.95:
            continue
        left_mean = float(np.mean(before))
        right_mean = float(np.mean(after))
        within_sse = float(
            np.sum((before - left_mean) ** 2)
            + np.sum((after - right_mean) ** 2)
        )
        gain = overall_sse - within_sse
        candidate = (split, before_level, after_level, confidence)
        if best is None or score > best_score or (
            score == best_score and gain > best_gain
        ):
            best = candidate
            best_score = score
            best_gain = gain
    return best


def _binary_changes(
    values: Sequence[float],
    *,
    offset: int = 0,
) -> list[tuple[int, float, float, float]]:
    """Recursively find significant level changes in one contiguous series."""

    if len(values) < 2 * _MIN_DRIFT_SIDE:
        return []
    change = _best_change(values)
    if change is None:
        return []
    split, before, after, confidence = change
    absolute_split = offset + split
    found = [(absolute_split, before, after, confidence)]
    found.extend(_binary_changes(values[:split], offset=offset))
    found.extend(_binary_changes(values[split:], offset=absolute_split))
    return sorted(found, key=lambda item: item[0])


def detect_drift(
    conn: sqlite3.Connection,
    kind: str,
    *,
    _ledger: _LedgerIndex | None = None,
) -> tuple[list[DriftPoint], Insufficient | None]:
    """Detect stable level changes in the per-window capacity series."""

    windows = _build_windows(conn, kind, ledger=_ledger)
    by_scope: dict[str | None, list[WindowStat]] = defaultdict(list)
    for window in windows:
        if window.p_end < 20.0 or window.p_end <= 0:
            continue
        c_hat = window.w_usd / (window.p_end / 100.0)
        if window.claude_code_share is not None and window.claude_code_share > 0:
            c_hat /= window.claude_code_share
        if math.isfinite(c_hat) and c_hat >= 0:
            by_scope[window.scope_model].append(
                WindowStat(
                    kind=window.kind,
                    scope_model=window.scope_model,
                    start_ts=window.start_ts,
                    end_ts=window.end_ts,
                    w_usd=window.w_usd,
                    p_end=window.p_end,
                    claude_code_share=window.claude_code_share,
                    c_hat=c_hat,
                    contaminated=window.contaminated,
                    n_requests=window.n_requests,
                )
            )

    eligible = [series for series in by_scope.values() if len(series) >= 2 * _MIN_DRIFT_SIDE]
    if not eligible:
        have = max((len(series) for series in by_scope.values()), default=0)
        return [], Insufficient(
            have=have,
            need=2 * _MIN_DRIFT_SIDE,
            reason="drift needs at least 8 completed windows on each side",
        )

    points: list[DriftPoint] = []
    for scope_model, series in by_scope.items():
        if len(series) < 2 * _MIN_DRIFT_SIDE:
            continue
        values = [float(window.c_hat) for window in series if window.c_hat is not None]
        changes = _binary_changes(values)
        if not changes:
            continue
        for split, before, after, confidence in changes:
            left = series[:split]
            right = series[split:]
            points.append(
                DriftPoint(
                    kind=kind,
                    scope_model=scope_model,
                    at_ts=right[0].start_ts,
                    before=before,
                    after=after,
                    delta_pct=(after - before) / before * 100.0 if before else math.inf,
                    confidence=confidence * 100.0,
                    n_before=len(left),
                    n_after=len(right),
                    versions_before=_versions_for_range(
                        conn, left[0].start_ts, right[0].start_ts, scope_model
                    ),
                    versions_after=_versions_for_range(
                        conn, right[0].start_ts, right[-1].end_ts, scope_model
                    ),
                )
            )
    points.sort(key=lambda point: (point.at_ts, point.scope_model or ""))
    return points, None


def _period_windows(
    conn: sqlite3.Connection,
    start_ts: float,
    end_ts: float,
    *,
    ledger: _LedgerIndex | None = None,
) -> tuple[str, list[WindowStat]]:
    weekly = [
        window
        for window in _build_windows(conn, "seven_day", ledger=ledger)
        if window.end_ts > start_ts and window.end_ts <= end_ts
    ]
    if weekly:
        return "seven_day", weekly
    short = [
        window
        for window in _build_windows(conn, "five_hour", ledger=ledger)
        if window.end_ts > start_ts and window.end_ts <= end_ts
    ]
    return "five_hour", short


def _ceiling_for_period(
    conn: sqlite3.Connection,
    start_ts: float,
    end_ts: float,
    *,
    ledger: _LedgerIndex | None = None,
) -> Estimate | Insufficient:
    kind, period_windows = _period_windows(
        conn, start_ts, end_ts, ledger=ledger
    )
    capacity = estimate_capacity(conn, kind, _ledger=ledger)
    if isinstance(capacity, Insufficient):
        return capacity
    count = len(period_windows)
    if count <= 0:
        return Insufficient(
            have=0,
            need=1,
            reason=f"no completed {kind} windows fall inside the requested period",
        )
    ci_lo = capacity.ci_lo * count if capacity.ci_lo is not None else None
    ci_hi = capacity.ci_hi * count if capacity.ci_hi is not None else None
    return Estimate(
        value=capacity.value * count,
        ci_lo=ci_lo,
        ci_hi=ci_hi,
        n=capacity.n,
        method=f"{capacity.method} x {count} {kind} windows",
    )


def value_report(
    conn: sqlite3.Connection,
    start_ts: float,
    end_ts: float,
    cfg: config.Config,
    *,
    _ledger: _LedgerIndex | None = None,
) -> ValueReport:
    """Calculate list-price value for the deduplicated request ledger."""

    if _ledger is not None:
        row_costs = _ledger.rows_and_costs_between(
            start_ts,
            end_ts,
            start_inclusive=True,
            end_inclusive=True,
        )
        rows = [row for row, _ in row_costs]
    else:
        rows = conn.execute(
            """
            SELECT ts, model, project,
                   input, cache_write_5m, cache_write_1h, cache_read, output
            FROM requests
            WHERE ts >= ? AND ts <= ?
            ORDER BY ts, request_id, message_id
            """,
            (start_ts, end_ts),
        ).fetchall()
        row_costs = [(row, _request_cost(row)) for row in rows]
    by_model: dict[str, float] = defaultdict(float)
    by_project: dict[str, float] = defaultdict(float)
    delivered = 0.0
    for row, cost in row_costs:
        model = str(row["model"])
        project = str(row["project"]) if row["project"] else "(unknown)"
        delivered += cost
        by_model[model] += cost
        by_project[project] += cost

    plan = getattr(cfg, "plan", None)
    plan_cost = getattr(plan, "amount", None)
    plan_currency = getattr(plan, "currency", None)
    plan_cost_usd = plan.amount_usd() if plan is not None else None
    realized_multiple = (
        delivered / plan_cost_usd
        if plan_cost_usd is not None and plan_cost_usd > 0
        else None
    )
    ceiling = _ceiling_for_period(
        conn, start_ts, end_ts, ledger=_ledger
    )
    efficiency = None
    if isinstance(ceiling, Estimate) and ceiling.value > 0:
        efficiency = delivered / ceiling.value

    return ValueReport(
        period_start=float(start_ts),
        period_end=float(end_ts),
        delivered_usd=float(delivered),
        n_requests=len(rows),
        by_model=dict(sorted(by_model.items())),
        by_project=dict(sorted(by_project.items())),
        plan_cost=plan_cost,
        plan_currency=plan_currency,
        plan_cost_usd=plan_cost_usd,
        realized_multiple=realized_multiple,
        ceiling_usd=ceiling,
        utilization_efficiency=efficiency,
        pricing_caveat=not pricing.LONG_CONTEXT_PREMIUM_CONFIRMED,
    )


def _latest_gauge_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT id, ts, kind, scope_model, percent, resets_at
        FROM gauge_samples
        ORDER BY ts DESC, id DESC
        """
    ).fetchall()
    latest: dict[tuple[str, str | None], sqlite3.Row] = {}
    for row in rows:
        key = (str(row["kind"]), row["scope_model"])
        latest.setdefault(key, row)
    return sorted(latest.values(), key=lambda row: (str(row["kind"]), row["scope_model"] or ""))


def _current_start(
    conn: sqlite3.Connection, kind: str, scope_model: str | None, latest: sqlite3.Row
) -> float:
    latest_id = int(latest["id"]) if "id" in latest.keys() else None
    candidates = [
        group
        for group in _gauge_groups(conn, kind, include_live=True)
        if _scope_equal(group.scope_model, scope_model)
        and any(
            (
                sample.row_id == latest_id
                if latest_id is not None
                else sample.ts == float(latest["ts"])
            )
            for sample in group.samples
        )
    ]
    if candidates:
        return candidates[-1].start_ts

    current_reset = _float_or_none(latest["resets_at"])
    return (
        float(current_reset) - _window_length_seconds(kind)
        if current_reset is not None
        else float(latest["ts"])
    )


def _burn_rate(
    conn: sqlite3.Connection,
    kind: str,
    scope_model: str | None,
    latest: sqlite3.Row,
    *,
    ledger: _LedgerIndex | None = None,
) -> float | None:
    sampled_at = float(latest["ts"])
    start = _current_start(conn, kind, scope_model, latest)
    elapsed_hours = (sampled_at - start) / 3600.0
    if elapsed_hours <= 0:
        return None
    window = WindowStat(
        kind=kind,
        scope_model=scope_model,
        start_ts=start,
        end_ts=sampled_at + 1e-9,
        w_usd=0.0,
        p_end=float(latest["percent"]),
    )
    if ledger is not None:
        cost, _ = ledger.dollars_and_count(
            start,
            sampled_at,
            scope_model,
            end_inclusive=True,
        )
    else:
        cost = sum(_request_cost(row) for row in _request_rows_for_window(conn, window))
    return cost / elapsed_hours


def usage_now(
    conn: sqlite3.Connection,
    *,
    _ledger: _LedgerIndex | None = None,
) -> list[UsageNow]:
    """Return the newest sample for each gauge bucket."""

    now = time.time()
    result: list[UsageNow] = []
    for row in _latest_gauge_rows(conn):
        kind = str(row["kind"])
        scope_model = row["scope_model"]
        sampled_at = float(row["ts"])
        capacity = estimate_capacity(conn, kind, scope_model, _ledger=_ledger)
        headroom: Estimate | Insufficient | None
        burn: float | None = None
        projected: float | None = None
        if isinstance(capacity, Estimate):
            fraction = max(0.0, 1.0 - float(row["percent"]) / 100.0)
            headroom = Estimate(
                value=capacity.value * fraction,
                ci_lo=capacity.ci_lo * fraction if capacity.ci_lo is not None else None,
                ci_hi=capacity.ci_hi * fraction if capacity.ci_hi is not None else None,
                n=capacity.n,
                method=f"{capacity.method}; current headroom",
            )
            burn = _burn_rate(conn, kind, scope_model, row, ledger=_ledger)
            if burn is not None and burn > 0:
                projected = sampled_at + headroom.value / burn * 3600.0
        else:
            headroom = capacity
        result.append(
            UsageNow(
                kind=kind,
                scope_model=scope_model,
                percent=float(row["percent"]),
                resets_at=_float_or_none(row["resets_at"]),
                sampled_at=sampled_at,
                stale_seconds=max(0.0, now - sampled_at),
                headroom_usd=headroom,
                burn_usd_per_hour=burn,
                projected_exhaustion=projected,
            )
        )
    return result


def window_pace(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
) -> list[WindowPace]:
    """Return gauge samples in the latest live window for each gauge bucket."""

    current_time = time.time() if now is None else float(now)
    kinds = {
        str(row[0])
        for row in conn.execute("SELECT DISTINCT kind FROM gauge_samples")
        if row[0]
    }
    latest: dict[tuple[str, str | None], _GaugeGroup] = {}
    for kind in kinds:
        for group in _gauge_groups(
            conn,
            kind,
            include_live=True,
            now=current_time,
        ):
            key = (group.kind, group.scope_model)
            previous = latest.get(key)
            if previous is None or (
                group.last_ts,
                group.start_ts,
                float(group.resets_at),
            ) > (
                previous.last_ts,
                previous.start_ts,
                float(previous.resets_at),
            ):
                latest[key] = group

    result: list[WindowPace] = []
    for group in latest.values():
        if group.resets_at is None or float(group.resets_at) <= current_time:
            continue
        resets_at = float(group.resets_at)
        start_ts = float(group.start_ts)
        length = _window_length_seconds(group.kind)
        points = [
            PacePoint(
                ts=sample.ts,
                percent=sample.percent,
                elapsed_pct=min(
                    100.0,
                    max(0.0, 100.0 * (sample.ts - start_ts) / length),
                ),
            )
            for sample in sorted(group.samples, key=lambda item: (item.ts, item.row_id))
        ]
        result.append(
            WindowPace(
                kind=group.kind,
                scope_model=group.scope_model,
                start_ts=start_ts,
                resets_at=resets_at,
                points=points,
            )
        )

    kind_order = {"five_hour": 0, "seven_day": 1, "weekly_scoped": 2}
    return sorted(
        result,
        key=lambda pace: (
            kind_order.get(pace.kind, 99),
            pace.kind,
            pace.scope_model or "",
        ),
    )


def _display_surface(surface: str) -> str:
    return {
        "claude_code": "Claude Code",
        "chat": "Chat",
        "cowork": "Cowork",
        "other": "Other",
    }.get(surface, surface.replace("_", " ").title())


def surface_shares(conn: sqlite3.Connection) -> list[SurfaceShare]:
    """Return the most recent stored seven-day surface attribution."""

    records = [
        record
        for record in _load_breakdown_records(conn)
        if record.kind in (None, "seven_day", "weekly_scoped")
    ]
    if not records:
        return []

    def marker(record: _BreakdownRecord) -> tuple[int, float]:
        if record.resets_at is not None:
            return (3, record.resets_at)
        if record.end_ts is not None:
            return (2, record.end_ts)
        if record.start_ts is not None:
            return (1, record.start_ts)
        return (0, record.ts if record.ts is not None else -math.inf)

    latest_marker = max(marker(record) for record in records)
    chosen = [record for record in records if marker(record) == latest_marker]
    totals: dict[str, float] = defaultdict(float)
    display_names: dict[str, str] = {}
    for record in chosen:
        totals[record.surface] += record.fraction
        if record.display_name:
            display_names.setdefault(record.surface, record.display_name)
    preferred_order = {"claude_code": 0, "chat": 1, "cowork": 2, "other": 3}
    return [
        SurfaceShare(
            surface_key=surface,
            display_name=display_names.get(surface, _display_surface(surface)),
            percent=float(percent * 100.0),
        )
        for surface, percent in sorted(
            totals.items(), key=lambda item: (preferred_order.get(item[0], 99), item[0])
        )
    ]


def sampler_health(
    conn: sqlite3.Connection,
    min_interval_seconds: float = _DEFAULT_INTERVAL_SECONDS,
) -> SamplerHealth:
    """Summarize sampler freshness and recoverable failures."""

    rows = conn.execute(
        """
        SELECT ts, ok, error_kind, detail
        FROM sampler_health
        ORDER BY ts, rowid
        """
    ).fetchall()
    if not rows:
        return SamplerHealth(
            last_success=None,
            last_error_kind=None,
            last_error_detail=None,
            consecutive_failures=0,
            total_samples=0,
            is_healthy=False,
        )

    successes = [row for row in rows if int(row["ok"]) == 1]
    last_success = float(successes[-1]["ts"]) if successes else None
    error_rows = [row for row in rows if row["error_kind"]]
    last_error = error_rows[-1] if error_rows else None
    consecutive = 0
    for row in reversed(rows):
        if int(row["ok"]) == 1:
            break
        consecutive += 1

    latest_ts = float(rows[-1]["ts"])
    age = max(0.0, time.time() - latest_ts)
    interval = max(1.0, float(min_interval_seconds))
    trailing_rows = rows[-consecutive:] if consecutive else []
    only_rate_limited = bool(trailing_rows) and all(
        str(row["error_kind"] or "").lower() == "usageratelimited".lower()
        for row in trailing_rows
    )
    stale = age > 2.0 * interval
    failures_malfunction = consecutive > 0 and not only_rate_limited
    unknown_keys: tuple[str, ...] = ()
    if last_error is not None:
        detail = str(last_error["detail"] or "")
        marker = "unknown_keys="
        if marker in detail:
            raw_keys = detail.split(marker, 1)[1].split(";", 1)[0]
            unknown_keys = tuple(
                sorted(key.strip() for key in raw_keys.split(",") if key.strip())
            )
    return SamplerHealth(
        last_success=last_success,
        last_error_kind=str(last_error["error_kind"]) if last_error else None,
        last_error_detail=str(last_error["detail"]) if last_error and last_error["detail"] else None,
        consecutive_failures=consecutive,
        total_samples=len(rows),
        is_healthy=not stale and not failures_malfunction,
        unknown_keys=unknown_keys,
    )


def _system_timezone() -> tzinfo:
    """Return the system zone with historical DST rules when available."""

    configured = os.environ.get("TZ", "").strip()
    if configured and not configured.startswith("/"):
        try:
            return ZoneInfo(configured.lstrip(":"))
        except Exception:
            pass
    try:
        localtime = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in localtime:
            return ZoneInfo(localtime.split(marker, 1)[1])
    except Exception:
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def _resolve_timezone(tz: tzinfo | None) -> tzinfo:
    return _system_timezone() if tz is None else tz


def _tz_name(tz: tzinfo) -> str:
    key = getattr(tz, "key", None)
    if key:
        return str(key)
    try:
        name = tz.tzname(datetime.now(tz))
    except Exception:
        name = None
    return str(name or tz)


def _local_datetime(timestamp: float, tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(tz)


def _midnight_timestamp(day: date, tz: tzinfo) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()


def _plan_series_fields(
    cfg: config.Config, tz: tzinfo
) -> tuple[float | None, float | None]:
    plan = getattr(cfg, "plan", None)
    amount_usd: float | None = None
    if plan is not None:
        try:
            amount_usd = _float_or_none(plan.amount_usd())
        except Exception:
            amount_usd = None
    plan_usd_per_day = (
        amount_usd * 12.0 / 365.25 if amount_usd is not None else None
    )

    effective_from = getattr(plan, "effective_from", None) if plan is not None else None
    if not effective_from:
        return plan_usd_per_day, None
    try:
        effective_date = date.fromisoformat(str(effective_from))
    except (TypeError, ValueError):
        return plan_usd_per_day, None
    return plan_usd_per_day, _midnight_timestamp(effective_date, tz)


def _value_series_impl(
    conn: sqlite3.Connection,
    cfg: config.Config,
    *,
    tz: tzinfo | None = None,
    ledger: _LedgerIndex | None = None,
) -> ValueSeries:
    viewer_tz = _resolve_timezone(tz)
    plan_usd_per_day, plan_effective_from = _plan_series_fields(cfg, viewer_tz)
    ledger = ledger or _LedgerIndex(conn)
    if not ledger.rows:
        return ValueSeries(
            days=[],
            plan_usd_per_day=plan_usd_per_day,
            plan_effective_from=plan_effective_from,
        )

    daily: dict[date, dict[str, Any]] = {}
    for row, cost in zip(ledger.rows, ledger.costs, strict=False):
        local_day = _local_datetime(float(row["ts"]), viewer_tz).date()
        bucket = daily.setdefault(
            local_day,
            {"delivered_usd": 0.0, "n_requests": 0, "by_model": defaultdict(float)},
        )
        bucket["delivered_usd"] += float(cost)
        bucket["n_requests"] += 1
        bucket["by_model"][str(row["model"])] += float(cost)

    first_day = min(daily)
    last_day = max(daily)
    days: list[DailyValue] = []
    current_day = first_day
    while current_day <= last_day:
        bucket = daily.get(current_day)
        if bucket is None:
            delivered_usd = 0.0
            n_requests = 0
            by_model: dict[str, float] = {}
        else:
            delivered_usd = float(bucket["delivered_usd"])
            n_requests = int(bucket["n_requests"])
            by_model = dict(sorted(bucket["by_model"].items()))
        days.append(
            DailyValue(
                day=current_day.isoformat(),
                start_ts=_midnight_timestamp(current_day, viewer_tz),
                delivered_usd=delivered_usd,
                n_requests=n_requests,
                by_model=by_model,
            )
        )
        current_day += timedelta(days=1)
    return ValueSeries(
        days=days,
        plan_usd_per_day=plan_usd_per_day,
        plan_effective_from=plan_effective_from,
    )


def value_series(
    conn: sqlite3.Connection,
    cfg: config.Config,
    *,
    tz: tzinfo | None = None,
) -> ValueSeries:
    """Return contiguous local-calendar-day delivered-value buckets."""

    return _value_series_impl(conn, cfg, tz=tz)


def _bootstrap_ratio_ci(
    dollars: Sequence[float], points: Sequence[float]
) -> tuple[float | None, float | None]:
    usd = np.asarray(dollars, dtype=float)
    dp = np.asarray(points, dtype=float)
    if not len(usd):
        return None, None
    rng = np.random.default_rng(_BOOTSTRAP_SEED)
    sample_indices = rng.integers(
        0, len(usd), size=(_BOOTSTRAP_RESAMPLES, len(usd))
    )
    denominators = np.sum(dp[sample_indices], axis=1)
    valid = denominators > 0
    if not np.any(valid):
        return None, None
    estimates = np.sum(usd[sample_indices], axis=1)[valid] / denominators[valid]
    return (
        float(np.quantile(estimates, 0.05)),
        float(np.quantile(estimates, 0.95)),
    )


def _drain_bucket(
    label: str,
    hour: int | None,
    increments: Sequence[tuple[float, float, float]],
) -> DrainBucket:
    n_increments = len(increments)
    percent_points = float(sum(item[2] for item in increments))
    if n_increments < _MIN_DRAIN_INCREMENTS:
        estimate: Estimate | Insufficient = Insufficient(
            have=n_increments,
            need=_MIN_DRAIN_INCREMENTS,
            reason="drain estimate needs at least 6 increments",
        )
    elif percent_points < _MIN_DRAIN_POINTS:
        estimate = Insufficient(
            have=int(percent_points),
            need=_MIN_DRAIN_POINTS,
            reason="drain estimate needs at least 10 percentage points",
        )
    else:
        dollars = [item[1] for item in increments]
        points = [item[2] for item in increments]
        total_dollars = float(sum(dollars))
        ratio = total_dollars / percent_points
        ci_lo, ci_hi = _bootstrap_ratio_ci(dollars, points)
        estimate = Estimate(
            value=ratio,
            ci_lo=ci_lo,
            ci_hi=ci_hi,
            n=n_increments,
            method="pooled-ratio",
        )
    return DrainBucket(
        label=label,
        hour=hour,
        usd_per_percent=estimate,
        n_increments=n_increments,
        percent_points=percent_points,
    )


def _drain_profile_impl(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo | None = None,
    kind: str = "five_hour",
    ledger: _LedgerIndex | None = None,
) -> DrainProfile:
    viewer_tz = _resolve_timezone(tz)
    ledger = ledger or _LedgerIndex(conn)
    by_hour: list[list[tuple[float, float, float]]] = [[] for _ in range(24)]
    peak_increments: list[tuple[float, float, float]] = []
    off_peak_increments: list[tuple[float, float, float]] = []
    pacific = ZoneInfo("America/Los_Angeles")

    for group in _gauge_groups(conn, kind):
        if group.scope_model is not None:
            continue
        previous_ts = group.start_ts
        previous_percent = 0.0
        for sample in group.samples:
            current_ts = sample.ts
            current_percent = sample.percent
            gap = current_ts - previous_ts
            delta_percent = current_percent - previous_percent
            if (
                current_ts > previous_ts
                and gap <= _MAX_DRAIN_GAP_SECONDS
                and delta_percent >= 0
            ):
                dollars, _ = ledger.dollars_and_count(
                    previous_ts,
                    current_ts,
                    start_inclusive=False,
                    end_inclusive=True,
                )
                midpoint = (previous_ts + current_ts) / 2.0
                increment = (midpoint, dollars, delta_percent)
                hour = _local_datetime(midpoint, viewer_tz).hour
                by_hour[hour].append(increment)
                pacific_time = _local_datetime(midpoint, pacific)
                if pacific_time.weekday() < 5 and 5 <= pacific_time.hour < 11:
                    peak_increments.append(increment)
                else:
                    off_peak_increments.append(increment)
            previous_ts = current_ts
            previous_percent = current_percent

    buckets = [
        _drain_bucket(f"{hour:02d}:00", hour, increments)
        for hour, increments in enumerate(by_hour)
    ]
    return DrainProfile(
        kind=kind,
        by_hour=buckets,
        peak=_drain_bucket("peak", None, peak_increments),
        off_peak=_drain_bucket("off_peak", None, off_peak_increments),
        peak_definition="weekdays 05:00-11:00 America/Los_Angeles",
        tz_name=_tz_name(viewer_tz),
    )


def drain_profile(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo | None = None,
    kind: str = "five_hour",
) -> DrainProfile:
    """Measure dollars per gauge point by hour and peak status.

    Known bias: usage on other surfaces (chat, Cowork) raises the gauge without
    ledger dollars, biasing $/% low; surface shares are reported separately.
    """

    return _drain_profile_impl(conn, tz=tz, kind=kind)


def _spend_grid_impl(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo | None = None,
    ledger: _LedgerIndex | None = None,
) -> SpendGrid:
    viewer_tz = _resolve_timezone(tz)
    ledger = ledger or _LedgerIndex(conn)
    usd = [[0.0 for _ in range(24)] for _ in range(7)]
    n_requests = [[0 for _ in range(24)] for _ in range(7)]
    for row, cost in zip(ledger.rows, ledger.costs, strict=False):
        local = _local_datetime(float(row["ts"]), viewer_tz)
        usd[local.weekday()][local.hour] += float(cost)
        n_requests[local.weekday()][local.hour] += 1
    if ledger.rows:
        start_ts = float(ledger.timestamps[0])
        end_ts = float(ledger.timestamps[-1])
    else:
        start_ts = end_ts = None
    return SpendGrid(
        usd=usd,
        n_requests=n_requests,
        start_ts=start_ts,
        end_ts=end_ts,
        tz_name=_tz_name(viewer_tz),
    )


def spend_grid(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo | None = None,
) -> SpendGrid:
    """Return whole-ledger list-price spend by local weekday and hour."""

    return _spend_grid_impl(conn, tz=tz)


def _empty_value_report(start_ts: float, end_ts: float, cfg: config.Config) -> ValueReport:
    plan = getattr(cfg, "plan", None)
    plan_cost_usd = plan.amount_usd() if plan is not None else None
    return ValueReport(
        period_start=start_ts,
        period_end=end_ts,
        delivered_usd=0.0,
        n_requests=0,
        plan_cost=getattr(plan, "amount", None),
        plan_currency=getattr(plan, "currency", None),
        plan_cost_usd=plan_cost_usd,
        pricing_caveat=not pricing.LONG_CONTEXT_PREMIUM_CONFIRMED,
    )


def _empty_capacity() -> Insufficient:
    return Insufficient(have=0, need=_MIN_WINDOWS, reason="no completed gauge windows")


def build_dashboard(conn: sqlite3.Connection, cfg: config.Config) -> Dashboard:
    """Assemble the renderer payload, degrading each section independently."""

    generated_at = time.time()
    try:
        ledger: _LedgerIndex | None = _LedgerIndex(conn)
    except Exception:
        ledger = None
    try:
        ledger_bounds = conn.execute(
            "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM requests"
        ).fetchone()
        ledger_start = _float_or_none(ledger_bounds["first_ts"])
        ledger_end = _float_or_none(ledger_bounds["last_ts"])
    except Exception:
        ledger_start = ledger_end = None

    try:
        now = usage_now(conn, _ledger=ledger)
    except Exception:
        now = []
    try:
        pace = window_pace(conn)
    except Exception:
        pace = []
    try:
        surfaces = surface_shares(conn)
    except Exception:
        surfaces = []

    kinds = {"five_hour", "seven_day"}
    try:
        kinds.update(
            str(row[0])
            for row in conn.execute("SELECT DISTINCT kind FROM gauge_samples")
            if row[0]
        )
    except Exception:
        pass
    capacities: dict[str, Estimate | Insufficient] = {}
    for kind in sorted(kinds):
        try:
            capacities[kind] = estimate_capacity(conn, kind, _ledger=ledger)
        except Exception:
            capacities[kind] = _empty_capacity()

    windows: dict[str, list[WindowStat]] = {}
    for kind in sorted(kinds):
        try:
            windows[kind] = _build_windows(conn, kind, ledger=ledger)
        except Exception:
            pass

    fit: WeightFit | None
    try:
        fit_kind = "five_hour" if "five_hour" in kinds else "seven_day"
        fit = fit_weights(conn, fit_kind, _ledger=ledger)
    except Exception:
        fit = WeightFit()

    requested_period = os.environ.get("CLTRACK_PERIOD")
    if requested_period == "7d":
        period_start = generated_at - 7 * 86_400.0
        period_end = generated_at
    elif requested_period == "30d":
        period_start = generated_at - 30 * 86_400.0
        period_end = generated_at
    elif ledger_start is None:
        period_start = 0.0
        period_end = generated_at
    else:
        period_start = ledger_start
        period_end = ledger_end if ledger_end is not None else generated_at
    try:
        value = value_report(
            conn, period_start, period_end, cfg, _ledger=ledger
        )
    except Exception:
        value = _empty_value_report(period_start, period_end, cfg)

    try:
        series = _value_series_impl(conn, cfg, ledger=ledger)
    except Exception:
        series = None
    try:
        drain = _drain_profile_impl(conn, ledger=ledger)
    except Exception:
        drain = None
    try:
        grid = _spend_grid_impl(conn, ledger=ledger)
    except Exception:
        grid = None

    drift: list[DriftPoint] = []
    drift_status: Insufficient | None = None
    drift_kinds = sorted(kinds)
    for kind in drift_kinds:
        try:
            points, status = detect_drift(conn, kind, _ledger=ledger)
        except Exception:
            points, status = [], Insufficient(
                have=0,
                need=2 * _MIN_DRIFT_SIDE,
                reason="drift section unavailable",
            )
        drift.extend(points)
        if status is not None and drift_status is None:
            drift_status = status
    try:
        health = sampler_health(conn, cfg.min_interval_seconds)
    except Exception:
        health = SamplerHealth(
            last_success=None,
            last_error_kind=None,
            last_error_detail=None,
            consecutive_failures=0,
            total_samples=0,
            is_healthy=False,
        )

    return Dashboard(
        generated_at=generated_at,
        now=now,
        surfaces=surfaces,
        capacity=capacities,
        weight_fit=fit,
        value=value,
        drift=sorted(drift, key=lambda point: (point.at_ts, point.kind)),
        drift_status=drift_status,
        health=health,
        ledger_start=ledger_start,
        ledger_end=ledger_end,
        value_series=series,
        windows=windows,
        drain=drain,
        spend_grid=grid,
        pace=pace,
    )
