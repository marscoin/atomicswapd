"""Pure decision logic: what to offer, and whether a swap is safe.

Pricing and sizing mirror the Electrum-Mars Auto-Maker
(electrum_mars/plugins/atomic_swap/automaker.py). The safety rules mirror
the wallet's checks (electrum_mars/plugins/atomic_swap/safety.py), so the
dashboard says exactly what a 4.4.2 wallet would decide.
"""

from dataclasses import dataclass, asdict
from typing import Iterable, List, Optional

COIN = 100_000_000

# Swap protocol (electrum_mars/atomic_swap_htlc.py)
BTC_TIMELOCK_BLOCKS = 24
MARS_TIMELOCK_BLOCKS = 234          # what older makers lock; wallets still accept it
# What this maker locks. The swap engine of the installed Electrum-Mars
# decides, so the timeline shows what it really does: 234 blocks before
# the release that introduced MARS_MAKER_TIMELOCK_BLOCKS, 480 from then on.
try:
    from electrum_mars import atomic_swap_htlc as _htlc
    MARS_MAKER_TIMELOCK_BLOCKS = getattr(_htlc, 'MARS_MAKER_TIMELOCK_BLOCKS',
                                         _htlc.MARS_TIMELOCK_BLOCKS)
except ImportError:
    MARS_MAKER_TIMELOCK_BLOCKS = 480
BTC_BLOCK_SEC = 600
MARS_BLOCK_SEC = 123

# Wallet safety margins (electrum_mars/plugins/atomic_swap/safety.py)
BTC_SLOW = 1.25
# 0.5 since the wallets of November 2026: Marscoin is mined in bursts, and the
# fastest 234 blocks of the previous month took 3.25 hours. A lock needs about
# 352 blocks left; the old 234-block lock is refused.
MARS_FAST = 0.5
MIN_REFUND_GAP_SEC = 3600
MIN_BTC_WINDOW_SEC = 2 * 3600

# This maker's own Bitcoin rules (stricter than Electrum-Mars's 3 blocks).
# It claims the BTC only with at least MAKER_CLAIM_MIN_BLOCKS left before
# the buyer's refund opens, so the claim has time to confirm while its fee
# is raised every block; and it locks MARS only for acceptances with at
# least MIN_ACCEPT_BLOCKS left (the wallets stop offering payment below
# that). A claim counts once it has CLAIM_CONFIRMATIONS confirmations.
MAKER_CLAIM_MIN_BLOCKS = 12
MIN_ACCEPT_BLOCKS = 16
CLAIM_CONFIRMATIONS = 6
# The BTC claim's size: one P2WSH contract input with the secret, one
# output to the payout address (136 vB to P2WPKH, 148 vB to P2TR), rounded up.
CLAIM_VSIZE = 150

# Auto-Maker
MIN_BALANCE_THRESHOLD_MARS = 200
MAX_TIER_PREMIUM = 0.04


# ---------------------------------------------------------------- refund clocks

def btc_refund_seconds(btc_locktime: int, btc_height: int) -> float:
    return max(0, btc_locktime - btc_height) * BTC_BLOCK_SEC * BTC_SLOW


def mars_refund_seconds(mars_locktime: int, mars_height: int) -> float:
    return max(0, mars_locktime - mars_height) * MARS_BLOCK_SEC * MARS_FAST


def refund_margin_seconds(mars_locktime: int, mars_height: int,
                          btc_locktime: int, btc_height: int) -> float:
    """Pessimistic time between the BTC refund and the MARS refund."""
    return (mars_refund_seconds(mars_locktime, mars_height)
            - btc_refund_seconds(btc_locktime, btc_height))


def offer_safety(mars_locktime: int, mars_height: Optional[int],
                 btc_height: Optional[int]) -> dict:
    """Would a current wallet accept this offer right now?

    The taker's BTC refund would open BTC_TIMELOCK_BLOCKS from now; the
    MARS refund must open at least an hour later, pessimistically.
    """
    if not (mars_locktime and mars_height and btc_height):
        return {'safe': None, 'margin_sec': None, 'reason': 'waiting for block heights'}
    margin = refund_margin_seconds(mars_locktime, mars_height,
                                   btc_height + BTC_TIMELOCK_BLOCKS, btc_height)
    if margin < MIN_REFUND_GAP_SEC:
        return {'safe': False, 'margin_sec': round(margin),
                'reason': 'the seller could reclaim the MARS too soon after the BTC refund'}
    return {'safe': True, 'margin_sec': round(margin), 'reason': None}


