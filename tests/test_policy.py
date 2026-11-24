import pytest

from atomicswapd import policy
from atomicswapd.config import Maker

COIN = policy.COIN
BTC_H, MARS_H = 900_000, 3_000_000


# ---------------------------------------------------------------- safety

def test_offer_with_the_old_short_lock_is_refused():
    # 234 blocks can pass in under four hours; the Bitcoin refund may take five.
    s = policy.offer_safety(MARS_H + policy.MARS_TIMELOCK_BLOCKS, MARS_H, BTC_H)
    assert s['safe'] is False and 'too soon' in s['reason']


def test_offer_with_the_longer_maker_lock_is_safe():
    s = policy.offer_safety(MARS_H + 480, MARS_H, BTC_H)
    assert s['safe'] is True and s['margin_sec'] > policy.MIN_REFUND_GAP_SEC


def test_maker_lock_follows_the_installed_engine():
    from electrum_mars import atomic_swap_htlc as htlc
    assert policy.MARS_MAKER_TIMELOCK_BLOCKS == getattr(
        htlc, 'MARS_MAKER_TIMELOCK_BLOCKS', htlc.MARS_TIMELOCK_BLOCKS)
    assert policy.MARS_MAKER_TIMELOCK_BLOCKS in (234, 480)
    assert policy.MARS_TIMELOCK_BLOCKS == 234


def test_aged_offer_is_unsafe():
    # A 480-block offer has about 128 blocks of slack before wallets refuse it.
    s = policy.offer_safety(MARS_H + 480 - 130, MARS_H, BTC_H)
    assert s['safe'] is False and 'too soon' in s['reason']


def test_unknown_heights():
    assert policy.offer_safety(MARS_H + 234, None, BTC_H)['safe'] is None


def test_safety_matches_wallet_rule():
    # Same numbers as electrum_mars.plugins.atomic_swap.safety.refund_order_problem
    from electrum_mars.plugins.atomic_swap import safety as wallet
    for mars_lock in range(MARS_H + 150, MARS_H + 520, 7):
        ours = policy.offer_safety(mars_lock, MARS_H, BTC_H)['safe']
        theirs = wallet.refund_order_problem(mars_lock, MARS_H, BTC_H + 24, BTC_H) is None
        assert ours == theirs, mars_lock


def test_timeline():
    t = policy.timeline(MARS_H, BTC_H)
    assert t['btc_refund_height'] == BTC_H + 24
    assert t['mars_refund_height'] == MARS_H + policy.MARS_MAKER_TIMELOCK_BLOCKS
    assert t['mars_refund_sec'] == policy.MARS_MAKER_TIMELOCK_BLOCKS * policy.MARS_BLOCK_SEC
    assert t['margin_sec'] == t['mars_refund_sec_fast'] - t['btc_refund_sec_slow'] > 3600
    assert policy.timeline(None, BTC_H) is None


# ---------------------------------------------------------------- budget

def test_cap_limits_offers():
    inv = 10_000 * COIN
    assert policy.offer_budget_sat(inv, 0, reserve_percent=20, cap_percent=30,
                                   daily_remaining_sat=inv) == 3_000 * COIN


def test_locked_mars_counts_against_the_cap():
    inv = 10_000 * COIN
    assert policy.offer_budget_sat(inv, 2_000 * COIN, reserve_percent=20, cap_percent=30,
                                   daily_remaining_sat=inv) == 1_000 * COIN
    assert policy.offer_budget_sat(inv, 3_500 * COIN, reserve_percent=20, cap_percent=30,
                                   daily_remaining_sat=inv) == 0


def test_reserve_and_daily_limit():
    inv = 10_000 * COIN
    assert policy.offer_budget_sat(inv, 0, reserve_percent=90, cap_percent=100,
                                   daily_remaining_sat=inv) == 1_000 * COIN
    assert policy.offer_budget_sat(inv, 0, reserve_percent=0, cap_percent=100,
                                   daily_remaining_sat=500 * COIN) == 500 * COIN


# ---------------------------------------------------------------- tiers

def test_tiers_ascend_1_2_3():
    assert policy.tier_sizes(3_000 * COIN, 3, 10 * COIN, 10_000 * COIN) == \
        [500 * COIN, 1_000 * COIN, 1_500 * COIN]


