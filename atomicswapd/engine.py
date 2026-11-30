"""The swap engine the maker runs: Electrum-Mars's, with the maker's rules.

The protocol is Electrum-Mars's own (electrum_mars/plugins/atomic_swap).
This subclass changes how the maker side handles money:

* every transaction signs the amount really in the contract it spends,
  read from the funding transaction itself, never the offer's amount;
* MARS is locked at most once per swap: the funding transaction is
  signed and saved before it is broadcast, only that same transaction is
  ever re-sent, nothing is funded where a lock already exists, and a
  refund takes back every output at the contract address;
* the BTC claim goes out early (at least policy.MAKER_CLAIM_MIN_BLOCKS
  before the buyer's refund opens) at the fastest fee, signals RBF, and is
  replaced with a higher fee every block until it confirms. It is watched
  to policy.CLAIM_CONFIRMATIONS confirmations; only then is the swap
  done. A conflicting spend raises an alert.

The claim can't be sped up with CPFP: it pays the operator's payout
address, for which the maker has no key. Hence replace-by-fee.

Per-swap keys and secrets are derived from the wallet seed (SwapKeys), not
drawn at random and stored: the database holds only what is needed to
derive them again. Seed plus database restores every swap; the seed alone
can't, because each contract also needs the buyer's public key and both
refund heights, which only the database holds.

What the maker needs to remember beyond Electrum-Mars's SwapData lives in
its own table of the same database file, so one backup covers both.
"""

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import sqlite3
import time
from typing import Callable, List, Optional, Tuple

from electrum_mars import bitcoin, ecc
from electrum_mars.atomic_swap_htlc import (
    btc_address_to_scriptpubkey, create_funding_tx, create_refund_tx)
from electrum_mars.bip32 import BIP32Node
from electrum_mars.btc_monitor import BtcMonitor
from electrum_mars.crypto import hash_160, sha256
from electrum_mars.plugins.atomic_swap.swap_engine import (
    SwapData, SwapEngine, SwapRole, SwapState)
from electrum_mars.transaction import (
    PartialTransaction, PartialTxInput, PartialTxOutput, Transaction, TxOutpoint, TxOutput)
from electrum_mars.util import bfh

from . import policy
from .alerts import log_only

log = logging.getLogger(__name__)

MARS_REFUND_FEE_SAT = 100_000     # what create_refund_tx pays
MARS_DUST_SAT = 546

RBF_SEQUENCE = 0xfffffffd         # signals replace-by-fee (BIP125)
BTC_DUST_SAT = 330                # the largest standard dust limit (P2TR)
CLAIM_FEE_STEP = 1.25             # fee rate multiplier for each replacement
CLAIM_FEE_CAP_SHARE = 0.5         # a claim never pays more than half the BTC in fees
BROADCASTERS = ('https://mempool.space/api', 'https://blockstream.info/api')

# Per-swap keys: below the wallet's account key (Electrum's segwit seed puts
# it at m/0'), apart from the wallet's own m/0/* and m/1/* chains. The
# phone wallet uses m/1017'/0'/i' from its seed for taker keys.
MAKER_KEY_PATH = "m/1017'/1'"
KEY_DOMAIN = b'atomicswapd maker swap v1'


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


class KeyDerivationUnavailable(Exception):
    """The wallet has no BIP32 private key to derive swap keys from."""


