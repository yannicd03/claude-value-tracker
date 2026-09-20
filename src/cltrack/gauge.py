"""Claude Code utilization sampling.

The OAuth usage endpoint is undocumented and has changed shape in production.
This module keeps the network-facing code small, parses both observed shapes,
and archives the raw response through :func:`record` so a future parser can
revisit old samples.
"""

from __future__ import annotations

import json
import math
import os
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from . import store


USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
OAUTH_BETA = "oauth-2025-04-20"
DEFAULT_MIN_INTERVAL = 300.0

_BACKOFF_BASE_SECONDS = 5 * 60.0
_BACKOFF_MAX_SECONDS = 60 * 60.0
_BACKOFF_DEADLINE_KEY = "oauth_usage_backoff_deadline"
_BACKOFF_COUNT_KEY = "oauth_usage_backoff_count"
_DETAIL_LIMIT = 500


class GaugeError(Exception):
    """Base class for sampler errors."""


class CredentialsUnavailable(GaugeError):
    """No usable Claude OAuth credential could be found."""


class CredentialsExpired(GaugeError):
    """The Claude OAuth credential was rejected as expired or unauthorized."""


class UsageError(GaugeError):
    """Base class for errors talking to or decoding the usage endpoint."""


class UsageFetchError(UsageError):
    """The usage endpoint could not be reached or returned an HTTP error."""


class UsageRateLimited(UsageError):
    """The usage endpoint rejected the request with HTTP 429."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class UsagePayloadError(UsageError):
    """The usage endpoint returned a non-JSON or non-object payload."""


# More descriptive aliases make the distinction easy for callers to express
# without changing the two concrete exception classes used above.
UsageEndpointError = UsageFetchError
BadUsagePayload = UsagePayloadError


@dataclass(frozen=True)
class Credentials:
    """An OAuth access token and the optional plan name beside it."""

    access_token: str
    plan: str | None = None

    @property
    def token(self) -> str:
        """Compatibility alias for callers that call it simply a token."""

        return self.access_token


@dataclass(frozen=True)
class GaugeReading:
    """One utilization observation ready for ``gauge_samples``."""

    kind: str
    scope_model: str | None
    percent: float
    resets_at: float | None

    @property
    def utilization(self) -> float:
        """The endpoint's name for ``percent``."""

        return self.percent


# Short alias for code that prefers the generic name.
Reading = GaugeReading


@dataclass(frozen=True)
class BreakdownReading:
    """One per-surface attribution for a seven-day usage window."""

    surface_key: str
    display_name: str
    percent: float
    as_of: float | None
    window_started_at: float | None


UsageBreakdown = BreakdownReading


@dataclass
class ParseResult:
    """Readings parsed from one payload plus schema-drift warnings."""

    readings: list[GaugeReading]
    unknown_keys: list[str]
    health_details: list[str] = field(default_factory=list)
    breakdown: list[BreakdownReading] = field(default_factory=list)

    @property
    def details(self) -> list[str]:
        """Compatibility alias for callers that use a shorter name."""

        return self.health_details


@dataclass
class SampleResult:
    """The payload and readings written by one OAuth sample."""

    ts: float
    raw_payload: Mapping[str, Any]
    parse_result: ParseResult

    @property
    def payload(self) -> Mapping[str, Any]:
        return self.raw_payload

    @property
    def readings(self) -> list[GaugeReading]:
        return self.parse_result.readings

    @property
    def unknown_keys(self) -> list[str]:
        return self.parse_result.unknown_keys

    @property
    def health_details(self) -> list[str]:
        return self.parse_result.health_details

    @property
    def breakdown(self) -> list[BreakdownReading]:
        return self.parse_result.breakdown

    @property
    def parse(self) -> ParseResult:
        return self.parse_result


