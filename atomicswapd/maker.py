"""The maker: Electrum-Mars's own swap engine, with the daemon's limits.

The swap protocol is the Electrum-Mars code that desktop wallets run
(electrum_mars/plugins/atomic_swap). This module adds what an always-on
maker needs on top:

* an exposure cap: MARS locked in pending swaps plus MARS on offer stays
  under a share of inventory, so even if every offer were taken at once
  the exposure is bounded; the cap and the daily limit are checked again
  right before any MARS is locked;
* a daily limit computed from the real swap history;
* at most N swaps in progress, and at most M with MARS locked but no BTC
  paid yet, per buyer (relay client tag; acceptances without a tag share
  one bucket); a lock left unpaid is reported to the relays as soon as
  the buyer's pay window closes;
* acceptances read only from the configured relays, and only if they
  came in before the offer expired;
* prices only from fresh market data on which at least two sources
  agree, never a fallback, and never below the operator's floor; while
  prices are missing, disagree or just jumped, posted offers are
  withdrawn and nothing new is posted;
* no competing against its own earlier offers;
* expiring superseded offers so they stop being polled, and deleting them
  an hour later unless a buyer touched them;
* an optional ladder of offer sizes and a configurable tier premium;
* a time limit on each refresh, so a silent relay cannot stall posting.
"""

import asyncio
import json
import logging
import os
import socket
import sqlite3
import time
from typing import Dict, List, Optional, Tuple

from electrum_mars.atomic_swap_htlc import btc_address_to_scriptpubkey
from electrum_mars.plugins.atomic_swap.automaker import AutoMaker
from electrum_mars.plugins.atomic_swap.orderbook import OrderBook
from electrum_mars.plugins.atomic_swap.swap_engine import (
    SwapData, SwapEngine, SwapRole, SwapState)
from electrum_mars.plugins.atomic_swap.swap_worker import SwapWorker

from . import policy
from .alerts import log_only
from .config import Config, ConfigError

log = logging.getLogger(__name__)

DAY = 24 * 3600
EXPIRE_GRACE_SEC = 600
PRUNE_AFTER_SEC = 3600       # expired offers with no buyer are deleted after this
ACCEPT_GRACE_SEC = 60        # clock difference allowed between a relay and us
UNTAGGED = 'untagged'        # the bucket for acceptances from relays that send no tag
RELAY_RESOLVE_SEC = 3600

# A maker swap in these states has MARS committed to a buyer.
COMMITTED = (SwapState.MARS_LOCKED.value, SwapState.BTC_LOCKED.value)
DONE = (SwapState.BTC_CLAIMED.value, SwapState.COMPLETED.value)


def check_btc_address(address: str) -> str:
    """Raise unless ``address`` is a mainnet Bitcoin address the engine can pay."""
    address = (address or '').strip()
    low = address.lower()
    if low.startswith(('tb1', 'bcrt1')) or address[:1] in ('m', 'n', '2'):
        raise ConfigError('maker.btc_receive_address must be a mainnet Bitcoin address')
    try:
        btc_address_to_scriptpubkey(address)
    except Exception as e:
        raise ConfigError(f'maker.btc_receive_address is not a valid Bitcoin address: {e}')
    return address


def check_payout_address(extras, address: str, alert) -> bool:
    """Remember the BTC payout address; alert when it differs from the last
    one seen. It comes from the config or a secret, so a change nobody
    meant (a leaked deploy token, a mistyped secret) would send every new
    swap's BTC elsewhere. Returns True if it changed."""
    address = (address or '').strip()
    if not address:
        return False
    last = extras.meta('payout_address')
    if address == last:
        return False
    extras.set_meta('payout_address', address)
    if last:
        alert('payout_address_changed',
              f'The BTC payout address changed from {last} to {address}. New swaps pay the new '
              'one. If nobody meant to change ATOMICSWAPD_BTC_ADDRESS or the config, set '
              'ATOMICSWAPD_MODE=watch now and check.', old=last, new=address)
        return True
    return False


def is_committed(swap: SwapData) -> bool:
    """MARS locked, or about to be locked for an accepted offer."""
    if swap.role != SwapRole.MAKER.value:
        return False
    if swap.state in COMMITTED:
        return True
    return swap.state == SwapState.CREATED.value and bool(swap.peer_pubkey)


