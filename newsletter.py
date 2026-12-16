#!/usr/bin/env python3
"""
The Pokémon TCG Sniper: a daily vintage Pokémon market newsletter (Gen 1-6, WOTC through XY).
made by cradi

Every run it:
  1. reads TCGplayer market prices for every English Pokémon set from Base Set through XY Evolutions
     (via tcgcsv.com, a free daily mirror of TCGplayer's price data)
  2. saves each day's prices to build its own history (charts use TCGplayer's own price history)
  3. finds the cards (no commons/uncommons) with the biggest moves, re-checked against TCGplayer's
     Near Mint market price for the exact printing (1st Edition / Unlimited / Reverse Holo kept apart)
  4. looks up live MP-or-better listings from reputable sellers and shows them as a % of market
  5. builds a newsletter email with card images and price charts, and sends it with Gmail

Run locally:  python newsletter.py --no-email      (writes out/newsletter.html to preview)
"""
import argparse, datetime as dt, gzip, html, io, json, os, re, smtplib, ssl
import sys, time, urllib.error, urllib.request
from email.message import EmailMessage
from zoneinfo import ZoneInfo
from email.utils import make_msgid

BASE = 'https://tcgcsv.com'
CATEGORY = 3                      # Pokémon (English)
UA = 'BackwallReport/1.0 (personal daily market newsletter)'
ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, 'data')
HIST_FILE = os.path.join(DATA_DIR, 'history.json.gz')
OUT_DIR = os.path.join(ROOT, 'out')

DEFAULTS = {
    "window_days": 3,             # compare today's Near Mint market price with this many days ago
    "min_price": 20,              # ignore cards under this market price (before and after)
    "movers_n": 20,               # cards in "Other market movers"
    "candidates": 25,             # cards per direction re-checked against TCGplayer's Near Mint prices
    "listing_conditions": ["Near Mint", "Lightly Played", "Moderately Played"],
    "listing_min_rating": 98,     # seller feedback %
    "listing_min_sales": 500,     # seller total sales
    "listings_shown": 3,          # listings shown under each of the 4 featured cards
    "deal_pct": 33.3,             # Deal Radar: listing at or under this % of Near Mint market
    "deal_min_price": 20,
    "deal_candidates": 450,
    "deal_fill_pct": 50,          # if fewer than deals_top_n deals, fill the list with listings up to this %
    "deals_only_n": 40,           # cards in the noon / 6pm Deal Radar emails
    "live_deal_candidates": 1500, # cards re-checked in detail for those emails (stops early at 40 deals)
    "deal_vs_condition": 0.7,     # ...and at or under 70% of the market price for its own condition
    "deals_top_n": 20,
    "chart_days": 60,             # length of the price charts
    "last_set_date": "2016-12-01",  # sets released after this are not Gen 1-6
    "include_sets": ["^POP Series", "^Nintendo Promos$", "Best of Game", "^McDonald's Promos 20(0\\d|1[0-6])$"],
    "exclude_sets": ["^SM ", "Sun & Moon", "World Championship", "Jumbo", "Trainer Kit", "Miscellaneous",
                     "Deck Exclusives", "League & Championship", "Countdown Calendar"],
    "exclude_rarities": ["Common", "Uncommon", "Code Card", "None", ""],
    "newsletter_name": "The Pokémon TCG Sniper",
    "send_to": [],
}


# ---------------------------------------------------------------- helpers
LOG_LINES = []


def log(*a):
    line = ' '.join(str(x) for x in a)
    LOG_LINES.append(f'{dt.datetime.now(dt.timezone.utc):%H:%M:%S} {line}')
    print(line, flush=True)


def http_get(url, binary=False, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                data = r.read()
            time.sleep(0.25)      # be polite to tcgcsv
            return data if binary else data.decode('utf-8')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except Exception as e:  # network hiccup
            err = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f'GET {url} failed: {err}')


def get_json(url):
    return json.loads(http_get(url))


def results(obj):
    return obj.get('results', []) if isinstance(obj, dict) else (obj or [])


def load_config():
    cfg = dict(DEFAULTS)
    p = os.path.join(ROOT, 'config.json')
    if os.path.exists(p):
        with open(p) as f:
            user = json.load(f)
        cfg.update({k: v for k, v in user.items() if not k.startswith('_')})
    return cfg


def d2s(d):
    return d.isoformat()


def s2d(s):
    return dt.date.fromisoformat(s[:10])


# ---------------------------------------------------------------- catalog
def pick_groups(cfg):
    groups = results(get_json(f'{BASE}/tcgplayer/{CATEGORY}/groups'))
    inc = [re.compile(p, re.I) for p in cfg['include_sets']]
    exc = [re.compile(p, re.I) for p in cfg['exclude_sets']]
    keep = []
    for g in groups:
        name, pub = g.get('name', ''), (g.get('publishedOn') or '')[:10]
        if any(p.search(name) for p in exc):
            continue
        if (pub and pub < cfg['last_set_date']) or any(p.search(name) for p in inc):
            keep.append(g)
    return keep


def ext(prod, field):
    for e in prod.get('extendedData') or []:
        if e.get('name') == field or e.get('displayName') == field:
            return str(e.get('value') or '')
    return ''


def load_catalog(cfg):
    """Cards worth tracking + today's prices. Returns (cards, prices) where
    cards[pid] = {...} and prices['pid|printing'] = {market, low}."""
    groups = pick_groups(cfg)
    log(f'{len(groups)} Gen 1-6 sets')
    bad = set(cfg['exclude_rarities'])
    cards, prices = {}, {}
    for g in groups:
        gid = g['groupId']
        try:
            prods = results(get_json(f'{BASE}/tcgplayer/{CATEGORY}/{gid}/products'))
            pr = results(get_json(f'{BASE}/tcgplayer/{CATEGORY}/{gid}/prices'))
        except Exception as e:
            log(f'  ! {g["name"]}: {e}')
            continue
        n = 0
        for p in prods:
            rarity = ext(p, 'Rarity')
            if rarity in bad:
                continue      # sealed product has no rarity, so it drops out here too
            cards[p['productId']] = {
                'pid': p['productId'], 'name': p.get('name', ''), 'set': g['name'], 'gid': gid,
                'rarity': rarity, 'number': ext(p, 'Number'),
                'img': p.get('imageUrl') or f'https://tcgplayer-cdn.tcgplayer.com/product/{p["productId"]}_200w.jpg',
                'url': f'https://www.tcgplayer.com/product/{p["productId"]}',
            }
            n += 1
        for r in pr:
            pid = r.get('productId')
            if pid in cards and r.get('marketPrice'):
                prices[f'{pid}|{r.get("subTypeName") or "Normal"}'] = {
                    'market': float(r['marketPrice']),
                    'low': float(r['lowPrice']) if r.get('lowPrice') else None,
                }
        log(f'  {g["name"]}: {n} cards')
    return groups, cards, prices


def latest_data_date():
    try:
        return s2d(http_get(f'{BASE}/last-updated.txt').strip())
    except Exception:
        return dt.datetime.now(dt.timezone.utc).date()


# ---------------------------------------------------------------- history
def load_history():
    if os.path.exists(HIST_FILE):
        with gzip.open(HIST_FILE, 'rt') as f:
            return json.load(f)
    return {'d': {}, 'missing': []}


def save_history(h, keep_days, today):
    cutoff = d2s(today - dt.timedelta(days=keep_days))
    h['d'] = {k: v for k, v in h['d'].items() if k >= cutoff}
    h['missing'] = [m for m in h.get('missing', []) if m >= cutoff]
    os.makedirs(DATA_DIR, exist_ok=True)
    with gzip.open(HIST_FILE, 'wt') as f:
        json.dump(h, f, separators=(',', ':'))


