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
    #: True when `p_end` is a hard 100% recovered from a rejection event in a
    #: transcript rather than read from the usage endpoint. These are the only
    #: capacity points that predate the sampler.
    from_rejection: bool = False


@dataclass(frozen=True)
class PacePoint:
    """One gauge reading in the live window, against an even burn."""

    ts: float
    percent: float                  # gauge reading, 0-100
    elapsed_pct: float              # share of the window elapsed at `ts`, 0-100

    @property
    def deviation(self) -> float:
        """Percentage points ahead (+) or behind (-) an even pace to reset."""
        return self.percent - self.elapsed_pct


@dataclass(frozen=True)
class WindowPace:
    """The live window's burn so far - the "usage rate" card.

    Positive deviation means the limit will run out before it resets if the
    current pace holds; negative means there is room to spare.
    """

    kind: str
    scope_model: str | None
    start_ts: float
    resets_at: float
    points: list[PacePoint] = field(default_factory=list)


@dataclass(frozen=True)
class DailyValue:
    """Delivered list-price value for one local calendar day."""

    day: str                        # YYYY-MM-DD in the viewer's local time
    start_ts: float                 # local midnight, epoch seconds
    delivered_usd: float
    n_requests: int
    by_model: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ValueSeries:
    """Delivered value over time - the "is it worth it" chart.

    `days` is contiguous and zero-filled from the first to the last ledger day,
    so a day without requests is a real $0, not a gap.
    """

    days: list[DailyValue] = field(default_factory=list)
    #: Plan cost prorated per day in USD (monthly amount x 12 / 365.25). None
    #: when the plan cost or its FX rate is unknown - never a guessed rate.
    plan_usd_per_day: float | None = None
    #: Days before this timestamp accrue no plan cost (config `effective_from`).
    plan_effective_from: float | None = None


@dataclass(frozen=True)
class DrainBucket:
    """How many list-price dollars one gauge percentage point cost in a bucket.

    Built from consecutive gauge samples inside one window: each pair gives a
    gauge increment and the ledger dollars spent between them. Pooled as a
    ratio (sum of dollars / sum of points) because the gauge reports whole
    percents, so a single one-point increment is dominated by rounding.
    """

    label: str
    usd_per_percent: Maybe
    n_increments: int = 0
    percent_points: float = 0.0
    hour: int | None = None          # local hour of day, for hourly buckets


@dataclass(frozen=True)
class DrainProfile:
    """Does the limit drain faster at some times of day? (five-hour gauge)

    A lower `usd_per_percent` means each percent of the limit bought less
    inference - the limit is tighter at that time.
    """

    kind: str
    by_hour: list[DrainBucket] = field(default_factory=list)   # 24, local hours
    peak: DrainBucket | None = None
    off_peak: DrainBucket | None = None
    peak_definition: str = ""
    tz_name: str = ""


@dataclass(frozen=True)
class SpendGrid:
    """List-price spend by local weekday x hour of day - when you actually work."""

    usd: list[list[float]] = field(default_factory=list)       # [weekday 0=Mon][hour]
    n_requests: list[list[int]] = field(default_factory=list)
    start_ts: float | None = None
    end_ts: float | None = None
    tz_name: str = ""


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
    value_series: ValueSeries | None = None
    #: Completed windows per kind, oldest first - the "are limits moving" series.
    windows: dict[str, list[WindowStat]] = field(default_factory=dict)
    drain: DrainProfile | None = None
    spend_grid: SpendGrid | None = None
    #: One entry per live window (five_hour, seven_day, weekly_scoped...).
    pace: list[WindowPace] = field(default_factory=list)
