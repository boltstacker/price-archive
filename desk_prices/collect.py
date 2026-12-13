#!/usr/bin/env python3
"""Forward-only Hyperliquid candle and funding recorder. Standard library only."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import random
import re
import signal
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from contextlib import contextmanager
from pathlib import Path

from desk_prices import load

URL = "https://api.hyperliquid.xyz/info"
CUTOFF = 1796774400000  # 2026-12-09 00:00:00 UTC
HOUR = 3_600_000
MINUTE = 60_000
THRESHOLD = 500_000.0
ALWAYS = {"BTC", "xyz:SP500", "xyz:XYZ100"}
SCHEMA = {
    "candles_1h": ["market", "t", "T", "o", "h", "l", "c", "v", "n"],
    "candles_1m": ["market", "t", "T", "o", "h", "l", "c", "v", "n"],
    "funding": ["market", "raw_time", "time", "rate"],
    "markets": ["time", "market", "day_value", "oracle", "mark", "mid", "funding", "open_interest",
                "isDelisted", "growthMode", "deployerFeeScale", "lastFeeScaleChangeTime", "raw"],
}


class DeadlineExceeded(Exception):
    """Wall-clock interruption, deliberately outside urllib's OSError handling."""


@contextmanager
def interrupt_at(deadline):
    if deadline is None:
        yield
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded('collection time limit')
    old_handler = signal.getsignal(signal.SIGALRM)
    old_timer = signal.getitimer(signal.ITIMER_REAL)
    start = time.monotonic()
    def expired(signum, frame):
        raise DeadlineExceeded('collection time limit')
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        if old_timer[0]:
            signal.setitimer(signal.ITIMER_REAL, max(0.000001, old_timer[0] - (time.monotonic() - start)), old_timer[1])


def utc_ms():
    return int(time.time() * 1000)


def check_clock(venue_ms, machine_ms):
    if abs(int(machine_ms) - int(venue_ms)) > 60_000:
        raise RuntimeError("machine clock differs from venue Date by more than 60 seconds")