def locked_sat(swaps: List[SwapData]) -> int:
    return sum(s.mars_amount_sat for s in swaps if is_committed(s))


def sold_today_sat(swaps: List[SwapData], now: float) -> int:
    """MARS committed to buyers in the last 24 hours."""
    return sum(s.mars_amount_sat for s in swaps
               if s.role == SwapRole.MAKER.value and s.mars_funding_txid
               and s.created_at >= now - DAY)


def stale_offers(swaps: List[SwapData], offer_seconds: float, now: float) -> List[SwapData]:
    """Maker swaps for offers that expired without a buyer."""
    cutoff = now - offer_seconds - EXPIRE_GRACE_SEC
    return [s for s in swaps
            if s.role == SwapRole.MAKER.value and s.state == SwapState.CREATED.value
            and not s.peer_pubkey and s.created_at < cutoff]


def exposure_problem(swap: SwapData, swaps: List[SwapData], confirmed_sat: int,
                     cap_percent: float, daily_limit_sat: int, now: float) -> Optional[str]:
    """Why locking ``swap``'s MARS now would break the exposure cap or the
    daily limit, or None. Counts every other swap with MARS committed."""
    others = [s for s in swaps if s.swap_id != swap.swap_id]
    locked = locked_sat(others)
    inventory = confirmed_sat + locked
    amount = swap.mars_amount_sat
    if locked + amount > inventory * cap_percent / 100:
        return (f'locking {amount / policy.COIN:,.0f} MARS would put '
                f'{(locked + amount) / policy.COIN:,.0f} of {inventory / policy.COIN:,.0f} MARS '
                f'in swaps (cap {cap_percent:g}%)')
    sold = sold_today_sat(others, now)
    if sold + amount > daily_limit_sat:
        return (f'locking {amount / policy.COIN:,.0f} MARS would pass the daily limit '
                f'({sold / policy.COIN:,.0f} of {daily_limit_sat / policy.COIN:,.0f} MARS used)')
    return None


class RelayAllowlist:
    """The configured relays: by name, and by the addresses those names
    resolve to (Electrum-Mars's built-in server list names relays by IP)."""

    def __init__(self, servers, resolver=None):
        self.servers = [(s.host, int(s.port)) for s in servers]
        self.resolver = resolver or self._getaddrinfo
        self._ips: Dict[Tuple[str, int], set] = {}
        self._at = 0.0

    @staticmethod
    async def _getaddrinfo(host: str, port: int) -> List[str]:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 10)
        return [info[4][0] for info in infos]

    async def allowed(self) -> set:
        if time.time() - self._at > RELAY_RESOLVE_SEC:
            self._at = time.time()
            for host, port in self.servers:
                try:
                    self._ips[(host, port)] = set(await self.resolver(host, port))
                except Exception as e:
                    log.debug('could not resolve relay %s: %s', host, e)   # keep the old ones
        out = set(self.servers)
        for (host, port), ips in self._ips.items():
            out.update((ip, port) for ip in ips)
        return out


class TakerTags:
    """Which buyer (relay client tag) each of our swaps belongs to."""

    def __init__(self, path: str):
        self.path = path
        self.tags: Dict[str, str] = {}
        try:
            with open(path) as f:
                self.tags = json.load(f)
        except (FileNotFoundError, ValueError):
            pass

    def set(self, swap_id: str, tag: str):
        if self.tags.get(swap_id) != tag:
            self.tags[swap_id] = tag
            tmp = self.path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(self.tags, f)
            os.replace(tmp, self.path)

    def _mine(self, tag: str, swaps: List[SwapData], exclude: str):
        by_id = {s.swap_id: s for s in swaps}
        return [by_id[sid] for sid, t in self.tags.items()
                if t == tag and sid != exclude and sid in by_id and is_committed(by_id[sid])]

    def pending(self, tag: str, swaps: List[SwapData], exclude: str = '') -> int:
        """This buyer's swaps with MARS committed."""
        return len(self._mine(tag, swaps, exclude))

    def unpaid(self, tag: str, swaps: List[SwapData], exclude: str = '') -> int:
        """This buyer's swaps with MARS committed and no BTC paid."""
        return sum(1 for s in self._mine(tag, swaps, exclude) if not s.btc_funding_txid)


