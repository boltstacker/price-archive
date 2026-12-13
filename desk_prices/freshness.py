"""Fail collection when no candle or funding row has been saved for 18 hours."""
from __future__ import annotations
import argparse
import time

from desk_prices import load


def check(out, now_ms=None):
    age = load.overdue_hours(out, int(time.time() * 1000) if now_ms is None else now_ms)
    if age is None or age >= 18:
        raise RuntimeError(f"No desk prices saved for {age if age is not None else 'unknown'} hours")
    return age


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    age = check(args.out)
    print(f'Newest stored desk prices: {age} hours old')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
