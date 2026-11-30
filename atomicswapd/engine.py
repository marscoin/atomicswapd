"""The swap engine the maker runs: Electrum-Mars's, with the maker's rules.

The protocol is Electrum-Mars's own (electrum_mars/plugins/atomic_swap).
This subclass changes how the maker side handles money:

* every transaction signs the amount really in the contract it spends,
  read from the funding transaction itself, never the offer's amount;
* MARS is locked at most once per swap: the funding transaction is
  signed and saved before it is broadcast, only that same transaction is
  ever re-sent, nothing is funded where a lock already exists, and a
  refund takes back every output at the contract address.

What the maker needs to remember beyond Electrum-Mars's SwapData lives in
its own table of the same database file, so one backup covers both.
"""

import contextlib
import json
import logging
import sqlite3
from typing import List, Optional

from electrum_mars import bitcoin
from electrum_mars.atomic_swap_htlc import create_claim_tx, create_funding_tx, create_refund_tx
from electrum_mars.btc_monitor import BtcMonitor
from electrum_mars.crypto import sha256
from electrum_mars.plugins.atomic_swap.swap_engine import (
    SwapData, SwapEngine, SwapRole, SwapState)
from electrum_mars.transaction import Transaction
from electrum_mars.util import bfh

log = logging.getLogger(__name__)

