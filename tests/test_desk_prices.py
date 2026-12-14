from __future__ import annotations

import csv
import gzip
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from desk_prices import check, collect, freshness, load


BASE = collect.CUTOFF + 120 * collect.HOUR


def candle(market, ts, interval="1h", close="101", n=1):
    step = collect.HOUR if interval == "1h" else collect.MINUTE
    return {"t": ts, "T": ts + step - 1, "s": market, "i": interval, "o": "100", "h": str(max(102, float(close))),
            "l": "99", "c": close, "v": "4", "n": n}


class FakeVenue:
    def __init__(self, now, *, markets=None, omit=None, correction=None, bad_clock=False, retention_boundary=None, fail_coin=None, day_values=None, empty=False):
        self.first_date = now - (120_000 if bad_clock else 0)
        self.requests, self.weight, self.calls = 0, 0, []
        self.markets = markets or ["BTC", "xyz:SP500", "xyz:XYZ100"]
        self.omit = set(omit or [])
        self.correction = correction or {}
        self.bad_clock = bad_clock
        self.retention_boundary = retention_boundary
        self.fail_coin = fail_coin
        self.day_values = day_values or {}
        self.empty = empty
        self.invalid_ts = set()

    def post(self, body, weight):
        self.requests += 1
        self.weight += weight
        self.calls.append(body)
        if body["type"] == "metaAndAssetCtxs":
            names = [m for m in self.markets if m.startswith("xyz:")] if body.get("dex") == "xyz" else [m for m in self.markets if ":" not in m]
            meta = {"universe": [{"name": m.split(":")[-1], "isDelisted": False} for m in names]}
            context = [{"dayNtlVlm": str(self.day_values.get(m, 600000)), "oraclePx": "100", "markPx": "101", "midPx": "100.5",
                        "funding": "-0.0001", "openInterest": "50"} for m in names]
            return meta, context
        if body["type"] == "candleSnapshot":
            if self.empty: return []
            req = body["req"]
            market, interval = req["coin"], req["interval"]
            if market == self.fail_coin:
                raise OSError("fixture network failure")
            step = collect.HOUR if interval == "1h" else collect.MINUTE
            result = []
            for ts in range(max(req["startTime"], collect.CUTOFF), req["endTime"], step):
                if self.retention_boundary is not None and ts < self.retention_boundary:
                    continue
                if ts in self.invalid_ts:
                    result.append({**candle(market, ts, interval), "h": "1"})
                    continue
                if (market, interval, ts) in self.omit:
                    continue
                correction = self.correction.get((market, interval, ts), [])
                close = correction.pop(0) if correction else "101"
                result.append(candle(market, ts, interval, close, n=0 if market.startswith("xyz:") else 1))
            return result[-5000:]
        if body["type"] == "fundingHistory":
            if self.empty: return []
            market = body["coin"]
            return [{"coin": market, "time": ts + 127, "fundingRate": "-0.0001"}
                    for ts in range(max(body["startTime"] // collect.HOUR * collect.HOUR, collect.CUTOFF), body["endTime"] + 1, collect.HOUR)]
        raise AssertionError(body)


def run(out, now, *, venue=None, minutes=10):
    return collect.collect(Path(out), max_minutes=minutes, venue=venue or FakeVenue(now), fake_now=now)


def csv_rows(path):
    with gzip.open(path, "rt", newline="") as handle:
        return list(csv.DictReader(handle))


def last_run(out):
    return load.run_dirs(Path(out))[-1]



def head(out):
    return load.manifests(out)[-1][2]


def manifest(out):
    return load.manifests(out)[-1][1]


def test_partial_recovery_and_zero_trade_minutes(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    missing = collect.CUTOFF + collect.MINUTE
    run(tmp_path, now, venue=FakeVenue(now, omit={('xyz:SP500', '1m', missing)}))
    assert manifest(tmp_path)['status'] == 'partial'
    assert missing in set(load.timestamps(load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']))
    run(tmp_path, now + collect.HOUR)
    values = load.final_values(tmp_path)['values']
    assert values[('candles_1m:xyz:SP500', missing)]['value']['n'] == '0'
    assert missing not in set(load.timestamps(load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']))


def test_answered_ranges_include_successful_empty_and_exclude_failed_requests(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, fail_coin='xyz:XYZ100'))
    m = manifest(tmp_path)
    ok = next(spec for spec in m['series'].values() if spec['answered'])
    failed = next(spec for name, spec in m['series'].items() if name.endswith(':xyz:XYZ100') and spec['requested'])
    assert ok['answered'] and set(load.timestamps(ok['answered'])) <= set(load.timestamps(ok['requested']))
    assert failed['requested'] and not failed['answered']
    assert not set(load.timestamps(failed['answered']))


def test_collection_timeout_is_requested_but_never_answered(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    class TimedOut(FakeVenue):
        def post(self, body, weight):
            if body['type'] == 'candleSnapshot' and body['req']['coin'] == 'xyz:XYZ100' and body['req']['interval'] == '1h':
                raise TimeoutError('collection time limit')
            return super().post(body, weight)
    run(tmp_path, now, venue=TimedOut(now))
    spec = manifest(tmp_path)['series']['candles_1h:xyz:XYZ100']
    assert spec['requested'] and not spec['answered']


def test_successful_empty_answers_are_answered_not_stored(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, empty=True))
    spec = next(spec for spec in manifest(tmp_path)['series'].values() if spec['answered'])
    assert spec['answered'] and not spec['stored']


def test_market_rows_alone_do_not_advance_stored_price_clock(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, empty=True))
    assert manifest(tmp_path)['stored_anything'] is False
    assert manifest(tmp_path)['last_stored_started_ms'] is None


def test_unpublished_tail_is_pending_then_retried_and_stored(tmp_path):
    now = collect.CUTOFF + 7000 * collect.MINUTE
    omitted = set(range(now - 11 * collect.MINUTE, now - 2 * collect.MINUTE, collect.MINUTE))
    venue = FakeVenue(now, omit={('xyz:SP500', '1m', ts) for ts in omitted})
    run(tmp_path, now, venue=venue)
    item = manifest(tmp_path)['series']['candles_1m:xyz:SP500']
    assert manifest(tmp_path)['status'] == 'complete'
    assert set(load.timestamps(item['pending'])) == omitted
    assert not (set(load.timestamps(item['requested'])) & omitted)
    later = now + collect.MINUTE
    run(tmp_path, later)
    values = load.final_values(tmp_path)['values']
    assert all(('candles_1m:xyz:SP500', ts) in values for ts in omitted)


def test_aged_tail_and_interior_gap_remain_missing(tmp_path):
    now = collect.CUTOFF + 7000 * collect.MINUTE
    omitted = set(range(now - 11 * collect.MINUTE, now - 2 * collect.MINUTE, collect.MINUTE))
    run(tmp_path, now, venue=FakeVenue(now, omit={('xyz:SP500', '1m', ts) for ts in omitted}))
    assert set(load.timestamps(manifest(tmp_path)['series']['candles_1m:xyz:SP500']['pending'])) == omitted
    aged_now = now + 6 * collect.HOUR + collect.MINUTE
    run(tmp_path, aged_now, venue=FakeVenue(aged_now, omit={('xyz:SP500', '1m', ts) for ts in omitted}))
    assert manifest(tmp_path)['status'] == 'partial'
    missing = set(load.timestamps(load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']))
    assert omitted <= missing
    assert not (omitted & set(load.timestamps(manifest(tmp_path)['series']['candles_1m:xyz:SP500']['pending'])))

    other = tmp_path / 'interior'
    interior = now - 10 * collect.MINUTE
    run(other, now, venue=FakeVenue(now, omit={('xyz:SP500', '1m', interior)}))
    assert manifest(other)['status'] == 'partial'
    assert interior in set(load.timestamps(load.missing_ranges(other)['candles_1m:xyz:SP500']))


def test_successful_empty_minute_answer_splits_pending_and_missing(tmp_path):
    now = collect.CUTOFF + 7000 * collect.MINUTE
    run(tmp_path, now, venue=FakeVenue(now, empty=True))
    item = manifest(tmp_path)['series']['candles_1m:xyz:SP500']
    pending = set(load.timestamps(item['pending']))
    requested = set(load.timestamps(item['requested']))
    assert pending and requested
    assert max(pending) == item['end']
    assert max(requested) <= now - 6 * collect.HOUR
    assert manifest(tmp_path)['status'] == 'partial'


def test_check_reports_pending_separately_from_missing(tmp_path, monkeypatch, capsys):
    now = collect.CUTOFF + 7000 * collect.MINUTE
    omitted = set(range(now - 11 * collect.MINUTE, now - 2 * collect.MINUTE, collect.MINUTE))
    run(tmp_path, now, venue=FakeVenue(now, omit={('xyz:SP500', '1m', ts) for ts in omitted}))
    monkeypatch.setattr(check, 'utc_now', lambda: load.parse_time(collect.iso(now)))
    capsys.readouterr()
    assert check.main(['--out', str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    name = 'candles_1m:xyz:SP500'
    assert report['pending_last_7_days'][name] == len(omitted)
    item = manifest(tmp_path)['series'][name]
    stored = load.manifest_coverage(load.manifests(tmp_path))[1].get(name, set())
    pending = set(load.timestamps(item['pending']))
    lo = max(item['start'], ((now - 7 * 24 * collect.HOUR + collect.MINUTE - 1) // collect.MINUTE) * collect.MINUTE)
    expected_missing = sum(ts not in stored and ts not in pending
                           for ts in range(lo, item['end'] + 1, collect.MINUTE))
    assert report['missing_last_7_days'][name] == expected_missing


def test_two_failures_and_18_hour_delay_recover(tmp_path):
    now = collect.CUTOFF + 3 * collect.HOUR
    run(tmp_path, now)
    for delta in (12, 24):
        at = now + delta * collect.HOUR
        run(tmp_path, at, venue=FakeVenue(at, fail_coin='xyz:SP500'))
        assert manifest(tmp_path)['status'] == 'partial'
    at = now + 42 * collect.HOUR
    run(tmp_path, at)
    assert not load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']


def test_90_hour_outage_leaves_unobtainable_minutes(tmp_path):
    now = collect.CUTOFF + 2 * collect.HOUR
    run(tmp_path, now)
    later = now + 90 * collect.HOUR
    run(tmp_path, later, venue=FakeVenue(later, retention_boundary=later - 5000 * collect.MINUTE))
    missing = set(load.timestamps(load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']))
    old_end = (now - 120_000) // collect.MINUTE * collect.MINUTE - collect.MINUTE
    reachable = later - 5000 * collect.MINUTE
    assert missing == set(range(old_end + collect.MINUTE, reachable, collect.MINUTE))


def test_recovery_beyond_80_hours(tmp_path):
    now = collect.CUTOFF + 2 * collect.HOUR
    run(tmp_path, now)
    later = now + 82 * collect.HOUR
    venue = FakeVenue(later)
    run(tmp_path, later, venue=venue)
    assert not load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']


def test_earliest_value_revision_and_pinned_late_minute(tmp_path, monkeypatch, capsys):
    now = collect.CUTOFF + 4 * collect.HOUR
    ts = collect.CUTOFF + 2 * collect.MINUTE
    run(tmp_path, now, venue=FakeVenue(now, omit={('xyz:SP500', '1m', ts)}))
    pin = head(tmp_path)
    later = now + collect.HOUR
    revised_ts = ts + collect.MINUTE
    run(tmp_path, later, venue=FakeVenue(later, correction={('xyz:SP500', '1m', revised_ts): ['103']}))
    pinned = load.final_values(tmp_path, upto=pin)
    full = load.final_values(tmp_path)
    assert ('candles_1m:xyz:SP500', ts) not in pinned['values']
    assert ('candles_1m:xyz:SP500', ts) in full['values']
    assert full['values'][('candles_1m:xyz:SP500', revised_ts)]['value']['c'] == '101'
    assert full['revisions'] == 1 and 'revisions' not in manifest(tmp_path)
    assert all('value_hashes' not in item for item in manifest(tmp_path)['series'].values())
    monkeypatch.setattr(check, 'utc_now', lambda: load.parse_time(collect.iso(later)))
    capsys.readouterr()
    assert check.main(['--out', str(tmp_path), '--all']) == 0
    assert json.loads(capsys.readouterr().out)['revisions'] == 1
    assert load.final_values(tmp_path, upto=pin) == pinned


def test_funding_pages_signed_zero_and_late_funding_pin(tmp_path):
    now = collect.CUTOFF + 900 * collect.HOUR
    class FundingVenue(FakeVenue):
        def post(self, body, weight):
            result = super().post(body, weight)
            if body['type'] == 'fundingHistory' and result:
                result[0]['fundingRate'] = '0'
            return result
    venue = FundingVenue(now)
    run(tmp_path, now, venue=venue)
    calls = [x for x in venue.calls if x['type'] == 'fundingHistory']
    assert calls and all(x['endTime'] - x['startTime'] + 1 <= 400 * collect.HOUR for x in calls)
    rows = csv_rows(last_run(tmp_path) / 'funding.csv.gz')
    assert any(r['rate'] == '0' for r in rows) and any(r['rate'] == '-0.0001' for r in rows)
    assert all(int(r['raw_time']) - int(r['time']) == 127 for r in rows)
    pin = head(tmp_path)
    before = load.final_values(tmp_path, upto=pin)
    run(tmp_path, now + collect.HOUR)
    assert load.final_values(tmp_path, upto=pin) == before
    assert len(load.final_values(tmp_path)['values']) > len(before['values'])


def test_publication_order_not_start_time(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    run(tmp_path, now)
    pin = head(tmp_path)
    before = load.final_values(tmp_path, upto=pin)
    run(tmp_path, now - collect.HOUR)
    assert load.manifests(tmp_path)[0][2] == pin
    assert load.final_values(tmp_path, upto=pin) == before
    assert head(tmp_path) != pin


def test_cutoff_forming_and_requested_receipts(tmp_path):
    now = collect.CUTOFF + 6 * collect.HOUR
    venue = FakeVenue(now)
    run(tmp_path, now, venue=venue)
    for call in venue.calls:
        if call['type'] == 'candleSnapshot': assert call['req']['startTime'] >= collect.CUTOFF
        if call['type'] == 'fundingHistory': assert call['startTime'] >= collect.CUTOFF
    result = load.final_values(tmp_path)
    for (series, ts), rec in result['values'].items():
        assert ts >= collect.CUTOFF
        if series.startswith('candles'): assert int(rec['value']['T']) < now - 120_000
    assert all('requested' in item and 'stored' in item for item in manifest(tmp_path)['series'].values())


def test_broken_chain_missing_run_and_outside_request_refuse_loading(tmp_path):
    now = collect.CUTOFF + 3 * collect.HOUR
    run(tmp_path, now)
    first = last_run(tmp_path)
    run(tmp_path, now + collect.HOUR)
    second = last_run(tmp_path)
    second_hash = head(tmp_path)
    shutil.rmtree(first)
    with pytest.raises(ValueError, match='missing run|chain'):
        load.final_values(tmp_path, upto=second_hash)
    shutil.rmtree(second)
    run(tmp_path, now)
    path = last_run(tmp_path) / 'manifest.json'
    data = json.loads(path.read_text())
    name = next(k for k, v in data['series'].items() if v['stored'])
    data['series'][name]['requested'] = []
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='outside requested'):
        load.final_values(tmp_path)


def test_hash_and_check_complete_age(tmp_path, monkeypatch, capsys):
    now = collect.CUTOFF + 3 * collect.HOUR
    run(tmp_path, now)
    monkeypatch.setattr(check, 'utc_now', lambda: load.parse_time(collect.iso(now + collect.HOUR)))
    assert check.main(['--out', str(tmp_path)]) == 0
    (last_run(tmp_path) / 'markets.csv.gz').write_bytes(b'bad')
    assert check.main(['--out', str(tmp_path)]) == 1
    assert 'hash_ok' in capsys.readouterr().out


def test_empty_truncated_and_unattempted_are_partial(tmp_path, monkeypatch):
    now = collect.CUTOFF + 3 * collect.HOUR
    for index, venue, minutes in [(0, FakeVenue(now, empty=True), 10), (1, FakeVenue(now + collect.HOUR, omit={('xyz:SP500', '1m', collect.CUTOFF)}), 10), (2, FakeVenue(now + 2 * collect.HOUR), 0)]:
        run(tmp_path, now + index * collect.HOUR, venue=venue, minutes=minutes)
        assert manifest(tmp_path)['status'] == 'partial'
    monkeypatch.setattr(check, 'utc_now', lambda: load.parse_time(collect.iso(now + 30 * collect.HOUR)))
    assert check.main(['--out', str(tmp_path)]) == 1


def test_alternating_halves_and_inner_gap_override(tmp_path):
    now = collect.CUTOFF + 3 * collect.HOUR
    venue = FakeVenue(now, markets=['BTC', 'ALPHA', 'BETA'])
    run(tmp_path, now, venue=venue)
    for market in ['BTC', 'ALPHA', 'BETA']:
        half = int.from_bytes(hashlib.sha256(market.encode()).digest()[:8], 'big') % 2
        requests = manifest(tmp_path)['series'][f'funding:{market}']['requested']
        assert bool(requests) == (half == 0)
    venue2 = FakeVenue(now + collect.HOUR, markets=['BTC', 'ALPHA', 'BETA'])
    run(tmp_path, now + collect.HOUR, venue=venue2)
    for market in ['BTC', 'ALPHA', 'BETA']:
        half = int.from_bytes(hashlib.sha256(market.encode()).digest()[:8], 'big') % 2
        assert bool(manifest(tmp_path)['series'][f'funding:{market}']['requested']) == (half == 1)


def test_watch_retention_and_new_market_backfill(tmp_path):
    now = collect.CUTOFF + 10 * 24 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, markets=['BTC', 'LOW', 'xyz:SP500']))
    later = now + 89 * 24 * collect.HOUR
    venue = FakeVenue(later, markets=['BTC', 'NEW', 'xyz:SP500'], day_values={'BTC': 600000, 'NEW': 600000})
    run(tmp_path, later, venue=venue)
    m = manifest(tmp_path)
    assert 'LOW' in m['watch'] and m['watch']['LOW']['last_qualified_ms'] == now
    assert m['series']['funding:NEW']['start'] == later - 7 * 24 * collect.HOUR
    later += 2 * 24 * collect.HOUR
    run(tmp_path, later, venue=FakeVenue(later, markets=['BTC', 'xyz:SP500'], day_values={'BTC': 600000}))
    assert 'LOW' not in manifest(tmp_path)['watch']


def test_retry_weight_is_charged(monkeypatch):
    venue = collect.Venue()
    monkeypatch.setattr(collect.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(OSError('offline')))
    monkeypatch.setattr(collect.time, 'sleep', lambda _: None)
    with pytest.raises(RuntimeError): venue.post({'type': 'test'}, 20)
    assert venue.weight == 80


def test_workflow_shell_first_skip_second(tmp_path):
    bare = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', str(bare)], check=True, capture_output=True)
    script = Path(collect.__file__).with_name('archive.sh')
    first = tmp_path / 'first'
    first.mkdir()
    now = collect.CUTOFF + 3 * collect.HOUR
    def prepare(folder, at, first=False):
        return subprocess.run(['sh', str(script), 'prepare', str(bare), 'false', str(at), str(first).lower()], cwd=folder, check=True, capture_output=True, text=True).stdout.strip()
    def publish(folder, at):
        run(folder, at)
        new = load.manifests(folder)[-1][0].relative_to(folder).as_posix()
        subprocess.run(['sh', str(script), 'publish', new], cwd=folder, check=True, capture_output=True)
    assert prepare(first, now, first=True) == 'true'
    publish(first, now)
    skip = tmp_path / 'skip'
    skip.mkdir()
    assert prepare(skip, now + collect.HOUR) == 'false'
    second = tmp_path / 'second'
    second.mkdir()
    assert prepare(second, now + 12 * collect.HOUR) == 'true'
    publish(second, now + 12 * collect.HOUR)
    assert subprocess.check_output(['git', '--git-dir', str(bare), 'rev-list', '--count', 'data-desk'], text=True).strip() == '2'
    third = tmp_path / 'third'
    third.mkdir()
    assert prepare(third, now + 13 * collect.HOUR) == 'false'


def test_missing_archive_branch_fails_without_explicit_first_install(tmp_path):
    bare = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', str(bare)], check=True, capture_output=True)
    script = Path(collect.__file__).with_name('archive.sh')
    result = subprocess.run(['sh', str(script), 'prepare', str(bare), 'false', str(collect.CUTOFF), 'false'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0 and 'explicit first install required' in result.stderr



def test_inner_hour_gap_retried_on_off_half(tmp_path):
    now = collect.CUTOFF + 10 * collect.HOUR
    market = next(m for m in ('ALPHA', 'BETA', 'GAMMA', 'DELTA') if int.from_bytes(hashlib.sha256(m.encode()).digest()[:8], 'big') % 2 == 0)
    ts = collect.CUTOFF + collect.HOUR
    venue = FakeVenue(now, markets=[market], omit={(market, '1h', ts)})
    run(tmp_path, now, venue=venue)
    assert manifest(tmp_path)['status'] == 'partial'
    later = now + collect.HOUR
    run(tmp_path, later, venue=FakeVenue(later, markets=[market]))
    assert ('candles_1h:' + market, ts) in load.final_values(tmp_path)['values']


def test_late_funding_does_not_change_pin(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    market = next(m for m in ('ALPHA', 'BETA', 'GAMMA', 'DELTA') if int.from_bytes(hashlib.sha256(m.encode()).digest()[:8], 'big') % 2 == 0)
    ts = collect.CUTOFF + collect.HOUR
    class MissingFunding(FakeVenue):
        def post(self, body, weight):
            answer = super().post(body, weight)
            if body['type'] == 'fundingHistory' and body['coin'] == market:
                return [r for r in answer if r['time'] // collect.HOUR * collect.HOUR != ts]
            return answer
    run(tmp_path, now, venue=MissingFunding(now, markets=[market]))
    pin = head(tmp_path)
    before = load.final_values(tmp_path, upto=pin)
    assert ('funding:' + market, ts) not in before['values']
    run(tmp_path, now + collect.HOUR, venue=FakeVenue(now + collect.HOUR, markets=[market]))
    assert ('funding:' + market, ts) in load.final_values(tmp_path)['values']
    assert load.final_values(tmp_path, upto=pin) == before


def test_invalid_candle_and_conflicting_funding_make_partial(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    class BadVenue(FakeVenue):
        def post(self, body, weight):
            result = super().post(body, weight)
            if body['type'] == 'candleSnapshot' and result:
                result[0]['h'] = '1'
            if body['type'] == 'fundingHistory' and result:
                result.insert(1, {**result[0], 'fundingRate': '0.9'})
            return result
    run(tmp_path, now, venue=BadVenue(now))
    assert manifest(tmp_path)['status'] == 'partial'
    assert manifest(tmp_path)['errors']
    load.final_values(tmp_path)


def test_due_requires_twelve_hours(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    run(tmp_path, now)
    assert not collect.due_status(tmp_path, now + 11 * collect.HOUR)[0]
    assert collect.due_status(tmp_path, now + 12 * collect.HOUR)[0]


def test_freshness_check_fails_at_eighteen_hours_from_last_price_row(tmp_path):
    now = collect.CUTOFF + 5 * collect.HOUR
    run(tmp_path, now)
    newest = max(max(v) for k, v in load.manifest_coverage(load.manifests(tmp_path))[1].items() if k.startswith(('candles_', 'funding:')) and v)
    with pytest.raises(RuntimeError, match=r'No desk prices saved for 18 hours'):
        freshness.check(tmp_path, newest + 18 * collect.HOUR)
    assert freshness.check(tmp_path, newest + 17 * collect.HOUR) == 17


def test_live_test_is_opt_in():
    import os
    if os.getenv('DESK_LIVE_TEST') != '1': pytest.skip('opt-in live venue test')
    venue = collect.Venue()
    assert venue.post({'type': 'metaAndAssetCtxs'}, 20)


def test_pinned_head_is_resolved_once_during_concurrent_publish(tmp_path, monkeypatch):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now)
    old = head(tmp_path)
    original = load.read_runs
    def publish_after_resolution(*args, **kwargs):
        run(tmp_path, now + collect.HOUR)
        return original(*args, **kwargs)
    monkeypatch.setattr(load, 'read_runs', publish_after_resolution)
    result = load.final_values(tmp_path)
    assert result['manifest_sha256'] == old
    assert len(result['runs']) == 1 and head(tmp_path) != old


def test_decimal_string_validation_and_loaded_raw_dates(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    assert not collect.valid_candle({**candle('BTC', collect.CUTOFF), 'o': True}, 'BTC', '1h')[0]
    assert not collect.valid_candle({**candle('BTC', collect.CUTOFF), 'v': 2}, 'BTC', '1h')[0]
    for row in ({'coin': 'BTC', 'time': collect.CUTOFF, 'fundingRate': True},
                {'coin': 'BTC', 'time': str(collect.CUTOFF), 'fundingRate': '0'}):
        assert not collect.valid_funding(row, 'BTC')[0]
    with pytest.raises(ValueError):
        load.validate_row('funding', {'market': 'BTC', 'raw_time': str(collect.CUTOFF - 1), 'time': str(collect.CUTOFF), 'rate': '0'})
    with pytest.raises(ValueError):
        load.validate_row('funding', {'market': 'BTC', 'raw_time': str(collect.CUTOFF + 61000), 'time': str(collect.CUTOFF), 'rate': '0'})
    with pytest.raises(ValueError):
        load.validate_row('markets', {'time': '2026-12-08T23:59:59Z'})


def test_metadata_failure_carries_previous_watch_and_partial(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, markets=['BTC', 'LOW', 'xyz:SP500']))
    class Malformed(FakeVenue):
        def post(self, body, weight):
            if body['type'] == 'metaAndAssetCtxs':
                if body.get('dex') == 'xyz': return {'universe': []}, []
                return {'universe': [{'name': 'BTC'}, {'name': 'BTC'}]}, [{'dayNtlVlm': True}, {'dayNtlVlm': '500001'}]
            return super().post(body, weight)
    later = now + 76 * 24 * collect.HOUR
    run(tmp_path, later, venue=Malformed(later))
    assert manifest(tmp_path)['status'] == 'partial'
    assert 'LOW' in manifest(tmp_path)['watch']
    assert all(row['market'] != 'BTC' or row['day_value'] != 'True' for row in csv_rows(last_run(tmp_path) / 'markets.csv.gz'))


def test_write_reserve_prevents_late_requests(tmp_path, monkeypatch):
    now = collect.CUTOFF + 4 * collect.HOUR
    clock = [0.0]
    monkeypatch.setattr(collect.time, 'monotonic', lambda: clock[0])
    class SlowVenue(FakeVenue):
        def post(self, body, weight):
            answer = super().post(body, weight)
            if body['type'] == 'metaAndAssetCtxs': clock[0] += 271
            return answer
    venue = SlowVenue(now)
    run(tmp_path, now, venue=venue, minutes=10)
    assert manifest(tmp_path)['status'] == 'partial'
    assert not any(x['type'] != 'metaAndAssetCtxs' for x in venue.calls)
    assert clock[0] < 600


def test_near_retention_edge_extra_page(tmp_path):
    now = collect.CUTOFF + 2 * collect.HOUR
    run(tmp_path, now)
    later = now + 84 * collect.HOUR
    venue = FakeVenue(later, retention_boundary=later - 5080 * collect.MINUTE)
    run(tmp_path, later, venue=venue)
    cutoff = later - 5000 * collect.MINUTE
    eligible = [c['req'] for c in venue.calls if c['type'] == 'candleSnapshot' and c['req']['coin'] == 'xyz:SP500' and c['req']['interval'] == '1m' and c['req']['startTime'] < cutoff]
    assert eligible and eligible[0]['endTime'] < cutoff
    assert not load.missing_ranges(tmp_path)['candles_1m:xyz:SP500']


def test_publish_checks_previous_files_and_staged_complete_receipt(tmp_path):
    bare = tmp_path / 'remote.git'
    archive = tmp_path / 'archive'
    archive.mkdir()
    subprocess.run(['git', 'init', '--bare', str(bare)], check=True, capture_output=True)
    script = Path(collect.__file__).with_name('archive.sh')
    now = collect.CUTOFF + 4 * collect.HOUR
    subprocess.run(['sh', str(script), 'prepare', str(bare), 'false', str(now), 'true'], cwd=archive, check=True, capture_output=True)
    run(archive, now)
    first = last_run(archive).relative_to(archive)
    subprocess.run(['sh', str(script), 'publish', str(first)], cwd=archive, check=True, capture_output=True)
    run(archive, now + collect.HOUR, venue=FakeVenue(now + collect.HOUR, empty=True))
    second = last_run(archive).relative_to(archive)
    second_manifest = archive / second / 'manifest.json'
    data = json.loads(second_manifest.read_text())
    data['status'] = 'complete'
    second_manifest.write_text(json.dumps(data))
    bad = subprocess.run(['sh', str(script), 'publish', str(second)], cwd=archive, capture_output=True)
    assert bad.returncode != 0
    assert subprocess.check_output(['git', '--git-dir', str(bare), 'rev-list', '--count', 'data-desk'], text=True).strip() == '1'
    data['status'] = 'partial'
    second_manifest.write_text(json.dumps(data))
    (archive / first / 'markets.csv.gz').write_bytes(b'broken')
    bad = subprocess.run(['sh', str(script), 'publish', str(second)], cwd=archive, capture_output=True)
    assert bad.returncode != 0
    assert subprocess.check_output(['git', '--git-dir', str(bare), 'rev-list', '--count', 'data-desk'], text=True).strip() == '1'


def test_loader_rejects_corrupted_values_even_with_matching_hashes(tmp_path):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now)
    folder = last_run(tmp_path)
    path = folder / 'markets.csv.gz'
    rows = csv_rows(path)
    rows[0]['time'] = '2026-12-08T23:59:59Z'
    collect.gzip_csv(path, collect.SCHEMA['markets'], rows)
    receipt = json.loads((folder / 'manifest.json').read_text())
    receipt['files']['markets.csv.gz']['sha256'] = load.digest(path)
    (folder / 'manifest.json').write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='cutoff'):
        load.final_values(tmp_path)


def test_compression_deadline_aborts_atomic_write(tmp_path, monkeypatch):
    now = collect.CUTOFF + 4 * collect.HOUR
    clock = [0.0]
    monkeypatch.setattr(collect.time, 'monotonic', lambda: clock[0])
    original = collect.gzip_csv
    def slow_compression(path, fields, rows, deadline=None):
        clock[0] = 601
        return original(path, fields, rows, deadline)
    monkeypatch.setattr(collect, 'gzip_csv', slow_compression)
    with pytest.raises(TimeoutError, match='deadline'):
        run(tmp_path, now)
    assert not load.run_dirs(tmp_path)


def test_rows_lost_to_a_timed_out_save_are_not_answered_and_are_asked_for_again(tmp_path, monkeypatch):
    now = collect.CUTOFF + 4 * collect.HOUR
    original = collect.gzip_csv
    def once(*args, **kwargs):
        monkeypatch.setattr(collect, 'gzip_csv', original)
        raise collect.DeadlineExceeded()
    monkeypatch.setattr(collect, 'gzip_csv', once)
    run(tmp_path, now)
    lost = manifest(tmp_path)
    assert lost['status'] == 'partial' and not any(item['answered'] or item['stored'] for item in lost['series'].values())
    run(tmp_path, now + collect.MINUTE)
    saved = manifest(tmp_path)['series']['candles_1h:BTC']
    assert saved['stored'] == saved['answered'] and saved['stored'][0]['from'] == collect.CUTOFF


def test_empty_archive_concurrent_first_publication_returns_empty(tmp_path, monkeypatch):
    now = collect.CUTOFF + 4 * collect.HOUR
    original = load.manifests
    published = []
    def concurrent(out, upto=None):
        chain = original(out, upto)
        if not chain and not published:
            published.append(True)
            monkeypatch.setattr(load, 'manifests', original)
            run(tmp_path, now)
            monkeypatch.setattr(load, 'manifests', concurrent)
        return chain
    monkeypatch.setattr(load, 'manifests', concurrent)
    result = load.final_values(tmp_path)
    assert published and head(tmp_path)
    assert result == {'values': {}, 'runs': [], 'manifest_sha256': None, 'revisions': 0}


@pytest.mark.parametrize('bad_name', ['   ', 'A B', 'xyz:', 'xyz: ', 'xyz:A:B', 'other:BTC'])
def test_malformed_market_names_keep_prior_watch(tmp_path, bad_name):
    now = collect.CUTOFF + 4 * collect.HOUR
    run(tmp_path, now, venue=FakeVenue(now, markets=['BTC', 'LOW', 'xyz:SP500']))
    class BadNames(FakeVenue):
        def post(self, body, weight):
            if body['type'] == 'metaAndAssetCtxs' and body.get('dex') == 'xyz':
                return {'universe': [{'name': 'SP500'}, {'name': bad_name}]}, [{'dayNtlVlm': '600000'}, {'dayNtlVlm': '600000'}]
            return super().post(body, weight)
    later = now + 76 * 24 * collect.HOUR
    run(tmp_path, later, venue=BadNames(later, markets=['BTC', 'xyz:SP500']))
    result = manifest(tmp_path)
    assert result['status'] == 'partial' and 'LOW' in result['watch']
    assert bad_name not in result['watch'] and 'xyz:' not in result['watch']


def test_extended_retention_recovers_after_ancient_gap(tmp_path):
    now = collect.CUTOFF + 2 * collect.HOUR
    run(tmp_path, now)
    later = now + 150 * collect.HOUR
    boundary = later - 5080 * collect.MINUTE
    venue = FakeVenue(later, retention_boundary=boundary)
    run(tmp_path, later, venue=venue)
    values = load.final_values(tmp_path)['values']
    assert all(('candles_1m:xyz:SP500', ts) in values for ts in range(boundary, later - 5000 * collect.MINUTE, collect.MINUTE))
    calls = [c['req'] for c in venue.calls if c['type'] == 'candleSnapshot' and c['req']['coin'] == 'xyz:SP500' and c['req']['interval'] == '1m']
    assert calls[0]['startTime'] == boundary


def test_blocking_download_is_interrupted_without_retries_and_is_partial(tmp_path, monkeypatch):
    import time
    now = collect.CUTOFF + 4 * collect.HOUR
    base = FakeVenue(now)
    calls = []
    class BlockingResponse:
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size):
            time.sleep(2)
            return b''
    def urlopen(*args, **kwargs):
        calls.append(True)
        return BlockingResponse()
    class Venue(collect.Venue):
        def __init__(self):
            super().__init__()
            self.first_date = now
        def post(self, body, weight):
            if body['type'] == 'metaAndAssetCtxs': return base.post(body, weight)
            return super().post(body, weight)
    monkeypatch.setattr(collect.urllib.request, 'urlopen', urlopen)
    begin = time.monotonic()
    collect.collect(tmp_path, max_minutes=10, venue=Venue(), fake_now=now, process_start=begin - 539.9)
    assert time.monotonic() - begin < 1.5 and len(calls) == 1
    assert manifest(tmp_path)['status'] == 'partial'
    load.final_values(tmp_path)


def test_blocking_write_is_interrupted_and_publishes_partial(tmp_path, monkeypatch):
    import time
    now = collect.CUTOFF + 4 * collect.HOUR
    original = collect.gzip_csv
    calls = []
    def blocking(path, fields, rows, deadline=None):
        if not calls:
            calls.append(True)
            time.sleep(2)
        return original(path, fields, rows, deadline)
    monkeypatch.setattr(collect, 'gzip_csv', blocking)
    begin = time.monotonic()
    collect.collect(tmp_path, max_minutes=10, venue=FakeVenue(now), fake_now=now, process_start=begin - 599.5)
    assert time.monotonic() - begin < 1.5
    assert manifest(tmp_path)['status'] == 'partial'
    assert not list(tmp_path.glob('.desk-prices-*'))
    load.final_values(tmp_path)