def weight_wait_seconds(used, request_weight, epoch_seconds):
    """Return zero when the request fits the conservative 950/minute budget."""
    return 0.0 if used + request_weight <= 950 else max(0.01, 60 - epoch_seconds % 60 + 0.02)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def align_up(timestamp_ms, interval_ms):
    return ((int(timestamp_ms) + interval_ms - 1) // interval_ms) * interval_ms


def funding_last_closed(venue_ms):
    return ((int(venue_ms) - 120_000) // HOUR) * HOUR


def series_name(kind, market):
    return f"{kind}:{market}"


class Venue:
    def __init__(self, timeout=15):
        self.timeout = timeout
        self.first_date = None
        self.weight_minute = None
        self.weight = 0
        self.requests = 0
        self.deadline = None

    def post(self, body, weight):
        error = None
        for attempt in range(4):
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise TimeoutError('collection time limit')
            minute = int(time.time() // 60)
            if self.weight_minute != minute:
                self.weight_minute, self.weight = minute, 0
            wait = weight_wait_seconds(self.weight, weight, time.time())
            if wait:
                if self.deadline is not None and time.monotonic() + wait >= self.deadline:
                    raise TimeoutError('collection time limit')
                time.sleep(wait)
                minute = int(time.time() // 60)
                if self.weight_minute != minute:
                    self.weight_minute, self.weight = minute, 0
            self.weight += weight
            try:
                req = urllib.request.Request(URL, json.dumps(body).encode(),
                    {"Content-Type": "application/json", "User-Agent": "price-archive/1"})
                timeout = self.timeout if self.deadline is None else min(self.timeout, max(0.001, self.deadline - time.monotonic()))
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    raw_date = response.headers.get("Date")
                    if self.first_date is None:
                        if not raw_date:
                            raise RuntimeError("first venue response has no HTTP Date header")
                        self.first_date = int(datetime.strptime(raw_date, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=timezone.utc).timestamp() * 1000)
                        check_clock(self.first_date, utc_ms())
                    chunks = []
                    while True:
                        if self.deadline is not None and time.monotonic() >= self.deadline:
                            raise TimeoutError('collection time limit during download')
                        block = response.read(65536)
                        if not block: break
                        chunks.append(block)
                    data = b''.join(chunks)
                self.requests += 1
                return json.loads(data)
            except urllib.error.HTTPError as exc:
                error = exc
                if exc.code not in (429,) and exc.code < 500:
                    raise
            except (TimeoutError, OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
                error = exc
            if attempt < 3:
                delay = min(8, (2 ** attempt) + random.random())
                if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                    raise TimeoutError('collection time limit')
                time.sleep(delay)
        raise RuntimeError(f"request failed after 4 tries: {type(error).__name__}: {error}")


def decimal_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', value):
        raise ValueError('expected decimal text')
    try:
        number = Decimal(value)
        if not number.is_finite(): raise ValueError('non-finite decimal')
        return number
    except InvalidOperation as exc:
        raise ValueError('invalid decimal') from exc


def market_snapshot(venue):
    def snapshot(dex):
        last = None
        for _ in range(2):
            last = venue.post({"type": "metaAndAssetCtxs", **({"dex": dex} if dex != "main" else {})}, 20)
            if isinstance(last, (list, tuple)) and len(last) == 2:
                meta, ctx = last
                if isinstance(meta, dict) and isinstance(meta.get("universe"), list) and meta['universe'] and isinstance(ctx, list) and len(meta["universe"]) == len(ctx):
                    return meta, ctx, False
        return {"universe": []}, [], True
    main_meta, main_ctx, main_bad = snapshot("main")
    xyz_meta, xyz_ctx, xyz_bad = snapshot("xyz")
    all_rows = []
    mismatch = main_bad or xyz_bad
    seen = set()
    for dex, meta, contexts in (("main", main_meta, main_ctx), ("xyz", xyz_meta, xyz_ctx)):
        universe = meta.get("universe", [])
        if not isinstance(universe, list) or not isinstance(contexts, list) or len(universe) != len(contexts):
            mismatch = True
            continue
        for asset, ctx in zip(universe, contexts):
            if not isinstance(asset, dict) or not isinstance(ctx, dict):
                mismatch = True
                continue
            name = asset.get("name", "")
            if (not isinstance(name, str) or not name or any(c.isspace() for c in name)
                    or (':' in name and not (dex == 'xyz' and name.startswith('xyz:') and name.count(':') == 1 and len(name) > 4))):
                mismatch = True
                continue
            market = name if dex == "main" or name.startswith("xyz:") else f"xyz:{name}"
            try:
                if decimal_value(ctx.get('dayNtlVlm')) < 0: raise ValueError('negative turnover')
                for field in ('oraclePx', 'markPx', 'midPx', 'funding', 'openInterest'):
                    value = ctx.get(field)
                    if value is not None and value != '':
                        number = decimal_value(value)
                        if field != 'funding' and number < 0: raise ValueError('negative market value')
            except ValueError:
                mismatch = True
                continue
            if market in seen:
                mismatch = True
                continue
            seen.add(market)
            raw = {**asset, **ctx}
            all_rows.append({"market": market, "day_value": ctx.get("dayNtlVlm", ""), "oracle": ctx.get("oraclePx", ""),
                "mark": ctx.get("markPx", ""), "mid": ctx.get("midPx", ""), "funding": ctx.get("funding", ""),
                "open_interest": ctx.get("openInterest", ""), "isDelisted": asset.get("isDelisted", ""),
                "growthMode": asset.get("growthMode", ""), "deployerFeeScale": asset.get("deployerFeeScale", ""),
                "lastFeeScaleChangeTime": asset.get("lastFeeScaleChangeTime", ""), "raw": json.dumps(raw, sort_keys=True, separators=(",", ":"))})
    return all_rows, mismatch


def valid_candle(row, market, interval):
    try:
        t, end, n = row["t"], row["T"], row["n"]
        if row.get("s") != market or row.get("i") != interval: return False, "market or interval mismatch"
        if type(t) is not int or type(end) is not int or type(n) is not int or n < 0: return False, "bad integer field"
        step = HOUR if interval == "1h" else MINUTE
        if t % step or end - t != step - 1: return False, "misaligned or wrong end time"
        o, h, l, c, v = (decimal_value(row[k]) for k in ("o", "h", "l", "c", "v"))
        if t < CUTOFF or min(o, h, l, c) <= 0 or v < 0: return False, "non-finite or invalid price/volume"
        if h < max(o, c) or l > min(o, c) or h < l: return False, "invalid candle bounds"
        return True, ""
    except (KeyError, TypeError, ValueError):
        return False, "malformed candle"


def valid_funding(row, market):
    try:
        raw_time = row["time"]
        if type(raw_time) is not int or raw_time < CUTOFF: return False, "invalid funding timestamp"
        decimal_value(row["fundingRate"])
        if row.get("coin") != market: return False, "market or rate invalid"
        hour = raw_time // HOUR * HOUR
        if raw_time - hour > 60_000: return False, "funding timestamp outside first minute of hour"
        return True, hour
    except (KeyError, TypeError, ValueError):
        return False, "malformed funding"


def gzip_csv(path, fields, rows, deadline=None):
    with path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as compressed:
            with io.TextIOWrapper(compressed, encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
                writer.writeheader()
                for index, row in enumerate(rows):
                    if index % 256 == 0 and deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError('collection deadline reached during compression')
                    writer.writerow({k: row.get(k, "") for k in fields})


def due_status(out, now=None):
    now = utc_ms() if now is None else now
    # A skipped tick reads the newest small manifest only, even on a sparse clone.
    _, manifest = load.latest_manifest(out)
    if not manifest or manifest.get('last_stored_started_ms') is None: return True, None
    last = int(manifest['last_stored_started_ms'])
    return now - last >= 12 * HOUR, last



def main(argv=None):
    process_start = time.monotonic()
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--check-due', action='store_true')
    ap.add_argument('--max-minutes', type=float, default=10)
    args = ap.parse_args(argv)
    due, last = due_status(Path(args.out))
    if args.check_due:
        print(json.dumps({'due': due, 'last_started': iso(last) if last else None}))
        return 0
    if not due and not args.force:
        print('Not due')
        return 0
    return collect(Path(args.out), args.max_minutes, process_start=process_start)


def code_digest():
    digest = hashlib.sha256()
    for path in (Path(__file__), Path(__file__).with_name('load.py')):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def collect(out: Path, max_minutes=10, venue=None, fake_now=None, process_start=None):
    out = Path(out)
    started = utc_ms() if fake_now is None else fake_now
    begin_mono = time.monotonic() if process_start is None else process_start
    deadline = begin_mono + max(0, max_minutes) * 60
    fetch_deadline = max(begin_mono, deadline - 60)
    venue = venue or Venue()
    if isinstance(venue, Venue): venue.deadline = fetch_deadline
    chain = load.manifests(out)
    starts, stored = load.manifest_coverage(chain)
    watch_dates = {}
    for _, manifest, _ in chain:
        for market, record in manifest.get('watch', {}).items():
            date = record.get('last_qualified_ms')
            if date is not None: watch_dates[market] = max(watch_dates.get(market, 0), int(date))
    try:
        with interrupt_at(fetch_deadline if max_minutes > 0 else None):
            market_rows, mismatch = market_snapshot(venue)
    except DeadlineExceeded:
        market_rows, mismatch = [], True
    if venue.first_date is None and not mismatch: raise RuntimeError('venue did not provide a clock')
    if fake_now is None and venue.first_date is not None: check_clock(venue.first_date, utc_ms())
    now = (venue.first_date or started) if fake_now is None else fake_now
    configured = set()
    for line in Path(__file__).with_name('always_watch.txt').read_text().splitlines():
        name = line.split('#', 1)[0].strip()
        if name: configured.add(name)
    qualified = {r['market'] for r in market_rows if (r['market'].startswith('xyz:') or ':' not in r['market']) and decimal_value(r['day_value']) >= THRESHOLD}
    for name in qualified: watch_dates[name] = started
    carry = set(chain[-1][1].get('watch', {})) if mismatch and chain else set()
    keep = sorted(ALWAYS | configured | qualified | carry | {name for name, date in watch_dates.items() if started - date <= 90 * 24 * HOUR})
    watch = {name: {'last_qualified_ms': watch_dates.get(name)} for name in keep}
    rows = {kind: [] for kind in SCHEMA}
    for row in market_rows:
        row['time'] = iso(now)
        rows['markets'].append(row)
    specs = []
    for market in keep:
        for kind, step in [('candles_1h', HOUR), ('funding', HOUR)] + ([('candles_1m', MINUTE)] if market.startswith('xyz:') else []):
            name = series_name(kind, market)
            back = 5000 * MINUTE if kind == 'candles_1m' else 7 * 24 * HOUR
            start = starts.get(name, CUTOFF if market in ALWAYS else align_up(max(CUTOFF, now - back), step))
            end = funding_last_closed(now) if kind == 'funding' else (now - 120_000) // step * step - step
            present = stored.get(name, set())
            missing = [ts for ts in range(start, end + 1, step) if ts not in present]
            reachable = max(start, align_up(now - 5000 * step, step)) if kind != 'funding' else start
            eligible = [ts for ts in missing if ts >= reachable]
            newest = max(present, default=None)
            inner = newest is not None and any(ts < newest for ts in eligible)
            half = int.from_bytes(hashlib.sha256(market.encode()).digest()[:8], 'big') % 2
            selected = kind == 'candles_1m' or half == len(chain) % 2 or inner
            first = min(eligible) if eligible else end + step
            extended = align_up(now - 5080 * MINUTE, MINUTE)
            old_missing = next((ts for ts in missing if extended <= ts < reachable), None) if kind == 'candles_1m' else None
            specs.append((0 if kind == 'candles_1m' else 1 if market in ALWAYS else 2, old_missing if old_missing is not None else first, name, kind, market, step, start, end, selected, first, old_missing, reachable))
    specs.sort()
    series, errors, partial = {}, {}, bool(mismatch)
    for _, _, name, kind, market, step, start, end, selected, first, old_missing, reachable in specs:
        item = {'start': start, 'end': end, 'requested': [], 'answered': [], 'stored': [], 'pending': []}
        series[name] = item
        if not selected or (first > end and old_missing is None): continue
        page_size = 400 if kind == 'funding' else 4000
        stored_now, requests, attempted, answered, returned = [], [], [], [], []
        pages = []
        if old_missing is not None:
            pages.append((old_missing, min(reachable - step, old_missing + (page_size - 1) * step)))
        pages.extend((lo, min(end, lo + (page_size - 1) * step)) for lo in range(first, end + 1, page_size * step))
        for lo, hi in pages:
            requests.append({'from': lo, 'to': hi, 'step_ms': step})
            attempted.extend(range(lo, hi + 1, step))
            if time.monotonic() >= fetch_deadline:
                partial = True
                errors.setdefault(name, []).append('time limit reached before request')
                continue
            if kind == 'funding':
                body = {'type': 'fundingHistory', 'coin': market, 'startTime': lo, 'endTime': hi + step - 1}
            else:
                body = {'type': 'candleSnapshot', 'req': {'coin': market, 'interval': '1m' if step == MINUTE else '1h', 'startTime': lo, 'endTime': hi + step - 1}}
            try:
                with interrupt_at(fetch_deadline):
                    answer = venue.post(body, 20 + math.ceil(((hi - lo) // step + 1) / (20 if kind == 'funding' else 60)))
                if not isinstance(answer, list): raise ValueError('answer is not a list')
                answered.extend(range(lo, hi + 1, step))
            except Exception as exc:
                partial = True
                errors.setdefault(name, []).append(str(exc))
                continue
            valid, bad, previous = {}, set(), None
            for raw in answer:
                ok, detail = valid_funding(raw, market) if kind == 'funding' else valid_candle(raw, market, '1m' if step == MINUTE else '1h')
                if not ok:
                    partial = True
                    errors.setdefault(name, []).append('invalid row: ' + str(detail))
                    continue
                ts = detail if kind == 'funding' else raw['t']
                if ts < lo or ts > hi or (previous is not None and ts <= previous):
                    partial = True
                    bad.add(ts)
                    valid.pop(ts, None)
                    errors.setdefault(name, []).append('out of range, duplicate or unordered row')
                    previous = ts
                    continue
                previous = ts
                if kind == 'funding':
                    row = {'market': market, 'raw_time': str(raw['time']), 'time': str(ts), 'rate': str(raw['fundingRate'])}
                else:
                    if raw['T'] >= now - 120_000: continue
                    row = {'market': market, **{k: str(raw[k]) for k in ('t', 'T', 'o', 'h', 'l', 'c', 'v', 'n')}}
                valid[ts] = row
            for ts in bad: valid.pop(ts, None)
            if len(valid) != (hi - lo) // step + 1 and kind != 'candles_1m':
                partial = True
                errors.setdefault(name, []).append('missing intervals')
            for ts, row in valid.items():
                rows[kind].append(row)
                stored_now.append(ts)
                returned.append(ts)
        pending = []
        if kind == 'candles_1m' and requests:
            newest_returned = max(returned, default=None)
            grace_start = align_up(now - 6 * HOUR + 1, step)
            pending = [ts for ts in answered if ts >= grace_start and
                       (newest_returned is None or ts > newest_returned) and ts not in stored_now]
        pending_set = set(pending)
        requested = [ts for ts in attempted if ts not in pending_set]
        item['requested'] = load.ranges(requested, step)
        item['answered'] = load.ranges((ts for ts in answered if ts not in pending_set), step)
        item['stored'] = load.ranges(stored_now, step)
        item['pending'] = load.ranges(pending, step)
        if kind == 'candles_1m' and any(ts not in stored_now for ts in attempted if ts not in pending_set):
            partial = True
            errors.setdefault(name, []).append('missing intervals')
    manifest = {'started': iso(started), 'started_ms': started, 'cutoff_now': iso(now),
                'ended': iso(utc_ms() if fake_now is None else fake_now),
                'status': 'partial' if partial else 'complete',
                # Market snapshots are observations, not saved price history and do not reset
                # the 12-hour collection clock.
                'stored_anything': any(rows[k] for k in rows if k != 'markets'),
                'code_version': code_digest(), 'previous_manifest_sha256': chain[-1][2] if chain else None,
                'watch': watch, 'series': series, 'errors': errors, 'files': {},
                'duration_seconds': round(time.monotonic() - begin_mono, 3)}
    manifest['last_stored_started_ms'] = (started if manifest['stored_anything'] else
                                           chain[-1][1].get('last_stored_started_ms') if chain else None)
    stamp = datetime.fromtimestamp(started / 1000, timezone.utc).strftime('%Y/%m/%d/%H%M%SZ')
    destination = out / 'runs' / stamp
    if destination.exists(): raise FileExistsError(f'immutable run exists: {destination}')
    out.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix='.desk-prices-', dir=out))
    try:
        temp = temp_root / 'run'
        temp.mkdir()
        def write_files(payload, write_deadline):
            with interrupt_at(write_deadline):
                for kind, values in payload.items():
                    if max_minutes > 0 and time.monotonic() >= deadline:
                        raise TimeoutError('collection deadline reached during writing')
                    name = kind + '.csv.gz'
                    gzip_csv(temp / name, SCHEMA[kind], values, deadline if max_minutes > 0 else None)
                    manifest['files'][name] = {'rows': len(values), 'sha256': load.digest(temp / name)}
                manifest['ended'] = iso(utc_ms() if fake_now is None else fake_now)
                manifest['duration_seconds'] = round(time.monotonic() - begin_mono, 3)
                (temp / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, separators=(',', ':')) + '\n')
        try:
            remaining = max(0, deadline - time.monotonic())
            soft_deadline = time.monotonic() + remaining * 0.8 if max_minutes > 0 else None
            write_files(rows, soft_deadline)
        except DeadlineExceeded:
            # Discard incomplete output and publish a small partial receipt while time remains.
            manifest['status'] = 'partial'
            manifest['stored_anything'] = False
            manifest['last_stored_started_ms'] = chain[-1][1].get('last_stored_started_ms') if chain else None
            manifest['errors'].setdefault('archive', []).append('time limit reached while writing')
            for item in series.values(): item['stored'] = []
            manifest['files'] = {}
            write_files({kind: [] for kind in SCHEMA}, deadline)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp.rename(destination)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    print(json.dumps({'run': str(destination), 'status': manifest['status'], 'duration_seconds': manifest['duration_seconds'], 'requests': venue.requests}))
    return 0


if __name__ == '__main__':
    try: raise SystemExit(main())
    except Exception as exc:
        print(f'desk price collection failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        raise SystemExit(1)