def test_tiers_respect_max_and_threshold():
    assert policy.tier_sizes(3_000 * COIN, 3, 10 * COIN, 800 * COIN) == \
        [500 * COIN, 800 * COIN, 800 * COIN]
    assert policy.tier_sizes(150 * COIN, 3, 10 * COIN, 1_000 * COIN) == []   # under 200 MARS


def test_tier_rates_and_competition():
    assert policy.tier_rate(1.0, 0, 3, 5) == pytest.approx(1.05)
    assert policy.tier_rate(1.0, 2, 3, 5) == pytest.approx(1.09)
    # undercut half the gap, but never below the floor
    assert policy.compete(1.09, [1.07], 1.0, 5) == pytest.approx(1.08)
    assert policy.compete(1.09, [1.00], 1.0, 5) == pytest.approx(1.05)
    assert policy.compete(1.05, [1.07], 1.0, 5) == pytest.approx(1.05)


def test_plan_needs_a_price():
    assert policy.plan_offers(market_rate=None, inventory_sat=10_000 * COIN, locked_sat=0,
                              daily_remaining_sat=10_000 * COIN, competing_rates=[],
                              maker=Maker()) == []


def test_plan():
    plan = policy.plan_offers(market_rate=8.6e-7, inventory_sat=10_000 * COIN, locked_sat=0,
                              daily_remaining_sat=10_000 * COIN, competing_rates=[],
                              maker=Maker(max_offer_mars=10_000))
    assert [p.mars_sat for p in plan] == [500 * COIN, 1_000 * COIN, 1_500 * COIN]
    assert [p.spread_percent for p in plan] == [5.0, 7.0, 9.0]
    assert all(p.btc_sat == int(p.mars_sat * p.rate) for p in plan)


# ---------------------------------------------------------------- ladder

LADDER = [10, 10, 25, 25, 50, 50, 100, 100, 250, 250, 500, 1000, 2500, 5000]


def test_ladder_posts_smallest_first_within_budget():
    sizes = policy.ladder_sizes(400 * COIN, [100, 10, 250, 25, 50], 10 * COIN, 5_000 * COIN)
    assert sizes == [10 * COIN, 25 * COIN, 50 * COIN, 100 * COIN]      # 250 no longer fits
    assert policy.ladder_sizes(150 * COIN, [10, 25], 10 * COIN, 5_000 * COIN) == []  # under 200


def test_ladder_repeats_sizes_and_skips_out_of_range():
    sizes = policy.ladder_sizes(1_000 * COIN, [10, 10, 5, 20_000], 10 * COIN, 5_000 * COIN)
    assert sizes == [10 * COIN, 10 * COIN]


def test_flat_premium_prices_every_offer_alike():
    assert policy.tier_rate(1.0, 0, 14, 8, premium_percent=0) == pytest.approx(1.08)
    assert policy.tier_rate(1.0, 13, 14, 8, premium_percent=0) == pytest.approx(1.08)
    assert policy.tier_rate(1.0, 2, 3, 5) == pytest.approx(1.09)          # default unchanged


def test_plan_with_ladder_and_flat_spread():
    maker = Maker(fee_percent=8, tier_premium_percent=0, offer_ladder_mars=LADDER,
                  max_offer_mars=5_000, daily_limit_mars=20_000)
    plan = policy.plan_offers(market_rate=1e-6, inventory_sat=43_000 * COIN, locked_sat=0,
                              daily_remaining_sat=43_000 * COIN, competing_rates=[], maker=maker)
    assert [p.mars_sat // COIN for p in plan] == LADDER                  # 9,870 under the 30% cap
    assert {p.spread_percent for p in plan} == {8.0}


def test_ladder_config_is_validated():
    from atomicswapd.config import Config, ConfigError
    cfg = Config()
    cfg.maker.offer_ladder_mars = [10, 5_000]
    with pytest.raises(ConfigError):
        cfg.validate()                                                   # 5,000 > max 1,000
    cfg.maker.max_offer_mars = 5_000
    cfg.validate()
    cfg.maker.refresh_timeout_seconds = cfg.maker.refresh_seconds
    with pytest.raises(ConfigError):
        cfg.validate()