def series(h, key, start):
    return [(d, v[key]) for d, v in sorted(h['d'].items()) if d >= start and key in v]


def price_at(ser, date_s, slack=4):
    """Last price on or before date_s (no older than `slack` extra days)."""
    best = None
    lo = d2s(s2d(date_s) - dt.timedelta(days=slack))
    for d, p in ser:
        if lo <= d <= date_s:
            best = (d, p)
    return best


# ---------------------------------------------------------------- TCGplayer (Near Mint prices + live listings)
TCG_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*', 'Origin': 'https://www.tcgplayer.com', 'Referer': 'https://www.tcgplayer.com/'}
HIST_URL = 'https://infinite-api.tcgplayer.com/price/history/{}/detailed?range={}'
LIST_URL = 'https://mp-search-api.tcgplayer.com/v1/product/{}/listings'
TCG_STATE = {'blocked': False, 'calls': 0, 'errors': 0}
_cache = {}


def tcg(url, body=None):
    """One TCGplayer request (two tries). Returns parsed JSON or None."""
    if TCG_STATE['blocked']:
        return None
    data = json.dumps(body).encode() if body is not None else None
    hdr = dict(TCG_HEADERS)
    if data:
        hdr['Content-Type'] = 'application/json'
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=hdr, method='POST' if data else 'GET')
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.loads(r.read().decode('utf-8'))
            TCG_STATE['calls'] += 1
            time.sleep(0.3)
            return out
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                TCG_STATE['errors'] += 1
                if TCG_STATE['errors'] >= 3:
                    TCG_STATE['blocked'] = True
                    log(f'  ! TCGplayer is refusing requests ({e.code}); using tcgcsv prices only')
                return None
            if e.code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(7)
                continue
            return None
        except Exception:
            if attempt == 0:
                time.sleep(3)
                continue
            return None
    return None


def parallel(fn, items, workers=4):
    """Run fn over items a few at a time (TCGplayer requests are slow one by one)."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(fn, items))


def hist_rows(pid, rng):
    k = ('h', pid, rng)
    if k not in _cache:
        j = tcg(HIST_URL.format(pid, rng))
        _cache[k] = (j.get('result') or []) if isinstance(j, dict) else []
    return _cache[k]


def norm(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip().lower()


def match_variant(rows, printing):
    """The TCGplayer printing name that matches this tcgcsv printing (1st Ed / Unlimited / Reverse kept apart)."""
    variants = sorted({r.get('variant') for r in rows if r.get('variant')})
    for v in variants:
        if norm(v) == norm(printing):
            return v
    if len(variants) == 1 and norm(printing) in ('normal', 'holofoil', 'unlimited', 'unlimited holofoil'):
        return variants[0]
    return None


def nm_points(rows, variant):
    for r in rows:
        if r.get('variant') == variant and norm(r.get('condition')) == 'near mint' \
                and norm(r.get('language') or 'english') == 'english':
            return sorted((b['bucketStartDate'][:10], float(b['marketPrice'])) for b in r.get('buckets') or []
                          if b.get('bucketStartDate') and b.get('marketPrice') and float(b['marketPrice']) > 0)
    return []


def cond_markets(pid, variant):
    """Latest market price for each condition of this printing."""
    out = {}
    for row in hist_rows(pid, 'month'):
        if row.get('variant') == variant and norm(row.get('language') or 'english') == 'english':
            pts = sorted((b['bucketStartDate'][:10], float(b['marketPrice'])) for b in row.get('buckets') or []
                         if b.get('bucketStartDate') and b.get('marketPrice') and float(b['marketPrice']) > 0)
            if pts:
                out[row.get('condition')] = pts[-1][1]
    return out


def is_custom(l):
    """A listing with the seller's own photos, title or description (TCGplayer "custom" listing)."""
    cd = l.get('customData') or {}
    return (str(l.get('listingType') or '').lower() == 'custom'
            or bool(cd.get('images') or cd.get('title') or cd.get('description')))


def listings(pid, printing, cfg):
    """Cheapest live listings for this printing: chosen conditions, reputable sellers only."""
    k = ('l', pid, printing)
    if k in _cache:
        return _cache[k]
    body = {'filters': {'term': {'sellerStatus': 'Live', 'channelId': 0, 'condition': cfg['listing_conditions']},
                        'range': {'quantity': {'gte': 1}}, 'exclude': {'channelExclusion': 0}},
            'from': 0, 'size': 50, 'sort': {'field': 'price', 'order': 'asc'},
            'context': {'shippingCountry': 'US', 'cart': {}}, 'aggregations': ['listingType']}
    j = tcg(LIST_URL.format(pid), body)
    if j is None:
        _cache[k] = None
        return None
    blk = (j.get('results') or [{}])[0]
    ok = []
    for l in blk.get('results') or []:
        if norm(l.get('printing')) != norm(printing) and not (
                norm(printing) in ('normal', 'holofoil') and norm(l.get('printing')) in ('normal', 'holofoil')):
            continue
        if norm(l.get('language') or 'english') != 'english':
            continue
        if is_custom(l):                          # seller added photos / a description: often a different card
            continue                              # (e.g. a Japanese copy listed on the English page) — never trust it
        if l.get('condition') not in cfg['listing_conditions']:
            continue
        if num(l.get('sellerRating')) < cfg['listing_min_rating'] or num(l.get('sellerSales')) < cfg['listing_min_sales']:
            continue
        ok.append({'price': num(l.get('price')), 'ship': num(l.get('shippingPrice')), 'cond': l.get('condition'),
                   'seller': l.get('sellerName') or '', 'rating': num(l.get('sellerRating')), 'sales': l.get('sellerSales')})
    ok.sort(key=lambda x: x['price'])
    _cache[k] = ok
    return ok


def num(x, d=0.0):
    try:
        return float(str(x).replace(',', '').replace('$', '').replace('%', '').replace('+', ''))
    except Exception:
        return d


# ---------------------------------------------------------------- analysis
def change(points, window):
    """(old, new, old_date) comparing the newest point with the one `window` days earlier.
    For a month or more, uses the oldest daily point (TCGplayer keeps about 30 days of daily prices)."""
    if len(points) < 2:
        return None
    last_d, last_p = points[-1]
    if window >= 28:
        d0, p0 = points[0]
        return (p0, last_p, d0) if (s2d(last_d) - s2d(d0)).days >= 25 else None
    target = d2s(s2d(last_d) - dt.timedelta(days=window))
    old = None
    for d, p in points:
        if d <= target:
            old = (d, p)
    if not old or s2d(target) - s2d(old[0]) > dt.timedelta(days=4):
        return None
    return old[1], last_p, old[0]


def set_change(r, old, new):
    r['old'], r['now'] = old, new
    r['chg'] = new - old
    r['pct'] = (new - old) / old * 100 if old else 0


def enrich(r, cfg, today):
    """Swap in TCGplayer's daily Near Mint numbers for this exact printing."""
    if r.get('_enriched'):
        return r
    r['_enriched'] = True
    month = hist_rows(r['pid'], 'month')
    variant = match_variant(month, r['printing'])
    r['variant'] = variant
    r['daily'] = nm_points(month, variant) if variant else []
    r['cond_mkt'] = cond_markets(r['pid'], variant) if variant else {}
    c = change(r['daily'], cfg['window_days'])
    if c:
        set_change(r, c[0], c[1])
        r['old_date'], r['nm'] = c[2], True
    return r


def horizon(r, days):
    """A copy of this card measured over a different number of days."""
    c = change(r.get('daily') or [], days)
    if not c:
        return None
    x = dict(r, horizon=days, old_date=c[2])
    set_change(x, c[0], c[1])
    x.pop('listings', None)
    return x


