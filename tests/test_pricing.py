"""Tests for the price table and token weighting (SPEC.md 3.1)."""

from __future__ import annotations

import pytest

from cltrack import pricing


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("claude-opus-5", "claude-opus-5"),
        ("claude-opus-5[1m]", "claude-opus-5"),
        ("claude-opus-5[1M]", "claude-opus-5"),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
        ("  claude-sonnet-5  ", "claude-sonnet-5"),
    ],
)
def test_normalise_model(raw, expected):
    assert pricing.normalise_model(raw) == expected


def test_every_model_on_this_machine_is_priced():
    """Models observed in this machine's own transcripts and stats cache."""
    for model in (
        "claude-opus-5", "claude-opus-5[1m]", "claude-opus-4-8", "claude-opus-4-7",
        "claude-opus-4-6", "claude-sonnet-5", "claude-sonnet-4-6",
        "claude-haiku-4-5-20251001", "claude-fable-5-1", "claude-opus-5-5",
        "claude-opus-5-5[1m]", "claude-sonnet-5-5", "claude-sonnet-5-5[1m]",
        "claude-haiku-5-5", "claude-fable-5",
    ):
        assert pricing.price_for(model).input > 0


def test_unknown_model_raises_rather_than_pricing_at_zero():
    with pytest.raises(pricing.UnknownModelError):
        pricing.price_for("claude-imaginary-9")


def test_cache_multipliers():
    p = pricing.price_for("claude-opus-5")
    assert p.cache_write_5m == pytest.approx(p.input * 1.25)
    assert p.cache_write_1h == pytest.approx(p.input * 2.00)
    assert p.cache_read == pytest.approx(p.input * 0.10)


def test_fable_has_the_cheaper_cache_read_rate():
    p = pricing.price_for("claude-fable-5-1")
    assert p.cache_read == pytest.approx(p.input * 0.025)
    assert p.cache_read == pytest.approx(0.25)


def test_opus_5_5_list_price_and_cache_read_rate():
    p = pricing.price_for("claude-opus-5-5[1m]")
    assert (p.input, p.output) == (4.00, 20.00)
    assert p.cache_read == pytest.approx(0.20)


def test_weighted_cost_matches_hand_computation():
    # 1M input + 1M output on Opus 5 at $5 / $25 per MTok.
    cost = pricing.weighted_cost_usd(
        "claude-opus-5", {"input": 1_000_000, "output": 1_000_000}
    )
    assert cost == pytest.approx(30.0)


def test_weighted_cost_counts_each_class():
    tokens = {
        "input": 1_000_000, "cache_write_5m": 1_000_000, "cache_write_1h": 1_000_000,
        "cache_read": 1_000_000, "output": 1_000_000,
    }
    # 5 + 6.25 + 10 + 0.5 + 25
    assert pricing.weighted_cost_usd("claude-opus-5", tokens) == pytest.approx(46.75)


def test_absent_classes_count_as_zero():
    assert pricing.weighted_cost_usd("claude-sonnet-5", {}) == 0.0


def test_price_vector_is_ordered_like_token_classes():
    vector = pricing.price_vector("claude-opus-5")
    assert len(vector) == len(pricing.TOKEN_CLASSES)
    p = pricing.price_for("claude-opus-5")
    for value, cls in zip(vector, pricing.TOKEN_CLASSES):
        assert value == pytest.approx(getattr(p, cls) / 1_000_000)


def test_long_context_premium_is_still_unconfirmed():
    """Guards SPEC.md 3.1's open question.

    This machine runs claude-opus-5[1m]. If a >200K-input premium exists, every
    dollar figure moves. Flipping this flag must be a deliberate act that
    updates the price model, not an accident.
    """
    assert pricing.LONG_CONTEXT_PREMIUM_CONFIRMED is False


def test_synthetic_model_prices_at_zero_without_a_price_entry():
    """`<synthetic>` records are placeholders, not API calls.

    They appear in real transcripts (23 on the reference install) and would
    otherwise raise UnknownModelError and crash the whole report.
    """
    assert pricing.weighted_cost_usd("<synthetic>", {}) == 0.0
    assert pricing.weighted_cost_usd("<synthetic>", {"input": 0, "output": 0}) == 0.0


def test_synthetic_model_with_tokens_is_fatal():
    """The zero-token invariant is asserted, not assumed.

    If a placeholder ever carries real tokens the assumption has broken, and
    returning 0.0 would silently understate the ledger.
    """
    with pytest.raises(pricing.SyntheticModelHasTokens):
        pricing.weighted_cost_usd("<synthetic>", {"input": 1})


def test_unknown_model_is_still_fatal():
    """Guard against the non-billable list becoming a silent catch-all."""
    with pytest.raises(pricing.UnknownModelError):
        pricing.weighted_cost_usd("claude-not-a-real-model", {"input": 1})


def test_sonnet_5_5_list_price_and_cache_read_rate():
    p = pricing.price_for("claude-sonnet-5-5")
    assert (p.input, p.output) == (2.00, 10.00)
    assert (p.cache_write_5m, p.cache_write_1h) == pytest.approx((2.50, 4.00))
    assert p.cache_read == pytest.approx(0.10)


def test_fable_5_has_the_standard_cache_read_rate():
    assert pricing.price_for("claude-fable-5").cache_read == pytest.approx(1.00)


def test_haiku_5_5_is_priced_by_prompt_length():
    # At the threshold: the short-prompt tier ($0.10 in, $0.50 out per MTok).
    short = {"input": 40_000, "cache_read": 60_000, "output": 1_000_000}
    assert pricing.weighted_cost_usd("claude-haiku-5-5", short) == pytest.approx(
        0.10 * 0.04 + 0.01 * 0.06 + 0.50
    )
    # One token over, counting cache writes: the whole request moves tier.
    long = {"input": 40_000, "cache_read": 60_000, "cache_write_5m": 1, "output": 1_000_000}
    assert pricing.weighted_cost_usd("claude-haiku-5-5", long) == pytest.approx(
        0.50 * 0.04 + 0.05 * 0.06 + 0.625 / 1_000_000 + 2.50
    )
