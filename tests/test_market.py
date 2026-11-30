"""Prices: three sources, agreement, jumps, the floor, and pausing offers."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from electrum_mars.plugins.atomic_swap.orderbook import OrderBook, SwapOffer

from atomicswapd import maker, market, policy
from atomicswapd.config import Config, Maker
from atomicswapd.engine import MakerSwapEngine
from atomicswapd.market import Market, MarketFeed, Quote, agreed_rate

from swapfakes import FakeBtc, FakeNetwork, FakeWallet

NOW = time.time()
COIN = policy.COIN


def quotes(**rates):
    return {name: Quote(rate, NOW - 30) for name, rate in rates.items()}


# ---------------------------------------------------------------- agreement

def test_three_sources_that_agree_give_their_median():
    rate, used, problem = agreed_rate(quotes(marscoin=1.00e-6, coingecko=1.03e-6, coinpaprika=1.10e-6),
                                      NOW, 600, 15)
    assert rate == pytest.approx(1.03e-6) and problem is None and len(used) == 3


def test_one_wrong_source_is_outvoted():
    rate, used, problem = agreed_rate(quotes(marscoin=0.5e-6, coingecko=1.03e-6, coinpaprika=1.04e-6),
                                      NOW, 600, 15)
    assert rate == pytest.approx(1.035e-6) and sorted(used) == ['coingecko', 'coinpaprika']


def test_one_source_alone_is_not_enough():
    rate, _, problem = agreed_rate(quotes(marscoin=1e-6), NOW, 600, 15)
    assert rate is None and 'only 1 fresh' in problem
    stale = {'marscoin': Quote(1e-6, NOW - 30), 'coingecko': Quote(1e-6, NOW - 3600)}
    assert agreed_rate(stale, NOW, 600, 15)[0] is None


def test_two_sources_that_disagree_pause_offers():
    rate, _, problem = agreed_rate(quotes(marscoin=1.0e-6, coingecko=1.2e-6), NOW, 600, 15)
    assert rate is None and 'disagree by more than 15%' in problem


def test_between_two_equal_groups_the_dearer_wins():
    rate, used, _ = agreed_rate(quotes(marscoin=1.00e-6, coingecko=1.12e-6, coinpaprika=1.25e-6),
                                NOW, 600, 15)
    assert sorted(used) == ['coingecko', 'coinpaprika']
    assert rate == pytest.approx((1.12e-6 + 1.25e-6) / 2)


def test_source_payloads_parse():
    mars = {'data': {'154': {'last_updated': '2026-11-30T18:55:33.161Z',
                             'quote': {'USD': {'price': 0.0602}}}}}
    btc = {'time': 1796064604, 'USD': 58348}
    q = market.quote_marscoin(mars, btc, NOW)
    assert q.mars_btc == pytest.approx(0.0602 / 58348) and q.at < NOW
    q = market.quote_coingecko({'marscoin': {'btc': 1.03e-06, 'usd': 0.06, 'last_updated_at': 1796064946}}, NOW)
    assert q.mars_btc == 1.03e-06 and q.at == 1796064946
    q = market.quote_coinpaprika({'last_updated': '2026-11-30T18:55:05Z',
                                  'quotes': {'BTC': {'price': 1.0322e-06}}}, NOW)
    assert q.mars_btc == 1.0322e-06
    for bad in ({'marscoin': {'btc': 0}}, {'marscoin': {'btc': 'nan'}}, {'marscoin': {}}):
        with pytest.raises((KeyError, ValueError)):
            market.quote_coingecko(bad, NOW)


class FakeResponse:
    def __init__(self, data):
        self.data = data

    async def __aenter__(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def json(self, content_type=None):
        return self.data


def feed_with(**by_source):
    urls = {market.MARS_PRICE_URL: by_source.get('mars'), market.BTC_PRICE_URL: by_source.get('btc'),
            market.COINGECKO_URL: by_source.get('gecko'), market.COINPAPRIKA_URL: by_source.get('paprika')}
    session = SimpleNamespace(get=lambda url: FakeResponse(urls[url]))
    return MarketFeed(session)


def payloads(mars_usd=0.06, btc_usd=60_000, gecko=1e-6, paprika=1e-6):
    return dict(mars={'data': {'154': {'quote': {'USD': {'price': mars_usd}}}}},
                btc={'USD': btc_usd},
                gecko={'marscoin': {'btc': gecko}},
                paprika={'quotes': {'BTC': {'price': paprika}}})


def test_the_feed_prices_offers_only_when_two_sources_agree():
    feed = feed_with(**payloads())
    assert asyncio.run(feed.refresh_prices()) == []
    m = feed.market
    assert m.offer_rate(600) == pytest.approx(1e-6) and m.problem is None
    assert set(m.sources) == {'marscoin', 'coingecko', 'coinpaprika'}

    feed = feed_with(**dict(payloads(), gecko=RuntimeError('429'), paprika=2e-6))
    errors = asyncio.run(feed.refresh_prices())
    assert errors and feed.market.offer_rate(600) is None
    assert 'only 1 fresh' in feed.market.problem or 'disagree' in feed.market.problem


def test_a_sudden_jump_pauses_offers():
    feed = MarketFeed(None, jump_percent=10, jump_window_sec=900, jump_pause_sec=1800)
    feed.quotes = {'marscoin': Quote(1.00e-6, NOW), 'coingecko': Quote(1.00e-6, NOW)}
    feed.update(NOW)
    assert feed.market.problem is None
    feed.quotes = {'marscoin': Quote(1.15e-6, NOW + 60), 'coingecko': Quote(1.16e-6, NOW + 60)}
    feed.update(NOW + 60)
    assert 'moved more than 10%' in feed.market.problem
    assert feed.market.offer_rate(600, now=NOW + 60) is None
    feed.update(NOW + 60 + 1799)
    assert feed.market.problem
    feed.quotes = {'marscoin': Quote(1.15e-6, NOW + 1900), 'coingecko': Quote(1.16e-6, NOW + 1900)}
    feed.update(NOW + 1900)
    assert feed.market.problem is None


# ---------------------------------------------------------------- the floor

def test_the_floor_holds_against_market_and_competition(tmp_path):
    cfg = Config(data_dir=str(tmp_path), maker=Maker(floor_sats_per_mars=150, fee_percent=5))
    (tmp_path / 'electrum' / 'atomic_swaps').mkdir(parents=True)
    am = maker.CappedAutoMaker(SimpleNamespace(wallet=FakeWallet(), get_all_swaps=lambda: []),
                               OrderBook(), cfg, SimpleNamespace(market=Market()))
    assert am.calculate_tiered_rate(1e-6, 0, 3) == pytest.approx(1.5e-6)
    am.stats.last_rate_mars_btc = 1.6e-6
    cheap = SimpleNamespace(rate=1.0e-6)
    assert am._adjust_rate_for_competition(1.9e-6, [cheap]) >= 1.5e-6
    am.stats.last_rate_mars_btc = 1.0e-6
    assert am._adjust_rate_for_competition(1.9e-6, [cheap]) == pytest.approx(1.5e-6)
    plan = policy.plan_offers(market_rate=1e-6, inventory_sat=10_000 * COIN, locked_sat=0,
                              daily_remaining_sat=10_000 * COIN, competing_rates=[],
                              maker=cfg.maker)
    assert plan and all(p.rate >= 1.5e-6 for p in plan)


# ---------------------------------------------------------------- pausing

@pytest.fixture
def live_maker(tmp_path):
    cfg = Config(data_dir=str(tmp_path), mode='live',
                 maker=Maker(btc_receive_address='bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq'))
    (tmp_path / 'electrum' / 'atomic_swaps').mkdir(parents=True)
    engine = MakerSwapEngine(FakeWallet(), FakeNetwork(), cfg.swaps_dir)
    engine.btc_monitor = FakeBtc()
    feed = SimpleNamespace(market=Market(rate=1e-6, prices_at=time.time(), mars_usd=0.06, btc_usd=6e4,
                                         btc_fee_fast=2))
    am = maker.CappedAutoMaker(engine, OrderBook(), cfg, feed)
    return am


def post(am, mars=100):
    swap = am.engine.create_maker_swap(mars * COIN, 10_000, 3_000_000, am.config.btc_receive_address)
    am.orderbook.add_my_offer(SwapOffer(
        offer_id=swap.swap_id, mars_amount_sat=mars * COIN, btc_amount_sat=10_000, rate=1e-6,
        maker_pubkey=swap.my_pubkey, payment_hash160=swap.payment_hash160, mars_htlc_address='',
        mars_htlc_script='', mars_locktime=swap.mars_locktime, expires_at=time.time() + 900))
    return swap


def test_offers_are_withdrawn_while_prices_disagree(live_maker, monkeypatch):
    am = live_maker
    posted, taken = post(am), post(am)
    relay = am.engine.network.interface
    relay.acceptances[taken.swap_id] = {'taker_pubkey': '02' + '11' * 32}
    am.market.market.problem = 'price sources disagree by more than 15%'
    called = []

    async def refresh(self):
        called.append(1)
    monkeypatch.setattr(maker.AutoMaker, 'create_offers', refresh)
    asyncio.run(am.create_offers())
    assert called == [] and am.paused.startswith('price sources disagree')
    assert relay.cancelled == [posted.swap_id]
    assert am.engine.get_swap(posted.swap_id).state == 'expired'
    assert am.engine.get_swap(taken.swap_id).state == 'created'      # the worker's now
    assert am.last_refresh is not None                              # a pause is not a stall
    am.market.market.problem = None
    asyncio.run(am.create_offers())
    assert called == [1] and am.paused is None


def test_a_jump_between_refreshes_withdraws_offers_at_once(live_maker):
    am = live_maker
    posted = post(am)
    asyncio.run(am.guard_offers())
    assert am.engine.network.interface.cancelled == []
    am.market.market.problem = 'the price moved more than 10% within 15 min'
    asyncio.run(am.guard_offers())
    assert am.engine.network.interface.cancelled == [posted.swap_id]
    assert am.orderbook.get_my_offers() == []


# ---------------------------------------------------------------- offers worth claiming

def test_the_claim_size_estimate_covers_real_claims():
    from electrum_mars.util import bfh
    from atomicswapd.engine import build_btc_claim, tx_vsize
    from swapfakes import maker_swap
    for payout in ('bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq',
                   'bc1p5d7rjq7g6rdk2yhzks9smlaqtedr4dekq08ge8ztwac72sfr9rusxg3297'):
        s = maker_swap(btc=100_000)
        tx = build_btc_claim(txid='ab' * 32, vout=0, value=100_000,
                             witness_script=bfh(s.btc_htlc_script), preimage=bfh(s.preimage),
                             privkey=bfh(s.my_privkey), destination=payout, fee_sat=1_000)
        assert tx_vsize(tx.serialize()) <= policy.CLAIM_VSIZE


def test_offers_too_small_to_claim_are_skipped_while_fees_are_high(live_maker):
    am = live_maker
    am.cfg.maker.offer_ladder_mars = [10, 100, 1000]
    am.cfg.maker.fee_percent = 0
    am.cfg.maker.tier_premium_percent = 0
    am.engine.wallet.confirmed = 100_000 * COIN
    am.stats.last_rate_mars_btc = 1e-6           # 10 MARS = 1,000 sat; 1,000 MARS = 100,000 sat
    am.market.market.btc_fee_fast = 2            # claim ~300 sat
    assert am.calculate_offer_sizes() == [100 * COIN, 1000 * COIN]
    am.market.market.btc_fee_fast = 50           # claim ~7,500 sat
    assert am.calculate_offer_sizes() == [1000 * COIN]
    am.market.market.btc_fee_fast = None         # unknown: nothing is worth the risk
    assert am.calculate_offer_sizes() == []
    plan = policy.plan_offers(market_rate=1e-6, inventory_sat=100_000 * COIN, locked_sat=0,
                              daily_remaining_sat=10_000 * COIN, competing_rates=[],
                              maker=am.cfg.maker, btc_fee_rate=50)
    assert [p.mars_sat for p in plan] == [1000 * COIN]


def test_posted_offers_are_withdrawn_when_fees_rise(live_maker):
    am = live_maker
    small, big = post(am, mars=10), post(am, mars=1000)
    am.orderbook._my_offers[big.swap_id].btc_amount_sat = 1_000_000
    asyncio.run(am.guard_offers())
    assert am.engine.network.interface.cancelled == []
    am.market.market.btc_fee_fast = 30                  # 4,500 sat to claim 10,000
    asyncio.run(am.guard_offers())
    assert am.engine.network.interface.cancelled == [small.swap_id]
    assert [o.offer_id for o in am.orderbook.get_my_offers()] == [big.swap_id]
    assert am.paused is None
