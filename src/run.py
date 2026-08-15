r"""Entry point. Resumable, concurrent batch runner for the whole workbook.

Usage:
    python -m address_filler.run \
        --input  "C:\\...\\clean_companies_joined.xlsx" \
        --workers 16 --limit 500        # --limit for a trial run first

    python -m address_filler.run --export-only     # just rebuild the xlsx from
                                                    # the checkpoint DB

Resume: just rerun the same command. Rows already in the checkpoint DB are
skipped. Safe to Ctrl-C; progress is flushed continuously.
"""

import argparse
import asyncio
import logging
import re
import signal
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from .config import (
    ALL_COLUMNS,
    COL_ID,
    COL_NAME,
    Settings,
    is_missing_text,
)
from .dq_clean import HEADER_ALIASES
from .pipeline import process_row
from .providers import Providers
from .store import Store

META_COLS = ["_status", "_filled", "_sources", "_confidence", "_flags"]

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def parse_args() -> Settings:
    s = Settings()
    p = argparse.ArgumentParser(description="Fill missing company address cells.")
    p.add_argument("--input", default=s.input_path)
    p.add_argument("--output", default="")
    p.add_argument("--db", default="")
    p.add_argument("--sheet", default=s.sheet_name)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--workers", type=int, default=s.workers)
    p.add_argument("--geocode-interval", type=float, default=s.geocode_min_interval)
    p.add_argument("--search-interval", type=float, default=s.search_min_interval)
    p.add_argument(
        "--search-backend",
        default=s.search_backend,
        help="Comma-delimited ddgs engines, or 'auto' for all nine. Defaults to "
        "the engines observed still answering; 'auto' triggers rate limiting.",
    )
    p.add_argument("--nominatim", default=s.nominatim_base)
    p.add_argument("--no-scrape", action="store_true")
    p.add_argument("--no-url", action="store_true")
    p.add_argument("--no-phone", action="store_true")
    p.add_argument("--export-only", action="store_true")
    p.add_argument(
        "--llm",
        action="store_true",
        help="Use Azure OpenAI to read an address off pages the rules cannot "
        "parse. Needs AZURE_OPENAI_* in the environment or .env. Sends page "
        "text off-site; off by default.",
    )
    a = p.parse_args()

    s.input_path = a.input
    pth = Path(s.input_path)
    stem = pth.stem
    s.output_path = a.output or f"{stem}_filled.xlsx"
    s.checkpoint_db = a.db or f"{stem}.progress.sqlite"
    s.sheet_name = a.sheet
    s.limit = a.limit
    s.workers = a.workers
    s.geocode_min_interval = a.geocode_interval
    s.search_min_interval = a.search_interval
    s.search_backend = a.search_backend
    s.nominatim_base = a.nominatim
    s.scrape_enabled = not a.no_scrape
    s.fill_url = not a.no_url
    s.fill_phone = not a.no_phone
    s.llm_fallback = a.llm
    s._export_only = a.export_only  # type: ignore
    return s


def load_rows(s: Settings) -> list[dict[Any, Any]]:
    """Load rows from the input Excel file as a list of dictionaries.

    Headers are canonicalised before use. Without this a workbook labelled
    "Company Name"/"Street"/"City" silently produced an all-empty run: the
    columns did not match ALL_COLUMNS, so every one was created as None, every
    row looked blank to the router, and all of them came back `unresolved` while
    the real data sat in the sheet untouched.

    Raises:
        SystemExit: If the id or company-name column cannot be identified.
    """
    df = pd.read_excel(s.input_path, sheet_name=s.sheet_name, dtype=str)

    renames = {}
    for col in df.columns:
        key = re.sub(r"[^a-z0-9]", "", str(col).strip().lower())
        canon = HEADER_ALIASES.get(key)
        if canon and canon != col and canon not in df.columns:
            renames[col] = canon
    if renames:
        df = df.rename(columns=renames)
        logger.info(f"Canonicalised headers: {renames}")

    # Without an id or a name there is nothing to key on or search for, so fail
    # loudly rather than producing a workbook full of `unresolved`.
    essential = [c for c in (COL_ID, COL_NAME) if c not in df.columns]
    if essential:
        sys.exit(
            f"Input is missing required column(s): {essential}\n"
            f"Headers seen: {list(df.columns)}\n"
            "Run src.dq_clean first, or rename the columns to match config.py."
        )

    created = [c for c in ALL_COLUMNS if c not in df.columns]
    for col in created:
        df[col] = None
    if created:
        logger.warning(f"Columns absent from the input, created empty: {created}")

    if s.limit:
        df = df.head(s.limit)

    # Blank the placeholders at ingestion. "Undefined", "NULL" and "N/A" are not
    # values, and leaving them in place has two effects: the router sees a
    # populated cell and never fills it, and the text survives into the output.
    # Recognising them as gaps is not enough on its own -- the filler only ever
    # writes into an empty cell, it never clears one -- so they are cleared here.
    # After --limit, so the count reflects the rows actually processed.
    blanked = 0
    for col in ALL_COLUMNS:
        if col == COL_ID:
            continue  # a placeholder id is a data problem, not a gap to fill
        series = df[col]
        mask = series.notna() & series.map(lambda v: is_missing_text(str(v)))
        blanked += int(mask.sum())
        df.loc[mask, col] = None
    if blanked:
        logger.info(f"Blanked {blanked:,} placeholder cells (NULL/Undefined/N/A/...)")
    return df.to_dict(orient="records")


