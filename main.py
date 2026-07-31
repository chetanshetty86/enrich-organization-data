"""main.py.

Company Address Resolution Pipeline.

Input Columns
-------------
unique_id
company_name
street
city
zip
state
country
company_url
company_phone
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from src.config import (
    ALL_COLUMNS,
    settings,
)
from src.enrichment import enrich_company_record

# ==========================================================
# Setup
# ==========================================================

checkpoint_folder: str | None = getattr(settings, "CHECKPOINT_FOLDER", None)
save_every: bool | None = getattr(settings, "SAVE_EVERY", None)

if checkpoint_folder:
    Path(checkpoint_folder).mkdir(parents=True, exist_ok=True)

# ==========================================================
# Main
# ==========================================================


async def main() -> None:
    """Main asynchronous function to process company records."""
    logging.info("\nLoading input file...")

    df = pd.read_excel(
        settings.input_path,
        dtype=str,
        engine="openpyxl",
    ).fillna("")

    # Test only
    df = df.head(20)

    df["_row_index"] = df.index

    logging.info(f"Loaded {len(df):,} records")

    records = df.to_dict("records")

    total_records = len(records)

    logging.info("\nStarting concurrent enrichment...")

    completed = 0

    semaphore = asyncio.Semaphore(
        1  # 2
    )

    async def process_record(
        record: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal completed

        async with semaphore:
            try:
                result: dict[str, Any] | None = await enrich_company_record(record)

                if result is None:
                    record["processing_status"] = "No Result"

                    result = record

            except Exception as e:
                logging.error(f"Processing error: {e}")

                record["processing_status"] = f"ERROR: {e}"

                result = record

            completed += 1

            logging.info(f"Processed {completed:,}/{total_records:,}")

            return result

    tasks = [process_record(record) for record in records]

    results = await asyncio.gather(*tasks, return_exceptions=False)

    # ======================================================
    # Checkpoint Save
    # ======================================================

    if save_every and checkpoint_folder:
        checkpoint_file = Path(checkpoint_folder) / f"checkpoint_{len(results)}.xlsx"

        checkpoint_df = pd.DataFrame(results).sort_values("_row_index")

        checkpoint_df.to_excel(checkpoint_file, index=False)

        logging.info(f"Checkpoint saved: {checkpoint_file}")

    # ======================================================
    # Final Output
    # ======================================================

    logging.info("\nPreparing final output...")

    final_df = pd.DataFrame(results)

    # ======================================================
    # Ensure Output Columns Exist
    # ======================================================

    for column in ALL_COLUMNS:
        if column not in final_df.columns:
            final_df[column] = ""

    # ======================================================
    # Restore Original Order
    # ======================================================

    if "_row_index" in final_df.columns:
        final_df = final_df.sort_values("_row_index")

    # ======================================================
    # Output Column Order
    # ======================================================

    final_df = final_df.reindex(
        columns=[col for col in ALL_COLUMNS if col in final_df.columns]
    )

    # ======================================================
    # Remove Helper Column
    # ======================================================

    if "_row_index" in final_df.columns:
        final_df = final_df.drop(columns=["_row_index"])

    # ======================================================
    # Save Result
    # ======================================================

    logging.info("\nSaving final output...")

    output_file = settings.output_path or "outputxxx.xlsx"

    final_df.to_excel(output_file, index=False)

    logging.info("\n=================================")

    logging.info("Enrichment Completed")

    logging.info(f"Output File: {output_file}")

    logging.info(f"Total Records: {len(final_df):,}")

    logging.info("=================================\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
