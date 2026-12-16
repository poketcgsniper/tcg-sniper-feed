#!/usr/bin/env python3
"""
The Pokémon TCG Sniper: data feed for the iPhone widget.

Runs every hour on GitHub Actions and writes feed/widget.json:
  - market movers (biggest % and $ gains and drops, 7-day and 30-day risers, 20 other movers),
    worked out once per tcgcsv data day from this repo's own daily price history
  - the deal radar: live TCGplayer listings checked every run (up to 40 cards)

It reuses newsletter.py (the same code as the email) and sends no email.
"""
import datetime as dt, gzip, json, os, shutil, subprocess, sys, tempfile, urllib.error
from zoneinfo import ZoneInfo

import newsletter as N

FEED_DIR = os.path.join(N.ROOT, 'feed')
STATE_FILE = os.path.join(N.DATA_DIR, 'movers.json')
BACKFILL_DAYS = 36


# ---------------------------------------------------------------- history backfill (first run only)
def find_7z():
    for b in ('7z', '7za', '7zz'):
        if shutil.which(b):
            return b
    return None


def backfill(h, groups, keys, today, days):
    """Fill missing days from tcgcsv's daily price archive."""
    sz = find_7z()
    if not sz:
        N.log('7z not installed, skipping history backfill')
        return
    gids = {g['groupId'] for g in groups}
    want = [N.d2s(today - dt.timedelta(days=i)) for i in range(1, days + 1)]
    todo = [d for d in want if d not in h['d'] and d not in h.get('missing', [])]
    if todo:
        N.log(f'Backfilling {len(todo)} days of price history...')
    for d in sorted(todo):
        tmp = tempfile.mkdtemp()
        try:
            arc = os.path.join(tmp, 'a.7z')
            try:
                data = N.http_get(f'{N.BASE}/archive/tcgplayer/prices-{d}.ppmd.7z', binary=True)
            except urllib.error.HTTPError:
                h.setdefault('missing', []).append(d)
                continue
            with open(arc, 'wb') as f:
                f.write(data)
            ex = os.path.join(tmp, 'x')
            subprocess.run([sz, 'x', '-y', f'-o{ex}', arc, f'{d}/{N.CATEGORY}/*', '-r'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not os.path.isdir(os.path.join(ex, d, str(N.CATEGORY))):
                subprocess.run([sz, 'x', '-y', f'-o{ex}', arc], check=True, stdout=subprocess.DEVNULL)
            base = next((r for r, dirs, _ in os.walk(ex)
                         if os.path.basename(r) == str(N.CATEGORY) and any(x.isdigit() for x in dirs)), None)
            day = {}
            for gid in gids:
                p = os.path.join(base or ex, str(gid), 'prices')
                if not os.path.exists(p):
                    continue
                with open(p) as f:
                    for r in N.results(json.load(f)):
                        k = f'{r.get("productId")}|{r.get("subTypeName") or "Normal"}'
                        if k in keys and r.get('marketPrice'):
                            day[k] = round(float(r['marketPrice']), 2)
            h['d'][d] = day
            N.log(f'  {d}: {len(day)} prices')
        except Exception as e:
            N.log(f'  ! {d}: {e}')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- compact records for the widget
def r2(v):
    return round(float(v), 2) if v is not None else None


def thin(points, n=40):
    """At most n prices, evenly spread, always keeping the newest."""
    vals = [p for _, p in points]
    if len(vals) <= n:
        return [r2(v) for v in vals]
    step = (len(vals) - 1) / (n - 1)
    return [r2(vals[round(i * step)]) for i in range(n)]


def card(r, kind=None):
    best = r.get('best')
    out = {'pid': r['pid'], 'name': r['name'], 'set': r['set'], 'num': r.get('number') or '',
           'pr': r['printing'], 'rar': r.get('rarity') or '', 'now': r2(r['now']), 'old': r2(r.get('old')),
           'pct': round(r.get('pct') or 0, 1), 'chg': r2(r.get('chg') or 0), 'days': r.get('horizon') or None,
           'best': ({'cond': N.COND.get(best['cond'], best['cond']), 'price': r2(best['price']),
                     'pct': round(r['best_pct'], 1)} if best and r.get('best_pct') is not None else None),
           'spark': thin(r.get('chart') or r.get('daily') or [], 30)}
    if kind:
        out['k'] = kind
    return out


def deal(r):
    b = r['best']
    return {'pid': r['pid'], 'name': r['name'], 'set': r['set'], 'num': r.get('number') or '', 'pr': r['printing'],
            'rar': r.get('rarity') or '', 'cond': N.COND.get(b['cond'], b['cond']), 'price': r2(b['price']),
            'ship': r2(b.get('ship') or 0), 'mkt': r2(r['now']), 'pct': round(r['best_pct'], 1),
            'seller': b.get('seller') or ''}


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ---------------------------------------------------------------- main
def main():
    cfg = N.load_config()
    cfg['send_to'] = []
    today = N.latest_data_date()
    N.log(f'tcgcsv data date: {today}')
    groups, cards, prices = N.load_catalog(cfg)
    if not prices:
        sys.exit('No prices downloaded; tcgcsv may be down. Try again later.')

    # 1. Market movers: once per data day
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    if state.get('date') != N.d2s(today) or '--movers' in sys.argv:
        h = N.load_history()
        backfill(h, groups, set(prices), today, BACKFILL_DAYS)
        h['d'][N.d2s(today)] = {k: round(v['market'], 2) for k, v in prices.items()}
        cfg_m = dict(cfg, deal_candidates=0)            # the deal radar is done live below
        rep = N.analyze(cards, prices, h, today, cfg_m)
        feat = [card(rep[k], k) for k in ('gain_pct', 'gain_usd', 'drop_pct', 'drop_usd', 'week', 'month') if rep.get(k)]
        state = {'date': N.d2s(today), 'at': now_iso(), 'window': rep['window'], 'tracked': rep['tracked'],
                 'up': rep['n_up'], 'down': rep['n_down'], 'historyDays': rep['history_days'],
                 'feat': feat, 'movers': [card(r) for r in rep['movers']]}
        N.save_history(h, cfg['chart_days'] + 15, today)
        os.makedirs(N.DATA_DIR, exist_ok=True)
        with open(STATE_FILE, 'w') as f:
            json.dump(state, f)
        N.log(f"Movers: {len(state['movers'])} + {len(feat)} featured")
    else:
        N.log(f"Movers already worked out for {state['date']}")

    # 2. Deal radar: live listings, every run
    lows = N.live_lows(groups, cards, cfg)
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
    deals, n_deals = N.find_deals(rows, cfg, today, cfg['deals_only_n'], cfg['live_deal_candidates'])

    out = dict(state, v=1, at=now_iso(), dealPct=cfg['deal_pct'], nDeals=n_deals, checked=len(lows),
               deals=[deal(r) for r in deals])
    os.makedirs(FEED_DIR, exist_ok=True)
    with open(os.path.join(FEED_DIR, 'widget.json'), 'w') as f:
        json.dump(out, f, separators=(',', ':'), ensure_ascii=False)
    N.log(f"Wrote feed/widget.json: {len(out['movers'])} movers, {len(out['deals'])} deals "
          f"({n_deals} at or under {cfg['deal_pct']:g}%), {os.path.getsize(os.path.join(FEED_DIR, 'widget.json')) // 1024} KB; "
          f"TCGplayer requests: {N.TCG_STATE['calls']}")


if __name__ == '__main__':
    try:
        main()
    finally:
        os.makedirs(N.OUT_DIR, exist_ok=True)
        with open(os.path.join(N.OUT_DIR, 'run.log'), 'w') as f:
            f.write('\n'.join(N.LOG_LINES) + '\n')
