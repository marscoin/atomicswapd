"""The public order book, merged from every relay."""

import math
import time
from typing import Dict, Iterable, List, Optional

from . import policy

COIN = policy.COIN


def merge_offers(per_relay: Dict[str, Iterable[dict]], now: float) -> Dict[str, dict]:
    """One entry per offer id, remembering which relays carry it.

    Relays may hold slightly different copies; the most recently seen one
    wins. Expired and malformed offers are dropped.
    """
    merged: Dict[str, dict] = {}
    for relay, offers in per_relay.items():
        if not isinstance(offers, (list, tuple)):
            continue
        for o in offers:
            try:
                oid, mars_sat, btc_sat, expires_at, last_seen = _checked(o)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if mars_sat <= 0 or btc_sat <= 0 or expires_at <= now:
                continue
            entry = merged.get(oid)
            if entry is None or last_seen > entry['last_seen']:
                merged[oid] = {'raw': o, 'relays': set(entry['relays']) if entry else set(),
                               'last_seen': last_seen}
            merged[oid]['relays'].add(relay)
    return merged


def _whole(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError('not a number')
    number = float(value)
    if not math.isfinite(number) or number != int(number):
        raise ValueError('not a whole number')
    return int(number)


def _finite(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError('not a number')
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('not finite')
    return number


def _checked(o):
    """The fields every view of an offer relies on, or an exception.

    Offers are untrusted relay data; anything that would make a view fail
    (a missing field, NaN, a string where a number belongs) drops the
    offer here, so one bad offer never breaks the book or the snapshot.
    """
    if not isinstance(o, dict):
        raise TypeError('an offer must be an object')
    oid = o['offer_id']
    if not isinstance(oid, str) or not oid:
        raise ValueError('bad offer id')
    _whole(o.get('mars_locktime') or 0)
    address = o.get('maker_address')
    if address is not None and not isinstance(address, str):
        raise TypeError('bad maker address')
    return (oid, _whole(o['mars_amount_sat']), _whole(o['btc_amount_sat']),
            _finite(o['expires_at']), _finite(o.get('last_seen') or 0))


def public_offer(entry: dict, *, now: float, market_rate: Optional[float],
                 mars_height: Optional[int], btc_height: Optional[int],
                 taken: bool, ours: bool) -> dict:
    o = entry['raw']
    mars_sat, btc_sat = _whole(o['mars_amount_sat']), _whole(o['btc_amount_sat'])
    rate = btc_sat / mars_sat
    mars_locktime = _whole(o.get('mars_locktime') or 0)
    address = str(o.get('maker_address') or '')
    return {
        'id': str(o['offer_id'])[:12],
        'mars': mars_sat / COIN,
        'btc': btc_sat / COIN,
        'rate': rate,
        'sats_per_mars': round(rate * COIN, 2),
        'premium_percent': round((rate / market_rate - 1) * 100, 2) if market_rate else None,
        'expires_in': round(_finite(o['expires_at']) - now),
        'maker': address[:6] + '…' + address[-4:] if len(address) > 12 else address,
        'relays': len(entry['relays']),
        'taken': taken,
        'ours': ours,
        'mars_locktime': mars_locktime,
        'safety': policy.offer_safety(mars_locktime, mars_height, btc_height),
    }


def sorted_book(offers: List[dict]) -> List[dict]:
    """Cheapest first, like an ask ladder."""
    return sorted(offers, key=lambda o: (o['rate'], -o['mars']))


def depth(offers: List[dict]) -> List[dict]:
    """Cumulative MARS available at or below each price (open offers only)."""
    total = 0.0
    out = []
    for o in sorted_book([o for o in offers if not o['taken']]):
        total += o['mars']
        out.append({'sats_per_mars': o['sats_per_mars'], 'cumulative_mars': round(total, 8)})
    return out


def quote(offers: List[dict], btc_amount: float) -> Optional[dict]:
    """The single open, safe offer a buyer with ``btc_amount`` BTC would take.

    Swaps fill one whole offer, so this picks the cheapest offer whose
    full price fits the budget.
    """
    fits = [o for o in sorted_book(offers)
            if not o['taken'] and o['safety'].get('safe') and o['btc'] <= btc_amount + 1e-12]
    return fits[0] if fits else None