def timeline(mars_height: Optional[int], btc_height: Optional[int]) -> Optional[dict]:
    """The refund schedule of a swap this maker started now."""
    if not (mars_height and btc_height):
        return None
    btc_refund = btc_height + BTC_TIMELOCK_BLOCKS
    mars_refund = mars_height + MARS_MAKER_TIMELOCK_BLOCKS
    return {
        'btc_height': btc_height,
        'mars_height': mars_height,
        'btc_refund_height': btc_refund,
        'mars_refund_height': mars_refund,
        'btc_refund_sec': BTC_TIMELOCK_BLOCKS * BTC_BLOCK_SEC,
        'mars_refund_sec': MARS_MAKER_TIMELOCK_BLOCKS * MARS_BLOCK_SEC,
        'btc_refund_sec_slow': round(btc_refund_seconds(btc_refund, btc_height)),
        'mars_refund_sec_fast': round(mars_refund_seconds(mars_refund, mars_height)),
        'margin_sec': round(refund_margin_seconds(mars_refund, mars_height, btc_refund, btc_height)),
        'min_margin_sec': MIN_REFUND_GAP_SEC,
        'pay_window_sec': (BTC_TIMELOCK_BLOCKS - MIN_ACCEPT_BLOCKS) * BTC_BLOCK_SEC,
        'claim_min_blocks': MAKER_CLAIM_MIN_BLOCKS,
    }


# ---------------------------------------------------------------- offers

def offer_budget_sat(inventory_sat: int, locked_sat: int, *, reserve_percent: float,
                     cap_percent: float, daily_remaining_sat: int) -> int:
    """How much MARS may be on offer right now.

    The Auto-Maker keeps a reserve. On top of that, MARS already locked in
    pending swaps plus everything on offer never exceeds the cap, so even
    if every offer were taken at once the exposure stays bounded.
    """
    # Same arithmetic as AutoMaker.get_available_balance_sat
    after_reserve = inventory_sat - int(inventory_sat * reserve_percent / 100.0)
    under_cap = int(inventory_sat * cap_percent / 100) - locked_sat
    return max(0, min(after_reserve - locked_sat, under_cap, daily_remaining_sat))


def tier_sizes(total_sat: int, num_offers: int, min_sat: int, max_sat: int) -> List[int]:
    """Ascending tiers in the ratio 1:2:3..., as the Auto-Maker posts them."""
    if total_sat < MIN_BALANCE_THRESHOLD_MARS * COIN or total_sat < min_sat:
        return []
    weights = range(1, num_offers + 1)
    weight_sum = sum(weights)
    tiers = [size for size in (min(int(total_sat * w / weight_sum), max_sat) for w in weights)
             if size >= min_sat]
    if not tiers:
        size = min(total_sat, max_sat)
        return [size] if size >= min_sat else []
    return tiers


def ladder_sizes(total_sat: int, ladder_mars: Iterable[float], min_sat: int, max_sat: int) -> List[int]:
    """The operator's own offer sizes, smallest first, as many as the budget covers."""
    if total_sat < MIN_BALANCE_THRESHOLD_MARS * COIN:
        return []
    sizes, left = [], total_sat
    for mars in sorted(ladder_mars):
        size = int(round(mars * COIN))
        if not min_sat <= size <= max_sat:
            continue
        if size > left:
            break
        sizes.append(size)
        left -= size
    return sizes


def offer_sizes(total_sat: int, maker) -> List[int]:
    """The ladder when the operator set one, else 1:2:3 tiers."""
    min_sat, max_sat = int(maker.min_offer_mars * COIN), int(maker.max_offer_mars * COIN)
    if maker.offer_ladder_mars:
        return ladder_sizes(total_sat, maker.offer_ladder_mars, min_sat, max_sat)
    return tier_sizes(total_sat, maker.num_offers, min_sat, max_sat)


