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


async def no_dns(host, port):
    return []


def worker_for(engine, cfg, resolver=no_dns):
    from atomicswapd.maker import RelayAllowlist
    return GuardedSwapWorker(engine, cfg, None, relays=RelayAllowlist(cfg.servers, resolver))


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


# ---------------------------------------------------------------- H1: claim timing

from atomicswapd import engine as engine_mod, policy          # noqa: E402
from swapfakes import BTC_HEIGHT, MARS_HEIGHT, raw_tx, tx_vsize, witness_items  # noqa: E402
from electrum_mars.transaction import Transaction             # noqa: E402


def locked(engine, blocks_left=20, btc=500_000, value=None, **kw):
    """A swap whose BTC lock has confirmed, ``blocks_left`` before the buyer's refund."""
    swap = maker_swap(state='mars_locked', btc=btc, btc_locktime=BTC_HEIGHT + blocks_left, **kw)
    engine.db.save(swap)
    engine.btc_monitor.fund(swap.btc_htlc_address, value or btc)
    run(engine.record_btc_funding(swap.swap_id, run(engine.btc_monitor.check_htlc_funded(
        swap.btc_htlc_address, btc))))
    return engine.get_swap(swap.swap_id)


def claims(engine, swap):
    return engine.extras.get(swap.swap_id).get('btc_claims') or []


def test_no_claim_with_fewer_than_12_blocks_left(engine, cfg):
    w = worker_for(engine, cfg)
    late = locked(engine, blocks_left=11)
    run(w._advance_maker(late))
    assert engine.btc_monitor.broadcasts == [] and claims(engine, late) == []
    on_time = locked(engine, blocks_left=12)
    run(w._advance_maker(on_time))
    assert len(claims(engine, on_time)) == 1


def test_acceptances_need_16_blocks(engine, cfg):
    w = worker_for(engine, cfg)
    swap = maker_swap(state='created', mars_locktime=MARS_HEIGHT + 480)
    ok = w._acceptance_problem(swap, {'btc_locktime': BTC_HEIGHT + 16}, BTC_HEIGHT, MARS_HEIGHT)
    short = w._acceptance_problem(swap, {'btc_locktime': BTC_HEIGHT + 15}, BTC_HEIGHT, MARS_HEIGHT)
    assert ok is None
    assert short and '15 Bitcoin blocks' in short


def test_claim_pays_the_fastest_fee_and_signals_rbf(engine, cfg):
    engine.btc_monitor.fast = 40
    swap = locked(engine)
    run(worker_for(engine, cfg)._advance_maker(swap))
    raw = engine.btc_monitor.broadcasts[-1]
    tx = Transaction(raw)
    assert tx.inputs()[0].nsequence == 0xfffffffd
    fee = 500_000 - tx.outputs()[0].value
    assert 40 <= fee / tx_vsize(raw) <= 41
    assert witness_items(raw)[1] == bfh(swap.preimage)
    assert signature_valid(raw, 0, 500_000, bfh(swap.btc_htlc_script), bfh(swap.my_pubkey))
    # Not done: the swap waits for the claim to confirm.
    assert engine.get_swap(swap.swap_id).state == 'btc_locked'


def test_claim_fee_rises_every_block_until_it_confirms(engine, cfg):
    btc, w = engine.btc_monitor, worker_for(engine, cfg)
    swap = locked(engine)
    run(w._advance_maker(swap))
    run(w._advance_maker(swap))                 # same block: nothing new
    assert len(claims(engine, swap)) == 1
    btc.mine()                                  # a block without our claim
    run(w._advance_maker(swap))
    c = claims(engine, swap)
    assert len(c) == 2 and c[1]['fee'] >= c[0]['fee'] * 1.25
    assert {Transaction(x['raw']).inputs()[0].prevout.txid.hex() for x in c} == {swap.btc_funding_txid}
    assert btc.spends[(swap.btc_funding_txid, 0)] == c[1]['txid']   # replaced
    btc.mine(c[1]['txid'])
    for _ in range(5):
        run(w._advance_maker(engine.get_swap(swap.swap_id)))
        assert engine.get_swap(swap.swap_id).state == 'btc_locked'
        btc.mine()
    run(w._advance_maker(engine.get_swap(swap.swap_id)))     # 6 confirmations
    done = engine.get_swap(swap.swap_id)
    assert done.state == 'btc_claimed' and done.btc_claim_txid == c[1]['txid']
    assert len(claims(engine, swap)) == 2


def test_claim_fee_is_capped_at_half_the_amount(engine, cfg):
    btc = engine.btc_monitor
    btc.fast = 2_000
    swap = locked(engine, btc=200_000)
    w = worker_for(engine, cfg)
    for _ in range(3):
        run(w._advance_maker(swap))
        btc.mine()
    assert max(c['fee'] for c in claims(engine, swap)) <= 100_000