MARS_REFUND_FEE_SAT = 100_000     # what create_refund_tx pays
MARS_DUST_SAT = 546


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

    # ---------------------------------------------------------------- the MARS lock

    async def _server_request(self, method: str, params: list):
        iface = self.network.interface if self.network else None
        if iface is None:
            raise Exception('not connected to a Marscoin server')
        return await iface.session.send_request(method, params)

    async def lockbox_outputs(self, address: str) -> List[dict]:
        """Unspent outputs paying ``address`` (txid, vout, value, height).

        Raises if the server can't answer, so a failed lookup is never
        mistaken for an empty contract. Falls back to the repair RPC for
        P2WSH outputs a server's index may have missed.
        """
        sh = bitcoin.address_to_scripthash(address)
        out = [{'txid': u['tx_hash'], 'vout': u['tx_pos'], 'value': u.get('value', 0),
                'height': u.get('height', 0)}
               for u in await self._server_request('blockchain.scripthash.listunspent', [sh]) or []]
        if out:
            return out
        try:
            repaired = await self._server_request('blockchain.scripthash.repair', [sh, address]) or []
        except Exception:
            repaired = []
        for item in repaired:
            if not item.get('tx_hex'):
                continue
            tx = Transaction(item['tx_hex'])
            for i, o in enumerate(tx.outputs()):
                if o.address == address:
                    out.append({'txid': item['tx_hash'], 'vout': i, 'value': o.value,
                                'height': item.get('height', 0)})
        return out

    async def address_history(self, address: str) -> List[str]:
        """Every transaction the server knows that touches ``address``. Raises
        if the server can't answer."""
        sh = bitcoin.address_to_scripthash(address)
        return [h['tx_hash'] for h in
                await self._server_request('blockchain.scripthash.get_history', [sh]) or []]

    def _wallet_paid(self, address: str) -> List[dict]:
        """Outputs to ``address`` in transactions our wallet knows."""
        db = getattr(self.wallet, 'db', None)
        found = []
        try:
            for txid in list(db.list_transactions()):
                tx = db.get_transaction(txid)
                for i, o in enumerate(tx.outputs() if tx else ()):
                    if o.address == address:
                        found.append({'txid': txid, 'vout': i, 'value': o.value, 'height': 0})
        except Exception:
            pass
        return found

    async def _server_has_tx(self, txid: str) -> bool:
        try:
            return bool(await self.network.get_transaction(txid))
        except Exception:
            return False

    async def fund_mars_htlc(self, swap_id: str, password=None) -> str:
        """Lock the swap's MARS, at most once.

        The signed funding transaction is saved, and the swap marked
        MARS_LOCKED, before anything is broadcast. Electrum raises on a
        timeout or a server error even when the transaction went out, so
        after an error only this same transaction is re-sent (by
        broadcast_funding, every tick); a second lock is never signed.
        Nothing is funded if the contract address already holds anything.
        """
        swap = self.db.load(swap_id)
        if not swap or swap.role != SwapRole.MAKER.value:
            raise Exception('Not a maker swap')
        if not swap.mars_htlc_address:
            raise Exception('MARS HTLC address not set (need peer pubkey)')
        if swap.mars_funding_txid:
            await self.broadcast_funding(swap)
            return swap.mars_funding_txid

        address = swap.mars_htlc_address
        existing = await self.lockbox_outputs(address) or self._wallet_paid(address)
        if existing:
            lock = existing[0]
            log.warning('swap %s: the contract already holds MARS (%s:%d); not funding again',
                        swap_id[:8], lock['txid'][:16], lock['vout'])
            swap.mars_funding_txid, swap.mars_funding_vout = lock['txid'], lock['vout']
            swap.state = SwapState.MARS_LOCKED.value
            self.db.save(swap)
            self.extras.update(swap_id, mars_funding_seen=True)
            return lock['txid']
        if await self.address_history(address):
            swap.state = SwapState.FAILED.value
            swap.error_msg = 'the MARS contract address was used before; not funding it'
            self.db.save(swap)
            raise Exception(f'swap {swap_id[:8]}: {swap.error_msg}')

        tx = create_funding_tx(self.wallet, address, swap.mars_amount_sat, password=password)
        txid = tx.txid()
        vout = next((i for i, o in enumerate(tx.outputs()) if o.address == address), None)
        if vout is None:
            raise Exception('the funding transaction does not pay the contract')
        self.extras.update(swap_id, mars_funding_tx=tx.serialize())
        swap.mars_funding_txid, swap.mars_funding_vout = txid, vout
        swap.state = SwapState.MARS_LOCKED.value
        self.db.save(swap)
        # Known to the wallet at once, so its coins are never spent twice.
        try:
            self.wallet.add_transaction(tx)
        except Exception as e:
            log.debug('could not add the funding tx to the wallet: %s', e)
        log.info('swap %s: MARS lock signed and saved, txid=%s', swap_id[:8], txid)
        await self.broadcast_funding(swap)
        return txid

    async def broadcast_funding(self, swap: SwapData) -> bool:
        """Send the saved funding transaction until a server knows it.

        Raises if it could not be sent this time; the next tick tries again
        with the very same transaction.
        """
        extra = self.extras.get(swap.swap_id)
        raw = extra.get('mars_funding_tx')
        if extra.get('mars_funding_seen') or not raw:
            return True                 # done, or locked by an older version
        txid = swap.mars_funding_txid
        if not await self._server_has_tx(txid):
            try:
                await self.network.broadcast_transaction(Transaction(raw))
            except Exception as e:
                # A timeout says nothing about whether it went out.
                if not await self._server_has_tx(txid):
                    log.warning('swap %s: MARS lock %s not sent yet (%s); resending the '
                                'same transaction next time', swap.swap_id[:8], txid[:16], e)
                    raise
        self.extras.update(swap.swap_id, mars_funding_seen=True)
        log.info('swap %s: MARS lock broadcast, txid=%s', swap.swap_id[:8], txid)
        return True

    async def refund_mars_htlc(self, swap_id: str, password=None) -> List[str]:
        """After the timeout, take back every output at our MARS contract.

        Each refund signs the value of the output it spends, read from that
        output's transaction. A lock that never reached any server is
        dropped from the wallet instead, freeing its coins.
        """
        swap = self.db.load(swap_id)
        if not swap or not swap.mars_funding_txid:
            raise Exception('No MARS funding to refund')
        outputs = await self.lockbox_outputs(swap.mars_htlc_address)
        if not outputs:
            return await self._nothing_to_refund(swap)
        destination = self.wallet.get_receiving_address()
        sent = list(self.extras.get(swap_id).get('mars_refunds', []))
        for o in outputs:
            value = await self.mars_output_value(swap, o['txid'], o['vout'])
            if value <= MARS_REFUND_FEE_SAT + MARS_DUST_SAT:
                log.info('swap %s: %d sat at %s:%d is too little to refund', swap_id[:8],
                         value, o['txid'][:16], o['vout'])
                continue
            refund_tx = create_refund_tx(
                funding_txid=o['txid'],
                funding_vout=o['vout'],
                funding_amount_sat=value,
                witness_script=bfh(swap.mars_htlc_script),
                refund_privkey=bfh(swap.my_privkey),
                destination_address=destination,
                locktime=swap.mars_locktime,
            )
            sent.append(refund_tx.txid())
            self.extras.update(swap_id, mars_refunds=sent)    # before it can go out
            await self.network.broadcast_transaction(refund_tx)
            log.info('swap %s: refunded %d sat from %s:%d, txid=%s', swap_id[:8], value,
                     o['txid'][:16], o['vout'], refund_tx.txid())
        swap.state = SwapState.MARS_REFUNDED.value
        self.db.save(swap)
        return sent

    async def _nothing_to_refund(self, swap: SwapData) -> List[str]:
        """Nothing unspent at the contract: either the lock never went out,
        or everything in it was already spent."""
        extra = self.extras.get(swap.swap_id)
        history = await self.address_history(swap.mars_htlc_address)
        if not history and not await self._server_has_tx(swap.mars_funding_txid):
            try:
                self.wallet.remove_transaction(swap.mars_funding_txid)
            except Exception as e:
                log.debug('could not drop the funding tx from the wallet: %s', e)
            swap.state = SwapState.FAILED.value
            swap.error_msg = 'the MARS lock never reached the network; nothing was locked'
        elif extra.get('mars_refunds'):
            swap.state = SwapState.MARS_REFUNDED.value
        else:
            swap.error_msg = 'nothing left to refund: the MARS contract was already spent'
            log.warning('swap %s: %s', swap.swap_id[:8], swap.error_msg)
            swap.state = SwapState.FAILED.value
        self.db.save(swap)
        return []
