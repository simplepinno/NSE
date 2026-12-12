# NSE market data

The scraper stores timestamped NSE snapshots in `data/YYYY-MM-DD/HHMM/`, then
merges complete collections into CSV analysis files under `data/merged/`.
Original source rows are also retained in `data/nse_history.sqlite3`.

## Run and collection status

Install `requirements.txt` and Playwright's Chromium browser, then run:

```sh
python scraper.py
python monitor.py
```

Each run writes a `manifest.json` with `status: complete` or `status: failed`.
A collection is complete only when the ticker API returns usable records and no
collection errors occurred. Failed attempts remain in the archive and database
for monitoring, but are not merged into analytical CSVs. The workflow preserves
the failed manifest and logs rather than presenting a partial run as successful.

## Historical database and data quality

`data/nse_history.sqlite3` separates:

- `raw_observations`: original CSV rows and their collection/source provenance.
- `analytical_observations`: normalized ticker OHLC, price, volume and change fields.
- `instruments`: exchange identity, ISIN, symbol, issuer and instrument type.
- `quality_issues`: duplicate rows, missing fields, impossible OHLC ranges,
  out-of-range values, suspicious price moves and ambiguous ticker symbols.
- `collections`: completed and failed collection attempts with their manifests.

ISINs identify securities independently of issuer symbols. Equity, preference
share, ETF, bond and derivative types are inferred from the source section and
security description. When the ticker feed repeats a symbol without a row-level
security identifier, the rows are left unassigned and flagged as ambiguous
rather than assigned identities based on row order. An optional
`data/ticker_isin_map.csv` can supply `code,isin` mappings; add an optional
`instrument_type` column to specify a mapped security's type. A code with
conflicting ISINs is intentionally not inferred.

`python monitor.py` reports collection outcomes, quality issue counts, weekday
dates with no successful collection (candidates only; exchange holidays are
not known), and changes in observed API field sets.

## Merging

```sh
python merge.py             # merge unprocessed complete runs
python merge.py --rebuild   # rebuild merged CSVs from archived complete runs
```

Replaying the same snapshot does not duplicate rows. Daily table blocks are
replaced as a whole when newer observations arrive, while hourly API rows retain
their collection timestamps. `--rebuild` only resets `data/merged/`; it keeps
the SQLite history intact.