def test_a_conflicting_spend_is_alerted_and_outbid(engine, cfg):
    raised = []
    engine.alert = lambda kind, text, **kw: raised.append(kind)
    btc, w = engine.btc_monitor, worker_for(engine, cfg)
    swap = locked(engine, blocks_left=13)
    run(w._advance_maker(swap))
    ours = claims(engine, swap)[0]
    # The buyer's refund replaces our claim, paying more.
    refund = raw_tx([(400_000, b'\x00\x14' + bytes(20))], inputs=[(swap.btc_funding_txid, 0)])
    refund_id = btc.add(refund, fee=100_000)
    run(w._advance_maker(swap))
    assert raised == ['claim_conflict']
    c = claims(engine, swap)
    assert len(c) == 2 and c[1]['rate'] > 100_000 / tx_vsize(refund) > ours['rate']
    assert btc.spends[(swap.btc_funding_txid, 0)] == c[1]['txid']
    # Replaced again by the refund, which then confirms: we lost the BTC.
    btc.add(refund)
    btc.mine(refund_id)
    run(w._advance_maker(engine.get_swap(swap.swap_id)))
    s = engine.get_swap(swap.swap_id)
    assert raised == ['claim_conflict', 'claim_lost']
    assert s.state == 'btc_locked' and 'claim lost' in s.error_msg
    sent = len(btc.broadcasts)
    run(w._advance_maker(s))
    assert len(btc.broadcasts) == sent       # no more claims


def test_mars_is_not_taken_back_once_our_claim_confirmed(engine, cfg):
    btc, net, w = engine.btc_monitor, engine.network, worker_for(engine, cfg)
    swap = locked(engine)
    lock = net.fund(swap.mars_htlc_address, swap.mars_amount_sat, height=1)
    s = engine.get_swap(swap.swap_id)
    s.mars_funding_txid = lock
    engine.db.save(s)
    run(w._advance_maker(s))
    btc.mine(claims(engine, swap)[0]['txid'])
    net.height = swap.mars_locktime                 # the MARS timeout, claim 1 deep
    run(w._tick())
    assert net.broadcasts == []                     # no MARS refund
    assert engine.get_swap(swap.swap_id).state == 'btc_locked'


# ---------------------------------------------------------------- M2: exposure, relays, expiry

def test_the_exposure_cap_holds_right_before_funding(engine, cfg, signer):
    """Two acceptances that each passed alone must not both lock MARS."""
    engine.wallet.confirmed = 10_000 * COIN
    a, b = accepted(engine, mars=2_500 * COIN), accepted(engine, mars=2_500 * COIN)
    run(worker_for(engine, cfg)._tick())
    states = sorted(engine.get_swap(s.swap_id).state for s in (a, b))
    assert states == ['failed', 'mars_locked'] and len(signer) == 1
    failed = next(engine.get_swap(s.swap_id) for s in (a, b)
                  if engine.get_swap(s.swap_id).state == 'failed')
    assert 'cap 30%' in failed.error_msg


def test_the_daily_limit_holds_right_before_funding(engine, cfg, signer):
    cfg.maker.daily_limit_mars = 3_000
    earlier = maker_swap(state='btc_claimed', mars=2_000 * COIN, mars_funding_txid='aa' * 32)
    engine.db.save(earlier)
    late = accepted(engine, mars=1_500 * COIN)
    run(worker_for(engine, cfg)._tick())
    s = engine.get_swap(late.swap_id)
    assert s.state == 'failed' and 'daily limit' in s.error_msg and signer == []


def test_no_lock_once_the_buyer_could_no_longer_pay_in_time(engine, cfg, signer):
    swap = accepted(engine, btc_locktime=BTC_HEIGHT + 15)
    run(worker_for(engine, cfg)._tick())
    assert engine.get_swap(swap.swap_id).state == 'failed' and signer == []


def offer(engine, cfg):
    swap = maker_swap(state='created', peer_pubkey=None)
    engine.db.save(swap)
    engine.extras.update(swap.swap_id, offer_expires_at=swap.created_at + 900)
    return engine.get_swap(swap.swap_id)


def test_acceptances_only_from_the_configured_relays(engine, cfg):
    swap = offer(engine, cfg)
    peer = engine.network.add_interface('203.0.113.9')        # found through peer discovery
    peer.acceptances[swap.swap_id] = {'taker_pubkey': '02' + '11' * 32, 'taker_tag': 'x'}
    w = worker_for(engine, cfg)
    assert run(w._check_for_acceptance(swap)) is None

    async def dns(host, port):
        return ['161.35.136.251'] if host == 'electrum.marscoin.org' else []
    by_ip = engine.network.add_interface('161.35.136.251')    # Electrum-Mars names it by IP
    by_ip.acceptances[swap.swap_id] = {'taker_pubkey': '02' + '22' * 32, 'taker_tag': 'y'}
    got = run(worker_for(engine, cfg, dns)._check_for_acceptance(swap))
    assert got['taker_pubkey'] == '02' + '22' * 32


