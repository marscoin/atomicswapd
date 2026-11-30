"""The swap engine the maker runs: Electrum-Mars's, with the maker's rules.

The protocol is Electrum-Mars's own (electrum_mars/plugins/atomic_swap).
This subclass changes how the maker side handles money:

* every transaction signs the amount really in the contract it spends,
  read from the funding transaction itself, never the offer's amount.

What the maker needs to remember beyond Electrum-Mars's SwapData lives in
its own table of the same database file, so one backup covers both.
"""

import contextlib
import json
import logging
import sqlite3
from typing import Optional

from electrum_mars.atomic_swap_htlc import create_claim_tx, create_refund_tx
from electrum_mars.btc_monitor import BtcMonitor
from electrum_mars.crypto import sha256
from electrum_mars.plugins.atomic_swap.swap_engine import (
    SwapData, SwapEngine, SwapRole, SwapState)
from electrum_mars.transaction import Transaction
from electrum_mars.util import bfh

log = logging.getLogger(__name__)


def p2wsh_script(witness_script: bytes) -> bytes:
    """The output script of a P2WSH contract (the same on both chains)."""
    return bytes([0, 32]) + sha256(witness_script)


def contract_output_value(raw_tx: str, txid: str, vout: int, witness_script: bytes) -> int:
    """The value of output ``vout`` of ``raw_tx``, after checking that the
    transaction really is ``txid`` and the output pays the contract.

    Raises ValueError otherwise. Nothing here trusts the server that sent
    the transaction: the txid is the hash of what we parsed.
    """
    tx = Transaction(raw_tx)
    if tx.txid() != txid:
        raise ValueError('the transaction does not match its id')
    outputs = tx.outputs()
    if not 0 <= vout < len(outputs):
        raise ValueError('the transaction has no such output')
    out = outputs[vout]
    if bytes(out.scriptpubkey) != p2wsh_script(witness_script):
        raise ValueError('the output does not pay the contract')
    return out.value


class SwapExtras:
    """Per-swap data the maker keeps beyond Electrum-Mars's SwapData.

    One JSON object per swap in a ``maker_extras`` table, plus a small
    ``maker_meta`` key-value table, in the swap database itself.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        with self._conn() as c:
            c.execute('CREATE TABLE IF NOT EXISTS maker_extras '
                      '(swap_id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS maker_meta '
                      '(key TEXT PRIMARY KEY, value TEXT NOT NULL)')

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def get(self, swap_id: str) -> dict:
        with self._conn() as c:
            row = c.execute('SELECT data FROM maker_extras WHERE swap_id = ?',
                            (swap_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def update(self, swap_id: str, **fields) -> dict:
        with self._conn() as c:
            row = c.execute('SELECT data FROM maker_extras WHERE swap_id = ?',
                            (swap_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            data.update(fields)
            c.execute('INSERT OR REPLACE INTO maker_extras (swap_id, data) VALUES (?, ?)',
                      (swap_id, json.dumps(data)))
        return data

    def meta(self, key: str, default=None):
        with self._conn() as c:
            row = c.execute('SELECT value FROM maker_meta WHERE key = ?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value):
        with self._conn() as c:
            c.execute('INSERT OR REPLACE INTO maker_meta (key, value) VALUES (?, ?)',
                      (key, json.dumps(value)))

    def prune(self) -> int:
        """Forget extras of swaps that are no longer in the database."""
        with self._conn() as c:
            return c.execute('DELETE FROM maker_extras WHERE swap_id NOT IN '
                             '(SELECT swap_id FROM swaps)').rowcount


class MakerBtcMonitor(BtcMonitor):
    """Electrum-Mars's mempool.space client."""