def add_chart(r, cfg, today):
    if 'chart' in r or not r.get('variant'):
        return r
    daily = r.get('daily') or []
    older = nm_points(hist_rows(r['pid'], 'quarter'), r['variant'])
    first = daily[0][0] if daily else '9999'
    start = d2s(today - dt.timedelta(days=cfg['chart_days']))
    r['chart'] = sorted(p for p in [q for q in older if q[0] < first] + daily if p[0] >= start)
    return r


def add_listings(r, cfg):
    if 'listings' not in r:
        r['listings'] = listings(r['pid'], r['printing'], cfg)
    best = (r['listings'] or [None])[0]
    r['best'] = best
    r['best_pct'] = best['price'] / r['now'] * 100 if best and r['now'] else None
    return r


def analyze(cards, prices, h, today, cfg):
    days = sorted(d for d, v in h['d'].items() if v)
    span = (today - s2d(days[0])).days if days else 0
    W = cfg['window_days']
    horizons = sorted({W, 7, 30})
    eff = {H: min(H, span) for H in horizons}       # while our own history is short, compare fewer days
    rows = []
    for key, pr in prices.items():
        pid, printing = key.split('|', 1)
        card = cards.get(int(pid))
        if not card:
            continue
        r = dict(card, key=key, printing=printing, now=pr['market'], low=pr.get('low'), tc={})
        ser = series(h, key, d2s(today - dt.timedelta(days=36)))
        for H, e in eff.items():
            if e >= 1:
                old = price_at(ser, d2s(today - dt.timedelta(days=e)))
                if old and old[1] > 0 and max(old[1], pr['market']) >= cfg['min_price']:
                    r['tc'][H] = ((pr['market'] - old[1]) / old[1] * 100, pr['market'] - old[1])
        if W in r['tc']:
            set_change(r, r['now'] - r['tc'][W][1], r['now'])
        rows.append(r)

    def eligible(r):
        return 'pct' in r and abs(r['pct']) > 0.05 and max(r['now'], r['old']) >= cfg['min_price']

    # shortlist from the daily tcgcsv snapshots, then re-check each against TCGplayer's Near Mint history
    k = cfg['candidates']
    cand = {}
    for H in horizons:
        pool = [r for r in rows if H in r['tc'] and abs(r['tc'][H][0]) > 0.05]
        lists = [lambda r: -r['tc'][H][0]] if H != W else [
            lambda r: -r['tc'][H][0], lambda r: r['tc'][H][0], lambda r: -r['tc'][H][1], lambda r: r['tc'][H][1]]
        for fn in lists:
            for r in sorted(pool, key=fn)[:k]:
                cand[r['key']] = r
    pool = [r for r in rows if eligible(r)]
    log(f'History: {len(days)} days; comparing ' + ', '.join(f'{H}d→{e}d' for H, e in eff.items()) +
        f'; {len(pool):,} cards moved; checking {len(cand)} with TCGplayer Near Mint data')
    parallel(lambda r: enrich(r, cfg, today), list(cand.values()))
    cand = list(cand.values())
    main = [r for r in cand if eligible(r)]

    used = set()

    def pick(items, key_fn):
        for r in sorted(items, key=key_fn):
            if r['pid'] not in used:
                used.add(r['pid'])
                return r
        return None

    gains = [r for r in main if r['pct'] > 0]
    drops = [r for r in main if r['pct'] < 0]
    rep = {'date': today, 'issue': dt.datetime.now(ZoneInfo('America/New_York')).date(), 'window': W, 'tracked': len(rows), 'history_days': len(days),
           'n_up': sum(1 for r in pool if r['pct'] > 0), 'n_down': sum(1 for r in pool if r['pct'] < 0)}
    rep['gain_pct'] = pick(gains, lambda r: -r['pct'])
    rep['gain_usd'] = pick(gains, lambda r: -r['chg'])
    rep['drop_pct'] = pick(drops, lambda r: r['pct'])
    rep['drop_usd'] = pick(drops, lambda r: r['chg'])
    for H, name in ((7, 'week'), (30, 'month')):
        hs = [x for x in (horizon(r, H) for r in cand) if x and x['pct'] > 0 and max(x['now'], x['old']) >= cfg['min_price']]
        rep[name] = pick(hs, lambda r: -r['pct'])
    movers, seen = [], set()
    for r in sorted(main, key=lambda r: -abs(r['pct'])):
        if r['pid'] in used or r['pid'] in seen:
            continue
        seen.add(r['pid'])
        movers.append(r)
        if len(movers) >= cfg['movers_n']:
            break
    rep['movers'] = movers
    feats = [rep[x] for x in ('gain_pct', 'gain_usd', 'drop_pct', 'drop_usd', 'week', 'month') if rep[x]]
    for r in feats:
        add_chart(r, cfg, today)
    parallel(lambda r: add_listings(r, cfg), movers + feats)

    # Deal radar: a reputable MP-or-better listing at or under deal_pct of NM market,
    # that is also cheap for its own condition (so a thin Near Mint market can't fake a deal)
    maybe = sorted([r for r in rows if r.get('low') and r['now'] >= cfg['deal_min_price']
                    and r['low'] / r['now'] * 100 <= cfg['deal_pct'] * 1.8], key=lambda r: r['low'] / r['now'])
    rep['deals'], rep['n_deals'] = find_deals(maybe, cfg, today, cfg['deals_top_n'], cfg['deal_candidates'])
    log(f"TCGplayer requests: {TCG_STATE['calls']}")
    return rep


def find_deals(maybe, cfg, today, top_n, max_check):
    """Re-check possible deals against live listings + Near Mint prices. Returns (list, number at/under deal_pct)."""
    deals, near = [], []

    def prep(r):
        # Listings first (1 request). Only cards with a cheap reputable listing get the price-history request.
        add_listings(r, cfg)
        if r['best_pct'] is None or r['best_pct'] > cfg['deal_fill_pct'] * 1.3:
            return
        enrich(r, cfg, today)
        if r.get('variant'):
            if r.get('daily'):
                r['now'] = r['daily'][-1][1]
            add_listings(r, cfg)                      # re-scores the listing against the Near Mint price
    todo = maybe[:max_check]
    for b in range(0, len(todo), 40):
        if len(deals) >= top_n:
            break
        parallel(prep, todo[b:b + 40])
        for r in todo[b:b + 40]:
            if not r.get('_enriched') or not r.get('variant') or 'listings' not in r:
                continue
            own = (r.get('cond_mkt') or {}).get(r['best']['cond']) if r.get('best') else None
            if own and r['best']['price'] > own * cfg['deal_vs_condition']:
                continue
            if r['best_pct'] is None or r['now'] < cfg['deal_min_price']:
                continue
            if r['best_pct'] <= cfg['deal_pct']:
                deals.append(r)
            elif r['best_pct'] <= cfg['deal_fill_pct']:
                near.append(r)
    log(f"Deal radar: checked {sum(1 for r in todo if 'listings' in r)} of {len(maybe)} possibles; "
        f"{len(deals)} at or under {cfg['deal_pct']:g}%, {len(near)} more under {cfg['deal_fill_pct']:g}%")
    out = (sorted(deals, key=lambda r: r['best_pct']) + sorted(near, key=lambda r: r['best_pct']))[:top_n]
    return out, len(deals)


# ---------------------------------------------------------------- Deal Radar only (noon & 6pm)
SEARCH_URL = 'https://mp-search-api.tcgplayer.com/v1/search/request?q=&isList=false'


def slugify(t):
    t = str(t or '').lower().replace("'", '').replace('&', ' and ')
    return re.sub(r'[^a-z0-9]+', '-', t).strip('-')


