# Hyperliquid price archive

Public market data from Hyperliquid's public API, recorded on a schedule because the venue keeps minute candles for only about 3.5 days.

- **Prices** (branch `data-desk`): hourly candles and hourly funding for liquid markets, plus 1-minute candles for `xyz` markets, about twice a day. Each run is an immutable folder of compressed CSV files with a manifest; each manifest holds the SHA-256 of the one before it. Data starts on 9 December 2026.
- **Order books** (branch `data-books`): hourly spread, depth and slippage for the most traded markets.

A manifest lists, for each series, which times were requested, answered, stored and still pending. A time that was never answered is missing; it is never filled in. Minutes without trades are real rows with `n = 0`. The earliest stored value wins; later differences are counted as revisions.

Check a copy: `python3 -m desk_prices.check --out <folder of the data-desk branch> --all`. Tests: `python3 -m pytest tests`. Python standard library only.

No guarantee of completeness or accuracy. Not affiliated with Hyperliquid.
