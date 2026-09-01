<<<<<<< HEAD
```markdown
# Company Address Completion Pipeline

## Project Overview
This project implements a resumable, cached, and rate-limited pipeline to complete and verify company address data. It enriches incomplete address records by filling missing fields such as street, city, zip, phone, and domain using geocoding, domain finding, and web scraping. The pipeline ensures data integrity by applying strict guardrails to avoid overwriting existing values or introducing conflicting information, flagging discrepancies for human review.

## Architecture
The system is designed as a modular, asynchronous batch processor with the following layers:
- **Configuration**: Centralized and tunable settings for external service interaction.
- **Providers**: Async, rate-limited adapters for external services (geocoding, domain finding, scraping).
- **Pipeline**: Orchestrates per-row processing, routing each row through the cheapest path to fill missing data.
- **Matcher**: Applies logic to fill missing fields while preserving existing data and flagging conflicts.
- **Scraper**: Lightweight scraping of company websites to recover missing street addresses and phone numbers.
- **Store**: SQLite-backed persistence for caching results, checkpointing progress, and enabling resumability.
- **Runner**: Concurrent batch runner with checkpointing and progress logging.
- **Selftest**: Offline validation suite using fakes to verify pipeline correctness without network calls.

## Key Components
- **Settings**: Configurable parameters for tuning pipeline behavior and external service limits.
- **RateLimiter**: Ensures minimum intervals between calls to external providers to respect rate limits.
- **Providers**: Encapsulates HTTP clients and rate limiters for geocoding, domain finding, and scraping.
- **Pipeline**: Implements routing logic to select the most cost-effective method to fill missing address fields.
- **Matcher**: Enforces fill-only-empty and conflict-flagging rules with provenance and confidence scoring.
- **Scraper**: Extracts street addresses and phone numbers from company websites when geocoding is insufficient.
- **Store**: Manages persistent caching and checkpointing using SQLite to support resumable processing.
- **Run**: Entry point for batch processing with CLI interface supporting concurrency and export-only mode.
- **Selftest**: Provides deterministic offline tests to validate pipeline logic and caching behavior.

## Module Descriptions

### `src/__init__.py`
Defines the package as a company address-completion pipeline supporting resumability, caching, and rate limiting.

### `src/config.py`
Holds central configuration settings. Supports overrides via CLI flags or direct edits. Tunable parameters control external service usage and pipeline behavior.

### `src/matcher.py`
Contains logic to fill missing address fields with strict guardrails:
- Only fills empty cells.
- Flags rows with conflicting data instead of overwriting.
- Records provenance and confidence for each filled cell.

### `src/pipeline.py`
Orchestrates per-row processing by routing rows through different strategies based on missing data:
- Domain finding if URL is missing.
- Geocoding known address parts.
- Scraping company websites when geocoding is insufficient.
- Normalizes all recovered data via geocoding.

### `src/providers.py`
Implements async, rate-limited adapters for external services:
- Geocoding
- Domain finding
- HTTP fetching for scraping
Includes domain cleaning and junk domain detection utilities.

### `src/run.py`
Entry point for batch processing:
- Supports resumable concurrent processing with checkpointing.
- CLI interface for input files, worker count, and trial limits.
- Export-only mode to rebuild output from checkpoint DB.

### `src/scrape.py`
Lightweight scraping helpers to recover street addresses and phone numbers from company websites:
- Targets homepage and contact/location pages.
- Prioritizes content near known city names.
- Extracts phone numbers from tel: links and structured data.

### `src/selftest.py`
Offline validation suite using fake providers to test pipeline logic without network calls:
- Verifies routing, fill-only-missing, conflict flagging, caching, checkpoint persistence, and resume functionality.

### `src/store.py`
SQLite-backed persistence layer for:
- Storing results and caches.
- Managing checkpointing for resumability.
- Providing efficient retrieval and counting of processed rows.

## Installation
1. Clone the repository:
   ```bash
   git clone <repository-url>
   cd <repository-directory>
   ```
2. Create and activate a Python virtual environment:
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Configuration
- Edit `src/config.py` to adjust default settings such as rate limits, cache paths, and external service parameters.
- Override settings at runtime via CLI flags in `run.py` (e.g., `--workers`, `--limit`).
- All external service parameters are tunable without code changes to control throughput and cost.

## Running the Project
Run the batch processing pipeline with:
```bash
python -m address_filler.run --input "path/to/input.xlsx" --workers 16 --limit 500
```
- `--input`: Path to the input Excel file containing company data.
- `--workers`: Number of concurrent workers.
- `--limit`: Maximum number of rows to process (useful for trial runs).

To rebuild the output workbook from the checkpoint database without processing:
```bash
python -m address_filler.run --export-only
```

The pipeline supports safe interruption (Ctrl-C) and will resume from the last checkpoint on rerun.

## Testing
Run the offline selftest suite to validate core pipeline logic without network dependencies:
```bash
python -m address_filler.selftest
```
This test uses deterministic fake providers to verify routing, caching, conflict detection, and checkpoint persistence.

## Data Flow
1. Load input rows from Excel.
2. For each row, determine missing fields.
3. Route row through the cheapest path to fill gaps:
   - Domain finding if URL missing.
   - Geocoding known address parts.
   - Scraping company website if geocoding insufficient.
4. Normalize all recovered data via geocoding.
5. Apply matcher logic to fill only empty fields and flag conflicts.
6. Save results and caches to SQLite store.
7. Continuously checkpoint progress for resumability.
8. Export final enriched dataset from the checkpoint store.

## Error Handling
- Rows with conflicting data between input and external sources are flagged for human review rather than overwritten.
- Rate limiting and caching prevent excessive external calls and reduce failure risk.
- The pipeline supports safe interruption and resumption without data loss.
- Scraping is shallow and limited to avoid failures from deep crawling or unexpected site structures.

## Future Enhancements
- Expand scraping depth and heuristics to recover more complex address components.
- Integrate additional external data providers for improved coverage and accuracy.
- Enhance conflict resolution with automated suggestions or machine learning.
- Add a web-based dashboard for monitoring progress, reviewing flagged rows, and manual corrections.
- Support additional input/output formats beyond Excel.
- Implement distributed processing for very large datasets.
```
=======
# enrich-organization-data
The Organization Data Enrichment project
>>>>>>> 8de479f7d89ef0d48d68931db24cf5bb0f1aa9d8
