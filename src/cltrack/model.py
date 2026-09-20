"""Shared result types.

This module is the contract between the analysis layer (which computes) and the
report layer (which renders). Both import it; neither owns it.

Design rule that runs through every type here: **a number and its uncertainty
travel together.** An estimate that cannot be made honestly is not a number - it
is an `Insufficient`, carrying how much data exists and how much is needed. The
renderer prints that verbatim rather than a plausible-looking figure, because
the entire point of this tool is to distinguish a real change in the limit from
noise, and a point estimate with no error bar cannot do that.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Union


@dataclass(frozen=True)
class Insufficient:
    """Not enough data to answer. Rendered literally, never as a number."""

    have: int
    need: int
    reason: str = ""

    def __str__(self) -> str:
        base = f"insufficient data (n={self.have}, need >= {self.need})"
        return f"{base} - {self.reason}" if self.reason else base


@dataclass(frozen=True)
class Estimate:
    """A point estimate that always carries its uncertainty and sample size."""

    value: float
    ci_lo: float | None = None
    ci_hi: float | None = None
    n: int = 0
    method: str = ""

    @property
    def relative_width(self) -> float | None:
        """CI width as a fraction of the estimate - how much to trust it."""
        if self.ci_lo is None or self.ci_hi is None or not self.value:
            return None
        return (self.ci_hi - self.ci_lo) / abs(self.value)


Maybe = Union[Estimate, Insufficient]


@dataclass(frozen=True)
class UsageNow:
    """Current state of each limit window, from the most recent gauge sample."""

    kind: str                       # five_hour | seven_day
    scope_model: str | None
    percent: float
    resets_at: float | None
    sampled_at: float
    stale_seconds: float = 0.0
    #: Headroom in list-price dollars, when capacity is known.
    headroom_usd: Maybe | None = None
    #: Observed burn rate in $/hour over the current window.
    burn_usd_per_hour: float | None = None
    #: Projected exhaustion timestamp at the current burn rate.
    projected_exhaustion: float | None = None


@dataclass(frozen=True)
class SurfaceShare:
    """Per-surface attribution of a window (Claude Code / chat / Cowork / other).

    Makes shared-pool contamination measurable rather than merely bounded - see
    SPEC.md 3.2. Absent on installs whose API response omits the breakdown.
    """

    surface_key: str
    display_name: str
    percent: float


@dataclass(frozen=True)
class WindowStat:
    """One completed limit window, the unit of capacity estimation."""

    kind: str
    scope_model: str | None
    start_ts: float
    end_ts: float
    w_usd: float                    # price-weighted ledger sum over the window
    p_end: float                    # final observed utilization percent
    claude_code_share: float | None = None   # from the breakdown, when present
    c_hat: float | None = None      # implied capacity for this window alone
    contaminated: bool = False
    n_requests: int = 0


@dataclass(frozen=True)
class WeightFit:
    """Result of testing the limit-unit hypothesis (SPEC.md 3.3).

    `verdict` is one of: 'price-weighted', 'uniform', 'other', 'undetermined'.
    This is the project's gate - if `r2` is poor, capacity is meaningless.
    """

    weights: dict[str, float] = field(default_factory=dict)
    price_ratios: dict[str, float] = field(default_factory=dict)
    r2: float | None = None
    n: int = 0
    #: Windows required before a fit is even determined (one weight per token
    #: class means `n` must exceed the class count). Carried so the renderer can
    #: say how far off the answer is instead of only that it is missing.
    need: int = 0
    verdict: str = "undetermined"


@dataclass(frozen=True)
class DriftPoint:
    """A detected change in capacity - the headline deliverable."""

    kind: str
    scope_model: str | None
    at_ts: float
    before: float
    after: float
    delta_pct: float
    confidence: float | None = None
    n_before: int = 0
    n_after: int = 0
    #: Claude Code build distribution each side, to tell a client-side
    #: accounting change from a server-side limit change.
    versions_before: tuple[str, ...] = ()
    versions_after: tuple[str, ...] = ()

    @property
    def is_version_confounded(self) -> bool:
        return bool(
            self.versions_before and self.versions_after
            and set(self.versions_before) != set(self.versions_after)
        )


@dataclass(frozen=True)
class ValueReport:
    """What the subscription delivered over a period, versus what it cost."""

    period_start: float
    period_end: float
    delivered_usd: float            # list-price value of the deduplicated ledger
    n_requests: int
    by_model: dict[str, float] = field(default_factory=dict)
    by_project: dict[str, float] = field(default_factory=dict)
    plan_cost: float | None = None
    plan_currency: str | None = None
    plan_cost_usd: float | None = None
    realized_multiple: float | None = None
    ceiling_usd: Maybe | None = None        # capacity x windows in period
    utilization_efficiency: float | None = None
    #: True when list prices could not be confirmed for long-context requests.
    pricing_caveat: bool = True


@dataclass(frozen=True)
class SamplerHealth:
    """Whether the gauge series can be trusted - a silent outage is invisible."""

    last_success: float | None
    last_error_kind: str | None
    last_error_detail: str | None
    consecutive_failures: int
    total_samples: int
    is_healthy: bool
    #: Unrecognised keys most recently seen, the early warning for schema drift.
    unknown_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Dashboard:
    """Everything `/value` renders. Assembled by analysis, consumed by report."""

    generated_at: float
    now: list[UsageNow] = field(default_factory=list)
    surfaces: list[SurfaceShare] = field(default_factory=list)
    capacity: dict[str, Maybe] = field(default_factory=dict)   # keyed by window kind
    weight_fit: WeightFit | None = None
    value: ValueReport | None = None
    drift: list[DriftPoint] = field(default_factory=list)
    drift_status: Insufficient | None = None
    health: SamplerHealth | None = None
    ledger_start: float | None = None
    ledger_end: float | None = None