class SwapKeys:
    """Per-swap private keys and secrets derived from the wallet seed.

    For a swap with key index ``i``, created at Marscoin height ``h``,
    with id ``swap_id``:

        I = HMAC-SHA512(k || c, KEY_DOMAIN || i || h || swap_id)
        private key = I[0:32], secret (preimage) = I[32:64]

    where k and c are the private key and chain code of MAKER_KEY_PATH
    below the wallet's account key. The swap id is random and the height
    moves on, so even a key index restored from an older backup never
    repeats a key or a secret; the engine also refuses any it has used.
    """

    def __init__(self, wallet, password_getter: Optional[Callable] = None):
        self.wallet = wallet
        self.password_getter = password_getter or (lambda: None)
        self._root: Optional[bytes] = None

    def available(self) -> bool:
        ks = getattr(self.wallet, 'keystore', None)
        return hasattr(ks, 'get_master_private_key') and not ks.is_watching_only()

    def _root_key(self) -> bytes:
        if self._root is None:
            if not self.available():
                raise KeyDerivationUnavailable('the wallet has no BIP32 private key')
            xprv = self.wallet.keystore.get_master_private_key(self.password_getter())
            node = BIP32Node.from_xkey(xprv).subkey_at_private_derivation(MAKER_KEY_PATH)
            self._root = node.eckey.get_secret_bytes() + node.chaincode
        return self._root

    def derive(self, index: int, height: int, swap_id: str) -> Tuple[bytes, bytes, bytes]:
        """(private key, compressed public key, preimage)."""
        msg = (KEY_DOMAIN + index.to_bytes(8, 'big') + height.to_bytes(8, 'big')
               + bytes.fromhex(swap_id))
        out = hmac.new(self._root_key(), msg, hashlib.sha512).digest()
        privkey, preimage = out[:32], out[32:]
        pubkey = ecc.ECPrivkey(privkey).get_public_key_bytes(compressed=True)
        return privkey, pubkey, preimage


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

    def key_used(self, pubkey: str, payment_hash160: str) -> bool:
        """Is this key or secret hash already in a swap?"""
        with self._conn() as c:
            return c.execute(
                "SELECT 1 FROM swaps WHERE json_extract(data, '$.my_pubkey') = ? "
                "OR json_extract(data, '$.payment_hash160') = ? LIMIT 1",
                (pubkey, payment_hash160)).fetchone() is not None

    def take_key_index(self) -> int:
        """The next per-swap key index, recorded as used before it is returned."""
        with self._conn() as c:
            row = c.execute("SELECT value FROM maker_meta WHERE key = 'next_key_index'").fetchone()
            stored = json.loads(row[0]) if row else 0
            highest = c.execute("SELECT MAX(json_extract(data, '$.key.index')) "
                                "FROM maker_extras").fetchone()[0]
            index = max(stored, (highest + 1) if highest is not None else 0)
            c.execute("INSERT OR REPLACE INTO maker_meta (key, value) VALUES ('next_key_index', ?)",
                      (json.dumps(index + 1),))
        return index

    def prune(self) -> int:
        """Forget extras of swaps that are no longer in the database."""
        with self._conn() as c:
            return c.execute('DELETE FROM maker_extras WHERE swap_id NOT IN '
                             '(SELECT swap_id FROM swaps)').rowcount


def tx_vsize(raw_hex: str) -> int:
    """Virtual size of a complete transaction, in vbytes."""
    full = len(raw_hex) // 2
    stripped = len(Transaction(raw_hex).serialize_to_network(force_legacy=True)) // 2
    return math.ceil((stripped * 3 + full) / 4)


def build_btc_claim(*, txid: str, vout: int, value: int, witness_script: bytes,
                    preimage: bytes, privkey: bytes, destination: str,
                    fee_sat: int) -> PartialTransaction:
    """A signed claim of the BTC contract that signals replace-by-fee.

    Electrum-Mars's create_claim_tx, except that the input's sequence
    number opts in to RBF, so a stuck claim can be replaced with a higher
    fee. ``value`` must be the amount really in the contract.
    """
    txin = PartialTxInput(prevout=TxOutpoint(txid=bfh(txid), out_idx=vout))
    txin._trusted_value_sats = value
    txin.script_type = 'p2wsh'
    txin.script_sig = b''
    txin.witness_script = witness_script
    txin.num_sig = 1
    txin.nsequence = RBF_SEQUENCE
    txout = PartialTxOutput.from_txout(TxOutput(
        scriptpubkey=btc_address_to_scriptpubkey(destination), value=value - fee_sat))
    tx = PartialTransaction.from_io([txin], [txout], version=2)
    sig = bytes.fromhex(tx.sign_txin(0, privkey))
    txin.witness = bfh(bitcoin.construct_witness([sig, preimage, b'\x01', witness_script]))
    return tx