def _render_plan(value: Any) -> str | None:
    """Render the credential store's plan identifiers for human display."""

    if not isinstance(value, str):
        return None
    text = " ".join(value.strip().split())
    if not text:
        return None

    lowered = text.lower()
    for prefix in ("default_claude_", "default_claude ", "claude_", "claude "):
        if lowered.startswith(prefix):
            text = text[len(prefix) :]
            break
    words = [word for word in text.replace("_", " ").split() if word]
    if not words:
        return None
    return " ".join(word[:1].upper() + word[1:].lower() for word in words)


def _plan_from_mapping(value: Mapping[str, Any]) -> str | None:
    for key in ("rateLimitTier", "subscriptionType", "plan", "tier"):
        plan = _render_plan(value.get(key))
        if plan is not None:
            return plan
    return None


def _canonical_credentials(value: Any) -> Credentials | None:
    """Read the current Claude Code credential shape before any fallback."""

    if not isinstance(value, Mapping):
        return None
    oauth = value.get("claudeAiOauth")
    if not isinstance(oauth, Mapping):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return None
    return Credentials(access_token=token, plan=_plan_from_mapping(oauth))


def _credential_from_tree(value: Any, *, under_oauth: bool = False) -> Credentials | None:
    """Find a legacy token only below a mapping whose key mentions OAuth."""

    if isinstance(value, Mapping):
        if under_oauth:
            for key in ("accessToken", "access_token"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate:
                    return Credentials(
                        access_token=candidate,
                        plan=_plan_from_mapping(value),
                    )

        for key, child in value.items():
            child_under_oauth = under_oauth or (
                isinstance(key, str) and "oauth" in key.lower()
            )
            result = _credential_from_tree(child, under_oauth=child_under_oauth)
            if result is not None:
                return result
        return None

    if isinstance(value, list):
        for child in value:
            result = _credential_from_tree(child, under_oauth=under_oauth)
            if result is not None:
                return result
    return None


def resolve_credentials() -> Credentials:
    """Resolve the OAuth token without exposing it in errors or persistence."""

    env_token = os.environ.get("CLTRACK_OAUTH_TOKEN")
    if env_token:
        return Credentials(access_token=env_token)

    credentials_path = Path.home() / ".claude" / ".credentials.json"
    try:
        with credentials_path.open("r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        raise CredentialsUnavailable("Claude OAuth credentials are unavailable") from exc

    credentials = _canonical_credentials(document)
    if credentials is None:
        credentials = _credential_from_tree(document)
    if credentials is None:
        raise CredentialsUnavailable("Claude OAuth credentials are unavailable")
    return credentials


def _status_code(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _response_status(response: Any) -> int | None:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        status = getcode() if callable(getcode) else None
    return _status_code(status)


def _header_value(headers: Any, name: str) -> Any:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        for candidate in (name, name.lower(), name.upper()):
            value = getter(candidate)
            if value is not None:
                return value
    getheader = getattr(headers, "getheader", None)
    if callable(getheader):
        value = getheader(name)
        if value is not None:
            return value
    if isinstance(headers, Mapping):
        lowered_name = name.lower()
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == lowered_name:
                return value
    return None


def _retry_after_seconds(value: Any, *, now: float | None = None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="replace")
    text = str(value).strip()
    if not text:
        return None

    try:
        seconds = float(text)
    except (TypeError, ValueError):
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds

    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    delay = retry_at.timestamp() - (time.time() if now is None else now)
    return max(0.0, delay) if math.isfinite(delay) else None


def _short_text(value: Any, *, token: str | None = None) -> str:
    if value is None:
        text = ""
    elif isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    if token:
        text = text.replace(token, "[REDACTED]")
    text = " ".join(text.split())
    if len(text) > _DETAIL_LIMIT:
        text = text[: _DETAIL_LIMIT - 3] + "..."
    return text or "<empty>"


def _body_snippet(body: Any, *, token: str | None = None) -> str:
    return repr(_short_text(body, token=token))


def _safe_exception_detail(exc: BaseException, *, token: str | None = None) -> str:
    return _short_text(f"{type(exc).__name__}: {exc}", token=token)


def _response_error_message(
    prefix: str,
    *,
    status: int | None,
    body: Any,
    token: str,
    cause: BaseException | None = None,
) -> str:
    status_text = status if status is not None else "unknown"
    message = f"{prefix} (status={status_text}); body={_body_snippet(body, token=token)}"
    if cause is not None:
        message += f"; cause={_safe_exception_detail(cause, token=token)}"
    return message


def fetch_usage(token: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Fetch and decode the OAuth utilization response.

    ``UsageRateLimited`` distinguishes HTTP 429 from other transport and HTTP
    failures.  A successful response that is not a JSON object raises
    ``UsagePayloadError`` instead.  Neither error includes the bearer token.
    """

    status: int | None = None
    body: bytes | str | None = None
    headers: Any = None
    try:
        request = urllib.request.Request(
            USAGE_URL,
            method="GET",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": OAUTH_BETA,
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = _response_status(response)
            headers = getattr(response, "headers", None)
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = _status_code(exc.code)
        headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
        try:
            body = exc.read()
        except Exception:
            body = None
        message = _response_error_message(
            "Claude usage endpoint returned an HTTP error",
            status=status,
            body=body,
            token=token,
        )
        if status == 429:
            raise UsageRateLimited(
                message,
                retry_after=_retry_after_seconds(
                    _header_value(headers, "Retry-After")
                ),
            ) from exc
        error_type = CredentialsExpired if status in (401, 403) else UsageFetchError
        raise error_type(message) from exc
    except Exception as exc:
        message = _response_error_message(
            "Claude usage endpoint is unreachable",
            status=status,
            body=body,
            token=token,
            cause=exc,
        )
        raise UsageFetchError(message) from exc

    if status is not None and not 200 <= status < 300:
        message = _response_error_message(
            "Claude usage endpoint returned an HTTP error",
            status=status,
            body=body,
            token=token,
        )
        if status == 429:
            raise UsageRateLimited(
                message,
                retry_after=_retry_after_seconds(
                    _header_value(headers, "Retry-After")
                ),
            )
        error_type = CredentialsExpired if status in (401, 403) else UsageFetchError
        raise error_type(message)

    try:
        payload = json.loads(body)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise UsagePayloadError(
            _response_error_message(
                "Claude usage endpoint returned invalid JSON",
                status=status,
                body=body,
                token=token,
            )
        ) from exc
    if not isinstance(payload, dict):
        raise UsagePayloadError(
            _response_error_message(
                "Claude usage endpoint returned an invalid payload",
                status=status,
                body=body,
                token=token,
            )
        )
    return payload


def _add_unknown(unknown_keys: list[str], seen: set[str], value: Any) -> None:
    key = str(value)
    if key not in seen:
        seen.add(key)
        unknown_keys.append(key)


def _safe_parse_ts(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return store.parse_ts(value)
    except Exception:
        # A malformed reset timestamp should not take down a hook.  The store
        # explicitly permits NULL for this column, so retain the percentage.
        return None


def _numeric_percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _bucket_reading(
    value: Any,
    *,
    kind: str,
    scope_model: str | None,
    percent_key: str,
) -> GaugeReading | None:
    if not isinstance(value, Mapping):
        return None
    percent = _numeric_percent(value.get(percent_key))
    if percent is None:
        return None
    return GaugeReading(
        kind=kind,
        scope_model=scope_model,
        percent=percent,
        resets_at=_safe_parse_ts(value.get("resets_at")),
    )


def _shape_a_bucket(key: Any) -> tuple[str, str | None] | None:
    if key == "five_hour":
        return "five_hour", None
    if key == "seven_day":
        return "seven_day", None
    if isinstance(key, str) and key.startswith("seven_day_"):
        model = key[len("seven_day_") :]
        if model:
            return "seven_day", model.lower()
    return None


def _parse_limits(
    limits: Any,
    unknown_keys: list[str],
    seen_unknown: set[str],
) -> list[GaugeReading]:
    readings: list[GaugeReading] = []
    if not isinstance(limits, list):
        return readings
    for item in limits:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("kind")
        if kind == "session":
            mapped_kind, scope_model = "five_hour", None
        elif kind == "weekly_all":
            mapped_kind, scope_model = "seven_day", None
        elif kind == "weekly_scoped":
            scope = item.get("scope")
            model = scope.get("model") if isinstance(scope, Mapping) else None
            display_name = model.get("display_name") if isinstance(model, Mapping) else None
            if not isinstance(display_name, str) or not display_name:
                continue
            mapped_kind, scope_model = "seven_day", display_name.lower()
        else:
            if kind is not None:
                _add_unknown(unknown_keys, seen_unknown, kind)
            continue

        reading = _bucket_reading(
            item,
            kind=mapped_kind,
            scope_model=scope_model,
            percent_key="percent",
        )
        if reading is not None:
            readings.append(reading)
    return readings


def _parse_breakdown(value: Any) -> list[BreakdownReading]:
    if not isinstance(value, Mapping):
        return []

    rows = value.get("rows")
    if not isinstance(rows, list):
        return []

    as_of = _safe_parse_ts(value.get("as_of"))
    window_started_at = _safe_parse_ts(value.get("window_started_at"))
    breakdown: list[BreakdownReading] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        surface_key = row.get("key")
        display_name = row.get("display_name")
        percent = _numeric_percent(row.get("percent"))
        if (
            not isinstance(surface_key, str)
            or not surface_key
            or not isinstance(display_name, str)
            or not display_name
            or percent is None
        ):
            continue
        breakdown.append(
            BreakdownReading(
                surface_key=surface_key,
                display_name=display_name,
                percent=percent,
                as_of=as_of,
                window_started_at=window_started_at,
            )
        )
    return breakdown


def _reading_key(reading: GaugeReading) -> tuple[str, str | None]:
    return reading.kind, reading.scope_model


def _bucket_label(key: tuple[str, str | None]) -> str:
    kind, scope_model = key
    return f"{kind}/{scope_model or '*'}"


def _reconcile_readings(
    shape_a: list[GaugeReading],
    shape_b: list[GaugeReading],
) -> tuple[list[GaugeReading], list[str]]:
    """Choose one canonical reading per bucket, preferring the limits shape."""

    a_by_key: dict[tuple[str, str | None], GaugeReading] = {}
    for reading in shape_a:
        a_by_key.setdefault(_reading_key(reading), reading)

    b_by_key: dict[tuple[str, str | None], GaugeReading] = {}
    for reading in shape_b:
        b_by_key.setdefault(_reading_key(reading), reading)

    readings: list[GaugeReading] = []
    health_details: list[str] = []
    seen: set[tuple[str, str | None]] = set()

    for reading_a in shape_a:
        key = _reading_key(reading_a)
        if key in seen:
            continue
        reading_b = b_by_key.get(key)
        if reading_b is None:
            readings.append(reading_a)
        else:
            differences: list[str] = []
            if reading_a.percent != reading_b.percent:
                differences.append(
                    f"percent shape_a={reading_a.percent!r}"
                    f" shape_b={reading_b.percent!r}"
                )
            if reading_a.resets_at != reading_b.resets_at:
                differences.append(
                    f"resets_at shape_a={reading_a.resets_at!r}"
                    f" shape_b={reading_b.resets_at!r}"
                )
            if differences:
                health_details.append(
                    f"schema_drift {_bucket_label(key)}: "
                    + ", ".join(differences)
                )
            readings.append(reading_b)
        seen.add(key)

    # Preserve Shape B-only buckets, including weekly_scoped buckets that do
    # not have a flat counterpart.
    for reading_b in shape_b:
        key = _reading_key(reading_b)
        if key not in seen:
            readings.append(reading_b)
            seen.add(key)

    return readings, health_details


def parse_usage(payload: Any) -> ParseResult:
    """Parse either observed OAuth response shape without raising on drift."""

    if not isinstance(payload, Mapping):
        return ParseResult(readings=[], unknown_keys=[])

    shape_a: list[GaugeReading] = []
    unknown_keys: list[str] = []
    seen_unknown: set[str] = set()
    shape_b: list[GaugeReading] = []
    breakdown: list[BreakdownReading] = []

    for key, value in payload.items():
        if key == "limits":
            shape_b = _parse_limits(value, unknown_keys, seen_unknown)
            continue
        if key == "seven_day_breakdown":
            breakdown = _parse_breakdown(value)
            continue
        if key in {
            "extra_usage",
            "spend",
            "member_dashboard_available",
        }:
            # Known metadata; it intentionally produces no gauge rows.
            continue

        bucket = _shape_a_bucket(key)
        if bucket is None:
            # Null codename buckets are unreleased feature flags, not schema
            # drift.  A mapping with utilization=0.0 remains a real signal.
            if value is not None:
                _add_unknown(unknown_keys, seen_unknown, key)
            continue
        kind, scope_model = bucket
        reading = _bucket_reading(
            value,
            kind=kind,
            scope_model=scope_model,
            percent_key="utilization",
        )
        if reading is not None:
            shape_a.append(reading)

    readings, health_details = _reconcile_readings(shape_a, shape_b)
    return ParseResult(
        readings=readings,
        unknown_keys=unknown_keys,
        health_details=health_details,
        breakdown=breakdown,
    )


def parse_statusline_stdin(payload: Any) -> ParseResult:
    """Parse a status-line payload or its contained ``rate_limits`` block."""

    if isinstance(payload, Mapping) and "rate_limits" in payload:
        return parse_usage(payload.get("rate_limits"))
    return parse_usage(payload)


def _reading_value(reading: Any, name: str) -> Any:
    if isinstance(reading, Mapping):
        return reading.get(name)
    return getattr(reading, name)


def record(
    conn: Any,
    readings: Iterable[GaugeReading],
    *,
    raw_payload: Any,
    ts: float,
    source: str,
) -> None:
    """Persist one archived row for each parsed reading."""

    raw_json = json.dumps(raw_payload)
    rows = [
        (
            float(ts),
            _reading_value(reading, "kind"),
            _reading_value(reading, "scope_model"),
            float(_reading_value(reading, "percent")),
            _reading_value(reading, "resets_at"),
            source,
            raw_json,
        )
        for reading in readings
    ]
    if rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO gauge_samples
                (ts, kind, scope_model, percent, resets_at, source, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    conn.commit()


def _breakdown_value(breakdown: Any, name: str) -> Any:
    if isinstance(breakdown, Mapping):
        return breakdown.get(name)
    return getattr(breakdown, name)


def record_breakdown(
    conn: Any,
    breakdown: Iterable[BreakdownReading],
    *,
    sample_ts: float,
) -> None:
    """Persist per-surface seven-day attribution for one sample."""

    rows = [
        (
            float(sample_ts),
            _breakdown_value(item, "surface_key"),
            _breakdown_value(item, "display_name"),
            float(_breakdown_value(item, "percent")),
            _breakdown_value(item, "as_of"),
            _breakdown_value(item, "window_started_at"),
        )
        for item in breakdown
    ]
    if rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO usage_breakdown
                (sample_ts, surface_key, display_name, percent,
                 as_of, window_started_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    conn.commit()


_SAMPLE_SOURCE = "oauth_usage"


def _state_float(conn: Any, key: str) -> float:
    row = conn.execute(
        "SELECT value FROM sampler_state WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return 0.0
    try:
        value = float(row[0])
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _state_int(conn: Any, key: str) -> int:
    value = _state_float(conn, key)
    return int(value) if value >= 0 else 0


def _write_backoff_state(conn: Any, *, deadline: float, count: int) -> None:
    conn.executemany(
        """
        INSERT INTO sampler_state (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        [
            (_BACKOFF_DEADLINE_KEY, str(float(deadline))),
            (_BACKOFF_COUNT_KEY, str(int(count))),
        ],
    )
    conn.commit()


def _reset_backoff(conn: Any) -> None:
    _write_backoff_state(conn, deadline=0.0, count=0)


def _backoff_delay(consecutive_429s: int) -> float:
    exponent = max(0, min(consecutive_429s - 1, 16))
    base = min(_BACKOFF_BASE_SECONDS * (2**exponent), _BACKOFF_MAX_SECONDS)
    jitter = random.uniform(0.0, min(base * 0.1, 60.0))
    return min(_BACKOFF_MAX_SECONDS, base + jitter)


def _persist_rate_limit_backoff(
    conn: Any,
    *,
    sample_ts: float,
    error: UsageRateLimited,
) -> None:
    consecutive_429s = _state_int(conn, _BACKOFF_COUNT_KEY) + 1
    retry_after = _retry_after_seconds(error.retry_after, now=sample_ts)
    delay = retry_after if retry_after is not None else _backoff_delay(consecutive_429s)
    _write_backoff_state(
        conn,
        deadline=sample_ts + delay,
        count=consecutive_429s,
    )


def _backoff_is_active(conn: Any, *, now: float) -> bool:
    return now < _state_float(conn, _BACKOFF_DEADLINE_KEY)


def _configured_min_interval() -> float:
    raw_value = os.environ.get("CLTRACK_MIN_INTERVAL")
    if raw_value is None:
        return DEFAULT_MIN_INTERVAL
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return DEFAULT_MIN_INTERVAL
    if not math.isfinite(value) or value < 0:
        return DEFAULT_MIN_INTERVAL
    return value


def _last_oauth_sample_ts(conn: Any) -> float | None:
    row = conn.execute(
        """
        SELECT MAX(ts)
        FROM (
            SELECT ts
            FROM gauge_samples
            WHERE source = ?
            UNION ALL
            SELECT ts
            FROM sampler_health
            WHERE source = ? AND ok = 1
        )
        """,
        (_SAMPLE_SOURCE, _SAMPLE_SOURCE),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


def _parse_result_detail(parse_result: ParseResult) -> str | None:
    details: list[str] = []
    if parse_result.unknown_keys:
        details.append("unknown_keys=" + ",".join(parse_result.unknown_keys))
    details.extend(parse_result.health_details)
    if not details:
        return None
    return _short_text("; ".join(details))


def _record_health(
    conn: Any,
    *,
    ts: float,
    ok: bool,
    source: str,
    error: BaseException | None = None,
    token: str | None = None,
    error_kind: str | None = None,
    detail: str | None = None,
) -> None:
    if error is not None:
        error_kind = type(error).__name__
        detail = _safe_exception_detail(error, token=token)
    conn.execute(
        """
        INSERT INTO sampler_health (ts, ok, error_kind, detail, source)
        VALUES (?, ?, ?, ?, ?)
        """,
        (float(ts), int(ok), error_kind, detail, source),
    )
    conn.commit()


def record_parse_health(
    conn: Any,
    parse_result: ParseResult,
    *,
    ts: float,
    source: str,
) -> None:
    """Persist parser warnings without producing hook stderr noise."""

    detail = _parse_result_detail(parse_result)
    if detail is None:
        return
    _record_health(
        conn,
        ts=ts,
        ok=True,
        source=source,
        error_kind="SchemaDrift",
        detail=detail,
    )


def sample(
    conn: Any,
    *,
    min_interval: float | None = None,
    now: float | None = None,
    fetcher: Callable[[str], Mapping[str, Any]] | None = None,
) -> SampleResult | None:
    """Take an OAuth sample unless a recent OAuth row already exists.

    The default interval is five minutes and can be overridden with
    ``CLTRACK_MIN_INTERVAL``.  The measured windows are five hours and seven
    days, so five-minute resolution is more than sufficient and reduces
    contention with a status-line monitor polling the same endpoint.
    """

    sample_ts = time.time() if now is None else float(now)
    interval = _configured_min_interval() if min_interval is None else float(min_interval)
    if not math.isfinite(interval) or interval < 0:
        interval = DEFAULT_MIN_INTERVAL

    last_sample_ts = _last_oauth_sample_ts(conn)
    if last_sample_ts is not None and sample_ts - last_sample_ts < interval:
        return None
    if _backoff_is_active(conn, now=sample_ts):
        return None

    token: str | None = None
    try:
        credentials = resolve_credentials()
        token = credentials.access_token
        request_fetcher = fetch_usage if fetcher is None else fetcher
        payload = request_fetcher(token)
        parse_result = parse_usage(payload)
        record(
            conn,
            parse_result.readings,
            raw_payload=payload,
            ts=sample_ts,
            source=_SAMPLE_SOURCE,
        )
        record_breakdown(
            conn,
            parse_result.breakdown,
            sample_ts=sample_ts,
        )
        _reset_backoff(conn)
        result = SampleResult(
            ts=sample_ts,
            raw_payload=payload,
            parse_result=parse_result,
        )
        _record_health(
            conn,
            ts=sample_ts,
            ok=True,
            source=_SAMPLE_SOURCE,
            error_kind=(
                "SchemaDrift"
                if _parse_result_detail(parse_result) is not None
                else None
            ),
            detail=_parse_result_detail(parse_result),
        )
        return result
    except UsageRateLimited as exc:
        _persist_rate_limit_backoff(conn, sample_ts=sample_ts, error=exc)
        try:
            _record_health(
                conn,
                ts=sample_ts,
                ok=False,
                source=_SAMPLE_SOURCE,
                error=exc,
                token=token,
            )
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            _record_health(
                conn,
                ts=sample_ts,
                ok=False,
                source=_SAMPLE_SOURCE,
                error=exc,
                token=token,
            )
        except Exception:
            pass
        raise


def diagnose() -> str:
    """Return a short status summary without making a network request."""

    token: str | None = None
    try:
        credentials = resolve_credentials()
        token = credentials.access_token
        credential_status = "found"
        plan = credentials.plan or "unknown"
    except Exception as exc:
        credential_status = f"not found ({type(exc).__name__})"
        plan = "unknown"

    last_success = "never"
    last_error = "none"
    latest_detail: str | None = None
    connection = None
    try:
        connection = store.connect()
        success = connection.execute(
            """
            SELECT ts
            FROM sampler_health
            WHERE source = ? AND ok = 1
            ORDER BY ts DESC
            LIMIT 1
            """,
            (_SAMPLE_SOURCE,),
        ).fetchone()
        if success is not None:
            last_success = store.iso(float(success[0]))

        detail_row = connection.execute(
            """
            SELECT detail
            FROM sampler_health
            WHERE ok = 1 AND detail IS NOT NULL
            ORDER BY ts DESC
            LIMIT 1
            """
        ).fetchone()
        if detail_row is not None:
            latest_detail = _short_text(detail_row[0], token=token)

        failure = connection.execute(
            """
            SELECT ts, error_kind, detail
            FROM sampler_health
            WHERE source = ? AND ok = 0
            ORDER BY ts DESC
            LIMIT 1
            """,
            (_SAMPLE_SOURCE,),
        ).fetchone()
        if failure is not None:
            error_kind = failure[1] or "error"
            detail = _short_text(failure[2], token=token)
            if error_kind == "UsageRateLimited":
                error_kind = "rate limited (expected, recoverable)"
            if detail != "<empty>":
                error_kind = f"{error_kind}: {detail}"
            last_error = f"{error_kind} at {store.iso(float(failure[0]))}"
    except Exception as exc:
        last_success = "unavailable"
        last_error = f"unavailable ({_safe_exception_detail(exc, token=token)})"
    finally:
        if connection is not None:
            connection.close()

    detail_suffix = (
        f"; latest sampler detail: {latest_detail}"
        if latest_detail is not None
        else ""
    )
    return (
        f"credentials: {credential_status}; plan: {plan}; "
        f"last successful sample: {last_success}; last error: {last_error}"
        f"{detail_suffix}"
    )