class CappedAutoMaker(AutoMaker):
    """The Electrum-Mars Auto-Maker with the daemon's limits."""

    def __init__(self, engine: SwapEngine, orderbook: OrderBook, cfg: Config, market):
        super().__init__(engine, orderbook, cfg.swaps_dir)
        self.cfg = cfg
        self.market = market
        m = cfg.maker
        c = self.config
        c.enabled = cfg.mode == 'live'
        c.btc_receive_address = m.btc_receive_address
        c.fee_percent = m.fee_percent
        c.num_offers = len(m.offer_ladder_mars) or m.num_offers
        c.min_single_swap_sat = int(m.min_offer_mars * policy.COIN)
        c.max_single_swap_sat = int(m.max_offer_mars * policy.COIN)
        c.daily_limit_mars_sat = int(m.daily_limit_mars * policy.COIN)
        c.reserve_percent = m.reserve_percent
        c.offer_duration_hours = m.offer_minutes / 60
        c.refresh_interval_sec = m.refresh_seconds
        c.also_buy_mars = False
        self.save_config()
        self.last_error: Optional[str] = None
        self.last_refresh: Optional[float] = None
        self.paused: Optional[str] = None       # why offers are not posted now
        self._guarding = False

    def swaps(self) -> List[SwapData]:
        return self.engine.get_all_swaps()

    def inventory_sat(self) -> int:
        confirmed = self.engine.wallet.get_balance()[0]
        return confirmed + locked_sat(self.swaps())

    def posting_problem(self) -> Optional[str]:
        """Why no offers may be posted now, or None."""
        m = self.market.market
        if m.offer_rate(self.cfg.max_price_age_seconds):
            return None
        return m.problem or 'no fresh market price'

    async def fetch_market_price(self) -> Optional[dict]:
        m = self.market.market
        rate = m.offer_rate(self.cfg.max_price_age_seconds)
        if not rate:
            log.warning('not posting offers: %s', self.posting_problem())
            return None
        self.stats.last_price_mars_usd = m.mars_usd or 0.0
        self.stats.last_price_btc_usd = m.btc_usd or 0.0
        self.stats.last_rate_mars_btc = rate
        return {'mars_usd': m.mars_usd or 0.0, 'btc_usd': m.btc_usd or 0.0, 'mars_btc': rate}

    def get_available_balance_sat(self) -> int:
        swaps = self.swaps()
        inventory = self.engine.wallet.get_balance()[0] + locked_sat(swaps)
        return policy.offer_budget_sat(
            inventory, locked_sat(swaps),
            reserve_percent=self.cfg.maker.reserve_percent,
            cap_percent=self.cfg.maker.inventory_cap_percent,
            daily_remaining_sat=inventory)

    def get_remaining_daily_limit_sat(self) -> int:
        sold = sold_today_sat(self.swaps(), time.time())
        return max(0, self.config.daily_limit_mars_sat - sold)

    def _get_competing_offers(self) -> list:
        mine = {s.my_pubkey for s in self.swaps() if s.role == SwapRole.MAKER.value}
        address = self.engine.wallet.get_receiving_address()
        return [o for o in self.orderbook.get_offers()
                if o.maker_pubkey not in mine and o.maker_address != address]

    def calculate_offer_sizes(self) -> list:
        """The operator's ladder (or 1:2:3 tiers), within the budget, without
        offers too small to be worth claiming at the current Bitcoin fee."""
        total = min(self.get_available_balance_sat(), self.get_remaining_daily_limit_sat())
        sizes = policy.offer_sizes(total, self.cfg.maker)
        market_rate = self.stats.last_rate_mars_btc
        if not sizes or not market_rate:
            return sizes
        affordable = policy.affordable_sizes(
            sizes, policy.lowest_rate(market_rate, self.cfg.maker), self.fast_fee_rate(),
            self.cfg.maker.max_claim_fee_percent)
        if len(affordable) < len(sizes):
            log.info('skipping %d offer(s) too small to claim at %s sat/vB',
                     len(sizes) - len(affordable), self.fast_fee_rate())
        return affordable

    def fast_fee_rate(self) -> Optional[float]:
        """The fastest Bitcoin fee rate now (sat/vB), or None if unknown."""
        m = self.market.market
        fee = getattr(m, 'btc_fee_fast', None)
        return float(fee) if isinstance(fee, (int, float)) and fee > 0 else None

    def _too_costly(self, offer) -> bool:
        return policy.claim_too_costly(offer.btc_amount_sat, self.fast_fee_rate(),
                                       self.cfg.maker.max_claim_fee_percent)

    def calculate_tiered_rate(self, market_rate: float, tier_index: int, num_tiers: int) -> float:
        m = self.cfg.maker
        return policy.with_floor(policy.tier_rate(market_rate, tier_index, num_tiers,
                                                  m.fee_percent, m.tier_premium_percent),
                                 m.floor_sats_per_mars)

    def _adjust_rate_for_competition(self, rate: float, competing: list) -> float:
        """Undercutting never goes below the operator's floor either."""
        return policy.with_floor(super()._adjust_rate_for_competition(rate, competing),
                                 self.cfg.maker.floor_sats_per_mars)

    async def create_offers(self):
        timeout = self.cfg.maker.refresh_timeout_seconds
        try:
            self.expire_stale_offers()
            if self.cfg.mode == 'live':
                await self._refresh_with_time_limit(timeout)
                self.last_refresh = time.time()
            self.last_error = None
        except asyncio.TimeoutError:
            self.last_error = f'a refresh took over {timeout} s and was abandoned; retrying'
            log.warning(self.last_error)
            raise
        except Exception as e:
            self.last_error = str(e)
            raise

    async def _refresh_with_time_limit(self, timeout: float):
        """Run the Auto-Maker's refresh, giving up after ``timeout`` seconds.

        The Auto-Maker awaits the relays without time limits, and the relay
        client can swallow a cancellation and carry on, so asyncio.wait_for
        (which waits for the cancelled refresh to finish) once hung for 17
        minutes. Here the loop moves on at once. A refresh that is still
        running is never doubled: the next one waits its turn instead of
        posting a second set of offers.
        """
        old = getattr(self, '_refresh_task', None)
        if old is not None and not old.done():
            old.cancel()
            raise RuntimeError('an abandoned refresh is still running; not posting twice')
        task = asyncio.ensure_future(self._refresh())
        self._refresh_task = task
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()
            raise asyncio.TimeoutError()
        task.result()

    async def _refresh(self):
        """Post a fresh set of offers, or, while posting is paused, take the
        posted ones down."""
        problem = self.posting_problem()
        if problem:
            if problem != self.paused:
                log.warning('offers paused: %s', problem)
            self.paused = problem
            await self.withdraw_offers(problem)
            return
        if self.paused:
            log.info('offers resume')
        self.paused = None
        await AutoMaker.create_offers(self)

    def _refreshing(self) -> bool:
        task = getattr(self, '_refresh_task', None)
        return task is not None and not task.done()

    async def guard_offers(self):
        """Between refreshes: withdraw the posted offers at once when
        posting must pause (a price jump, sources that stop agreeing), and
        those too small to claim since fees rose."""
        if self.cfg.mode != 'live' or self._guarding or self._refreshing():
            return
        posted = self.orderbook.get_my_offers()
        if not posted:
            return
        problem = self.posting_problem()
        if problem:
            reason, only = problem, None
        elif any(self._too_costly(o) for o in posted):
            reason, only = (f'the BTC claim would cost more than '
                            f'{self.cfg.maker.max_claim_fee_percent:g}% at '
                            f'{self.fast_fee_rate()} sat/vB'), self._too_costly
        else:
            return
        self._guarding = True
        try:
            if problem:
                self.paused = problem
            await asyncio.wait_for(self.withdraw_offers(reason, only),
                                   self.cfg.maker.refresh_timeout_seconds)
        except Exception as e:
            log.warning('withdrawing offers: %s', e)
        finally:
            self._guarding = False

    async def withdraw_offers(self, reason: str, only=None) -> int:
        """Take our posted offers (those ``only`` selects) off the relays.

        An offer a buyer already took is left to the swap worker. The swap
        behind each withdrawn offer is expired at once, so an acceptance
        that still reaches a relay is never acted on.
        """
        offers = [o for o in self.orderbook.get_my_offers() if only is None or only(o)]
        if not offers:
            return 0
        network = self.engine.network
        interfaces = []
        if network is not None:
            with network.interfaces_lock:
                interfaces = list(network.interfaces.values())
        withdrawn = 0
        for offer in offers:
            if interfaces and await self._has_acceptance(offer.offer_id, interfaces):
                continue
            self.orderbook.remove_offer(offer.offer_id)
            swap = self.engine.get_swap(offer.offer_id)
            if swap and swap.state == SwapState.CREATED.value and not swap.peer_pubkey:
                swap.state = SwapState.EXPIRED.value
                swap.error_msg = f'offer withdrawn: {reason}'
                self.engine.db.save(swap)
            for iface in interfaces:
                try:
                    await iface.session.send_request('atomicswap.cancel_offer',
                                                     [offer.offer_id], timeout=10)
                except Exception:
                    pass
            withdrawn += 1
        if withdrawn:
            log.warning('withdrew %d offer(s): %s', withdrawn, reason)
        return withdrawn

    def expire_stale_offers(self) -> int:
        stale = stale_offers(self.swaps(), self.cfg.maker.offer_minutes * 60, time.time())
        for s in stale:
            s.state = SwapState.EXPIRED.value
            s.error_msg = 'offer expired without a buyer'
            self.engine.db.save(s)
        if stale:
            log.info('expired %d superseded offers', len(stale))
        self.prune_expired_offers()
        return len(stale)

    def prune_expired_offers(self, older_than_sec: float = PRUNE_AFTER_SEC) -> int:
        """Delete offers that expired without a buyer.

        Every refresh posts a fresh set, and the swap engine reads every
        record on each call, so these would otherwise pile up (about 10,700
        after two weeks with three offers) and slow every refresh. Swaps a
        buyer touched are kept forever.
        """
        path = getattr(self.engine.db, 'db_path', None)
        if not path:
            return 0
        cutoff = time.time() - older_than_sec
        conn = sqlite3.connect(path)
        try:
            n = conn.execute(
                "DELETE FROM swaps WHERE state = ? AND updated_at < ? "
                "AND json_extract(data, '$.role') = ? "
                "AND COALESCE(json_extract(data, '$.peer_pubkey'), '') = '' "
                "AND COALESCE(json_extract(data, '$.mars_funding_txid'), '') = ''",
                (SwapState.EXPIRED.value, cutoff, SwapRole.MAKER.value)).rowcount
            conn.commit()
        finally:
            conn.close()
        if n:
            log.info('pruned %d expired offers that never had a buyer', n)
            prune_extras = getattr(getattr(self.engine, 'extras', None), 'prune', None)
            if prune_extras:
                prune_extras()
        return n