def live_lows(groups, cards, cfg):
    """Cheapest live listing (NM/LP/MP) for every tracked card, straight from TCGplayer search — a few seconds per 50 cards."""
    rarities = sorted({c['rarity'] for c in cards.values() if c.get('rarity')})
    slugs = [slugify(g['name']) for g in groups]
    lows, frm, total = {}, 0, 0
    while True:
        body = {'algorithm': 'sales_synonym_exp_proximity', 'from': frm, 'size': 50,
                'filters': {'term': {'productLineName': ['pokemon'], 'setName': slugs, 'rarityName': rarities}, 'range': {}, 'match': {}},
                'listingSearch': {'context': {'cart': {}}, 'filters': {
                    'term': {'sellerStatus': 'Live', 'channelId': 0, 'condition': cfg['listing_conditions']},
                    'range': {'quantity': {'gte': 1}}, 'exclude': {'channelExclusion': 0}}},
                'context': {'cart': {}, 'shippingCountry': 'US', 'userProfile': {}},
                'settings': {'useFuzzySearch': False, 'didYouMean': {}}, 'sort': {}}
        j = tcg(SEARCH_URL, body)
        if not j:
            log(f'  ! TCGplayer search stopped at {frm} cards')
            break
        blk = (j.get('results') or [{}])[0]
        total = blk.get('totalResults') or 0
        res = blk.get('results') or []
        for p in res:
            pid, low = int(num(p.get('productId'))), num(p.get('lowestPrice'))
            if pid and low > 0:
                lows[pid] = low
        frm += 50
        if not res or frm >= total or frm >= 10000:
            break
    log(f'Live listings: {len(lows):,} cards with an NM/LP/MP listing right now (search found {total:,}; tracking {len(cards):,})')
    return lows


def build_deals_email(rep, cfg):
    when = rep['when']
    name = cfg['newsletter_name']
    def tile(label, value, color=INK, last=False):
        br = '' if last else 'border-right:1px solid #e2e8f0;'
        return (f'<td width="33%" align="center" style="padding:14px 4px;{br}">'
                f'<div style="font:800 22px {FONT};color:{color}">{value}</div>'
                f'<div style="font:600 9px {FONT};color:{MUTED};letter-spacing:.06em;text-transform:uppercase;margin-top:2px">{label}</div></td>')
    parts = [f'''
<tr><td style="background:#0f172a;padding:26px 28px 22px;border-radius:14px 14px 0 0">
  <div style="font:700 10px {FONT};letter-spacing:.22em;color:#f5b301">DEAL RADAR · {esc(rep['slot'].upper())} UPDATE</div>
  <div style="font:700 30px {SERIF};color:#ffffff;margin-top:6px">{esc(name)}</div>
  <div style="font:13px {FONT};color:#94a3b8;margin-top:6px">{when.strftime('%A, %B %-d · %-I:%M %p')} ET · live TCGplayer listings checked just now</div>
</td></tr>
<tr><td style="padding:0;background:#f8fafc;border-bottom:1px solid #e2e8f0">
 <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
  {tile('Cards with listings', f"{rep['checked']:,}")}{tile(f'Deals ≤{cfg["deal_pct"]:g}%', str(rep['n_deals']), '#b45309')}{tile('Shown below', str(len(rep['deals'])), INK, True)}
 </tr></table></td></tr>''']
    if rep['deals']:
        parts.append(section_title('Deal radar', f'Cheapest MP-or-better listings vs Near Mint market, from reputable sellers. Gold = at or under {cfg["deal_pct"]:g}%'))
        parts.append(grid(rep['deals'], deal_cell, cfg))
    else:
        parts.append(f'<tr><td class="bw-pad" style="padding:28px;font:14px {FONT};color:#334155">No listings under {cfg["deal_fill_pct"]:g}% of market right now. The next check is at {"6 PM" if rep["slot"] == "Midday" else "noon tomorrow"}.</td></tr>')
    parts.append(f'''
<tr><td style="padding:32px 28px 26px;font:11px/1.6 {FONT};color:#94a3b8;border-top:1px solid #e2e8f0">
  Deal radar updates at noon and 6 PM ET; the full market report arrives every morning. Market prices are TCGplayer's Near Mint market price for each exact printing.
  Listings are live TCGplayer listings in {", ".join(COND.get(c, c) for c in cfg['listing_conditions'])} condition from sellers rated {cfg['listing_min_rating']:g}%+ with {cfg['listing_min_sales']:,}+ sales; shipping not included in the %.<br>
  <span style="font-style:italic">made by cradi</span> · <span style="color:#cbd5e1">sent {dt.datetime.now(ZoneInfo('America/New_York')).strftime('%-I:%M %p')} ET</span>
</td></tr>''')
    return f'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only">
