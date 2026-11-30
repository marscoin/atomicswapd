"""The maker's swap engine and worker, on real transactions over fake networks."""

import asyncio

import pytest

from electrum_mars.plugins.atomic_swap.swap_engine import SwapEngine
from electrum_mars.util import bfh

from atomicswapd.config import Config, Maker
from atomicswapd.engine import MakerSwapEngine
from atomicswapd.maker import GuardedSwapWorker

from swapfakes import (COIN, FakeBtc, FakeNetwork, FakeWallet, maker_swap,
                       signature_valid, txid_of)

run = asyncio.run


@pytest.fixture
def cfg(tmp_path):
    c = Config(data_dir=str(tmp_path), maker=Maker(btc_receive_address='bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq'))
    (tmp_path / 'electrum' / 'atomic_swaps').mkdir(parents=True)
    return c


@pytest.fixture
def engine(cfg):
    e = MakerSwapEngine(FakeWallet(), FakeNetwork(), cfg.swaps_dir)
    e.btc_monitor = FakeBtc()
    return e


def worker_for(engine, cfg):
    return GuardedSwapWorker(engine, cfg, None)


# ---------------------------------------------------------------- C3: sign the real amount

def test_claim_signs_what_the_buyer_really_locked(engine, cfg):
    """A buyer who overpays by 1 sat must not make the claim invalid."""
    swap = maker_swap(state='mars_locked', btc=50_000)
    engine.db.save(swap)
    engine.btc_monitor.fund(swap.btc_htlc_address, 50_001)
    run(worker_for(engine, cfg)._advance_maker(engine.get_swap(swap.swap_id)))
    locked = engine.get_swap(swap.swap_id)
    assert locked.state == 'btc_locked'
    assert engine.extras.get(swap.swap_id)['btc_funding_value'] == 50_001

    raw = run(engine.claim_btc(swap.swap_id))
    script, maker_pub = bfh(swap.btc_htlc_script), bfh(swap.my_pubkey)
    assert signature_valid(raw, 0, 50_001, script, maker_pub)

    # Electrum-Mars's own claim signs the offer's amount: invalid on chain.
    engine.btc_monitor.spends.clear()
    old = run(SwapEngine.claim_btc(engine, swap.swap_id))
    assert not signature_valid(old, 0, 50_001, script, maker_pub)


def test_a_btc_lock_that_does_not_pay_the_contract_is_not_recorded(engine, cfg):
    """mempool.space says the contract is paid; the transaction says otherwise."""
    swap = maker_swap(state='mars_locked', btc=50_000)
    engine.db.save(swap)
    other = engine.btc_monitor.fund('bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq', 90_000)

    async def lying(address, amount, min_confirmations=1):
        return {'txid': other, 'vout': 0, 'value': 90_000, 'confirmations': 3}
    engine.btc_monitor.check_htlc_funded = lying
    run(worker_for(engine, cfg)._advance_maker(engine.get_swap(swap.swap_id)))
    assert engine.get_swap(swap.swap_id).state == 'mars_locked'


def test_mars_refund_signs_the_amount_in_the_lock(engine):
    swap = maker_swap(state='mars_locked', mars=100 * COIN)
    funding = engine.network.fund(swap.mars_htlc_address, 100 * COIN + 1, height=1)
    swap.mars_funding_txid, swap.mars_funding_vout = funding, 0
    engine.db.save(swap)
    engine.network.height = swap.mars_locktime
    run(engine.refund_mars_htlc(swap.swap_id))
    raw = engine.network.broadcasts[-1]
    assert signature_valid(raw, 0, 100 * COIN + 1, bfh(swap.mars_htlc_script), bfh(swap.my_pubkey))
    assert engine.get_swap(swap.swap_id).state == 'mars_refunded'