def next_claim_rate(previous: float, fastest: Optional[float],
                    conflict: Optional[float] = None) -> float:
    """Fee rate (sat/vB) for the next version of an unconfirmed claim: at
    least the fastest rate now, a step above the previous version, and a
    step above a conflicting spend's rate."""
    rate = max(fastest or 0, previous * CLAIM_FEE_STEP, previous + 1)
    if conflict:
        rate = max(rate, conflict * CLAIM_FEE_STEP + 1)
    return rate


def claim_problem(btc_locktime: int, btc_height: int) -> Optional[str]:
    """Why it is too late to claim the BTC, or None."""
    if not (btc_locktime and btc_height):
        return 'missing Bitcoin block height'
    left = btc_locktime - btc_height
    if left < policy.MAKER_CLAIM_MIN_BLOCKS:
        return (f'only {max(left, 0)} Bitcoin blocks before the buyer can refund '
                f'(the maker claims with {policy.MAKER_CLAIM_MIN_BLOCKS} or more)')
    return None


class MakerBtcMonitor(BtcMonitor):
    """Electrum-Mars's mempool.space client, plus what the claim needs:
    the fastest fee rate, who spent an output, and a second broadcaster."""

    async def get_fast_fee_rate(self) -> Optional[float]:
        fees = await self._get('/v1/fees/recommended')
        rate = fees.get('fastestFee') if isinstance(fees, dict) else None
        return float(rate) if isinstance(rate, (int, float)) and rate > 0 else None

    async def get_outspend(self, txid: str, vout: int) -> Optional[dict]:
        """{'spent': False} or {'spent': True, 'txid', 'vin', 'status'}; the
        spender may be in the mempool. None if mempool.space can't say."""
        result = await self._get(f'/tx/{txid}/outspend/{vout}')
        return result if isinstance(result, dict) and 'spent' in result else None

    async def get_tx_info(self, txid: str) -> Optional[dict]:
        return await self._get(f'/tx/{txid}')

    async def address_paid(self, address: str, amount_sat: int) -> Optional[bool]:
        """Whether ``address`` holds an output of at least ``amount_sat``,
        confirmed or not. None if mempool.space can't say."""
        utxos = await self._get(f'/address/{address}/utxo')
        if not isinstance(utxos, list):
            return None
        return any(u.get('value', 0) >= amount_sat for u in utxos)

    async def broadcast_tx(self, tx_hex: str) -> Optional[str]:
        """Send to mempool.space and Blockstream; the txid if either took it."""
        session = await self._get_session()
        accepted = None
        for base in BROADCASTERS:
            try:
                async with session.post(f'{base}/tx', data=tx_hex) as resp:
                    text = (await resp.text()).strip()
                    if resp.status == 200:
                        accepted = accepted or text
                    else:
                        log.info('BTC broadcast via %s refused (%d): %s', base, resp.status, text[:200])
            except Exception as e:
                log.info('BTC broadcast via %s failed: %s', base, e)
        return accepted