def test_acceptances_after_the_offer_expired_are_refused(engine, cfg):
    swap = offer(engine, cfg)
    expires = swap.created_at + 900
    relay = engine.network.interface
    relay.acceptances[swap.swap_id] = {'taker_pubkey': '02' + '11' * 32, 'accepted_at': expires + 120}
    assert run(worker_for(engine, cfg)._check_for_acceptance(swap)) is None
    relay.acceptances[swap.swap_id]['accepted_at'] = expires - 10
    assert run(worker_for(engine, cfg)._check_for_acceptance(swap)) is not None


def test_an_acceptance_without_a_time_counts_from_when_we_first_saw_it(engine, cfg, monkeypatch):
    from atomicswapd import maker as maker_mod
    swap = offer(engine, cfg)
    engine.network.interface.acceptances[swap.swap_id] = {'taker_pubkey': '02' + '11' * 32}
    monkeypatch.setattr(maker_mod.time, 'time', lambda: swap.created_at + 900 + 300)
    assert run(worker_for(engine, cfg)._check_for_acceptance(swap)) is None


# ---------------------------------------------------------------- M3: griefing

def acceptance_test_worker(engine, cfg, monkeypatch, acceptance):
    from atomicswapd import maker as maker_mod

    async def query(self, s):
        return dict(acceptance)
    monkeypatch.setattr(maker_mod.GuardedSwapWorker, '_query_acceptance', query)
    return worker_for(engine, cfg)


def test_one_unpaid_lock_per_buyer_even_with_room_for_more_swaps(engine, cfg, monkeypatch):
    cfg.maker.max_pending_per_taker = 3
    w = acceptance_test_worker(engine, cfg, monkeypatch, {'taker_pubkey': '02' + '11' * 32,
                                                           'taker_tag': 'A'})
    unpaid = maker_swap(state='mars_locked', mars_funding_txid='aa' * 32)
    engine.db.save(unpaid)
    w.tags.set(unpaid.swap_id, 'A')
    assert run(w._check_for_acceptance(offer(engine, cfg))) is None
    # Once that buyer has paid, another swap is fine.
    unpaid.btc_funding_txid = 'bb' * 32
    unpaid.state = 'btc_locked'
    engine.db.save(unpaid)
    assert run(w._check_for_acceptance(offer(engine, cfg))) is not None


def test_acceptances_without_a_tag_share_one_allowance(engine, cfg, monkeypatch):
    w = acceptance_test_worker(engine, cfg, monkeypatch, {'taker_pubkey': '02' + '11' * 32})
    first = offer(engine, cfg)
    assert run(w._check_for_acceptance(first)) is not None
    s = engine.get_swap(first.swap_id)
    s.peer_pubkey, s.state = '02' + '11' * 32, 'mars_locked'
    engine.db.save(s)
    assert run(w._check_for_acceptance(offer(engine, cfg))) is None


def test_an_unpaid_lock_is_reported_when_the_pay_window_closes(engine, cfg):
    btc, relay = engine.btc_monitor, engine.network.interface
    swap = maker_swap(state='mars_locked', btc_locktime=BTC_HEIGHT + 16, mars_funding_txid='aa' * 32)
    engine.db.save(swap)
    w = worker_for(engine, cfg)
    run(w._advance_maker(swap))
    assert relay.reported == []                     # 16 blocks left: still time to pay
    btc.mine()
    run(w._advance_maker(swap))
    assert relay.reported == [swap.swap_id]         # 15 left: hours before the MARS timeout
    run(w._advance_maker(swap))
    engine.network.height = swap.mars_locktime
    run(w._tick())                                  # refund time: no second report
    assert relay.reported == [swap.swap_id]


def test_a_buyer_who_paid_is_not_reported(engine, cfg):
    btc, relay = engine.btc_monitor, engine.network.interface
    swap = maker_swap(state='mars_locked', btc_locktime=BTC_HEIGHT + 15, mars_funding_txid='aa' * 32)
    engine.db.save(swap)
    btc.fund(swap.btc_htlc_address, swap.btc_amount_sat, confirmations=0)   # in the mempool
    run(worker_for(engine, cfg)._advance_maker(swap))
    btc.down = True
    run(worker_for(engine, cfg)._advance_maker(swap))
    assert relay.reported == []