<style>
@media only screen and (max-width:520px){{
  .bw-pad{{padding-left:10px!important;padding-right:10px!important}}
  .bw-gl{{padding-right:4px!important}}
  .bw-gr{{padding-left:4px!important}}
  .bw-rank{{display:none!important}}
  .bw-tc{{width:28px!important}}
  .bw-ti{{width:26px!important}}
  .bw-tx{{padding-left:6px!important}}
}}
</style><title>{esc(name)} · Deal Radar</title></head>
<body style="margin:0;padding:0;background:#eef2f7">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7"><tr><td align="center" style="padding:24px 8px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px;background:#ffffff;border-radius:14px;box-shadow:0 2px 12px rgba(15,23,42,.08)">
{''.join(parts)}
</table></td></tr></table></body></html>'''


def deals_only(cfg, groups, cards, prices, today):
    when = dt.datetime.now(ZoneInfo('America/New_York'))
    lows = live_lows(groups, cards, cfg)
    # TCGplayer's lowest price is for the card as a whole (any printing), so compare it with the card's
    # CHEAPEST printing — otherwise a cheap Unlimited copy looks like a steal next to the 1st Edition price
    floor = {}
    for key, pr in prices.items():
        pid = int(key.split('|', 1)[0])
        floor[pid] = min(floor.get(pid, 1e9), pr['market'])
    rows = []
    for key, pr in prices.items():
        pid, printing = key.split('|', 1)
        pid = int(pid)
        low, mkt = lows.get(pid), pr['market']
        if pid in cards and low and mkt >= cfg['deal_min_price'] and low / floor[pid] * 100 <= cfg['deal_fill_pct']:
            rows.append(dict(cards[pid], key=key, printing=printing, now=mkt, low=low, _ratio=low / floor[pid]))
    rows.sort(key=lambda r: r['_ratio'])
    log(f'{len(rows):,} printings have a listing under {cfg["deal_fill_pct"]:g}% of market; checking the best {min(len(rows), cfg["live_deal_candidates"])} in detail')
    deals, n_deals = find_deals(rows, cfg, today, cfg['deals_only_n'], cfg['live_deal_candidates'])
    rep = {'when': when, 'slot': 'Midday' if when.hour < 15 else 'Evening', 'deals': deals, 'n_deals': n_deals, 'checked': len(lows)}
    html_s = minify(build_deals_email(rep, cfg))
    while len(html_s.encode()) > GMAIL_CLIP - 8 * 1024 and len(rep['deals']) > 10:
        rep['deals'] = rep['deals'][:-2]
        html_s = minify(build_deals_email(rep, cfg))
        log(f'  email too large for Gmail; showing {len(rep["deals"])} deals')
    log(f'Email size: {len(html_s.encode()) / 1024:.0f} KB (Gmail clips at 102 KB)')
    top = rep['deals'][0] if rep['deals'] else None
    subject = (f"Deal Radar · {when.strftime('%b %-d')} {rep['slot'].lower()}: {n_deals} deal{'s' if n_deals != 1 else ''} ≤{cfg['deal_pct']:g}%"
               + (f" · {top['name']} at {top['best_pct']:.0f}%" if top else ''))
    text = '\n'.join([f"{cfg['newsletter_name']} — Deal Radar ({rep['slot']}, {when.strftime('%b %-d %-I:%M %p')} ET)", ''] +
                     [f"{i + 1}. {r['name']} ({subtitle(r)}): {COND.get(r['best']['cond'], '')} {money(r['best']['price'])} vs NM market {money(r['now'])} ({r['best_pct']:.0f}%)  {r['url']}"
                      for i, r in enumerate(rep['deals'])])
    log(f"TCGplayer requests: {TCG_STATE['calls']}")
    return html_s, text, subject


def slot_due(schedule):
    """For scheduled runs: only send when this cron firing lands at ~11:40 or ~5:40 PM New York time (handles daylight saving)."""
    m = re.match(r'\s*(\d+)\s+(\d+)\s', schedule or '')
    if not m:
        return True
    utc = dt.datetime.now(dt.timezone.utc).replace(hour=int(m.group(2)), minute=int(m.group(1)), second=0, microsecond=0)
    ny = utc.astimezone(ZoneInfo('America/New_York'))
    return ny.hour in (11, 17)


# ---------------------------------------------------------------- charts
UP, DOWN, INK, MUTED, GRID = '#15803d', '#b91c1c', '#0f172a', '#64748b', '#e2e8f0'


def chart_png(r, cfg, size='big', shade=None):
    big = size == 'big'
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    pts = [(s2d(d), p) for d, p in r.get('chart') or []]
    if len(pts) < 3:
        return None
    xs, ys = zip(*pts)
    color = UP if r.get('pct', 0) >= 0 else DOWN
    w, hgt = {'big': (6.0, 2.3), 'mid': (3.0, 1.45)}.get(size, (2.6, 1.05))
    fig, ax = plt.subplots(figsize=(w, hgt), dpi=200)
    fig.patch.set_facecolor('white')
    end = xs[-1]
    ax.axvspan(end - dt.timedelta(days=shade or cfg['window_days']), end, color=color, alpha=0.08, lw=0)
    ax.plot(xs, ys, color=color, lw=2.0 if big else 1.6, solid_capstyle='round', solid_joinstyle='round')
    lo, hi = min(ys), max(ys)
    span = (hi - lo) or hi * 0.1 or 1
    ax.fill_between(xs, ys, lo - span * 0.15, color=color, alpha=0.08, lw=0)
    ax.scatter([end], [ys[-1]], s=40 if big else 18, color=color, zorder=3, edgecolors='white', linewidths=1.5)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.grid(axis='y', color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=8 if big else 7, length=0)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f'${v:,.0f}'))
    ax.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(4 if big else 3))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=6 if big else 3))
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%b %-d'))
    ax.set_ylim(lo - span * 0.15, hi + span * 0.22)
    ax.set_xlim(xs[0], end + dt.timedelta(days=1))
    if big:
        ax.annotate(f'${ys[-1]:,.2f}', (end, ys[-1]), xytext=(-6, 10), textcoords='offset points',
                    ha='right', fontsize=9, color=INK, fontweight='bold')
    fig.tight_layout(pad=0.3)
    buf = io.BytesIO()
    fig.savefig(buf, format='png', facecolor='white')
    plt.close(fig)
    return buf.getvalue()


# ---------------------------------------------------------------- email html
FONT = "Helvetica,Arial,sans-serif"   # kept short: Gmail cuts off emails over ~102 KB
SERIF = "Georgia,serif"
GMAIL_CLIP = 102 * 1024
esc = html.escape
COND = {'Near Mint': 'NM', 'Lightly Played': 'LP', 'Moderately Played': 'MP', 'Heavily Played': 'HP', 'Damaged': 'DMG'}


def money(v):
    return f'${v:,.2f}'


def up(r):
    return r.get('pct', 0) >= 0


def pct_badge(r, size=13):
    c, bg, arrow = (UP, '#dcfce7', '▲') if up(r) else (DOWN, '#fee2e2', '▼')
    return (f'<span style="display:inline-block;background:{bg};color:{c};font:700 {size}px {FONT};'
            f'padding:3px 9px;border-radius:999px;white-space:nowrap">{arrow} {abs(r["pct"]):.1f}%</span>')


def usd_text(r, size=13):
    return (f'<span style="color:{UP if up(r) else DOWN};font:700 {size}px {FONT};white-space:nowrap">'
            f'{"+" if up(r) else "−"}{money(abs(r["chg"]))}</span>')


def subtitle(r):
    bits = [r['set']]
    if r.get('number'):
        bits.append('#' + r['number'])
    bits.append(r['printing'])
    return ' · '.join(bits)


def mkt_chip(pct_v, cfg, size=11):
    deal = pct_v <= cfg['deal_pct']
    bg, fg = ('#fef3c7', '#92400e') if deal else ('#f1f5f9', '#334155')
    return (f'<span style="display:inline-block;background:{bg};color:{fg};font:700 {size}px {FONT};padding:2px 7px;'
            f'border-radius:999px;white-space:nowrap">{pct_v:.0f}% of market</span>')


def ship_txt(l):
    return 'free shipping' if l['ship'] <= 0 else f'+{money(l["ship"])} ship'


def listings_box(r, cfg):
    head = (f'<div style="font:700 10px {FONT};letter-spacing:.12em;color:{MUTED};text-transform:uppercase;margin-bottom:6px">'
            f'Cheapest listings · MP or better · {cfg["listing_min_rating"]:g}%+ sellers with {cfg["listing_min_sales"]:,}+ sales</div>')
    ls = r.get('listings')
    if ls is None:
        body = f'<div style="font:13px {FONT};color:{MUTED}">Listings unavailable right now.</div>'
    elif not ls:
        body = f'<div style="font:13px {FONT};color:{MUTED}">No listings from sellers like that right now.</div>'
    else:
        rows = ''
        for l in ls[:cfg['listings_shown']]:
            rows += f'''<tr>
  <td style="padding:5px 0;font:700 12px {FONT};color:{INK};width:34px">{COND.get(l['cond'], l['cond'])}</td>
  <td style="padding:5px 0;font:700 14px {FONT};color:{INK}"><span style="white-space:nowrap">{money(l['price'])}</span> <span style="font:400 11px {FONT};color:{MUTED};white-space:nowrap">{ship_txt(l)}</span></td>
  <td class="bw-hide-m" style="padding:5px 6px;font:11px {FONT};color:{MUTED}">{esc(l['seller'])}</td>
  <td align="right" style="padding:5px 0">{mkt_chip(l['price'] / r['now'] * 100, cfg)}</td></tr>'''
        body = f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>'
    return f'<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;margin-top:14px">{head}{body}</div>'


def feature_card(r, label, cfg, cid):
    color, tint = (UP, '#f0fdf4') if up(r) else (DOWN, '#fef2f2')
    arrow = '▲' if up(r) else '▼'
    chart = (f'<img src="cid:{cid}" width="520" alt="Near Mint market price, last {cfg["chart_days"]} days" '
             f'style="display:block;border:0;width:100%;max-width:520px;height:auto;margin-top:12px">' if cid else '')
    since = f' since {s2d(r["old_date"]).strftime("%b %-d")}' if r.get('old_date') else ''
    return f'''
