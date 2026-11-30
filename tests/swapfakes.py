"""Offline stand-ins for Bitcoin, Marscoin and the hot wallet.

The transactions, contracts and signatures are real (built with
Electrum-Mars); only the networks are fake. Used by the engine and worker
tests.
"""

import os
import threading
import time
from types import SimpleNamespace

from electrum_mars import bitcoin, ecc, keystore
from electrum_mars.atomic_swap_htlc import (
    Chain, _parse_witness, btc_address_to_scriptpubkey, create_htlc_script,
    htlc_to_p2wsh_address)
from electrum_mars.bip32 import BIP32Node
from electrum_mars.crypto import hash_160, sha256d
from electrum_mars.plugins.atomic_swap.swap_engine import SwapData
from electrum_mars.transaction import PartialTransaction, Transaction
from electrum_mars.util import bfh

COIN = 100_000_000
PAYOUT = 'bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq'
MARS_HEIGHT = 3_000_000
BTC_HEIGHT = 900_000


def keypair():
    priv = os.urandom(32)
    return priv, ecc.ECPrivkey(priv).get_public_key_bytes(compressed=True)


def mars_address() -> str:
    return bitcoin.pubkey_to_address('p2wpkh', keypair()[1].hex())


def _var_int(n: int) -> bytes:
    return bfh(bitcoin.var_int(n))


def raw_tx(outputs, inputs=None) -> str:
    """A complete legacy-format transaction. ``outputs`` are
    (value, scriptpubkey) pairs; ``inputs`` are (txid, vout) pairs
    (default: one random outpoint)."""
    inputs = inputs or [(os.urandom(32).hex(), 0)]
    s = (2).to_bytes(4, 'little') + _var_int(len(inputs))
    for txid, vout in inputs:
        s += bfh(txid)[::-1] + vout.to_bytes(4, 'little') + b'\x00' + (0xffffffff).to_bytes(4, 'little')
    s += _var_int(len(outputs))
    for value, spk in outputs:
        s += value.to_bytes(8, 'little') + _var_int(len(spk)) + spk
    s += (0).to_bytes(4, 'little')
    return s.hex()


def txid_of(raw: str) -> str:
    return Transaction(raw).txid()


def witness_items(raw: str, index: int = 0) -> list:
    return _parse_witness(Transaction(raw).inputs()[index].witness)


def signature_valid(raw: str, index: int, value: int, witness_script: bytes, pubkey: bytes) -> bool:
    """Does input ``index`` of ``raw`` carry a valid signature by ``pubkey``
    for a P2WSH output of ``value`` sat? (BIP143 commits to the value.)"""
    tx = PartialTransaction.from_tx(Transaction(raw))
    txin = tx.inputs()[index]
    txin._trusted_value_sats = value
    txin.script_type = 'p2wsh'
    txin.witness_script = witness_script
    der = witness_items(raw, index)[0][:-1]
    digest = sha256d(bfh(tx.serialize_preimage(index)))
    try:
        return ecc.ECPubkey(pubkey).verify_message_hash(ecc.sig_string_from_der_sig(der), digest)
    except Exception:
        return False


def tx_fee(raw: str, input_values) -> int:
    return sum(input_values) - sum(o.value for o in Transaction(raw).outputs())


def tx_vsize(raw: str) -> int:
    full = len(raw) // 2
    stripped = len(Transaction(raw).serialize_to_network(force_legacy=True)) // 2
    weight = stripped * 3 + full
    return (weight + 3) // 4


# ---------------------------------------------------------------- swaps

def maker_swap(swap_id=None, state='btc_locked', mars=100 * COIN, btc=50_000,
               btc_locktime=None, mars_locktime=None, legacy_keys=True, **kw):
    """A maker swap with real contracts on both chains."""
    maker_priv, maker_pub = keypair()
    _, taker_pub = keypair()
    preimage = os.urandom(32)
    h = hash_160(preimage)
    mars_locktime = mars_locktime or MARS_HEIGHT + 480
    btc_locktime = btc_locktime or BTC_HEIGHT + 24
    mars_script = create_htlc_script(h, taker_pub, maker_pub, mars_locktime)
    btc_script = create_htlc_script(h, maker_pub, taker_pub, btc_locktime)
    fields = dict(
        swap_id=swap_id or os.urandom(16).hex(), role='maker', state=state,
        mars_amount_sat=mars, btc_amount_sat=btc, rate=btc / mars,
        payment_hash160=h.hex(), my_pubkey=maker_pub.hex(), peer_pubkey=taker_pub.hex(),
        mars_htlc_script=mars_script.hex(),
        mars_htlc_address=htlc_to_p2wsh_address(mars_script, Chain.MARS),
        mars_locktime=mars_locktime,
        btc_htlc_script=btc_script.hex(),
        btc_htlc_address=htlc_to_p2wsh_address(btc_script, Chain.BTC),
        btc_locktime=btc_locktime, btc_receive_address=PAYOUT,
        created_at=time.time())
    if legacy_keys:
        fields.update(preimage=preimage.hex(), my_privkey=maker_priv.hex())
    fields.update(kw)
    swap = SwapData(**fields)
    swap._test_preimage = preimage
    swap._test_privkey = maker_priv
    return swap


