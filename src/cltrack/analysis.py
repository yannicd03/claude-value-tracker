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
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np

from . import config, pricing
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


@dataclass
class _GaugeGroup:
    """A run of gauge samples sharing one reset timestamp."""

    kind: str
    scope_model: str | None
    resets_at: float | None
    first_ts: float
    last_ts: float
    p_end: float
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


def _gauge_groups(conn: sqlite3.Connection, kind: str) -> list[_GaugeGroup]:
    rows = conn.execute(
        """
        SELECT ts, kind, scope_model, percent, resets_at
        FROM gauge_samples
        WHERE kind = ?
        ORDER BY scope_model, ts, id
        """,
        (kind,),
    ).fetchall()
    by_scope: dict[str | None, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_scope[row["scope_model"]].append(row)

    groups: list[_GaugeGroup] = []
    for scope_model, scoped_rows in by_scope.items():
        current: _GaugeGroup | None = None
        scoped_groups: list[_GaugeGroup] = []
        for row in scoped_rows:
            ts = float(row["ts"])
            percent = float(row["percent"])
            resets_at = _float_or_none(row["resets_at"])
            if current is None or not _same_number(current.resets_at, resets_at):
                if current is not None:
                    scoped_groups.append(current)
                current = _GaugeGroup(
                    kind=kind,
                    scope_model=scope_model,
                    resets_at=resets_at,
                    first_ts=ts,
                    last_ts=ts,
                    p_end=percent,
                    start_ts=ts,
                )
            else:
                current.last_ts = ts
                current.p_end = max(current.p_end, percent)
        if current is not None:
            scoped_groups.append(current)

        # The last run is the live window.  It is intentionally excluded even
        # when its reset timestamp is in the past: without a later observation
        # we cannot prove that the ledger/gauge pairing is complete.
        for index, group in enumerate(scoped_groups[:-1]):
            if group.resets_at is None:
                continue
            if index:
                previous_reset = scoped_groups[index - 1].resets_at
            else:
                previous_reset = None
            start_ts = previous_reset if previous_reset is not None else group.first_ts
            end_ts = group.resets_at
            if end_ts <= start_ts:
                start_ts = group.first_ts
            group.start_ts = start_ts
            groups.append(group)
    groups.sort(key=lambda item: (item.start_ts, item.scope_model or ""))
    return groups


def _request_rows_for_window(
    conn: sqlite3.Connection, window: WindowStat
) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT ts, model, project, cc_version,
               input, cache_write_5m, cache_write_1h, cache_read, output
        FROM requests
        WHERE ts >= ? AND ts < ?
        ORDER BY ts, request_id, message_id
        """,
        (window.start_ts, window.end_ts),
    ).fetchall()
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
    conn: sqlite3.Connection, kind: str
) -> list[WindowStat]:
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
        request_rows = _request_rows_for_window(conn, window)
        cost = sum(_request_cost(row) for row in request_rows)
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
                n_requests=len(request_rows),
            )
        )
    return result


def build_windows(conn: sqlite3.Connection, kind: str) -> list[WindowStat]:
    """Return completed gauge-defined windows for ``kind``.

    The live tail is omitted.  This matters more than it looks: including a
    partially observed window would systematically make the capacity estimate
    too small.
    """

    return _windows_with_breakdowns(conn, kind)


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
    conn: sqlite3.Connection, kind: str, scope_model: str | None = None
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
        for window in build_windows(conn, kind)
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
    conn: sqlite3.Connection, window: WindowStat
) -> tuple[np.ndarray, list[str]]:
    totals = np.zeros(len(pricing.TOKEN_CLASSES), dtype=float)
    models: list[str] = []
    for row in _request_rows_for_window(conn, window):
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


def fit_weights(conn: sqlite3.Connection, kind: str) -> WeightFit:
    """Fit the five token-class weights against completed windows."""

    windows = build_windows(conn, kind)
    rows: list[tuple[np.ndarray, float]] = []
    models_by_window: list[list[str]] = []
    for window in windows:
        tokens, models = _window_tokens(conn, window)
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
    conn: sqlite3.Connection, kind: str
) -> tuple[list[DriftPoint], Insufficient | None]:
    """Detect stable level changes in the per-window capacity series."""

    windows = build_windows(conn, kind)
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
    conn: sqlite3.Connection, start_ts: float, end_ts: float
) -> tuple[str, list[WindowStat]]:
    weekly = [
        window
        for window in build_windows(conn, "seven_day")
        if window.end_ts > start_ts and window.end_ts <= end_ts
    ]
    if weekly:
        return "seven_day", weekly
    short = [
        window
        for window in build_windows(conn, "five_hour")
        if window.end_ts > start_ts and window.end_ts <= end_ts
    ]
    return "five_hour", short


def _ceiling_for_period(
    conn: sqlite3.Connection, start_ts: float, end_ts: float
) -> Estimate | Insufficient:
    kind, period_windows = _period_windows(conn, start_ts, end_ts)
    capacity = estimate_capacity(conn, kind)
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
) -> ValueReport:
    """Calculate list-price value for the deduplicated request ledger."""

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
    by_model: dict[str, float] = defaultdict(float)
    by_project: dict[str, float] = defaultdict(float)
    delivered = 0.0
    for row in rows:
        cost = _request_cost(row)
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
    ceiling = _ceiling_for_period(conn, start_ts, end_ts)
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
        SELECT ts, kind, scope_model, percent, resets_at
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
    rows = conn.execute(
        """
        SELECT ts, resets_at
        FROM gauge_samples
        WHERE kind = ? AND scope_model IS ?
        ORDER BY ts, id
        """,
        (kind, scope_model),
    ).fetchall()
    current_reset = _float_or_none(latest["resets_at"])
    first_ts = float(latest["ts"])
    previous_reset: float | None = None
    for row in rows:
        row_reset = _float_or_none(row["resets_at"])
        if _same_number(row_reset, current_reset):
            if previous_reset is not None:
                return previous_reset
            return first_ts
        previous_reset = row_reset
        first_ts = float(row["ts"])
    return first_ts


def _burn_rate(
    conn: sqlite3.Connection, kind: str, scope_model: str | None, latest: sqlite3.Row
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
    cost = sum(_request_cost(row) for row in _request_rows_for_window(conn, window))
    return cost / elapsed_hours


def usage_now(conn: sqlite3.Connection) -> list[UsageNow]:
    """Return the newest sample for each gauge bucket."""

    now = time.time()
    result: list[UsageNow] = []
    for row in _latest_gauge_rows(conn):
        kind = str(row["kind"])
        scope_model = row["scope_model"]
        sampled_at = float(row["ts"])
        capacity = estimate_capacity(conn, kind, scope_model)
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
            burn = _burn_rate(conn, kind, scope_model, row)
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
        ledger_bounds = conn.execute(
            "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM requests"
        ).fetchone()
        ledger_start = _float_or_none(ledger_bounds["first_ts"])
        ledger_end = _float_or_none(ledger_bounds["last_ts"])
    except Exception:
        ledger_start = ledger_end = None

    try:
        now = usage_now(conn)
    except Exception:
        now = []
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
            capacities[kind] = estimate_capacity(conn, kind)
        except Exception:
            capacities[kind] = _empty_capacity()

    fit: WeightFit | None
    try:
        fit_kind = "five_hour" if "five_hour" in kinds else "seven_day"
        fit = fit_weights(conn, fit_kind)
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
        value = value_report(conn, period_start, period_end, cfg)
    except Exception:
        value = _empty_value_report(period_start, period_end, cfg)

    drift: list[DriftPoint] = []
    drift_status: Insufficient | None = None
    drift_kinds = sorted(kinds)
    for kind in drift_kinds:
        try:
            points, status = detect_drift(conn, kind)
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
    )
