# Company Address Filler

Fills missing cells (`street, city, zip, state, country, company_url,
company_phone`) for a workbook of companies. Built for ~200k rows: resumable,
cached, rate-limited, and concurrent.

## Core idea: route each row to the cheapest path

| Row situation | Path | External calls |
|---|---|---|
| Only `zip`/`state`/`country` missing (street + city present) | **Geocode** the known address | 1 geocode (cached) |
| `street` missing, `city` present | **POI geocode** `company, city`; else scrape | 1 geocode, maybe scrape |
| Sparse / `city` missing | Find domain → **scrape** → geocode result | search + scrape + geocode |
| `company_url` missing | **Search** for official domain | 1 search (cached per name) |
| `company_phone` missing | From the candidate's data, geocode extratags, or a scraped `tel:` link | reuses above |

Geocoding is also the **normalizer**: anything recovered (input or scraped) is
run through the geocoder to produce clean components. Most rows never touch a
website.

## Setup

```bash
pip install -r requirements.txt
```

Set a real contact email in `config.py` `user_agent` (Nominatim requires it).

## Run

```bash
# 1) Trial run on the first 500 rows to sanity-check output
python -m address_filler.run --input "C:\...\clean_companies_joined.xlsx" --limit 500

# 2) Full run (resumable — safe to Ctrl-C and rerun)
python -m address_filler.run --input "C:\...\clean_companies_joined.xlsx" --workers 16

# 3) Rebuild the output workbook from the checkpoint at any time
python -m address_filler.run --input "C:\...\clean_companies_joined.xlsx" --export-only
```

Outputs (next to the input):
- `<input>_filled.xlsx` — original columns filled in place, plus:
  - `_status` — `filled_complete | filled_partial | unresolved | review_conflict | already_complete | error`
  - `_filled` — which cells were populated
  - `_sources` — `geocode | geocode_poi | scrape+geocode | search | ...`
  - `_confidence` — 0–1
  - `_flags` — e.g. `conflict:city` (input disagrees with the source)
- `<input>.progress.sqlite` — checkpoint + caches (delete to start fresh)

## Resumability

Every processed row is written to the SQLite checkpoint as it completes. Rerun
the same command and it skips rows already done. A crash at row 150k costs you
nothing. Geocode and domain lookups are cached, so reruns and duplicate
companies/addresses are effectively free.

## Throughput & scaling (important)

The bottleneck is the **geocoder rate limit**, not CPU.

- **Public Nominatim caps at ~1 request/second.** With caching that dedupes
  repeated cities/addresses you'll still be looking at many hours for 200k. This
  is fine for a one-off but not ideal.
- **For real scale, self-host** Nominatim or Photon (Docker) and set
  `--nominatim http://localhost:8080` and `--geocode-interval 0`. Throughput then
  jumps by 1–2 orders of magnitude and there's no external rate limit or ToS
  concern. This is the recommended production setup.
- `--workers` controls concurrent rows; raise it once geocoding is local.
- Domain search (DDGS) is also rate-limited and can get blocked at high volume;
  run URL-fill as its own pass (`--no-scrape --no-phone`) if you want to isolate it.

Suggested plan for 200k:
1. `--no-scrape --no-phone` pass to fill everything geocoding can (fast, most rows).
2. Second pass with scraping on for the `unresolved` remainder.

## Notes for a Chambers-grade dataset

- **Nothing present is overwritten.** Filled cells are always inferred, never
  authoritative — `_sources`/`_confidence` mark them as such for review.
- **Conflicts are flagged, not resolved.** If the input city/country disagrees
  with the source, the row is marked `review_conflict` and left unfilled. (This
  is why the Lazard "Rome vs Milan" record surfaces for a human rather than being
  silently changed.)
- **Data leaves the approved stack** when you call Nominatim/DDGS/websites with
  company names and addresses. Self-hosting the geocoder keeps address data
  in-house. Confirm this is acceptable under Chambers' data-handling policy before
  a full 200k run, and treat every filled cell as requiring human review before
  publication.
- The LLM path is intentionally **omitted** — matching is deterministic
  (`rapidfuzz`), which is cheaper, scales better, and keeps firm data out of a
  third-party model.

## Files

- `config.py` — settings, columns, toggles
- `store.py` — SQLite checkpoint + caches
- `providers.py` — geocoder, domain search, HTTP (rate-limited, swappable)
- `scrape.py` — shallow geo-aware page discovery + street/phone extraction
- `matcher.py` — fill-only-missing, conflict detection, confidence
- `pipeline.py` — the per-row router
- `run.py` — resumable concurrent runner + exporter
- `selftest.py` — offline validation (no network): `python -m address_filler.selftest`
