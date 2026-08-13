"""Offline validation of the core pipeline WITHOUT any network.

Fakes the geocoder, domain finder, and scraper so we can prove: routing,
fill-only-missing, conflict flagging, caching, checkpoint persistence,
and resume.

Run:  python -m address_filler.selftest
"""

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any

from .config import Settings
from .pipeline import process_row
from .providers import _domain_matches_name
from .store import Store


class FakeProviders:
    """Deterministic stand-ins. Counts calls so we can assert caching works."""

    def __init__(self) -> None:
        """Initialize call counters."""
        self.geo_calls = 0
        self.domain_calls = 0
        self.scrape_calls = 0

    async def geocode(self, query: str) -> dict[str, Any] | None:
        """Fake geocode method returning deterministic results."""
        self.geo_calls += 1
        q = query.lower()
        # "Via Po 25" always resolves to Rome (a source of truth that may
        # DISAGREE with a present city cell -> conflict test).
        if "via po 25" in q:
            return {
                "street": "Via Po 25",
                "city": "Rome",
                "zip": "00198",
                "state": "Lazio",
                "country": "Italy",
                "phone": None,
                "confidence": 0.7,
                "raw_display": "Via Po 25, Rome",
            }
        # POI lookup for a company in a city
        if "acme" in q and "berlin" in q:
            return {
                "street": "Unter den Linden 5",
                "city": "Berlin",
                "zip": "10117",
                "state": "Berlin",
                "country": "Germany",
                "phone": "+49 30 111",
                "confidence": 0.6,
                "raw_display": "x",
            }
        # A scraped line for the sparse row
        if "1 infinite loop" in q:
            return {
                "street": "1 Infinite Loop",
                "city": "Cupertino",
                "zip": "95014",
                "state": "California",
                "country": "United States",
                "phone": None,
                "confidence": 0.8,
                "raw_display": "x",
            }
        return None

    async def find_domain(self, name: str, hint: str = "") -> str | None:
        """Fake domain finder returning deterministic results."""
        self.domain_calls += 1
        return {"acme corp": "acme.example", "globex": "globex.example"}.get(
            name.lower()
        )


async def fake_scrape_company(
    prov: FakeProviders, domain: str, geo: Any, city_hint: str = ""
) -> dict[str, Any]:
    """Fake scraper returning deterministic results."""
    prov.scrape_calls += 1
    if domain == "globex.example":
        return {
            "address_lines": ["1 Infinite Loop, Cupertino"],
            "phone": "+1 408 555",
            "url": f"https://{domain}",
        }
    return {"address_lines": [], "phone": None, "url": f"https://{domain}"}


def make_settings(db: str) -> Settings:
    """Create Settings object with given database path."""
    s = Settings()
    s.checkpoint_db = db
    s.scrape_enabled = True
    return s


async def run_case(
    store: Store, prov: FakeProviders, s: Settings, row: dict[str, Any]
) -> dict[str, Any]:
    """Process a single row and save the result."""
    result = await process_row(dict(row), prov, store, s)
    store.save_result(str(result["unique_id"]), result["_status"], result)
    return result


def check_domain_matching(check: Any) -> None:
    """The gate that stops a search hit being taken as identity.

    Without it the router assigned salezshark.com (a data vendor) to Thompson
    Coburn, register.fca.org.uk to Ernst & Young and melaniebracewell.com -- a
    comedian -- to Bracewell, then scraped THOSE sites for the firm's phone.
    """
    accept = [
        ("thompsoncoburn.com", "Thompson Coburn LLP, St Louis"),
        ("bracewell.com", "Bracewell LLP"),
        ("thompsonbowie.com", "Thompson Bowie & Hatch LLC"),
        ("reedsmith.com", "Reed Smith, London"),
        ("preti.com", "Preti Flaherty"),
        ("tmbf-law.com", "Trafton, Matzen, Belleau & Frenette"),  # initials
        ("mckees-law.com", "McKees Law, Belfast"),  # name carries an office
        ("jenner.com", "Jenner & Block LLP"),
        ("dlapiper.com", "DLA Piper US"),
        ("boiesbattin.com", "Battin Boies"),  # reordered words
        ("ey.com", "Ernst & Young"),  # initials only
        ("vcwlaw.co.uk", "VCW Legal"),
        ("marks-clerk.com", "Marks & Clerk"),
        ("khaitanco.com", "Khaitan & Co"),
    ]
    reject = [
        ("salezshark.com", "Thompson Coburn"),
        ("register.fca.org.uk", "Ernst & Young"),
        ("lawyers.com", "VCW Legal"),
        ("nhdlaw.com", "Thompson Bowie & Hatch"),
        ("melaniebracewell.com", "Bracewell LLP"),
        ("melaniebracewellcomedy.com", "Bracewell LLP"),
        ("thelawofficesofsmith.com", "Smith Chambers"),
        ("indeed.com", "Jenner & Block"),
        ("law.com", "Sachs Law Group"),
    ]
    for dom, name in accept:
        check(f"accept {dom} for {name!r}", _domain_matches_name(dom, name))
    for dom, name in reject:
        check(f"reject {dom} for {name!r}", not _domain_matches_name(dom, name))


