"""Market data: MARS and BTC prices, the Bitcoin tip and fee rates.

Every value carries the time it was fetched. There are no fallback
prices: a stale or missing price means no offers, never a guessed one.

The MARS/BTC rate comes from three independent sources:

* price.marscoin.org (CoinMarketCap's MARS/USD) over mempool.space's BTC/USD,
* CoinGecko's MARS/BTC,
* CoinPaprika's MARS/BTC.

Offers are priced only while at least two of them are fresh and agree
within ``max_spread_percent``; the rate is the median of the agreeing ones.
After a sudden jump of the agreed rate, offers pause for a while. Why
offers are paused is in ``Market.problem`` (and ``Market.error``).
"""

import asyncio
import logging
import math
import statistics
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import aiohttp

log = logging.getLogger(__name__)

MARS_PRICE_URL = 'https://price.marscoin.org/json/'
BTC_PRICE_URL = 'https://mempool.space/api/v1/prices'
COINGECKO_URL = ('https://api.coingecko.com/api/v3/simple/price'
                 '?ids=marscoin&vs_currencies=btc,usd&include_last_updated_at=true')
COINPAPRIKA_URL = 'https://api.coinpaprika.com/v1/tickers/mars-marscoin?quotes=USD,BTC'
BTC_BLOCKS_URL = 'https://mempool.space/api/v1/blocks'
BTC_FEES_URL = 'https://mempool.space/api/v1/fees/recommended'
MARS_CMC_ID = '154'
SOURCES = ('marscoin', 'coingecko', 'coinpaprika')


@dataclass
class Quote:
    """One source's MARS/BTC rate and the time the source gives for it."""
    mars_btc: Optional[float] = None
    at: Optional[float] = None
    error: Optional[str] = None


@dataclass
class Market:
    mars_usd: Optional[float] = None
    btc_usd: Optional[float] = None
    prices_at: Optional[float] = None
    btc_height: Optional[int] = None
    btc_tip_time: Optional[int] = None
    btc_at: Optional[float] = None
    btc_fee_fast: Optional[float] = None    # sat/vB
    btc_fee_hour: Optional[float] = None
    error: Optional[str] = None
    # The MARS/BTC rate at least two sources agree on, and from which sources.
    rate: Optional[float] = None
    rate_sources: List[str] = field(default_factory=list)
    sources: Dict[str, dict] = field(default_factory=dict)
    # Why offers are paused (sources missing or disagreeing, a jump), or None.
    problem: Optional[str] = None
    paused_until: Optional[float] = None

    @property
    def mars_btc(self) -> Optional[float]:
        """The agreed rate; for display only, a single source's when there is none."""
        if self.rate:
            return self.rate
        if self.mars_usd and self.btc_usd:
            return self.mars_usd / self.btc_usd
        return None

    def price_age(self, now: Optional[float] = None) -> Optional[float]:
        if self.prices_at is None:
            return None
        return (now or time.time()) - self.prices_at

    def offer_rate(self, max_age: float, now: Optional[float] = None) -> Optional[float]:
        """The rate to price offers at, or None while offers must pause."""
        age = self.price_age(now)
        if self.problem or not self.rate or age is None or age > max_age:
            return None
        return self.rate

    def to_dict(self) -> dict:
        d = asdict(self)
        d['mars_btc'] = self.mars_btc
        d['sats_per_mars'] = round(self.mars_btc * 1e8, 2) if self.mars_btc else None
        return d


# ---------------------------------------------------------------- parsing

