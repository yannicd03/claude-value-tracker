"""Dated list-price table and the token-class weighting.

Prices are Anthropic first-party API list prices in USD per million tokens.
They exist here for one purpose: to convert a token ledger into a comparable
scalar (see SPEC.md 3.1). They are NOT what the subscription charges - the
subscription charges an unknown unit, and estimating that unit is the project.

Source: bundled `claude-api` skill price table, cached 2026-06-24.
Cache multipliers (same source, `shared/prompt-caching.md`):
    5-minute cache write : 1.25x input
    1-hour  cache write  : 2.00x input
    cache read           : 0.10x input  (0.025x on Fable 5.1, 0.05x on Opus 5.5)

Opus 5.5 was added from the same skill's `shared/models.md` (bundle 2.1.280,
2026-09-23): $4 / $20 per MTok, cache reads $0.20. No distinct cache-write
multiplier is stated there, so the standard 1.25x / 2.00x apply.

Sonnet 5.5 and Haiku 5.5 were added from the live pricing page
(platform.claude.com/docs/en/about-claude/pricing, read 2026-10-20), which also
corrected Fable 5's cache read to the standard 0.10x ($1; only Fable 5.1 has
0.025x). The bundled skill table that day still said $0.20 for Sonnet 5.5 cache
reads; the live page says $0.10 (0.05x), and the live page wins.
    Sonnet 5.5 : $2 / $10, writes $2.50 / $4, cache read $0.10
    Haiku 5.5  : priced by prompt length. Up to 100,000 prompt tokens
                 $0.10 / $0.50 (writes $0.125 / $0.20, read $0.01); over that
                 $0.50 / $2.50 (writes $0.625 / $1, read $0.05). A request's
                 prompt length counts input, cache reads and cache writes.

OPEN QUESTION (SPEC.md 3.1): whether >200K-token requests on 1M-context models
carry a long-context premium. This machine runs `claude-opus-5[1m]`. Until it is
confirmed against the live pricing page, `LONG_CONTEXT_PREMIUM_CONFIRMED` stays
False and every dollar figure must be rendered with that caveat attached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LONG_CONTEXT_PREMIUM_CONFIRMED = False

PRICE_SOURCE = "claude-api skill bundled table"
PRICE_AS_OF = "2026-06-24"


class UnknownModelError(KeyError):
    """Raised when a model has no price entry.

    Deliberately fatal: silently pricing an unknown model at zero would
    understate the ledger and corrupt every capacity estimate downstream
    (SPEC.md 6.9).
    """


@dataclass(frozen=True)
class Price:
    """USD per million tokens, per token class."""

    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float

    @classmethod
    def from_base(
        cls, input_: float, output: float, *, cache_read_multiplier: float = 0.10
    ) -> "Price":
        return cls(
            input=input_,
            output=output,
            cache_write_5m=input_ * 1.25,
            cache_write_1h=input_ * 2.00,
            cache_read=input_ * cache_read_multiplier,
        )


# Keyed by normalised model id (see `normalise_model`).
PRICES: dict[str, Price] = {
    "claude-fable-5-1": Price.from_base(10.00, 50.00, cache_read_multiplier=0.025),
    "claude-fable-5": Price.from_base(10.00, 50.00),
    "claude-opus-5-5": Price.from_base(4.00, 20.00, cache_read_multiplier=0.05),
    "claude-opus-5": Price.from_base(5.00, 25.00),
    "claude-opus-4-8": Price.from_base(5.00, 25.00),
    "claude-opus-4-7": Price.from_base(5.00, 25.00),
    "claude-opus-4-6": Price.from_base(5.00, 25.00),
    "claude-sonnet-5-5": Price.from_base(2.00, 10.00, cache_read_multiplier=0.05),
    "claude-sonnet-5": Price.from_base(2.00, 10.00),
    "claude-sonnet-4-6": Price.from_base(3.00, 15.00),
    "claude-haiku-5-5": Price.from_base(0.10, 0.50),
    "claude-haiku-4-5": Price.from_base(1.00, 5.00),
}

#: Models priced by prompt length: above `threshold` prompt tokens (input plus
#: cache reads and writes) the whole request moves to the second price.
LONG_PROMPT_PRICES: dict[str, tuple[int, Price]] = {
    "claude-haiku-5-5": (100_000, Price.from_base(0.50, 2.50)),
}

#: Ledger token classes, in the canonical order used by the weight-fitting code.
TOKEN_CLASSES = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")

_DATE_SUFFIX = re.compile(r"-\d{8}$")
_CONTEXT_SUFFIX = re.compile(r"\[\d+[km]\]$", re.IGNORECASE)


def normalise_model(model: str) -> str:
    """Canonicalise a model id as it appears in transcripts or CLI settings.

    Strips a trailing dated snapshot (`claude-haiku-4-5-20251001`) and a context
    marker (`claude-opus-5[1m]`). Both forms occur on this machine.
    """
    m = model.strip()
    m = _CONTEXT_SUFFIX.sub("", m)
    m = _DATE_SUFFIX.sub("", m)
    return m


def price_for(model: str) -> Price:
    key = normalise_model(model)
    try:
        return PRICES[key]
    except KeyError as exc:
        raise UnknownModelError(
            f"no price entry for model {model!r} (normalised: {key!r}); "
            "add it to cltrack.pricing.PRICES rather than pricing it at zero"
        ) from exc


#: Placeholder model ids Claude Code writes for records that are not API calls.
#: Observed live: 23 `<synthetic>` records, all with every token class at zero.
#: They are not billable and have no price, but they must not be priced at zero
#: by accident either - so they are listed explicitly, and the zero-token
#: invariant is asserted rather than assumed (see `weighted_cost_usd`).
NON_BILLABLE_MODELS = frozenset({"<synthetic>"})


class SyntheticModelHasTokens(ValueError):
    """A placeholder record carried real tokens.

    Deliberately fatal for the same reason `UnknownModelError` is: it means the
    zero-token assumption behind `NON_BILLABLE_MODELS` has stopped holding, and
    silently dropping those tokens would understate the ledger.
    """


def weighted_cost_usd(model: str, tokens: dict[str, int]) -> float:
    """W(r) from SPEC.md 3.1 - the price-weighted ledger value of one request.

    `tokens` maps TOKEN_CLASSES to counts; absent classes count as zero.
    """
    if normalise_model(model) in NON_BILLABLE_MODELS:
        total = sum(tokens.get(cls, 0) for cls in TOKEN_CLASSES)
        if total:
            raise SyntheticModelHasTokens(
                f"model {model!r} is listed non-billable but carries {total} "
                "tokens; it now needs a real price entry"
            )
        return 0.0
    p = price_for(model)
    tier = LONG_PROMPT_PRICES.get(normalise_model(model))
    if tier is not None:
        threshold, long_price = tier
        prompt = sum(tokens.get(cls, 0) for cls in TOKEN_CLASSES if cls != "output")
        if prompt > threshold:
            p = long_price
    return sum(
        getattr(p, cls) * tokens.get(cls, 0) / 1_000_000.0 for cls in TOKEN_CLASSES
    )


def price_vector(model: str) -> tuple[float, ...]:
    """Per-token price in TOKEN_CLASSES order - the prior for the weight fit."""
    p = price_for(model)
    return tuple(getattr(p, cls) / 1_000_000.0 for cls in TOKEN_CLASSES)