<tr><td class="bw-pad" style="padding:8px 28px">
 <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-top:4px solid {color};border-radius:12px;background:#ffffff">
  <tr><td style="background:{tint};padding:8px 16px;font:800 11px {FONT};letter-spacing:.14em;color:{color};text-transform:uppercase">{arrow} {esc(label)}</td></tr>
  <tr><td style="padding:16px">
   <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td width="118" valign="top"><a href="{esc(r['url'])}"><img src="{esc(r['img'])}" width="110" alt="{esc(r['name'])}" style="display:block;border:0;width:110px;border-radius:6px;box-shadow:0 4px 14px rgba(15,23,42,.18)"></a></td>
    <td valign="top" style="padding-left:14px">
      <a href="{esc(r['url'])}" style="font:700 22px {SERIF};color:{INK};text-decoration:none;line-height:1.15">{esc(r['name'])}</a>
      <div style="font:13px {FONT};color:{MUTED};margin-top:4px">{esc(subtitle(r))}</div>
      <div style="font:700 10px {FONT};letter-spacing:.12em;color:{MUTED};margin-top:12px">NEAR MINT MARKET</div>
      <div style="font:800 30px {FONT};color:{INK};line-height:1.1">{money(r['now'])}</div>
      <div style="margin-top:8px">{pct_badge(r, 14)}&nbsp; {usd_text(r, 14)}</div>
      <div style="font:12px {FONT};color:{MUTED};margin-top:5px">from {money(r['old'])}{since}</div>
    </td></tr></table>
   {chart}
   {listings_box(r, cfg)}
  </td></tr></table>
</td></tr>'''


def two_cols(left, right, gap=6):
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed"><tr>'
            f'<td class="bw-gl" width="50%" valign="top" style="padding-right:{gap}px">{left}</td>'
            f'<td class="bw-gr" width="50%" valign="top" style="padding-left:{gap}px">{right}</td></tr></table>')


def half_card(r, label, cfg, cid):
    """Smaller card used side by side (drops, 7-day and 30-day movers)."""
    if not r:
        return ''
    color, tint = (UP, '#f0fdf4') if up(r) else (DOWN, '#fef2f2')
    arrow = '▲' if up(r) else '▼'
    chart = (f'<img src="cid:{cid}" width="240" alt="Near Mint market price chart" '
             f'style="display:block;border:0;width:100%;max-width:240px;height:auto;margin-top:10px">' if cid else '')
    since = f' since {s2d(r["old_date"]).strftime("%b %-d")}' if r.get('old_date') else ''
    best = r.get('best')
    lst = (f'<div style="font:11px {FONT};color:{MUTED};margin-top:8px;border-top:1px solid #f1f5f9;padding-top:7px">'
           f'Cheapest {COND.get(best["cond"], "")}: <b style="color:{INK}">{money(best["price"])}</b> '
           f'{mkt_chip(r["best_pct"], cfg, 10)}<br><span style="font-size:10px">{esc(best["seller"])} · {ship_txt(best)}</span></div>'
           if best else f'<div style="font:11px {FONT};color:#94a3b8;margin-top:8px">No MP+ listings from top sellers</div>')
    return f'''
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-top:4px solid {color};border-radius:12px;background:#ffffff;margin-bottom:12px">
 <tr><td style="background:{tint};padding:7px 12px;font:800 10px {FONT};letter-spacing:.12em;color:{color};text-transform:uppercase">{arrow} {esc(label)}</td></tr>
 <tr><td class="bw-hpad" style="padding:12px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
   <td width="62" class="bw-htc" valign="top"><a href="{esc(r['url'])}"><img class="bw-hti" src="{esc(r['img'])}" width="58" alt="{esc(r['name'])}" style="display:block;border:0;width:58px;border-radius:4px"></a></td>
   <td valign="top" class="bw-htx" style="padding-left:10px">
     <a href="{esc(r['url'])}" style="font:700 15px {SERIF};color:{INK};text-decoration:none;line-height:1.2">{esc(r['name'])}</a>
     <div style="font:11px {FONT};color:{MUTED};margin-top:2px">{esc(subtitle(r))}</div>
     <div class="bw-hprice" style="font:800 20px {FONT};color:{INK};margin-top:6px">{money(r['now'])}</div>
     <div style="margin-top:4px">{pct_badge(r, 12)} {usd_text(r, 12)}</div>
     <div style="font:11px {FONT};color:{MUTED};margin-top:3px">from {money(r['old'])}{since}</div>
   </td></tr></table>
  {chart}{lst}
 </td></tr></table>'''


def mover_cell(r, i, cfg):
    best = r.get('best')
    lst = (f'<div style="font:10px {FONT};color:{MUTED};margin-top:3px">{COND.get(best["cond"], "")} <b style="color:{INK}">{money(best["price"])}</b> '
           f'{mkt_chip(r["best_pct"], cfg, 9)}</div>' if best else
           f'<div style="font:10px {FONT};color:#94a3b8;margin-top:3px">No MP+ listings from top sellers</div>')
    return f'''
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-bottom:1px solid #f1f5f9"><tr>
 <td width="16" class="bw-rank" valign="top" style="padding:9px 0;font:700 10px {FONT};color:#94a3b8">{i}</td>
 <td width="36" class="bw-tc" valign="top" style="padding:9px 0"><a href="{esc(r['url'])}"><img class="bw-ti" src="{esc(r['img'])}" width="32" alt="" style="display:block;border:0;width:32px;border-radius:3px"></a></td>
 <td valign="top" class="bw-tx" style="padding:9px 0 9px 8px">
   <a href="{esc(r['url'])}" style="font:700 12px {FONT};color:{INK};text-decoration:none;line-height:1.2">{esc(r['name'])}</a>
   <div style="font:10px {FONT};color:{MUTED};line-height:1.3">{esc(subtitle(r))}</div>
   <div style="margin-top:4px">{pct_badge(r, 10)} {usd_text(r, 11)}</div>
   <div style="font:10px {FONT};color:{MUTED};margin-top:2px">{money(r['old'])} → <b style="color:{INK}">{money(r['now'])}</b></div>
   {lst}</td></tr></table>'''


def deal_cell(r, i, cfg):
    b = r['best']
    return f'''
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-bottom:1px solid #f1f5f9"><tr>
 <td width="16" class="bw-rank" valign="top" style="padding:9px 0;font:700 10px {FONT};color:#94a3b8">{i}</td>
 <td width="36" class="bw-tc" valign="top" style="padding:9px 0"><a href="{esc(r['url'])}"><img class="bw-ti" src="{esc(r['img'])}" width="32" alt="" style="display:block;border:0;width:32px;border-radius:3px"></a></td>
 <td valign="top" class="bw-tx" style="padding:9px 0 9px 8px">
   <a href="{esc(r['url'])}" style="font:700 12px {FONT};color:{INK};text-decoration:none;line-height:1.2">{esc(r['name'])}</a>
   <div style="font:10px {FONT};color:{MUTED};line-height:1.3">{esc(subtitle(r))}</div>
   <div style="font:11px {FONT};color:{MUTED};margin-top:4px">{COND.get(b['cond'], '')} <b style="color:{INK};font-size:13px">{money(b['price'])}</b> vs NM {money(r['now'])}</div>
   <div style="margin-top:3px">{mkt_chip(r['best_pct'], cfg, 10)}</div>
   <div style="font:10px {FONT};color:{MUTED};margin-top:2px">{esc(b['seller'])} · {ship_txt(b)}</div></td></tr></table>'''


def grid(items, cell, cfg):
    """Two cards per row, read left to right: 1 2 / 3 4 / ..."""
    rows = ''
    for i in range(0, len(items), 2):
        left = cell(items[i], i + 1, cfg)
        right = cell(items[i + 1], i + 2, cfg) if i + 1 < len(items) else ''
        rows += (f'<tr><td class="bw-gl" width="50%" valign="top" style="padding-right:8px">{left}</td>'
                 f'<td class="bw-gr" width="50%" valign="top" style="padding-left:8px">{right}</td></tr>')
    return (f'<tr><td class="bw-pad" style="padding:0 28px"><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" style="table-layout:fixed">{rows}</table></td></tr>')


def section_title(t, sub='', color='#b45309'):
    s = f'<div style="font:13px {FONT};color:{MUTED};margin-top:2px">{esc(sub)}</div>' if sub else ''
    return (f'<tr><td class="bw-pad" style="padding:30px 28px 8px"><div style="font:800 12px {FONT};letter-spacing:.16em;'
            f'color:{color};text-transform:uppercase">{esc(t)}</div>{s}</td></tr>')


def build_email(rep, cfg, cids):
    d, w = rep['issue'], rep['window']
    name = cfg['newsletter_name']
    parts = [f'''