def _timestamp(value) -> Optional[float]:
    """Unix seconds from a number or an ISO 8601 string; None if neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) and value > 0 else None
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _positive(value, what: str) -> float:
    price = float(value)
    if not (math.isfinite(price) and price > 0):
        raise ValueError(f'{what} is not a positive number')
    return price


def parse_mars_usd(data: dict) -> float:
    return _positive(data['data'][MARS_CMC_ID]['quote']['USD']['price'], 'MARS price')


def parse_btc_usd(data: dict) -> float:
    return _positive(data['USD'], 'BTC price')


def quote_marscoin(mars_data: dict, btc_data: dict, now: float) -> Quote:
    """Dated by the MARS quote: BTC/USD (refreshed every few minutes by
    mempool.space) moves too little to make the rate stale."""
    entry = mars_data['data'][MARS_CMC_ID]
    at = _timestamp(entry['quote']['USD'].get('last_updated') or entry.get('last_updated'))
    return Quote(parse_mars_usd(mars_data) / parse_btc_usd(btc_data), at or now)


def quote_coingecko(data: dict, now: float) -> Quote:
    entry = data['marscoin']
    return Quote(_positive(entry['btc'], 'CoinGecko MARS/BTC'),
                 _timestamp(entry.get('last_updated_at')) or now)


def quote_coinpaprika(data: dict, now: float) -> Quote:
    return Quote(_positive(data['quotes']['BTC']['price'], 'CoinPaprika MARS/BTC'),
                 _timestamp(data.get('last_updated')) or now)


def agreed_rate(quotes: Dict[str, Quote], now: float, max_age: float,
                max_spread_percent: float) -> Tuple[Optional[float], List[str], Optional[str]]:
    """(rate, sources used, problem).

    Of the fresh quotes, takes the largest group whose highest and lowest
    rate differ by at most ``max_spread_percent``; it needs two members.
    Between two equally large groups it takes the dearer one, so a single
    source quoting low can't make the maker sell cheap. The rate is the
    group's median.
    """
    fresh = sorted((q.mars_btc, name) for name, q in quotes.items()
                   if q.mars_btc and q.at is not None and now - min(q.at, now) <= max_age)
    if len(fresh) < 2:
        have = ', '.join(n for _, n in fresh) or 'none'
        return None, [], f'only {len(fresh)} fresh price source(s) ({have}); offers need 2 that agree'
    best: List[Tuple[float, str]] = []
    for i, (low, _) in enumerate(fresh):
        group = [q for q in fresh[i:] if q[0] <= low * (1 + max_spread_percent / 100)]
        if len(group) >= 2 and (len(group) > len(best) or (
                len(group) == len(best) and statistics.median(r for r, _ in group)
                > statistics.median(r for r, _ in best))):
            best = group
    if not best:
        listed = ', '.join(f'{n} {r * 1e8:.1f}' for r, n in fresh)
        return None, [], (f'price sources disagree by more than {max_spread_percent:g}% '
                          f'(sats per MARS: {listed})')
    return statistics.median(r for r, _ in best), [n for _, n in best], None


# ---------------------------------------------------------------- the feed

class MarketFeed:

    def __init__(self, session: aiohttp.ClientSession, *, max_age: float = 600,
                 max_spread_percent: float = 15, jump_percent: float = 10,
                 jump_window_sec: float = 900, jump_pause_sec: float = 1800):
        self.session = session
        self.market = Market()
        self.on_btc_block = None  # callback(height)
        self.max_age = max_age
        self.max_spread_percent = max_spread_percent
        self.jump_percent = jump_percent
        self.jump_window_sec = jump_window_sec
        self.jump_pause_sec = jump_pause_sec
        self.quotes: Dict[str, Quote] = {name: Quote() for name in SOURCES}
        self._recent: List[Tuple[float, float]] = []     # (time, agreed rate)
        self._logged_problem: Optional[str] = None

    async def _json(self, url: str):
        async with self.session.get(url) as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)

    async def refresh_prices(self) -> List[str]:
        """Fetch every source; returns the errors (an empty list if none)."""
        mars, btc, gecko, paprika = await asyncio.gather(
            self._json(MARS_PRICE_URL), self._json(BTC_PRICE_URL),
            self._json(COINGECKO_URL), self._json(COINPAPRIKA_URL), return_exceptions=True)
        now = time.time()
        m = self.market
        for attr, parse, data in (('mars_usd', parse_mars_usd, mars), ('btc_usd', parse_btc_usd, btc)):
            try:
                setattr(m, attr, parse(data))
            except Exception:
                pass
        errors = []
        for name, inputs, build in (
                ('marscoin', (mars, btc), quote_marscoin),
                ('coingecko', (gecko,), quote_coingecko),
                ('coinpaprika', (paprika,), quote_coinpaprika)):
            try:
                for result in inputs:
                    if isinstance(result, BaseException):
                        raise result
                self.quotes[name] = build(*inputs, now)
            except Exception as e:
                # Keep the last good quote: its age decides whether it still counts.
                self.quotes[name].error = f'{type(e).__name__}: {e}'[:200]
                errors.append(f'{name}: {e}')
        self.update(now)
        return errors

    def update(self, now: float):
        """Recompute the agreed rate and whether offers must pause."""
        m = self.market
        m.sources = {name: asdict(q) for name, q in self.quotes.items()}
        rate, used, problem = agreed_rate(self.quotes, now, self.max_age, self.max_spread_percent)
        if rate:
            m.rate, m.rate_sources = rate, used
            m.prices_at = min(min(self.quotes[n].at, now) for n in used)
            self._check_jump(rate, now)
        else:
            m.rate, m.rate_sources = None, []
        if not problem and m.paused_until and now < m.paused_until:
            problem = (f'the price moved more than {self.jump_percent:g}% within '
                       f'{self.jump_window_sec / 60:.0f} min; offers paused until '
                       f'{time.strftime("%H:%M UTC", time.gmtime(m.paused_until))}')
        m.problem = problem
        if problem != self._logged_problem:
            self._logged_problem = problem
            if problem:
                log.warning('not pricing offers: %s', problem)
            else:
                log.info('prices agree again (%s); offers resume', ', '.join(used))

    def _check_jump(self, rate: float, now: float):
        self._recent = [(t, r) for t, r in self._recent if now - t <= self.jump_window_sec]
        for _, earlier in self._recent:
            if abs(rate / earlier - 1) * 100 > self.jump_percent:
                self.market.paused_until = now + self.jump_pause_sec
                self._recent = [(now, rate)]
                log.warning('MARS/BTC moved from %.1f to %.1f sats within %.0f min; pausing offers',
                            earlier * 1e8, rate * 1e8, self.jump_window_sec / 60)
                return
        self._recent.append((now, rate))

    async def refresh_bitcoin(self):
        blocks = await self._json(BTC_BLOCKS_URL)
        tip = blocks[0]
        m = self.market
        new_block = m.btc_height is not None and tip['height'] > m.btc_height
        m.btc_height, m.btc_tip_time, m.btc_at = tip['height'], tip['timestamp'], time.time()
        try:
            fees = await self._json(BTC_FEES_URL)
            m.btc_fee_fast, m.btc_fee_hour = fees.get('fastestFee'), fees.get('hourFee')
        except Exception as e:
            log.debug('fee fetch failed: %s', e)
        if new_block and self.on_btc_block:
            self.on_btc_block(tip['height'])

    async def run(self, stop: asyncio.Event, price_every: float, btc_every: float = 20):
        next_price = 0.0
        price_errors: List[str] = []
        while not stop.is_set():
            errors = []
            if time.monotonic() >= next_price:
                try:
                    price_errors = [f'prices: {e}' for e in await self.refresh_prices()]
                except Exception as e:
                    price_errors = [f'prices: {e}']
                # Without an agreed rate, try again soon; one source failing
                # (CoinGecko rate-limits) waits for the next round.
                next_price = time.monotonic() + (15 if self.market.rate is None else price_every)
            errors.extend(price_errors)
            try:
                await self.refresh_bitcoin()
            except Exception as e:
                errors.append(f'bitcoin: {e}')
            if errors:
                log.warning('market feed: %s', '; '.join(errors))
            if self.market.problem:
                errors.append(f'offers paused: {self.market.problem}')
            self.market.error = '; '.join(errors) or None
            try:
                await asyncio.wait_for(stop.wait(), btc_every)
            except asyncio.TimeoutError:
                pass