class MakerSwapEngine(SwapEngine):
    """Electrum-Mars's swap engine with the maker's rules on top."""

    def __init__(self, wallet, network, data_dir: str):
        super().__init__(wallet, network, data_dir)
        self.btc_monitor = MakerBtcMonitor()
        self.extras = SwapExtras(self.db.db_path)

    # ---------------------------------------------------------------- amounts

    async def record_btc_funding(self, swap_id: str, found: dict) -> Optional[SwapData]:
        """Maker: the buyer's BTC lock was found. Check it against the
        Bitcoin transaction itself, remember the amount really locked, and
        move the swap to BTC_LOCKED. Returns None if it can't be checked yet.
        """
        swap = self.db.load(swap_id)
        if not swap or swap.role != SwapRole.MAKER.value or not swap.btc_htlc_script:
            return None
        txid, vout = found['txid'], int(found['vout'])
        try:
            value = await self._btc_output_value(swap, txid, vout)
        except Exception as e:
            log.warning('swap %s: BTC lock %s:%d not verified yet: %s', swap_id[:8], txid[:16], vout, e)
            return None
        if value < swap.btc_amount_sat:
            log.warning('swap %s: BTC lock holds %d sat, less than the %d agreed',
                        swap_id[:8], value, swap.btc_amount_sat)
            return None
        self.extras.update(swap_id, btc_funding_value=value)
        swap.btc_funding_txid, swap.btc_funding_vout = txid, vout
        swap.state = SwapState.BTC_LOCKED.value
        self.db.save(swap)
        log.info('swap %s: BTC lock confirmed and verified: %d sat in %s:%d',
                 swap_id[:8], value, txid[:16], vout)
        return swap

    async def _btc_output_value(self, swap: SwapData, txid: str, vout: int) -> int:
        raw = await self.btc_monitor.get_tx_hex(txid)
        if not raw:
            raise ValueError('the Bitcoin transaction could not be fetched')
        return contract_output_value(raw.strip(), txid, vout, bfh(swap.btc_htlc_script))

    async def btc_funding_value(self, swap: SwapData) -> int:
        """The amount in the buyer's BTC lock that the claim spends."""
        value = self.extras.get(swap.swap_id).get('btc_funding_value')
        if value is None:
            # Swaps that reached BTC_LOCKED before this version.
            value = await self._btc_output_value(swap, swap.btc_funding_txid, swap.btc_funding_vout)
            self.extras.update(swap.swap_id, btc_funding_value=value)
        return int(value)

    async def mars_output_value(self, swap: SwapData, txid: str, vout: int) -> int:
        """The amount in our MARS lock output ``txid:vout``, from the funding
        transaction (our wallet's copy, else the server's)."""
        raw = None
        try:
            tx = self.wallet.db.get_transaction(txid)
            raw = tx.serialize() if tx else None
        except Exception:
            raw = None
        if not raw:
            raw = await self.network.get_transaction(txid)
        return contract_output_value(raw, txid, vout, bfh(swap.mars_htlc_script))

    # ---------------------------------------------------------------- claim and refund

    async def claim_btc(self, swap_id: str) -> str:
        """Claim the buyer's BTC, signing the amount really locked."""
        swap = self.db.load(swap_id)
        if not swap or swap.role != SwapRole.MAKER.value:
            raise Exception('Not a maker swap')
        if not swap.preimage or not swap.btc_funding_txid:
            raise Exception('Missing preimage or BTC funding info')
        if not swap.btc_receive_address:
            raise Exception(f'Swap {swap_id}: no BTC receive address set')
        value = await self.btc_funding_value(swap)
        fee_rate = await self.btc_monitor.get_fee_rate()
        claim_tx = create_claim_tx(
            funding_txid=swap.btc_funding_txid,
            funding_vout=swap.btc_funding_vout,
            funding_amount_sat=value,
            witness_script=bfh(swap.btc_htlc_script),
            preimage=bfh(swap.preimage),
            claim_privkey=bfh(swap.my_privkey),
            destination_address=swap.btc_receive_address,
            fee_sat=int(fee_rate * 200),
            destination_is_btc=True,
        )
        raw_hex = claim_tx.serialize()
        txid = await self.btc_monitor.broadcast_tx(raw_hex)
        if not txid:
            raise Exception(f'Failed to broadcast BTC claim tx for swap {swap_id}')
        swap.btc_claim_txid = txid
        swap.state = SwapState.BTC_CLAIMED.value
        self.db.save(swap)
        log.info('swap %s: BTC claimed, txid=%s', swap_id[:8], txid)
        return raw_hex

    async def refund_mars_htlc(self, swap_id: str, password=None) -> str:
        """Refund our MARS lock after its timeout, signing the amount really locked."""
        swap = self.db.load(swap_id)
        if not swap or not swap.mars_funding_txid:
            raise Exception('No MARS funding to refund')
        value = await self.mars_output_value(swap, swap.mars_funding_txid, swap.mars_funding_vout)
        refund_tx = create_refund_tx(
            funding_txid=swap.mars_funding_txid,
            funding_vout=swap.mars_funding_vout,
            funding_amount_sat=value,
            witness_script=bfh(swap.mars_htlc_script),
            refund_privkey=bfh(swap.my_privkey),
            destination_address=self.wallet.get_receiving_address(),
            locktime=swap.mars_locktime,
        )
        await self.network.broadcast_transaction(refund_tx)
        swap.state = SwapState.MARS_REFUNDED.value
        self.db.save(swap)
        log.info('swap %s: MARS refunded', swap_id[:8])
        return refund_tx.txid()