class MakerSwapEngine(SwapEngine):
    """Electrum-Mars's swap engine with the maker's rules on top."""

    def __init__(self, wallet, network, data_dir: str, *, alert: Callable = log_only,
                 offer_seconds: Optional[float] = None,
                 password_getter: Optional[Callable] = None):
        super().__init__(wallet, network, data_dir)
        self.btc_monitor = MakerBtcMonitor()
        self.extras = SwapExtras(self.db.db_path)
        self.keys = SwapKeys(wallet, password_getter)
        self.alert = alert
        self.offer_seconds = offer_seconds
        # async (swap) -> (problem, final): the worker's limits, checked
        # right before a MARS lock is signed.
        self.funding_guard = None

    def create_maker_swap(self, mars_amount_sat: int, btc_amount_sat: int,
                          current_mars_height: int,
                          btc_receive_address: Optional[str] = None) -> SwapData:
        """A new offer's swap, with its key and secret derived from the seed.

        Only the derivation inputs are stored (index, height; the swap id is
        the row's key), never the key or the secret.
        """
        if not self.keys.available():
            log.warning('the wallet has no BIP32 key: this swap\'s key and secret are random '
                        'and stored in the swap database')
            swap = super().create_maker_swap(mars_amount_sat, btc_amount_sat,
                                             current_mars_height, btc_receive_address)
        else:
            swap = self._create_derived_swap(mars_amount_sat, btc_amount_sat,
                                             current_mars_height, btc_receive_address)
        if self.offer_seconds:
            # When the offer posted with this swap expires (the Auto-Maker
            # sets the same lifetime); later acceptances are refused.
            self.extras.update(swap.swap_id, offer_expires_at=swap.created_at + self.offer_seconds)
        return swap

    def _create_derived_swap(self, mars_amount_sat, btc_amount_sat, height, btc_receive_address):
        swap_id = os.urandom(16).hex()
        for _ in range(5):
            index = self.extras.take_key_index()
            _, pubkey, preimage = self.keys.derive(index, height, swap_id)
            payment_hash = hash_160(preimage)
            if not self.extras.key_used(pubkey.hex(), payment_hash.hex()):
                break
            log.error('swap key %d at height %d is already in use; taking the next one', index, height)
        else:
            raise Exception('could not derive an unused swap key')
        swap = SwapData(
            swap_id=swap_id, role=SwapRole.MAKER.value, state=SwapState.CREATED.value,
            mars_amount_sat=mars_amount_sat, btc_amount_sat=btc_amount_sat,
            rate=btc_amount_sat / mars_amount_sat if mars_amount_sat else 0,
            payment_hash160=payment_hash.hex(), my_pubkey=pubkey.hex(),
            mars_locktime=height + policy.MARS_MAKER_TIMELOCK_BLOCKS,   # as the engine locks
            btc_receive_address=btc_receive_address, created_at=time.time())
        # The derivation record first: a swap row never exists without it.
        self.extras.update(swap_id, key={'v': 1, 'index': index, 'height': height})
        self.db.save(swap)
        log.info('created maker swap %s: %d MARS sat for %d BTC sat (key %d)',
                 swap_id[:8], mars_amount_sat, btc_amount_sat, index)
        return swap

    def swap_secrets(self, swap: SwapData) -> Tuple[bytes, bytes]:
        """(preimage, private key) of a maker swap: derived from the seed,
        or, for swaps made before derivation, as stored."""
        if swap.preimage and swap.my_privkey:
            return bfh(swap.preimage), bfh(swap.my_privkey)
        key = self.extras.get(swap.swap_id).get('key')
        if not key:
            raise Exception(f'swap {swap.swap_id[:8]}: no key on record')
        privkey, pubkey, preimage = self.keys.derive(key['index'], key['height'], swap.swap_id)
        if pubkey.hex() != swap.my_pubkey or hash_160(preimage).hex() != swap.payment_hash160:
            raise Exception(f'swap {swap.swap_id[:8]}: the wallet\'s keys do not match this swap '
                            '(a different seed?)')
        return preimage, privkey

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

    # ---------------------------------------------------------------- the BTC claim

    async def claim_btc(self, swap_id: str) -> str:
        """Send the claim now (or move it along). Returns the latest claim."""
        problem = await self.advance_claim(swap_id)
        claims = self.extras.get(swap_id).get('btc_claims') or []
        if not claims:
            raise Exception(f'swap {swap_id[:8]}: not claimed: {problem}')
        return claims[-1]['raw']

    async def advance_claim(self, swap_id: str) -> Optional[str]:
        """Claim the buyer's BTC, then see the claim through.

        The first claim goes out only with at least MAKER_CLAIM_MIN_BLOCKS
        left before the buyer's refund opens, at the fastest fee rate.
        While it is unconfirmed it is replaced, every new block, by one
        paying more. Once it has CLAIM_CONFIRMATIONS confirmations the swap
        is BTC_CLAIMED. A spend of the contract by anything else is
        alerted, and outbid while it is unconfirmed. Returns why nothing
        could be done, or None.
        """
        swap = self.db.load(swap_id)
        if not swap or swap.role != SwapRole.MAKER.value or swap.state != SwapState.BTC_LOCKED.value:
            return None
        extra = self.extras.get(swap_id)
        if extra.get('btc_claim_lost'):
            return 'the buyer took the BTC back'
        tip = await self.btc_monitor.get_block_height()
        if not tip:
            return 'no Bitcoin block height'
        claims = extra.get('btc_claims') or []
        if not claims:
            if not swap.btc_receive_address:
                return 'no BTC payout address on this swap'
            problem = claim_problem(swap.btc_locktime, tip)
            if problem:
                return problem
            fastest = await self.btc_monitor.get_fast_fee_rate()
            if not fastest:
                return 'no Bitcoin fee estimate'
            await self._send_claim(swap, claims, fastest, tip)
            return None
        return await self._watch_claim(swap, extra, claims, tip)

    async def _send_claim(self, swap: SwapData, claims: List[dict], rate: float, tip: int):
        """Sign and send a claim at ``rate`` sat/vB (capped), replacing any earlier one."""
        value = await self.btc_funding_value(swap)
        preimage, privkey = self.swap_secrets(swap)
        args = dict(txid=swap.btc_funding_txid, vout=swap.btc_funding_vout, value=value,
                    witness_script=bfh(swap.btc_htlc_script), preimage=preimage,
                    privkey=privkey, destination=swap.btc_receive_address)
        vsize = tx_vsize(build_btc_claim(fee_sat=0, **args).serialize()) + 1
        fee = min(math.ceil(rate * vsize), int(value * CLAIM_FEE_CAP_SHARE), value - BTC_DUST_SAT)
        if claims and fee <= claims[-1]['fee']:
            log.warning('swap %s: the claim fee is at its cap (%d sat); re-sending it',
                        swap.swap_id[:8], claims[-1]['fee'])
            await self.btc_monitor.broadcast_tx(claims[-1]['raw'])
            return
        tx = build_btc_claim(fee_sat=fee, **args)
        raw, txid = tx.serialize(), tx.txid()
        # Recorded before it can go out, so every version is recognised as ours.
        claims = claims + [{'txid': txid, 'raw': raw, 'fee': fee, 'rate': round(fee / vsize, 2),
                            'height': tip, 'at': time.time()}]
        self.extras.update(swap.swap_id, btc_claims=claims)
        swap.btc_claim_txid = txid
        self.db.save(swap)
        sent = await self.btc_monitor.broadcast_tx(raw)
        log.info('swap %s: BTC claim %s %s at %.1f sat/vB (%d sat fee), %d blocks before the '
                 'buyer can refund%s', swap.swap_id[:8], 'replaced by' if len(claims) > 1 else 'sent',
                 txid, fee / vsize, fee, swap.btc_locktime - tip, '' if sent else ' (not accepted yet)')

    async def _watch_claim(self, swap: SwapData, extra: dict, claims: List[dict],
                           tip: int) -> Optional[str]:
        spend = await self.btc_monitor.get_outspend(swap.btc_funding_txid, swap.btc_funding_vout)
        if spend is None:
            return 'mempool.space did not say who spent the BTC contract'
        ours = {c['txid'] for c in claims}
        last = claims[-1]
        status = spend.get('status') or {}
        spender = spend.get('txid')
        confirmations = (tip - int(status['block_height']) + 1
                         if status.get('confirmed') and status.get('block_height') else 0)

        if spend.get('spent') and spender in ours:
            if confirmations:
                if extra.get('btc_claim_confirmations') != confirmations:
                    self.extras.update(swap.swap_id, btc_claim_confirmed=spender,
                                       btc_claim_confirmations=confirmations)
                    log.info('swap %s: BTC claim %s has %d confirmation(s)',
                             swap.swap_id[:8], spender, confirmations)
                swap.btc_claim_txid = spender
                if confirmations >= policy.CLAIM_CONFIRMATIONS:
                    swap.state = SwapState.BTC_CLAIMED.value
                    log.info('swap %s: claim confirmed; swap done', swap.swap_id[:8])
                    self.db.save(swap)
                elif extra.get('btc_claim_confirmed') != spender:
                    self.db.save(swap)
            elif tip > last['height']:
                await self._send_claim(swap, claims, next_claim_rate(
                    last['rate'], await self.btc_monitor.get_fast_fee_rate()), tip)
            return None

        if spend.get('spent'):
            return await self._conflict(swap, extra, claims, spender, confirmations, tip)

        # Nothing spends the contract: our claim fell out of the mempools.
        if tip > last['height']:
            await self._send_claim(swap, claims, next_claim_rate(
                last['rate'], await self.btc_monitor.get_fast_fee_rate()), tip)
        else:
            await self.btc_monitor.broadcast_tx(last['raw'])
        return None

    async def _conflict(self, swap: SwapData, extra: dict, claims: List[dict], spender: str,
                        confirmations: int, tip: int) -> Optional[str]:
        """Something other than our claim spends the BTC contract: the
        buyer's refund, once the refund height is reached."""
        alerted = list(extra.get('btc_conflicts', []))
        if spender not in alerted:
            self.extras.update(swap.swap_id, btc_conflicts=alerted + [spender])
            self.alert('claim_conflict',
                       f'Swap {swap.swap_id[:8]}: the BTC contract was spent by {spender}, not by '
                       f'our claim ({"confirmed" if confirmations else "unconfirmed"}). The buyer '
                       f'may be refunding the BTC while holding the revealed secret.',
                       swap=swap.swap_id[:8], txid=spender)
        if confirmations:
            swap.error_msg = (f'the BTC contract was spent by {spender}; our claim lost. '
                              'The MARS is refunded at its timeout unless the buyer claims it first.')
            self.extras.update(swap.swap_id, btc_claim_lost=spender)
            self.db.save(swap)
            self.alert('claim_lost', f'Swap {swap.swap_id[:8]}: {swap.error_msg}',
                       swap=swap.swap_id[:8], txid=spender)
            return 'the buyer took the BTC back'
        # Still unconfirmed: outbid it.
        conflict_rate = None
        info = await self.btc_monitor.get_tx_info(spender)
        if isinstance(info, dict) and info.get('fee') and info.get('weight'):
            conflict_rate = info['fee'] / (info['weight'] / 4)
        last = claims[-1]
        if tip > last['height'] or (conflict_rate and conflict_rate >= last['rate']):
            await self._send_claim(swap, claims, next_claim_rate(
                last['rate'], await self.btc_monitor.get_fast_fee_rate(), conflict_rate), tip)
        return None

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
        if swap.state != SwapState.CREATED.value:
            raise Exception(f'swap {swap_id[:8]} is {swap.state}; not locking MARS')
        if self.funding_guard is not None:
            problem, final = await self.funding_guard(swap)
            if problem:
                if final:
                    swap.state = SwapState.FAILED.value
                    swap.error_msg = f'MARS not locked: {problem}'
                    self.db.save(swap)
                raise Exception(f'swap {swap_id[:8]}: not locking MARS: {problem}')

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
                refund_privkey=self.swap_secrets(swap)[1],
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
        elif extra.get('btc_claims') and not extra.get('btc_claim_lost'):
            # The buyer claimed the MARS with the secret from our claim: keep
            # the swap active so the claim is still pushed until it confirms.
            if not swap.error_msg:
                swap.error_msg = 'the buyer claimed the MARS; waiting for our BTC claim to confirm'
                self.alert('claim_unconfirmed', f'Swap {swap.swap_id[:8]}: {swap.error_msg}',
                           swap=swap.swap_id[:8])
        else:
            swap.error_msg = 'nothing left to refund: the MARS contract was already spent'
            log.warning('swap %s: %s', swap.swap_id[:8], swap.error_msg)
            swap.state = SwapState.FAILED.value
        self.db.save(swap)
        return []