def tier_rate(market_rate: float, tier_index: int, num_tiers: int, fee_percent: float,
              premium_percent: float = MAX_TIER_PREMIUM * 100) -> float:
    """The smallest tier pays the floor fee; larger tiers up to +premium_percent points."""
    floor = fee_percent / 100
    if num_tiers <= 1:
        return market_rate * (1 + floor)
    return market_rate * (1 + floor + premium_percent / 100 * tier_index / (num_tiers - 1))


def compete(rate: float, competing_rates: Iterable[float], market_rate: float,
            fee_percent: float) -> float:
    """Undercut the best competitor by half the gap, never below the floor."""
    competing = [r for r in competing_rates if r and r > 0]
    if not competing:
        return rate
    best = min(competing)
    if rate <= best:
        return rate
    floor = market_rate * (1 + fee_percent / 100)
    return max(rate - (rate - best) / 2, floor)


def claim_fee_sat(fee_rate: float) -> int:
    """What the BTC claim costs at ``fee_rate`` sat/vB."""
    return int(-(-fee_rate * CLAIM_VSIZE // 1))


def claim_too_costly(btc_sat: int, fee_rate: Optional[float], max_percent: float) -> bool:
    """Would claiming ``btc_sat`` at ``fee_rate`` cost more than
    ``max_percent`` of it? Unknown fees count as too costly."""
    if not fee_rate or fee_rate <= 0:
        return True
    return claim_fee_sat(fee_rate) > btc_sat * max_percent / 100


def affordable_sizes(sizes: List[int], min_rate: float, fee_rate: Optional[float],
                     max_percent: float) -> List[int]:
    """The sizes whose BTC price, at the lowest rate the maker would ask,
    is worth claiming at the current fee."""
    return [s for s in sizes if not claim_too_costly(int(s * min_rate), fee_rate, max_percent)]


def with_floor(rate: float, floor_sats_per_mars: float) -> float:
    """``rate`` (BTC per MARS), raised to the operator's floor price if set."""
    return max(rate, (floor_sats_per_mars or 0) / COIN)


@dataclass
class PlannedOffer:
    tier: int
    mars_sat: int
    btc_sat: int
    rate: float          # BTC per MARS
    spread_percent: float

    def to_dict(self) -> dict:
        d = asdict(self)
        d['mars'] = self.mars_sat / COIN
        d['btc'] = self.btc_sat / COIN
        return d


def lowest_rate(market_rate: float, maker) -> float:
    """The lowest rate the maker asks: the minimum spread, or the floor."""
    return with_floor(market_rate * (1 + maker.fee_percent / 100),
                      getattr(maker, 'floor_sats_per_mars', 0))


def plan_offers(*, market_rate: Optional[float], inventory_sat: int, locked_sat: int,
                daily_remaining_sat: int, competing_rates: Iterable[float],
                maker, btc_fee_rate: Optional[float] = None) -> List[PlannedOffer]:
    """The offers the maker posts now, given a fresh market rate and the
    current fastest Bitcoin fee rate (None: no fee check)."""
    if not market_rate or market_rate <= 0:
        return []
    budget = offer_budget_sat(
        inventory_sat, locked_sat,
        reserve_percent=maker.reserve_percent,
        cap_percent=maker.inventory_cap_percent,
        daily_remaining_sat=daily_remaining_sat)
    sizes = offer_sizes(budget, maker)
    if btc_fee_rate is not None:
        sizes = affordable_sizes(sizes, lowest_rate(market_rate, maker), btc_fee_rate,
                                 getattr(maker, 'max_claim_fee_percent', 20))
    competing_rates = list(competing_rates)
    plan = []
    for i, mars_sat in enumerate(sizes):
        rate = tier_rate(market_rate, i, len(sizes), maker.fee_percent,
                         getattr(maker, 'tier_premium_percent', MAX_TIER_PREMIUM * 100))
        rate = compete(rate, competing_rates, market_rate, maker.fee_percent)
        rate = with_floor(rate, getattr(maker, 'floor_sats_per_mars', 0))
        btc_sat = int(mars_sat * rate)
        if btc_sat <= 0:
            continue
        plan.append(PlannedOffer(i + 1, mars_sat, btc_sat, rate,
                                 round((rate / market_rate - 1) * 100, 2)))
    return plan