<tr><td style="background:#0f172a;padding:26px 28px 22px;border-radius:14px 14px 0 0">
  <div style="font:700 10px {FONT};letter-spacing:.22em;color:#f5b301">VINTAGE POKÉMON MARKET · GEN 1–6</div>
  <div style="font:700 30px {SERIF};color:#ffffff;margin-top:6px">{esc(name)}</div>
  <div style="font:13px {FONT};color:#94a3b8;margin-top:6px">{d.strftime('%A, %B %-d, %Y')} · Near Mint market moves over {w} days · cards over ${cfg["min_price"]:.0f}</div>
</td></tr>''']

    def tile(label, value, color=INK, last=False):
        br = '' if last else 'border-right:1px solid #e2e8f0;'
        return (f'<td width="25%" align="center" style="padding:14px 4px;{br}">'
                f'<div style="font:800 22px {FONT};color:{color}">{value}</div>'
                f'<div style="font:600 9px {FONT};color:{MUTED};letter-spacing:.06em;text-transform:uppercase;margin-top:2px">{label}</div></td>')
    parts.append(f'''
<tr><td style="padding:0;background:#f8fafc;border-bottom:1px solid #e2e8f0">
 <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
  {tile('Cards tracked', f"{rep['tracked']:,}")}{tile('Rising', f"▲ {rep['n_up']:,}", UP)}{tile('Falling', f"▼ {rep['n_down']:,}", DOWN)}{tile('Deals', str(rep.get('n_deals', len(rep['deals']))), '#b45309', True)}
 </tr></table></td></tr>''')

    if not any(rep.get(k) for k in ('gain_pct', 'gain_usd', 'drop_pct', 'drop_usd')):
        parts.append(f'''<tr><td class="bw-pad" style="padding:24px 28px 0"><div style="background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:14px 16px;font:14px/1.5 {FONT};color:#78350f">
          <b>Building price history.</b> The report saves prices every day; market movers appear once it has two days to compare.</div></td></tr>''')
    if rep['gain_pct'] or rep['gain_usd']:
        parts.append(section_title('Biggest gains', f'Largest increases over {w} days', UP))
        for r, label in ((rep['gain_pct'], 'Biggest % gain'), (rep['gain_usd'], 'Biggest $ gain')):
            if r:
                parts.append(feature_card(r, label, cfg, cids.get(r['key'] + '#big')))
    if rep['drop_pct'] or rep['drop_usd']:
        parts.append(section_title('Biggest drops', f'Largest decreases over {w} days', DOWN))
        parts.append('<tr><td class="bw-pad" style="padding:0 28px">' + two_cols(
            half_card(rep['drop_pct'], 'Biggest % drop', cfg, cids.get((rep['drop_pct'] or {}).get('key', '') + '#mid')),
            half_card(rep['drop_usd'], 'Biggest $ drop', cfg, cids.get((rep['drop_usd'] or {}).get('key', '') + '#mid'))) + '</td></tr>')

    if rep['movers']:
        parts.append(section_title('Other market movers', f'Next {len(rep["movers"])} biggest % moves over {w} days, with the cheapest MP-or-better listing'))
        parts.append(grid(rep['movers'], mover_cell, cfg))

    if rep['deals']:
        parts.append(section_title('Deal radar', f'Cheapest MP-or-better listings vs Near Mint market, from reputable sellers. Gold = at or under {cfg["deal_pct"]:g}%'))
        parts.append(grid(rep['deals'], deal_cell, cfg))

    if rep.get('week') or rep.get('month'):
        parts.append(section_title('Longer-term growth', 'Biggest % gains over the last 7 and 30 days', UP))
        parts.append('<tr><td class="bw-pad" style="padding:0 28px">' + two_cols(
            half_card(rep.get('week'), 'Best 7 days', cfg, cids.get('week')),
            half_card(rep.get('month'), 'Best 30 days', cfg, cids.get('month'))) + '</td></tr>')

    parts.append(f'''
<tr><td style="padding:32px 28px 26px;font:11px/1.6 {FONT};color:#94a3b8;border-top:1px solid #e2e8f0">
  Prices as of {rep['date'].strftime('%b %-d')} (TCGplayer updates nightly). Market prices are TCGplayer's Near Mint market price for each exact printing (1st Edition, Unlimited and Reverse Holo are tracked separately).
  Listings are live TCGplayer listings in {", ".join(COND.get(c, c) for c in cfg['listing_conditions'])} condition from sellers rated {cfg['listing_min_rating']:g}%+ with {cfg['listing_min_sales']:,}+ sales; shipping not included in the %.
  Commons and uncommons are excluded. Charts show the last {cfg['chart_days']} days, with the measured period shaded.<br>
  <span style="font-style:italic">made by cradi</span> · <span style="color:#cbd5e1">sent {dt.datetime.now(ZoneInfo('America/New_York')).strftime('%-I:%M %p')} ET</span>
</td></tr>''')
    return f'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only">
<style>
@media only screen and (max-width:520px){{
  .bw-hide-m{{display:none!important}}
  .bw-pad{{padding-left:10px!important;padding-right:10px!important}}
  .bw-gl{{padding-right:4px!important}}
  .bw-gr{{padding-left:4px!important}}
  .bw-rank{{display:none!important}}
  .bw-tc{{width:28px!important}}
  .bw-ti{{width:26px!important}}
  .bw-tx{{padding-left:6px!important}}
  .bw-hpad{{padding:9px!important}}
  .bw-htc{{display:block!important;width:auto!important;padding-bottom:6px!important}}
  .bw-htx{{display:block!important;padding-left:0!important}}
  .bw-hti{{width:44px!important}}
  .bw-hprice{{font-size:17px!important}}
}}
</style><title>{esc(name)} · {d.strftime('%b %-d, %Y')}</title></head>
<body style="margin:0;padding:0;background:#eef2f7">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7"><tr><td align="center" style="padding:24px 8px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px;background:#ffffff;border-radius:14px;box-shadow:0 2px 12px rgba(15,23,42,.08)">
{''.join(parts)}
</table></td></tr></table></body></html>'''


def build_text(rep, cfg):
    L = [f"{cfg['newsletter_name']}: {rep['issue'].strftime('%A, %B %-d, %Y')}", '']
    def line(r, label=''):
        best = r.get('best')
        b = f"  cheapest {COND.get(best['cond'], '')} {money(best['price'])} ({r['best_pct']:.0f}% of market)" if best else ''
        return (f"{label}{r['name']} ({subtitle(r)}): {money(r['old'])} -> {money(r['now'])} "
                f"({r['pct']:+.1f}%, {'+' if r['chg'] >= 0 else '-'}{money(abs(r['chg']))}){b}  {r['url']}")
    for k, label in (('gain_pct', 'BIGGEST % GAIN: '), ('gain_usd', 'BIGGEST $ GAIN: '),
                     ('drop_pct', 'BIGGEST % DROP: '), ('drop_usd', 'BIGGEST $ DROP: ')):
        if rep.get(k):
            L.append(line(rep[k], label))
    if rep['movers']:
        L += ['', 'OTHER MARKET MOVERS'] + ['  ' + line(r) for r in rep['movers']]
    if rep['deals']:
        L += ['', 'DEAL RADAR'] + [f"  {r['name']} ({subtitle(r)}): {money(r['best']['price'])} vs NM market {money(r['now'])} ({r['best_pct']:.0f}%)  {r['url']}" for r in rep['deals']]
    for k, label in (('week', 'BEST OF THE WEEK (7 days): '), ('month', 'BEST OF THE MONTH (30 days): ')):
        if rep.get(k):
            L += ['', line(rep[k], label)]
    return '\n'.join(L)


