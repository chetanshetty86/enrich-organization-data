import pandas as pd
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

INPUT_FILE = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\files\address_filler\data\output_chunks\chunk_1_enriched.xlsx"
OUTPUT_FILE = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\output_chunk_1.xlsx"

MAX_WORKERS = 50


def get_domains(company_name):
    try:
        response = requests.get(
            "https://autocomplete.clearbit.com/v1/companies/suggest",
            params={"query": company_name},
            timeout=10
        )

        response.raise_for_status()

        results = response.json()

        if not results:
            return None

        domains = [
            item.get("domain")
            for item in results
            if item.get("domain")
        ]

        if not domains:
            return None

        if len(domains) == 1:
            return domains[0]

        return ", ".join(domains)

    except Exception:
        return None


def process_row(idx, company_name):
    return idx, get_domains(company_name)


def main():

    df = pd.read_excel(
        INPUT_FILE,
        engine="openpyxl",
        dtype=str
    ).fillna("")

    df["clearbit_domains"] = None

    companies = [
        (idx, row["company_name"].strip())
        for idx, row in df.iterrows()
        if row["company_name"].strip()
    ]

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = {
            executor.submit(process_row, idx, company): idx
            for idx, company in companies
        }

        completed = 0

        for future in as_completed(futures):

            idx, domains = future.result()

            df.at[idx, "clearbit_domains"] = domains

            completed += 1

            if completed % 100 == 0:
                print(f"Completed {completed}/{len(companies)}")

    df.to_excel(
        OUTPUT_FILE,
        index=False,
        engine="openpyxl"
    )

    print(f"Saved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()