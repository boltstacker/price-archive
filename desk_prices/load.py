"""Verified, manifest-pinned access to the immutable price archive."""
from __future__ import annotations
import csv
import gzip
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

CUTOFF = 1796774400000
HOUR = 3_600_000
MINUTE = 60_000
KINDS = ('candles_1m', 'candles_1h', 'funding', 'markets')

def parse_time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def run_dirs(out):
    return sorted(p for p in (Path(out) / 'runs').glob('*/*/*/*') if p.is_dir())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifests(out, upto=None):
    """Follow hashes, not timestamps: publication order determines the head."""
    index = {}
    for directory in run_dirs(out):
        path = directory / 'manifest.json'
        if not path.is_file():
            raise ValueError(f'missing manifest: {path}')
        raw = path.read_bytes()
        key = hashlib.sha256(raw).hexdigest()
        if key in index:
            raise ValueError('duplicate manifest hash')
        index[key] = (directory, raw)
    if not index:
        if upto: raise ValueError('pinned manifest not found')
        return []
    if upto is None:
        referenced = {json.loads(raw).get('previous_manifest_sha256') for _, raw in index.values()}
        heads = set(index) - referenced
        if len(heads) != 1: raise ValueError('broken or forked manifest chain')
        upto = heads.pop()
    if upto not in index: raise ValueError('pinned manifest not found')
    chain, seen = [], set()
    while upto is not None:
        if upto in seen or upto not in index: raise ValueError('broken manifest chain or missing run')
        seen.add(upto)
        directory, raw = index[upto]
        manifest = json.loads(raw)
        chain.append((directory, manifest, upto))
        upto = manifest.get('previous_manifest_sha256')
    chain.reverse()
    return chain


def latest_manifest(out):
    chain = manifests(out)
    return (chain[-1][0], chain[-1][1]) if chain else (None, None)


def ranges(values, step):
    ordered = sorted(set(values))
    if not ordered: return []
    result, start, end = [], ordered[0], ordered[0]
    for value in ordered[1:]:
        if value == end + step: end = value
        else:
            result.append({'from': start, 'to': end, 'step_ms': step})
            start = end = value
    result.append({'from': start, 'to': end, 'step_ms': step})
    return result


def timestamps(spans):
    for span in spans:
        start, end, step = int(span['from']), int(span['to']), int(span['step_ms'])
        if start < CUTOFF or step <= 0 or end < start or start % step or end % step:
            raise ValueError('invalid timestamp range')
        yield from range(start, end + 1, step)


def manifest_coverage(chain):
    starts, stored = {}, {}
    for _, manifest, _ in chain:
        for name, spec in manifest.get('series', {}).items():
            start = int(spec['start'])
            if start < CUTOFF: raise ValueError('series starts before cutoff')
            starts[name] = min(starts.get(name, start), start)
            stored.setdefault(name, set()).update(timestamps(spec.get('stored', [])))
            list(timestamps(spec.get('requested', [])))
    return starts, stored


def answered_coverage(chain):
    """Times a successful venue request covered; legacy receipts answer nothing."""
    result = {}
    for _, manifest, _ in chain:
        for name, spec in manifest.get('series', {}).items():
            result.setdefault(name, set()).update(timestamps(spec.get('answered', [])))
    return result