async def main() -> int:
    """Run selftest cases and print results."""
    from . import pipeline as pl

    pl.scrape_company = fake_scrape_company  # type: ignore[assignment]

    tmp = Path(tempfile.mkdtemp())
    db = tmp / "t.sqlite"
    store = Store(str(db), commit_every=1)
    s = make_settings(str(db))
    prov = FakeProviders()
    ok = True

    def check(label: str, cond: bool) -> None:
        nonlocal ok
        logging.info(("PASS " if cond else "FAIL ") + label)
        ok = ok and cond

    # --- Case B: only zip/state/country missing -> geocode, no domain/scrape ---
    r = await run_case(
        store,
        prov,
        s,
        {
            "unique_id": "1",
            "company_name": "Foo",
            "street": "Via Po 25",
            "city": "Rome",
            "zip": "",
            "state": "",
            "country": "Italy",
            "company_url": "https://foo.it",
            "company_phone": "+39 06 1",
        },
    )
    check(
        "B fills zip+state from geocode", r["zip"] == "00198" and r["state"] == "Lazio"
    )
    check("B does not overwrite present country", r["country"] == "Italy")
    check("B status complete", r["_status"] == "filled_complete")
    check("B did not call domain finder", prov.domain_calls == 0)

    # --- Case: conflict (input Rome, source Milan-like) is flagged, not filled ---
    r = await run_case(
        store,
        prov,
        s,
        {
            "unique_id": "2",
            "company_name": "Foo",
            "street": "Via Po 25",
            "city": "Milan",
            "zip": "",
            "state": "",
            "country": "Italy",
            "company_url": "https://foo.it",
            "company_phone": "+39 06 1",
        },
    )
    check("conflict flagged", r["_status"] == "review_conflict")
    check("conflict did NOT overwrite city", r["city"] == "Milan")
    check("conflict left zip empty", r["zip"] in ("", None))

    # --- Case C: street missing, city known -> POI geocode ---
    r = await run_case(
        store,
        prov,
        s,
        {
            "unique_id": "3",
            "company_name": "Acme",
            "street": "",
            "city": "Berlin",
            "zip": "",
            "state": "",
            "country": "Germany",
            "company_url": "https://acme.de",
            "company_phone": "",
        },
    )
    check("C fills street via POI", r["street"] == "Unter den Linden 5")
    check("C fills phone from geocode extratags", r["company_phone"] == "+49 30 111")

    # --- Case A+D: url missing -> domain finder; sparse -> scrape+geocode ---
    r = await run_case(
        store,
        prov,
        s,
        {
            "unique_id": "4",
            "company_name": "Globex",
            "street": "",
            "city": "",
            "zip": "",
            "state": "",
            "country": "",
            "company_url": "",
            "company_phone": "",
        },
    )
    check(
        "D fills url from domain finder", r["company_url"] == "https://globex.example"
    )
    check("D fills street via scrape+geocode", r["street"] == "1 Infinite Loop")
    check("D fills country via scrape+geocode", r["country"] == "United States")

    # --- Caching: repeat case B's exact address -> no new geocode call ---
    before = prov.geo_calls
    await run_case(
        store,
        prov,
        s,
        {
            "unique_id": "5",
            "company_name": "Bar",
            "street": "Via Po 25",
            "city": "Rome",
            "zip": "",
            "state": "",
            "country": "Italy",
            "company_url": "https://bar.it",
            "company_phone": "+39 06 9",
        },
    )
    check("geocode cache hit (no extra call)", prov.geo_calls == before)

    # --- Resume: reopen store, done_ids returns processed rows ---
    store.flush()
    store2 = Store(str(db))
    check("checkpoint persisted all rows", len(store2.done_ids()) == 5)
    store2.close()
    store.close()

    # --- Domain/name gate (no network) ---
    check_domain_matching(check)

    logging.info("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(asyncio.run(main()))