def export(s: Settings, store: Store) -> None:
    """Rebuild the output workbook from the checkpoint DB (source of truth)."""
    rows: list[dict[Any, Any]] = [data for _, _, data in store.iter_results()]
    if not rows:
        logger.info("Nothing to export yet.")
        return
    df = pd.DataFrame(rows)
    ordered = ALL_COLUMNS + [c for c in META_COLS if c in df.columns]
    df = df[[c for c in ordered if c in df.columns]]
    df.to_excel(s.output_path, index=False)
    logger.info(f"Exported {len(df):,} rows -> {s.output_path}")


async def worker(
    name: int,
    queue: asyncio.Queue,
    prov: Providers,
    store: Store,
    s: Settings,
    counters: dict[str, int],
) -> None:
    """Worker coroutine to process rows from the queue."""
    while True:
        row = await queue.get()
        if row is None:
            queue.task_done()
            return
        uid = str(row.get(COL_ID))
        try:
            result = await process_row(row, prov, store, s)
            store.save_result(uid, result["_status"], result)
            counters["done"] += 1
            counters[result["_status"]] = counters.get(result["_status"], 0) + 1
        except Exception as e:  # never let one row kill the run
            store.save_result(
                uid,
                "error",
                {**row, "_status": "error", "_flags": f"error:{type(e).__name__}"},
            )
            counters["error"] = counters.get("error", 0) + 1
        finally:
            queue.task_done()
            if counters["done"] % 500 == 0:
                _progress(counters)


def _progress(c: dict[str, int]) -> None:
    """Log progress of processing."""
    parts = [f"done={c['done']:,}"]
    for k in (
        "filled_complete",
        "filled_partial",
        "unresolved",
        "review_conflict",
        "error",
    ):
        if c.get(k):
            parts.append(f"{k}={c[k]:,}")
    logger.info("  " + "  ".join(parts))


async def main_async(s: Settings) -> None:
    """Main asynchronous function to run the batch processing."""
    store = Store(s.checkpoint_db, commit_every=s.commit_every)

    if getattr(s, "_export_only", False):
        export(s, store)
        store.close()
        return

    all_rows = load_rows(s)
    done = store.done_ids()
    todo = [r for r in all_rows if str(r.get(COL_ID)) not in done]
    logger.info(
        f"Total={len(all_rows):,}  already_done={len(done):,}  to_process={len(todo):,}"
    )
    if not todo:
        export(s, store)
        store.close()
        return

    prov = Providers(s)
    queue: asyncio.Queue = asyncio.Queue(maxsize=s.workers * 4)
    counters: dict[str, int] = {"done": 0}

    workers = [
        asyncio.create_task(worker(i, queue, prov, store, s, counters))
        for i in range(s.workers)
    ]

    stop = asyncio.Event()

    def _sig(*_: Any) -> None:
        """Signal handler to stop processing."""
        stop.set()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, _sig)
    except Exception:
        pass  # signals unavailable on some platforms/threads

    for row in todo:
        if stop.is_set():
            break
        await queue.put(row)
    for _ in workers:
        await queue.put(None)

    await queue.join()
    for w in workers:
        w.cancel()
    await prov.aclose()
    store.flush()
    _progress(counters)
    export(s, store)
    store.close()


def main() -> None:
    """Parse arguments and run the main async function."""
    s = parse_args()
    if not Path(s.input_path).exists() and not getattr(s, "_export_only", False):
        sys.exit(f"Input not found: {s.input_path}")
    asyncio.run(main_async(s))


if __name__ == "__main__":
    main()