def subject_line(rep, cfg):
    d = rep['issue'].strftime('%b %-d')
    bits = []
    g = rep['gain_pct'] or rep['gain_usd']
    dr = rep['drop_pct'] or rep['drop_usd']
    if g:
        bits.append(f"{g['name']} ▲{abs(g['pct']):.0f}%")
    if dr:
        bits.append(f"{dr['name']} ▼{abs(dr['pct']):.0f}%")
    return f"{cfg['newsletter_name']} · {d}: " + (' · '.join(bits) if bits else f"{len(rep['deals'])} deals on the radar")


def render(rep, cfg):
    """Returns (html, text, subject, images{cid: png})."""
    charts, cids = {}, {}

    def add(r, size, cid_key, shade):
        png = chart_png(r, cfg, size=size, shade=shade)
        if png:
            cid = f'c{len(charts)}'
            charts[cid] = png
            cids[cid_key] = cid
    W = rep['window']
    for k in ('gain_pct', 'gain_usd'):
        if rep.get(k):
            add(rep[k], 'big', rep[k]['key'] + '#big', W)
    for k in ('drop_pct', 'drop_usd'):
        if rep.get(k):
            add(rep[k], 'mid', rep[k]['key'] + '#mid', W)
    for k, H in (('week', 7), ('month', 30)):
        if rep.get(k):
            add(rep[k], 'mid', k, H)
    html_s = minify(build_email(rep, cfg, cids))
    # Gmail hides everything past ~102 KB ("Message clipped"), so trim the longest lists until it fits
    while len(html_s.encode()) > GMAIL_CLIP - 8 * 1024 and (len(rep['deals']) > 10 or len(rep['movers']) > 10):
        key = 'deals' if len(rep['deals']) >= len(rep['movers']) else 'movers'
        rep[key] = rep[key][:-2]
        html_s = minify(build_email(rep, cfg, cids))
        log(f'  email too large for Gmail; showing {len(rep[key])} {key}')
    log(f'Email size: {len(html_s.encode()) / 1024:.0f} KB (Gmail clips at 102 KB)')
    return html_s, build_text(rep, cfg), subject_line(rep, cfg), charts


def minify(h):
    h = re.sub(r'>[ \t]*\n\s*<', '><', h)     # only line breaks between tags; keeps real spaces
    h = re.sub(r'\n\s*', ' ', h)
    h = re.sub(r'  +', ' ', h)
    return h


def write_preview(html_s, charts, name='newsletter.html'):
    os.makedirs(OUT_DIR, exist_ok=True)
    for cid, png in charts.items():
        with open(os.path.join(OUT_DIR, cid + '.png'), 'wb') as f:
            f.write(png)
    prev = re.sub(r'src="cid:([^"]+)"', r'src="\1.png"', html_s)
    p = os.path.join(OUT_DIR, name)
    with open(p, 'w') as f:
        f.write(prev)
    return p


def send_email(html_s, text, subject, charts, send_to=''):
    user, pw = os.environ.get('GMAIL_ADDRESS', '').strip(), os.environ.get('GMAIL_APP_PASSWORD', '').replace(' ', '')
    to = [a.strip() for a in (os.environ.get('SEND_TO') or send_to or user).split(',') if a.strip()]
    if not (user and pw and to):
        log('No email sent. Missing secret(s): ' + ', '.join(n for n, v in (('GMAIL_ADDRESS', user), ('GMAIL_APP_PASSWORD', pw)) if not v))
        return False
    msg = EmailMessage()
    msg['Subject'], msg['From'], msg['To'] = subject, f'Pokémon TCG Sniper <{user}>', ', '.join(to)
    # a hidden one-off code at the end, so no part of today's email matches an earlier one
    stamp = f'<div style="display:none;max-height:0;overflow:hidden;font-size:1px;color:#ffffff">{make_msgid()[1:-1]}</div>'
    html_s = html_s.replace('</body>', stamp + '</body>', 1)
    # A unique ID per email stops Gmail from bundling issues into one conversation and
    # hiding the parts that look the same as an earlier issue behind a "..." button
    msg['X-Entity-Ref-ID'] = make_msgid().strip('<>')
    msg['Message-ID'] = make_msgid(domain='pokemon-tcg-sniper')
    msg.set_content(text)
    msg.add_alternative(html_s, subtype='html')
    part = msg.get_payload()[1]
    for cid, png in charts.items():
        part.add_related(png, 'image', 'png', cid=f'<{cid}>', filename=f'{cid}.png')
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.send_message(msg)
    log(f'Emailed {", ".join(to)}: {subject}')
    return True


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-email', action='store_true', help='only write out/newsletter.html')
    ap.add_argument('--force', action='store_true', help='send even if this data day was already sent')
    ap.add_argument('--deals-only', action='store_true', help='the noon / 6pm Deal Radar email')
    ap.add_argument('--schedule', default='', help='the cron line that started this run (deals-only)')
    a = ap.parse_args()
    cfg = load_config()
    if a.deals_only:
        if a.schedule and not slot_due(a.schedule):
            log(f'Not a noon / 6pm slot in New York right now ({a.schedule}); nothing to do.')
            return
        today = latest_data_date()
        groups, cards, prices = load_catalog(cfg)
        if not prices:
            sys.exit('No prices downloaded; tcgcsv may be down. Try again later.')
        html_s, text, subject = deals_only(cfg, groups, cards, prices, today)
        log('Preview: ' + write_preview(html_s, {}, 'deals.html'))
        if not a.no_email:
            send_email(html_s, text, subject, {}, ', '.join(cfg.get('send_to') or []))
        return

    today = latest_data_date()
    log(f'TCGplayer data date: {today}')
    groups, cards, prices = load_catalog(cfg)
    if not prices:
        sys.exit('No prices downloaded; tcgcsv may be down. Try again later.')
    log(f'{len(cards):,} cards, {len(prices):,} printings with a market price')

    h = load_history()
    h['d'][d2s(today)] = {k: round(v['market'], 2) for k, v in prices.items()}
    log(f"Price history: {sum(1 for v in h['d'].values() if v)} days")

    rep = analyze(cards, prices, h, today, cfg)
    feats = [rep[k]['name'] for k in ('gain_pct', 'gain_usd', 'drop_pct', 'drop_usd') if rep[k]]
    log(f"Featured: {', '.join(feats) or 'none'}; 7d: {(rep['week'] or {}).get('name')}; 30d: {(rep['month'] or {}).get('name')}; "
        f"movers: {len(rep['movers'])}; deals: {len(rep['deals'])}")
    html_s, text, subject, charts = render(rep, cfg)
    log('Preview: ' + write_preview(html_s, charts))

    # One scheduled email per New York calendar day. Test sends (--force) never block the daily one.
    issue = d2s(rep['issue'])
    if a.no_email:
        pass
    elif h.get('last_sent_day') == issue and not a.force:
        log(f'Already sent the {issue} issue today. (Use --force to send again.)')
    elif send_email(html_s, text, subject, charts, ', '.join(cfg.get('send_to') or [])) and not a.force:
        h['last_sent_day'] = issue
    save_history(h, cfg['chart_days'] + 15, today)


if __name__ == '__main__':
    try:
        main()
    except SystemExit as e:
        log(f'Stopped: {e}')
        raise
    except Exception:
        import traceback
        log('ERROR:\n' + traceback.format_exc())
        raise
    finally:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(os.path.join(OUT_DIR, 'run.log'), 'w') as f:
            f.write('\n'.join(LOG_LINES) + '\n')
