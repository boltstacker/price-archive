"""Snapshot Hyperliquid order books and append per-coin cost metrics to a monthly CSV.

Standard library only, so the GitHub Actions job needs no installs. One row per coin per run:
mid, spread, depth within 10 and 50 bp, and the slippage of $1k / $5k / $20k market orders
measured against mid (buy and sell).

Usage: python collect_books.py --out books [--top 30] [--xyz-top 10]
"""
import argparse, csv, json, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

URL = "https://api.hyperliquid.xyz/info"
SIZES = (1_000, 5_000, 20_000)
FIELDS = (["ts_utc", "dex", "coin", "day_volume_usd", "mid", "spread_bp",
           "bid_depth_10bp_usd", "ask_depth_10bp_usd", "bid_depth_50bp_usd", "ask_depth_50bp_usd"]
          + [f"{side}_{n // 1000}k_bp" for n in SIZES for side in ("buy", "sell")]
          + ["levels_bid", "levels_ask"])


def info(body, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(URL, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except Exception:
            if i == tries - 1: raise
            time.sleep(2 * (i + 1))


def top_coins(dex, n):
    body = {"type": "metaAndAssetCtxs"}
    if dex: body["dex"] = dex
    meta, ctxs = info(body)
    rows = [(u["name"], float(c.get("dayNtlVlm") or 0)) for u, c in zip(meta["universe"], ctxs)
            if not u.get("isDelisted")]
    return sorted(rows, key=lambda r: -r[1])[:n]


def impact_bp(levels, mid, usd, side):
    """Average-fill slippage vs mid in bp for a market order of `usd`; None if the book is too thin."""
    left, cost, qty = usd, 0.0, 0.0
    for lv in levels:
        px, sz = float(lv["px"]), float(lv["sz"])
        take = min(left, px * sz)
        cost += take; qty += take / px; left -= take
        if left <= 1e-9: break
    if left > 1e-9 or qty == 0: return None
    avg = cost / qty
    return round((avg / mid - 1) * 1e4 * (1 if side == "buy" else -1), 3)


def depth(levels, mid, bp, side):
    lim = mid * (1 + bp / 1e4) if side == "ask" else mid * (1 - bp / 1e4)
    ok = (lambda p: p <= lim) if side == "ask" else (lambda p: p >= lim)
    return round(sum(float(l["px"]) * float(l["sz"]) for l in levels if ok(float(l["px"]))), 2)


def row_for(dex, coin, vol, ts):
    book = info({"type": "l2Book", "coin": coin})
    bids, asks = book["levels"]
    if not bids or not asks: return None
    bb, ba = float(bids[0]["px"]), float(asks[0]["px"])
    mid = (bb + ba) / 2
    r = dict(ts_utc=ts, dex=dex or "main", coin=coin, day_volume_usd=round(vol, 2), mid=mid,
             spread_bp=round((ba - bb) / mid * 1e4, 3),
             bid_depth_10bp_usd=depth(bids, mid, 10, "bid"), ask_depth_10bp_usd=depth(asks, mid, 10, "ask"),
             bid_depth_50bp_usd=depth(bids, mid, 50, "bid"), ask_depth_50bp_usd=depth(asks, mid, 50, "ask"),
             levels_bid=len(bids), levels_ask=len(asks))
    for n in SIZES:
        r[f"buy_{n // 1000}k_bp"] = impact_bp(asks, mid, n, "buy")
        r[f"sell_{n // 1000}k_bp"] = impact_bp(bids, mid, n, "sell")
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="books")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--xyz-top", type=int, default=10)
    a = ap.parse_args()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    targets = [(None, c, v) for c, v in top_coins(None, a.top)]
    if a.xyz_top:
        try: targets += [("xyz", c, v) for c, v in top_coins("xyz", a.xyz_top)]
        except Exception as e: print(f"xyz dex unavailable: {e}", file=sys.stderr)
    rows, failed = [], []
    for dex, coin, vol in targets:
        try:
            r = row_for(dex, coin, vol, ts)
            (rows.append(r) if r else failed.append(coin))
        except Exception as e:
            failed.append(f"{coin} ({e.__class__.__name__})")
        time.sleep(0.3)
    if not rows:
        print("No books collected", file=sys.stderr); sys.exit(1)  # zero rows is not a success
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    path = out / f"{ts[:7]}.csv"
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new: w.writeheader()
        w.writerows(rows)
    print(f"{ts}: {len(rows)} books -> {path}" + (f"; failed: {', '.join(failed)}" if failed else ""))


if __name__ == "__main__":
    main()