class GuardedSwapWorker(SwapWorker):
    """The Electrum-Mars swap worker with the maker's rules: it refuses
    buyers who already have a swap in progress with us, and acceptances
    that leave too little time; it claims the BTC early and sees the claim
    through (MakerSwapEngine.advance_claim)."""

    def __init__(self, engine: SwapEngine, cfg: Config, password: Optional[str],
                 relays: Optional[RelayAllowlist] = None):
        super().__init__(engine, password_getter=lambda: password)
        self.cfg = cfg
        self.tags = TakerTags(os.path.join(cfg.swaps_dir, 'taker_tags.json'))
        self.relays = relays or RelayAllowlist(cfg.servers)
        self._busy_logged = set()
        self._claim_logged = {}
        self._first_seen: Dict[str, float] = {}
        # Checked by the engine right before it signs a MARS lock.
        engine.funding_guard = self._funding_problem

    async def _advance_maker(self, swap: SwapData):
        if swap.state == SwapState.MARS_LOCKED.value:
            return await self._advance_mars_locked(swap)
        if swap.state == SwapState.BTC_LOCKED.value:
            return await self._advance_btc_locked(swap)
        return await super()._advance_maker(swap)

    def _acceptance_problem(self, swap: SwapData, acceptance: dict,
                            btc_height: int, mars_height: int) -> Optional[str]:
        problem = SwapWorker._acceptance_problem(swap, acceptance, btc_height, mars_height)
        if problem:
            return problem
        left = acceptance['btc_locktime'] - btc_height
        if left < policy.MIN_ACCEPT_BLOCKS:
            return (f'only {left} Bitcoin blocks before the buyer can refund '
                    f'(need {policy.MIN_ACCEPT_BLOCKS})')
        return None

    async def _advance_btc_locked(self, swap: SwapData):
        """Claim the BTC, raise the claim's fee each block, watch it confirm."""
        self._in_flight.add(swap.swap_id)
        try:
            problem = await self.engine.advance_claim(swap.swap_id)
        finally:
            self._in_flight.discard(swap.swap_id)
        if problem and self._claim_logged.get(swap.swap_id) != problem:
            self._claim_logged[swap.swap_id] = problem
            log.warning('swap %s: not claiming the BTC: %s', swap.swap_id[:8], problem)

    async def _handle_expired(self, swap: SwapData):
        """The MARS timeout is reached. A claim already sent is still seen
        through, and once our claim has confirmed the MARS is the buyer's:
        it is never taken back. Otherwise refund the MARS."""
        if swap.role == SwapRole.MAKER.value and swap.state == SwapState.BTC_LOCKED.value:
            extra = self.engine.extras.get(swap.swap_id)
            if extra.get('btc_claims') and not extra.get('btc_claim_lost'):
                await self._advance_btc_locked(swap)
                if self.engine.extras.get(swap.swap_id).get('btc_claim_confirmed'):
                    return
        return await super()._handle_expired(swap)

    async def _advance_mars_locked(self, swap: SwapData):
        """MARS is locked: make sure the lock is out (re-sending the saved
        transaction if needed), wait for the buyer's BTC lock to confirm,
        then record it with the amount really locked (what the claim signs)."""
        try:
            await self.engine.broadcast_funding(swap)
        except Exception as e:
            log.warning('swap %s: MARS lock not broadcast yet: %s', swap.swap_id[:8], e)
        if not swap.btc_htlc_address:
            return
        found = await self.engine.btc_monitor.check_htlc_funded(
            swap.btc_htlc_address, swap.btc_amount_sat, min_confirmations=1)
        if found:
            await self.engine.record_btc_funding(swap.swap_id, found)
        else:
            await self._report_if_unpaid(swap)

    def _refuse_once(self, swap: SwapData, reason: str):
        if swap.swap_id not in self._busy_logged:
            self._busy_logged.add(swap.swap_id)
            log.warning('offer %s: not locking MARS: %s', swap.swap_id[:8], reason)

    def _exposure_problem(self, swap: SwapData) -> Optional[str]:
        m = self.cfg.maker
        return exposure_problem(swap, self.engine.get_all_swaps(),
                                self.engine.wallet.get_balance()[0], m.inventory_cap_percent,
                                int(m.daily_limit_mars * policy.COIN), time.time())

    async def _funding_problem(self, swap: SwapData) -> Tuple[Optional[str], bool]:
        """Right before MARS is locked: (reason not to, whether that is final).

        Checks the exposure cap and the daily limit against every swap as it
        is now, and that the buyer still has time to pay. Final refusals
        fail the swap, so it stops counting as committed.
        """
        problem = self._exposure_problem(swap)
        if problem:
            return problem, True
        btc_height = await self.engine.btc_monitor.get_block_height()
        mars_height = self.engine.network.get_local_height() if self.engine.network else 0
        if not btc_height or not mars_height:
            return 'no block heights to check the timing', False
        problem = self._acceptance_problem(swap, {'btc_locktime': swap.btc_locktime},
                                           btc_height, mars_height)
        return problem, bool(problem)

    def _offer_expires_at(self, swap: SwapData) -> float:
        extra = self.engine.extras.get(swap.swap_id)
        return extra.get('offer_expires_at') or swap.created_at + self.cfg.maker.offer_minutes * 60

    async def _query_acceptance(self, swap: SwapData) -> Optional[dict]:
        """The acceptance for this offer on one of the configured relays.

        Electrum-Mars asks every server the wallet is connected to,
        including peers found through server.peers.subscribe; an acceptance
        from a server the operator did not choose is never acted on.
        """
        network = self.engine.network
        if network is None:
            return None
        allowed = await self.relays.allowed()
        with network.interfaces_lock:
            interfaces = [i for i in network.interfaces.values()
                          if (str(i.server.host), int(i.server.port)) in allowed]

        async def ask(iface):
            try:
                result = await iface.session.send_request(
                    'atomicswap.get_acceptance', [swap.swap_id], timeout=15)
                return result if isinstance(result, dict) else None
            except Exception:
                return None
        for result in await asyncio.gather(*(ask(i) for i in interfaces)):
            if result:
                return result
        return None

    async def _check_for_acceptance(self, swap: SwapData) -> Optional[dict]:
        acceptance = await self._query_acceptance(swap)
        if not acceptance:
            return None
        now = time.time()
        first_seen = self._first_seen.setdefault(swap.swap_id, now)
        accepted_at = acceptance.get('accepted_at')
        arrived = (accepted_at if isinstance(accepted_at, (int, float))
                   and not isinstance(accepted_at, bool) else first_seen)
        if arrived > self._offer_expires_at(swap) + ACCEPT_GRACE_SEC:
            self._refuse_once(swap, 'the acceptance came in after the offer expired')
            return None
        problem = self._exposure_problem(swap)
        if problem:
            self._refuse_once(swap, problem)
            return None
        tag = acceptance.get('taker_tag')
        tag = tag if isinstance(tag, str) and tag else UNTAGGED
        swaps = self.engine.get_all_swaps()
        pending = self.tags.pending(tag, swaps, exclude=swap.swap_id)
        if pending >= self.cfg.maker.max_pending_per_taker:
            self._refuse_once(swap, f'the buyer already has {pending} swap(s) in progress')
            return None
        unpaid = self.tags.unpaid(tag, swaps, exclude=swap.swap_id)
        if unpaid >= self.cfg.maker.max_unpaid_per_taker:
            self._refuse_once(swap, f'the buyer has {unpaid} lock(s) not paid for yet')
            return None
        self.tags.set(swap.swap_id, tag)
        return acceptance

    async def _report_if_unpaid(self, swap: SwapData):
        """Once the buyer's pay window has closed (fewer than
        MIN_ACCEPT_BLOCKS left, when the wallets stop offering payment) and
        nothing was paid, report the abandoned lock to the relays at once.
        The MARS itself comes back at its timeout."""
        extra = self.engine.extras.get(swap.swap_id)
        if extra.get('abandoned_reported_at') or not swap.btc_locktime:
            return
        if extra.get('mars_funding_tx') and not extra.get('mars_funding_seen'):
            return              # our own lock isn't out: not the buyer's doing
        btc_height = await self.engine.btc_monitor.get_block_height()
        if not btc_height or swap.btc_locktime - btc_height >= policy.MIN_ACCEPT_BLOCKS:
            return
        paid = await self.engine.btc_monitor.address_paid(swap.btc_htlc_address, swap.btc_amount_sat)
        if paid is None or paid:
            return
        log.info('swap %s: the buyer\'s pay window closed without payment; reporting it',
                 swap.swap_id[:8])
        await self._report_abandoned(swap.swap_id)

    async def _report_abandoned(self, offer_id: str):
        """Report an acceptance to the relays, once."""
        if self.engine.extras.get(offer_id).get('abandoned_reported_at'):
            return
        await super()._report_abandoned(offer_id)
        self.engine.extras.update(offer_id, abandoned_reported_at=time.time())


def public_swap(s: SwapData) -> dict:
    """What the dashboard may show about a swap. Never keys or the secret."""
    return {
        'id': s.swap_id[:8],
        'state': s.state,
        'mars': s.mars_amount_sat / policy.COIN,
        'btc': s.btc_amount_sat / policy.COIN,
        'rate': s.rate,
        'created_at': s.created_at,
        'updated_at': s.updated_at,
        'mars_funding_txid': s.mars_funding_txid,
        'btc_funding_txid': s.btc_funding_txid,
        'btc_claim_txid': s.btc_claim_txid,
        'mars_claim_txid': s.mars_claim_txid,
    }