# ---------------------------------------------------------------- Bitcoin

class FakeBtc:
    """mempool.space as the maker's Bitcoin monitor sees it."""

    def __init__(self, height=BTC_HEIGHT, fast=10):
        self.height = height
        self.fast = fast
        self.half_hour = fast
        self.txs = {}          # txid -> raw
        self.fees = {}         # txid -> fee (sat), when known
        self.confirmed = {}    # txid -> block height
        self.spends = {}       # (txid, vout) -> spending txid
        self.broadcasts = []
        self.refuse = False
        self.down = False

    def add(self, raw, confirmed_at=None, fee=None) -> str:
        txid = txid_of(raw)
        self.txs[txid] = raw
        if fee is not None:
            self.fees[txid] = fee
        for txin in Transaction(raw).inputs():
            self.spends[(txin.prevout.txid.hex(), txin.prevout.out_idx)] = txid
        if confirmed_at is not None:
            self.confirmed[txid] = confirmed_at
        return txid

    def fund(self, address, value, confirmations=1) -> str:
        spk = btc_address_to_scriptpubkey(address)
        at = self.height - confirmations + 1 if confirmations else None
        return self.add(raw_tx([(value, spk)]), confirmed_at=at)

    def mine(self, *txids):
        self.height += 1
        for t in txids:
            self.confirmed[t] = self.height

    async def get_block_height(self):
        return None if self.down else self.height

    async def get_fee_rate(self):
        return self.half_hour

    async def get_fast_fee_rate(self):
        return None if self.down else self.fast

    async def get_tx_hex(self, txid):
        return None if self.down else self.txs.get(txid)

    async def get_tx_info(self, txid):
        raw = self.txs.get(txid)
        if raw is None or self.down:
            return None
        weight = tx_vsize(raw) * 4
        return {'txid': txid, 'fee': self.fees.get(txid), 'weight': weight}

    async def check_htlc_funded(self, address, amount, min_confirmations=1):
        if self.down:
            return None
        spk = btc_address_to_scriptpubkey(address)
        for txid, raw in self.txs.items():
            for i, o in enumerate(Transaction(raw).outputs()):
                if bytes(o.scriptpubkey) != spk or (txid, i) in self.spends or o.value < amount:
                    continue
                conf = self.height - self.confirmed[txid] + 1 if txid in self.confirmed else 0
                if conf >= min_confirmations:
                    return {'txid': txid, 'vout': i, 'value': o.value, 'confirmations': conf}
        return None

    async def address_paid(self, address, amount):
        if self.down:
            return None
        return bool(await self.check_htlc_funded(address, amount, min_confirmations=0))

    async def get_outspend(self, txid, vout):
        if self.down:
            return None
        spender = self.spends.get((txid, vout))
        if not spender:
            return {'spent': False}
        status = {'confirmed': spender in self.confirmed}
        if spender in self.confirmed:
            status['block_height'] = self.confirmed[spender]
        return {'spent': True, 'txid': spender, 'vin': 0, 'status': status}

    async def broadcast_tx(self, raw):
        self.broadcasts.append(raw)
        if self.refuse or self.down:
            return None
        txid = txid_of(raw)
        for txin in Transaction(raw).inputs():
            old = self.spends.get((txin.prevout.txid.hex(), txin.prevout.out_idx))
            if old in self.confirmed:
                return None             # conflicts with a confirmed spend
        return self.add(raw)


# ---------------------------------------------------------------- Marscoin