def overdue_hours(out, now_ms):
    """Age of newest stored candle or funding row; market snapshots never count."""
    _, stored = manifest_coverage(manifests(out))
    newest = max((max(times) for name, times in stored.items()
                  if name.startswith(('candles_1h:', 'candles_1m:', 'funding:')) and times), default=None)
    return None if newest is None else max(0, (int(now_ms) - newest) // 3_600_000)


def decimal_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', value):
        raise ValueError('expected decimal text')
    try:
        number = Decimal(value)
        if not number.is_finite(): raise ValueError('non-finite decimal')
        return number
    except InvalidOperation as exc:
        raise ValueError('invalid decimal') from exc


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


def validate_row(kind, row):
    """Revalidate the original venue values after CSV decoding."""
    try:
        if kind == 'markets':
            stamp = parse_time(row['time'])
            if int(stamp.timestamp() * 1000) < CUTOFF: raise ValueError('market before cutoff')
            if not row.get('market'): raise ValueError('missing market')
            for field in ('day_value', 'oracle', 'mark', 'mid', 'funding', 'open_interest'):
                value = row.get(field, '')
                if value:
                    number = decimal_value(value)
                    if field != 'funding' and number < 0: raise ValueError('negative market value')
            return
        if not row.get('market'): raise ValueError('missing market')
        def integer(key):
            text = row[key]
            if not isinstance(text, str) or not text.isascii() or not text.isdecimal():
                raise ValueError('invalid integer timestamp')
            return int(text)
        if kind == 'funding':
            raw, hour = integer('raw_time'), integer('time')
            ok, settled = valid_funding({'time': raw, 'coin': row['market'], 'fundingRate': row['rate']}, row['market'])
            if not ok or hour != settled or raw < CUTOFF or hour < CUTOFF:
                raise ValueError('invalid funding settlement')
        else:
            t, end, n = integer('t'), integer('T'), integer('n')
            interval = '1m' if kind == 'candles_1m' else '1h'
            candidate = {'t': t, 'T': end, 'n': n, 's': row['market'], 'i': interval,
                         **{k: row[k] for k in ('o', 'h', 'l', 'c', 'v')}}
            if t < CUTOFF or not valid_candle(candidate, row['market'], interval)[0]:
                raise ValueError('invalid candle')
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError(f'invalid {kind} row') from exc


def read_runs(out, upto=None, newest_only=False):
    chain = manifests(out, upto)
    all_rows = {kind: [] for kind in KINDS}
    manifest_coverage(chain)
    for index, (directory, manifest, _) in enumerate(chain):
        if newest_only and index != len(chain) - 1: continue
        for kind in KINDS:
            name = kind + '.csv.gz'
            spec = manifest.get('files', {}).get(name)
            if not spec: raise ValueError(f'missing file receipt: {name}')
            path = directory / name
            if not path.is_file() or digest(path) != spec['sha256']:
                raise ValueError(f'missing file or hash mismatch: {path}')
            with gzip.open(path, 'rt', newline='', encoding='utf-8') as stream:
                rows = list(csv.DictReader(stream))
            if len(rows) != spec['rows']: raise ValueError(f'row count mismatch: {path}')
            observed = {}
            requested = {series: set(timestamps(item.get('requested', []))) for series, item in manifest.get('series', {}).items()}
            answered = {series: set(timestamps(item.get('answered', []))) for series, item in manifest.get('series', {}).items()}
            for series, values in answered.items():
                if not values <= requested.get(series, set()):
                    raise ValueError(f'answered outside requested ranges: {series}')
            for row in rows:
                validate_row(kind, row)
                if kind != 'markets':
                    series = f'{kind}:{row["market"]}'
                    ts = int(row['time'] if kind == 'funding' else row['t'])
                    receipt = manifest.get('series', {}).get(series)
                    if ts < CUTOFF or not receipt or ts not in requested.get(series, set()):
                        raise ValueError(f'row outside requested ranges: {series} {ts}')
                    if ts in observed.get(series, set()):
                        raise ValueError(f'duplicate stored row: {series} {ts}')
                    observed.setdefault(series, set()).add(ts)
                row['__run_id'] = directory.as_posix()
                all_rows[kind].append(row)
            for series, spec in manifest.get('series', {}).items():
                if series.startswith(kind + ':'):
                    actual = observed.get(series, set())
                    if actual != set(timestamps(spec.get('stored', []))):
                        raise ValueError(f'stored range mismatch: {series}')
                    if manifest.get('status') == 'complete' and actual != requested[series]:
                        raise ValueError(f'complete run has missing requested rows: {series}')
    return [(p, m) for p, m, _ in chain], all_rows


def final_values(out, upto=None, manifest_sha256=None):
    if manifest_sha256 is not None:
        if upto is not None and upto != manifest_sha256: raise ValueError('conflicting pins')
        upto = manifest_sha256
    chain = manifests(out, upto)
    if not chain:
        return {'values': {}, 'runs': [], 'manifest_sha256': None, 'revisions': 0}
    pinned = chain[-1][2] if chain else None
    runs, rows = read_runs(out, upto=pinned)
    values, revisions = {}, 0
    for kind in KINDS[:-1]:
        for row in rows[kind]:
            key = (f'{kind}:{row["market"]}', int(row['time'] if kind == 'funding' else row['t']))
            comparable = tuple(row.get(k, '') for k in (('raw_time', 'rate') if kind == 'funding' else ('t', 'T', 'o', 'h', 'l', 'c', 'v', 'n')))
            if key not in values:
                values[key] = {'value': row, 'run': row['__run_id'], 'revisions': 0, '_comparison': comparable}
            elif values[key]['_comparison'] != comparable:
                values[key]['revisions'] += 1
                revisions += 1
    for value in values.values(): value.pop('_comparison')
    return {'values': values, 'runs': runs, 'manifest_sha256': pinned, 'revisions': revisions}


def missing_ranges(out, upto=None):
    chain = manifests(out, upto)
    starts, stored = manifest_coverage(chain)
    latest = {}
    for _, manifest, _ in chain:
        for name, spec in manifest.get('series', {}).items(): latest[name] = spec
    result = {}
    for name, start in starts.items():
        step = MINUTE if name.startswith('candles_1m:') else HOUR
        end = int(latest[name]['end'])
        result[name] = ranges((t for t in range(start, end + 1, step) if t not in stored.get(name, set())), step)
    return result
