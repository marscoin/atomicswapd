"""The daemon: relays, market data, the maker, and the public snapshot."""

import asyncio
import collections
import logging
import math
import os
import time
from typing import Dict, List, Optional

import aiohttp

from . import __version__, book, policy
from .alerts import Alerts
from .config import Config
from .electrumx import Relay
from .market import MarketFeed

log = logging.getLogger(__name__)

MAX_TRACKED_OFFERS = 40
HEADER_SLACK = 12          # blocks behind the relays that still count as synced


def setup_stage(maker: dict, *, mode: str, payout_set: bool, cap_percent: float) -> dict:
    """The setup stage of a maker, from its public status, plus the next step."""
    node = maker.get('node') or {}
    bal = maker.get('balance')
    min_inventory = round(policy.MIN_BALANCE_THRESHOLD_MARS / (cap_percent / 100))

    def stage(name, next_step, **extra):
        return {'stage': name, 'next': next_step, 'min_inventory_mars': min_inventory, **extra}

    if not node.get('wallet_ready'):
        err = node.get('wallet_error') or 'the wallet is not loaded'
        if err.startswith('no wallet'):
            return stage('needs_wallet', 'Create the hot wallet: atomicswapd wallet create '
                         '--seed-file /data/seed-backup.txt, then restart.')
        return stage('wallet_error', f'Fix the wallet: {err}')
    local, server = node.get('local_height'), node.get('server_height')
    if not (local and server) or local < server - HEADER_SLACK:
        pct = round(local / server * 100, 1) if local and server else 0
        return stage('syncing', f'Wait: downloading Marscoin headers ({pct}%).', progress=pct)
    if not node.get('wallet_synced'):
        return stage('syncing', 'Wait: the wallet is catching up with its history.', progress=100)
    if maker.get('error'):
        return stage('maker_error', f'Fix the maker: {maker["error"]}')
    inventory = (bal or {}).get('inventory') or 0
    if inventory <= 0:
        return stage('needs_funds', f'Send MARS to {(bal or {}).get("deposit_address")} '
                     f'(at least {min_inventory} MARS before any offer is posted).')
    if inventory < min_inventory:
        return stage('needs_funds', f'Inventory is {inventory:,.0f} MARS; offers start at '
                     f'{min_inventory} MARS. Send more to {bal.get("deposit_address")}.')
    if not payout_set:
        return stage('needs_payout_address', 'Set ATOMICSWAPD_BTC_ADDRESS to a Bitcoin '
                     'address you control.')
    if mode != 'live':
        if not maker.get('plan'):
            return stage('waiting_for_price', 'Wait for a fresh market price.')
        return stage('ready', 'Review "Would post now" on the dashboard, then set '
                     'ATOMICSWAPD_MODE=live.')
    if maker.get('stalled'):
        return stage('maker_stalled', 'Offers stopped refreshing. The daemon restarts the '
                     'maker on its own, and exits for a clean restart if that fails.')
    if not maker.get('offers'):
        return stage('live', 'Live. The first offers are posted at the next refresh '
                     '(every few minutes).')
    return stage('live', 'Live and posting offers.')


PUBLIC_BALANCE_FIGURES = ('confirmed', 'unconfirmed', 'locked', 'on_offer', 'inventory',
                          'sold_today')


def rounded(value: float, digits: int = 2) -> float:
    """``value`` to ``digits`` significant figures (12,345 -> 12,000)."""
    if not value:
        return 0
    places = digits - 1 - math.floor(math.log10(abs(value)))
    out = round(value, places)
    return int(out) if places <= 0 else out


def public_maker(maker: dict) -> dict:
    """The maker's status as the public sees it: balances to two
    significant figures and exposure to 5 points, so the snapshot doesn't
    show the hot wallet's exact holdings."""
    bal = maker.get('balance')
    if not bal:
        return maker
    shown = dict(bal)
    for key in PUBLIC_BALANCE_FIGURES:
        if isinstance(shown.get(key), (int, float)):
            shown[key] = rounded(shown[key])
    if isinstance(shown.get('exposure_percent'), (int, float)):
        shown['exposure_percent'] = 5 * round(shown['exposure_percent'] / 5)
    return {**maker, 'balance': shown}


