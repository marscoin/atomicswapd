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


# ---------------------------------------------------------------- H2: one lock per swap

@pytest.fixture
def signer(monkeypatch):
    """Stands in for the wallet's coin selection and signing: every call
    signs a new, different funding transaction."""
    from electrum_mars import bitcoin
    from electrum_mars.transaction import Transaction
    from atomicswapd import engine as engine_mod
    from swapfakes import raw_tx
    calls = []

    def create_funding_tx(wallet, address, amount, fee=None, password=None):
        change = bfh(bitcoin.address_to_script(wallet.get_receiving_address()))
        tx = Transaction(raw_tx([(5 * COIN, change), (amount, bfh(bitcoin.address_to_script(address)))]))
        calls.append(tx.txid())
        return tx
    monkeypatch.setattr(engine_mod, 'create_funding_tx', create_funding_tx)
    return calls


def accepted(engine, **kw):
    """A swap a buyer accepted, ready to be funded."""
    swap = maker_swap(state='created', **kw)
    engine.db.save(swap)
    return swap


def test_a_broadcast_error_after_the_lock_went_out_never_locks_twice(engine, cfg, signer):
    swap = accepted(engine)
    engine.network.fail, engine.network.fail_after_sending = 1, True
    w = worker_for(engine, cfg)
    run(w._tick())                  # times out, but the tx reached the server
    run(w._tick())
    run(w._tick())
    assert len(signer) == 1
    s = engine.get_swap(swap.swap_id)
    assert s.state == 'mars_locked' and s.mars_funding_txid == signer[0]
    assert s.mars_funding_vout == 1
    assert {txid_of(r) for r in engine.network.broadcasts} == {signer[0]}


def test_a_failed_broadcast_resends_the_same_transaction(engine, cfg, signer):
    swap = accepted(engine)
    engine.network.fail = 2         # lost twice
    w = worker_for(engine, cfg)
    for _ in range(4):
        run(w._tick())
    assert len(signer) == 1
    assert [txid_of(r) for r in engine.network.broadcasts] == [signer[0]] * 3
    assert signer[0] in engine.network.txs
    assert signer[0] in engine.wallet.local       # its coins are spoken for
    assert engine.extras.get(swap.swap_id)['mars_funding_seen'] is True


def test_no_funding_where_the_contract_already_holds_mars(engine, cfg, signer):
    swap = accepted(engine)
    earlier = engine.network.fund(swap.mars_htlc_address, swap.mars_amount_sat)
    run(worker_for(engine, cfg)._tick())
    assert signer == []
    s = engine.get_swap(swap.swap_id)
    assert s.state == 'mars_locked' and s.mars_funding_txid == earlier


def test_no_funding_while_the_server_cannot_say_what_the_contract_holds(engine, cfg, signer):
    swap = accepted(engine)
    engine.network.index_down = True
    run(worker_for(engine, cfg)._tick())
    assert signer == []
    assert engine.get_swap(swap.swap_id).state == 'created'


def test_refund_takes_back_every_output_at_the_contract(engine, cfg):
    swap = maker_swap(state='mars_locked', mars=100 * COIN)
    first = engine.network.fund(swap.mars_htlc_address, 100 * COIN, height=1)
    second = engine.network.fund(swap.mars_htlc_address, 100 * COIN + 7, height=2)
    swap.mars_funding_txid = first
    engine.db.save(swap)
    engine.network.height = swap.mars_locktime
    run(worker_for(engine, cfg)._tick())            # expired: refund
    refunds = engine.network.broadcasts
    assert len(refunds) == 2
    spent = {}
    from electrum_mars.transaction import Transaction
    for raw in refunds:
        txin = Transaction(raw).inputs()[0]
        spent[txin.prevout.txid.hex()] = raw
    assert set(spent) == {first, second}
    script, pub = bfh(swap.mars_htlc_script), bfh(swap.my_pubkey)
    assert signature_valid(spent[first], 0, 100 * COIN, script, pub)
    assert signature_valid(spent[second], 0, 100 * COIN + 7, script, pub)
    s = engine.get_swap(swap.swap_id)
    assert s.state == 'mars_refunded'
    assert sorted(engine.extras.get(swap.swap_id)['mars_refunds']) == sorted(map(txid_of, refunds))


def test_a_lock_that_never_went_out_frees_its_coins_at_the_timeout(engine, cfg, signer):
    swap = accepted(engine)
    engine.network.fail = 10**6     # the servers never take it
    w = worker_for(engine, cfg)
    run(w._tick())
    assert engine.get_swap(swap.swap_id).state == 'mars_locked'
    engine.network.height = swap.mars_locktime
    engine.network.fail = 0
    engine.network.broadcast_transaction = None     # must not send anything now
    run(w._tick())
    s = engine.get_swap(swap.swap_id)
    assert s.state == 'failed' and 'never reached' in s.error_msg
    assert signer[0] not in engine.wallet.local