class FakeInterface:
    def __init__(self, network, host, port=50002):
        self.network = network
        self.server = SimpleNamespace(host=host, port=port)
        self.acceptances = {}
        self.reported = []
        self.cancelled = []
        self.session = SimpleNamespace(send_request=self.send_request)

    async def send_request(self, method, params=None, timeout=None):
        net = self.network
        if method == 'blockchain.scripthash.listunspent':
            return net.listunspent(params[0])
        if method == 'blockchain.scripthash.get_history':
            return net.history(params[0])
        if method == 'blockchain.scripthash.repair':
            return []
        if method == 'atomicswap.get_acceptance':
            return self.acceptances.get(params[0])
        if method == 'atomicswap.report_abandoned':
            self.reported.append(params[0])
            return True
        if method == 'atomicswap.cancel_offer':
            self.cancelled.append(params[0])
            return True
        raise Exception(f'unexpected request {method}')


class FakeNetwork:
    """Electrum-Mars's Network as the swap engine uses it."""

    def __init__(self, height=MARS_HEIGHT):
        self.height = height
        self.txs = {}            # txid -> raw
        self.heights = {}        # txid -> height (0 = mempool)
        self.spends = {}         # (txid, vout) -> spending txid
        self.broadcasts = []
        self.fail = 0            # broadcasts to fail
        self.fail_after_sending = False   # ...after the tx went out anyway
        self.index_down = False
        self.interfaces_lock = threading.Lock()
        self.interface = FakeInterface(self, 'electrum.marscoin.org')
        self.interfaces = {('electrum.marscoin.org', 50002): self.interface}

    def add_interface(self, host, port=50002) -> FakeInterface:
        iface = FakeInterface(self, host, port)
        self.interfaces[(host, port)] = iface
        return iface

    def add(self, raw, height=0) -> str:
        txid = txid_of(raw)
        self.txs[txid] = raw
        self.heights[txid] = height
        for txin in Transaction(raw).inputs():
            self.spends[(txin.prevout.txid.hex(), txin.prevout.out_idx)] = txid
        return txid

    def fund(self, address, value, height=None) -> str:
        spk = bfh(bitcoin.address_to_script(address))
        return self.add(raw_tx([(value, spk)]), self.height if height is None else height)

    def get_local_height(self):
        return self.height

    def blockchain(self):
        return SimpleNamespace(height=lambda: self.height)

    def _outputs_for(self, scripthash):
        for txid, raw in self.txs.items():
            for i, o in enumerate(Transaction(raw).outputs()):
                if bitcoin.script_to_scripthash(bytes(o.scriptpubkey).hex()) == scripthash:
                    yield txid, i, o.value

    def listunspent(self, scripthash):
        if self.index_down:
            raise Exception('server busy')
        return [{'tx_hash': t, 'tx_pos': i, 'value': v, 'height': self.heights[t]}
                for t, i, v in self._outputs_for(scripthash) if (t, i) not in self.spends]

    def history(self, scripthash):
        if self.index_down:
            raise Exception('server busy')
        seen = {}
        for t, i, v in self._outputs_for(scripthash):
            seen[t] = self.heights[t]
            spender = self.spends.get((t, i))
            if spender:
                seen[spender] = self.heights[spender]
        return [{'tx_hash': t, 'height': h} for t, h in seen.items()]

    async def broadcast_transaction(self, tx, timeout=None):
        raw = tx.serialize()
        self.broadcasts.append(raw)
        if self.fail:
            self.fail -= 1
            if self.fail_after_sending:
                self.add(raw)
            raise Exception('request timed out')
        self.add(raw)

    async def get_transaction(self, txid, timeout=None):
        if txid not in self.txs:
            raise Exception('No such mempool or blockchain transaction')
        return self.txs[txid]


class FakeWallet:
    """The hot wallet: a balance, an address and a BIP32 keystore."""

    def __init__(self, confirmed=10_000 * COIN, password=None):
        self.confirmed = confirmed
        self.address = mars_address()
        self.local = {}
        self.keystore = keystore.from_xprv(
            BIP32Node.from_rootseed(os.urandom(32), xtype='p2wpkh').to_xprv())
        if password:
            self.keystore.update_password(None, password)
        self.db = SimpleNamespace(get_transaction=lambda txid: self.local.get(txid),
                                  add_transaction=lambda txid, tx: self.local.__setitem__(txid, tx))

    def get_balance(self):
        return self.confirmed, 0, 0

    def get_receiving_address(self):
        return self.address

    def add_transaction(self, tx):
        self.local[tx.txid()] = tx
        return True

    def remove_transaction(self, txid):
        self.local.pop(txid, None)