class Service:

    def __init__(self, cfg: Config, node=None):
        self.cfg = cfg
        self.node = node
        self.started_at = time.time()
        self.relays = [Relay(s) for s in cfg.servers]
        for r in self.relays:
            r.on_tip = self._on_mars_tip
        self.session: Optional[aiohttp.ClientSession] = None
        self.market: Optional[MarketFeed] = None
        self.offers: Dict[str, dict] = {}      # merged book, by offer id
        self.taken: set = set()
        self.history: dict = {'mars_btc': [], 'mars_usd': []}
        self.events = collections.deque(maxlen=200)
        self.changed = asyncio.Event()
        self.revision = 0
        self.stop = asyncio.Event()
        self._mars_height = None
        self._swap_states: Dict[str, str] = {}
        # Electrum-Mars swap machinery (only with a wallet)
        self.engine = self.orderbook = self.worker = self.automaker = None
        self.maker_error: Optional[str] = None
        self.maker_started_at: Optional[float] = None
        self.alerts = Alerts()

    # ------------------------------------------------------------ events

    def event(self, kind: str, text: str, **data):
        self.events.append({'t': time.time(), 'kind': kind, 'text': text, **data})
        self.touch()

    def touch(self):
        self.revision += 1
        self.changed.set()

    def _publish_alerts(self):
        """Alerts raised on the wallet's thread, into the activity feed."""
        for a in self.alerts.take_new():
            self.event('alert', a['text'], alert=a['kind'])

    def _on_mars_tip(self, relay: Relay):
        h = relay.tip_height
        if h and (self._mars_height is None or h > self._mars_height):
            if self._mars_height is not None:
                self.event('mars_block', f'Marscoin block {h:,}', height=h)
            self._mars_height = h

    def _on_btc_block(self, height: int):
        self.event('btc_block', f'Bitcoin block {height:,}', height=height)

    # ------------------------------------------------------------ heights

    @property
    def mars_height(self) -> Optional[int]:
        heights = [r.tip_height for r in self.relays if r.connected and r.tip_height]
        return max(heights) if heights else None

    @property
    def mars_tip_time(self) -> Optional[int]:
        best = max((r for r in self.relays if r.connected and r.tip_height),
                   key=lambda r: r.tip_height, default=None)
        return best.tip_time if best else None

    # ------------------------------------------------------------ maker

    async def start_maker(self):
        """Wire up Electrum-Mars's swap engine around the hot wallet.

        The engine, worker and Auto-Maker run on Electrum's own event loop,
        like in the desktop wallet. The dashboard runs on a separate loop so
        wallet work (header checks, signing) never stalls it.
        """
        if not (self.node and self.node.wallet):
            return

        async def on_node_loop():
            self._create_maker()
        try:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(on_node_loop(), self.node.loop))
        except Exception as e:
            self.maker_error = str(e)
            log.exception('maker did not start')
            self.event('maker', f'Maker did not start: {e}')
            return
        if self.cfg.mode == 'live':
            self.maker_started_at = time.time()
            self.event('maker', 'Maker is live: posting offers')
        else:
            self.event('maker', 'Maker is watching: nothing is posted or locked')

    def _create_maker(self):
        from electrum_mars.plugins.atomic_swap.orderbook import OrderBook
        from .engine import MakerSwapEngine
        from .maker import (CappedAutoMaker, GuardedSwapWorker, check_btc_address,
                            check_payout_address)
        from .node import wallet_password
        import os
        if self.cfg.mode == 'live':
            check_btc_address(self.cfg.maker.btc_receive_address)
        os.makedirs(self.cfg.swaps_dir, exist_ok=True)
        self.engine = MakerSwapEngine(self.node.wallet, self.node.network, self.cfg.swaps_dir,
                                      alert=self.alerts,
                                      offer_seconds=self.cfg.maker.offer_minutes * 60,
                                      password_getter=wallet_password)
        check_payout_address(self.engine.extras, self.cfg.maker.btc_receive_address, self.alerts)
        self.orderbook = OrderBook()
        # The worker always runs: swaps already in progress must be
        # finished or refunded even in watch mode.
        self.worker = GuardedSwapWorker(self.engine, self.cfg, wallet_password())
        self.worker.start()
        self.automaker = CappedAutoMaker(self.engine, self.orderbook, self.cfg, self.market)
        if self.cfg.mode == 'live':
            self.automaker.start()

    # ------------------------------------------------------------ watchdog

    @property
    def stall_seconds(self) -> float:
        m = self.cfg.maker
        return 3 * m.refresh_seconds + m.refresh_timeout_seconds

    def maker_stalled(self) -> bool:
        """Live, but no refresh has finished for three intervals."""
        if self.cfg.mode != 'live' or not self.automaker:
            return False
        last = self.automaker.last_refresh or self.maker_started_at
        return last is not None and time.time() - last > self.stall_seconds

    def _restart_automaker(self):
        """Runs on the wallet's loop: replace a stuck Auto-Maker task."""
        a = self.automaker
        if a._task:
            a._task.cancel()
            a._task = None
        a.start()

    async def _watch_maker(self, check_seconds: float = 60):
        """Restart a stalled Auto-Maker; if that does not help, exit.

        On 2026-11-19 the Auto-Maker stopped refreshing while everything else
        looked healthy, and the book stayed empty for five days. The platform
        restarts the machine when the process exits.
        """
        restarted_at = None
        while not self.stop.is_set():
            await asyncio.sleep(check_seconds)
            if not self.maker_stalled():
                restarted_at = None
                continue
            if restarted_at is None:
                log.error('maker stalled: no refresh for over %d s; restarting it',
                          self.stall_seconds)
                self.event('maker', 'Offers stopped refreshing; restarting the maker')
                self.node.loop.call_soon_threadsafe(self._restart_automaker)
                restarted_at = time.time()
                self.maker_started_at = restarted_at
            elif time.time() - restarted_at > self.stall_seconds:
                log.critical('maker still stalled after a restart; exiting so the '
                             'machine restarts')
                logging.shutdown()
                os._exit(1)

    def _my_offers(self) -> list:
        """Our posted offers, read from the dashboard thread without
        touching the order book's own (mutating) helpers."""
        if not self.orderbook:
            return []
        now = time.time()
        for _ in range(3):
            try:
                return [o for o in list(self.orderbook._my_offers.values()) if o.expires_at > now]
            except RuntimeError:   # changed while we read it
                continue
        return []

    def setup_status(self, maker: dict) -> dict:
        """Where this maker is in its setup, and the one thing to do next.

        Meant for operators and for agents running the daemon: the same
        answer appears on the dashboard, in /api/snapshot and in
        `atomicswapd status`.
        """
        return setup_stage(maker, mode=self.cfg.mode,
                           payout_set=bool(self.cfg.maker.btc_receive_address),
                           cap_percent=self.cfg.maker.inventory_cap_percent)

    def maker_status(self) -> dict:
        node = self.node.status() if self.node else {'wallet_ready': False,
                                                      'wallet_error': 'no Electrum-Mars node'}
        out = {'mode': self.cfg.mode, 'node': node, 'error': self.maker_error,
               'cap_percent': self.cfg.maker.inventory_cap_percent,
               'reserve_percent': self.cfg.maker.reserve_percent,
               'fee_percent': self.cfg.maker.fee_percent,
               'max_pending_per_taker': self.cfg.maker.max_pending_per_taker,
               'alerts': self.alerts.recent(),
               'balance': None, 'offers': [], 'swaps': [], 'plan': []}
        if not self.engine:
            return out
        from .maker import locked_sat, public_swap, sold_today_sat
        wallet = self.node.wallet
        confirmed, unconfirmed = wallet.get_balance()[:2]
        swaps = self.engine.get_all_swaps()
        maker_swaps = [s for s in swaps if s.role == 'maker']
        locked = locked_sat(maker_swaps)
        inventory = confirmed + locked
        my_offers = self._my_offers()
        on_offer = sum(o.mars_amount_sat for o in my_offers)
        out['balance'] = {
            'confirmed': confirmed / policy.COIN,
            'unconfirmed': unconfirmed / policy.COIN,
            'locked': locked / policy.COIN,
            'on_offer': on_offer / policy.COIN,
            'inventory': inventory / policy.COIN,
            'exposure_percent': round((locked + on_offer) / inventory * 100, 1) if inventory else 0,
            'sold_today': sold_today_sat(maker_swaps, time.time()) / policy.COIN,
            'deposit_address': wallet.get_receiving_address(),
        }
        now = time.time()
        out['offers'] = [{'id': o.offer_id[:12], 'mars': o.mars_amount_sat / policy.COIN,
                          'btc': o.btc_amount_sat / policy.COIN, 'rate': o.rate,
                          'expires_in': round(o.expires_at - now)}
                         for o in my_offers]
        # A posted offer is a 'created' swap with no buyer yet; those belong
        # to the order book, not to the list of swaps.
        shown = [s for s in sorted(maker_swaps, key=lambda s: s.updated_at, reverse=True)
                 if s.state != 'expired' and not (s.state == 'created' and not s.peer_pubkey)][:25]
        out['swaps'] = [public_swap(s) for s in shown]
        out['totals'] = {
            'completed': sum(1 for s in maker_swaps if s.state in ('btc_claimed', 'completed')),
            'refunded': sum(1 for s in maker_swaps if s.state == 'mars_refunded'),
            'mars_sold': sum(s.mars_amount_sat for s in maker_swaps
                             if s.state in ('btc_claimed', 'completed')) / policy.COIN,
            'btc_earned': sum(s.btc_amount_sat for s in maker_swaps
                              if s.state in ('btc_claimed', 'completed')) / policy.COIN,
        }
        if self.automaker:
            out['last_refresh'] = self.automaker.last_refresh
            out['stalled'] = self.maker_stalled()
            if self.automaker.last_error:
                out['refresh_error'] = self.automaker.last_error
            m = self.market.market if self.market else None
            if self.automaker.paused:
                out['paused'] = self.automaker.paused
            competing = [o['rate'] for o in self._public_offers() if not o['ours']]
            plan = policy.plan_offers(
                market_rate=m.offer_rate(self.cfg.max_price_age_seconds) if m else None,
                inventory_sat=inventory, locked_sat=locked,
                daily_remaining_sat=self.automaker.get_remaining_daily_limit_sat(),
                competing_rates=competing, maker=self.cfg.maker,
                btc_fee_rate=self.automaker.fast_fee_rate())
            out['plan'] = [p.to_dict() for p in plan]
        return out

    def _track_swaps(self):
        if not self.engine:
            return
        for s in self.engine.get_all_swaps():
            old = self._swap_states.get(s.swap_id)
            if old != s.state:
                self._swap_states[s.swap_id] = s.state
                if old is not None and s.state != 'expired':
                    self.event('swap', f'Swap {s.swap_id[:8]}: {s.state.replace("_", " ")}',
                               swap=s.swap_id[:8], state=s.state)

    # ------------------------------------------------------------ order book

    def _our_offer_ids(self) -> set:
        return {o.offer_id for o in self._my_offers()}

    def _public_offers(self) -> List[dict]:
        m = self.market.market if self.market else None
        now = time.time()
        ours = self._our_offer_ids()
        offers = []
        for oid, e in self.offers.items():
            try:
                offers.append(book.public_offer(
                    e, now=now, market_rate=m.mars_btc if m else None,
                    mars_height=self.mars_height, btc_height=m.btc_height if m else None,
                    taken=oid in self.taken, ours=oid in ours))
            except Exception as ex:          # one bad offer never breaks the snapshot
                log.debug('skipping offer %s: %s', str(oid)[:12], ex)
        return book.sorted_book(offers)

    async def _poll_book(self):
        while not self.stop.is_set():
            per_relay = {}
            for r in self.relays:
                if r.connected:
                    try:
                        per_relay[r.server.label] = await r.get_offers()
                    except Exception as e:
                        log.debug('get_offers %s: %s', r.server.label, e)
            now = time.time()
            merged = book.merge_offers(per_relay, now) if per_relay else self.offers
            for oid in merged.keys() - self.offers.keys():
                o = merged[oid]['raw']
                self.event('offer', f'New offer: {int(o["mars_amount_sat"]) / 1e8:,.0f} MARS',
                           offer=oid[:12])
            for oid in self.offers.keys() - merged.keys():
                if oid not in self.taken:
                    self.event('offer_gone', f'Offer {oid[:8]} withdrawn or expired', offer=oid[:12])
            self.offers = merged
            self._publish_alerts()
            await self._poll_acceptances()
            if self.automaker:
                # Swap state belongs to Electrum's loop; change it there.
                self.node.loop.call_soon_threadsafe(self.automaker.expire_stale_offers)
                if self.cfg.mode == 'live':
                    asyncio.run_coroutine_threadsafe(self.automaker.guard_offers(), self.node.loop)
            self._track_swaps()
            self.touch()
            try:
                await asyncio.wait_for(self.stop.wait(), self.cfg.poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def _poll_acceptances(self):
        for oid in list(self.offers)[:MAX_TRACKED_OFFERS]:
            if oid in self.taken:
                continue
            for r in self.relays:
                if not r.connected:
                    continue
                try:
                    if await r.get_acceptance(oid):
                        self.taken.add(oid)
                        self.event('taken', f'Offer {oid[:8]} accepted by a buyer', offer=oid[:12])
                        break
                except Exception:
                    pass
        self.taken &= set(self.offers)

    # ------------------------------------------------------------ history

    async def _poll_history(self):
        url = 'https://api.coingecko.com/api/v3/coins/marscoin/market_chart?vs_currency={}&days=30'
        retry = 60
        while not self.stop.is_set():
            ok = True
            for key, cur in (('mars_btc', 'btc'), ('mars_usd', 'usd')):
                try:
                    async with self.session.get(url.format(cur)) as resp:
                        resp.raise_for_status()
                        data = await resp.json(content_type=None)
                    points = [[int(t / 1000), p] for t, p in data.get('prices', [])]
                    if not points:
                        raise ValueError('no price points')
                    self.history[key] = points
                except Exception as e:
                    ok = False
                    log.warning('price history (%s): %s', cur, e)
            # A failed fetch (CoinGecko rate-limits its free API) is retried
            # within minutes, not at the next half-hourly refresh.
            delay = 1800 if ok else retry
            retry = 60 if ok else min(retry * 2, 900)
            try:
                await asyncio.wait_for(self.stop.wait(), delay)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------ snapshot

    def snapshot(self) -> dict:
        m = self.market.market if self.market else None
        offers = self._public_offers()
        maker = self.maker_status()
        setup = self.setup_status(maker)          # from the exact figures
        return {
            'version': __version__,
            'revision': self.revision,
            'now': time.time(),
            'started_at': self.started_at,
            'mode': self.cfg.mode,
            'chains': {
                'mars': {'height': self.mars_height, 'tip_time': self.mars_tip_time,
                         'block_sec': policy.MARS_BLOCK_SEC},
                'btc': {'height': m.btc_height if m else None,
                        'tip_time': m.btc_tip_time if m else None,
                        'fee_fast': m.btc_fee_fast if m else None,
                        'fee_hour': m.btc_fee_hour if m else None,
                        'block_sec': policy.BTC_BLOCK_SEC},
            },
            'market': m.to_dict() if m else None,
            'relays': [r.status() for r in self.relays],
            'book': offers,
            'depth': book.depth(offers),
            'timeline': policy.timeline(self.mars_height, m.btc_height if m else None),
            'maker': public_maker(maker),
            'setup': setup,
            'events': list(self.events)[-60:],
        }

    # ------------------------------------------------------------ agent API

    def agent_state(self) -> dict:
        """The public state behind /api/v1, before any formatting.

        The same data as the snapshot: the merged order book, the market
        feed, the chain tips, and the maker's swaps reduced to amounts,
        states and times. Never keys, secrets, addresses or balances.
        """
        m = self.market.market if self.market else None
        swaps = []
        if self.engine:
            swaps = [{'id': s.swap_id[:8], 'state': s.state,
                      'mars_amount_sat': s.mars_amount_sat, 'btc_amount_sat': s.btc_amount_sat,
                      'created_at': s.created_at, 'updated_at': s.updated_at,
                      'accepted': bool(s.peer_pubkey)}
                     for s in self.engine.get_all_swaps() if s.role == 'maker']
        return {
            'version': __version__,
            'mode': self.cfg.mode,
            'market': m,
            'max_price_age_seconds': self.cfg.max_price_age_seconds,
            'mars_height': self.mars_height,
            'mars_tip_time': self.mars_tip_time,
            'offers': dict(self.offers),
            'taken': set(self.taken),
            'ours': self._our_offer_ids(),
            'maker_running': bool(self.engine) and not self.maker_error,
            'maker_swaps': swaps,
            'relays': [{'host': s.host, 'port': s.port, 'tls_verify': s.tls_verify}
                       for s in self.cfg.servers],
            'relays_connected': sum(1 for r in self.relays if r.connected),
            'maker_config': {
                'offer_minutes': self.cfg.maker.offer_minutes,
                'refresh_seconds': self.cfg.maker.refresh_seconds,
                'max_pending_per_taker': self.cfg.maker.max_pending_per_taker,
                'max_unpaid_per_taker': self.cfg.maker.max_unpaid_per_taker,
                'min_offer_mars': self.cfg.maker.min_offer_mars,
                'max_offer_mars': self.cfg.maker.max_offer_mars,
            },
            'poll_seconds': self.cfg.poll_seconds,
            'public_url': self.cfg.public_url,
        }

    # ------------------------------------------------------------ run

    async def _wait_for_price(self, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stop.is_set():
            if self.market.market.rate:
                return True
            await asyncio.sleep(0.5)
        log.warning('no market price after %.0f s; the maker will retry at its next refresh', timeout)
        return False

    async def run(self):
        timeout = aiohttp.ClientTimeout(total=20)
        self.session = aiohttp.ClientSession(timeout=timeout,
                                             headers={'User-Agent': f'atomicswapd/{__version__}'})
        cfg = self.cfg
        self.market = MarketFeed(self.session, max_age=cfg.max_price_age_seconds,
                                 max_spread_percent=cfg.price_max_spread_percent,
                                 jump_percent=cfg.price_jump_percent,
                                 jump_window_sec=cfg.price_jump_window_minutes * 60,
                                 jump_pause_sec=cfg.price_jump_pause_minutes * 60)
        self.market.on_btc_block = self._on_btc_block
        tasks = [asyncio.create_task(r.run(self.stop)) for r in self.relays]
        tasks.append(asyncio.create_task(self.market.run(self.stop, self.cfg.market_seconds)))
        # The Auto-Maker posts its first offers as soon as it starts; give it
        # a price to work with, or it skips a whole refresh interval.
        await self._wait_for_price(45)
        await self.start_maker()
        tasks.append(asyncio.create_task(self._poll_book()))
        tasks.append(asyncio.create_task(self._poll_history()))
        if self.cfg.mode == 'live' and self.node:
            tasks.append(asyncio.create_task(self._watch_maker()))
        try:
            await self.stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.session.close()
