#!/usr/bin/env python3
"""Verify the archive and report recent missing intervals and revisions."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from desk_prices import load


def utc_now():
    return datetime.now(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-age-hours', type=float, default=26)
    parser.add_argument('--all', action='store_true')
    args = parser.parse_args(argv)
    try:
        chain = load.manifests(args.out)
        pin = chain[-1][2] if chain else None
        load.read_runs(args.out, upto=pin, newest_only=not args.all)
        starts, stored = load.manifest_coverage(chain)
        now = int(utc_now().timestamp() * 1000)
        latest = {}
        for _, manifest, _ in chain:
            latest.update(manifest.get('series', {}))
        missing, pending_last_7_days = {}, {}
        for name, start in starts.items():
            step = load.MINUTE if name.startswith('candles_1m:') else load.HOUR
            lo = max(start, ((now - 7 * 24 * load.HOUR + step - 1) // step) * step)
            end = min(int(latest[name]['end']), now // step * step)
            pending = set(load.timestamps(latest[name].get('pending', [])))
            pending_last_7_days[name] = sum(t in pending for t in range(lo, end + 1, step))
            missing[name] = sum(t not in stored.get(name, set()) and t not in pending
                                for t in range(lo, end + 1, step))
        complete = [m for _, m, _ in chain if m.get('status') == 'complete']
        age = (utc_now() - load.parse_time(complete[-1]['ended'])).total_seconds() / 3600 if complete else None
        revisions = load.final_values(args.out, upto=pin)['revisions'] if args.all else None
        print(json.dumps({'last_run': chain[-1][1]['started'] if chain else None,
                          'last_complete_run': complete[-1]['started'] if complete else None,
                          'last_complete_age_hours': age, 'missing_last_7_days': missing,
                          'pending_last_7_days': pending_last_7_days,
                          'revisions': revisions, 'hash_ok': True}, sort_keys=True))
        return 0 if age is not None and age <= args.max_age_hours else 1
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(json.dumps({'hash_ok': False, 'error': str(exc)}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
