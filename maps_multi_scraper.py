import asyncio
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import pandas as pd
from dotenv import load_dotenv
from openai import AzureOpenAI
from playwright.async_api import async_playwright
from pydantic import BaseModel

# =========================================================
# CONFIG
# =========================================================
load_dotenv()

client = AzureOpenAI(
    api_key=os.environ["AZURE_OPENAI_API_KEY"],
    azure_deployment=os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini"),
    azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
    api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-05-01-preview"),
)
DEPLOYMENT = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini")

# --- NEW: gate settings ---------------------------------------------------- #
# Addresses are never identical, so this is a similarity floor, not equality.
# Tune it against a sample of your own rows before a bulk run.
ADDRESS_SIM_THRESHOLD = 0.65
# Used when the row has no Country and no State to verify the region against.
ADDRESS_SIM_THRESHOLD_NO_REGION = 0.82
MIN_CONFIDENCE = 0.75

ADDRESS_COLUMNS = ["street", "city", "zip", "state", "country"]

# --- NEW: hang fix settings ------------------------------------------------ #
# Maps is image-heavy and none of it is parsed. Blocking these stops the page
# waiting on assets that are never read.
BLOCKED_RESOURCES = {"image", "media", "font", "stylesheet"}

# Hard ceiling on one listing. This is what guarantees the run cannot wedge.
LISTING_TIMEOUT = 60

MAX_CANDIDATES = 10

# A page left sitting on about:blank never recovers by itself. After this many
# consecutive rows that scraped nothing, the page is torn down and rebuilt.
DEAD_PAGE_STREAK = 3

# --- NEW: progress database ------------------------------------------------ #
# One row per input row, committed as soon as that row finishes, so a kill or a
# crash loses at most the row in flight. A rerun reads this and skips anything
# already done.
DB_PATH = "enrichment_progress.sqlite"


# =========================================================
# DATA MODELS
# =========================================================
@dataclass
class Business:
    name: str = ""
    address: str = ""
    phone: str = ""
    website: str = ""


class company_nameMatchResult(BaseModel):
    is_match: bool
    confidence: float
    name: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    street: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = None


# =========================================================
# NEW: normalisation + similarity
# =========================================================
from difflib import SequenceMatcher


def _ratio(a: str, b: str) -> float:
    """Character similarity, used for single values (names, state names) only.
    Whole-address comparison uses address_overlap() below instead."""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


ABBREV = {
    "street": "st", "road": "rd", "avenue": "ave", "drive": "dr",
    "lane": "ln", "court": "ct", "square": "sq", "place": "pl",
    "suite": "ste", "floor": "fl", "building": "bldg", "unit": "unit",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "saint": "st", "and": "", "the": "",
}

# US states appear as full names in source data and as codes in scraped
# addresses ('Texas' vs 'TX'), so both sides are folded to the code.
US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
    "district of columbia": "dc", "florida": "fl", "georgia": "ga",
    "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in",
    "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo", "montana": "mt",
    "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
    "new mexico": "nm", "new york": "ny", "north carolina": "nc",
    "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc",
    "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut",
    "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}

COUNTRY_ALIASES = {
    "uk": "gb", "u k": "gb", "gb": "gb", "great britain": "gb",
    "united kingdom": "gb", "england": "gb", "scotland": "gb",
    "wales": "gb", "northern ireland": "gb",
    "us": "us", "usa": "us", "u s a": "us", "united states": "us",
    "united states of america": "us", "america": "us",
    "uae": "ae", "united arab emirates": "ae",
    "roi": "ie", "ireland": "ie", "republic of ireland": "ie",
}


def is_blank(value) -> bool:
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text == "" or text.lower() in {"nan", "none", "null", "n/a", "na", "-"}


def norm(value) -> str:
    """Lowercase, drop punctuation, expand-then-shorten common address words."""
    if is_blank(value):
        return ""
    text = re.sub(r"[^\w\s]", " ", str(value).lower())
    tokens = [ABBREV.get(t, t) for t in text.split()]
    return " ".join(t for t in tokens if t)


def norm_zip(value) -> str:
    if is_blank(value):
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(value).upper())


def norm_country(value) -> str:
    key = norm(value)
    return COUNTRY_ALIASES.get(key, key)


def norm_state(value) -> str:
    key = norm(value)
    return US_STATES.get(key, key)


def _fold_states(text: str) -> str:
    """Fold any full US state name inside a longer string down to its code."""
    for name, code in US_STATES.items():
        text = re.sub(rf"\b{re.escape(name)}\b", code, text)
    return text


def _tokens(value) -> set:
    return {t for t in _fold_states(norm(value)).split() if t}


def address_overlap(row, scraped_address: str) -> Tuple[float, int]:
    """How much of what the row already asserts is corroborated by the scraped
    address. Directional on purpose: the scraped side is usually more complete,
    so a sparse row should not be penalised for the parts it lacks.

    Country is excluded (region_agrees handles it) and Zip is excluded (the
    postcode branch of address_gate handles it).

    Returns (score in 0-1, number of row tokens that were comparable).
    """
    row_tokens = set()
    for column in ("street", "city", "state"):
        row_tokens |= _tokens(row.get(column))
    # Building numbers vary in formatting far more than street names do.
    row_tokens = {t for t in row_tokens if not t.isdigit()}
    if not row_tokens:
        return 0.0, 0

    scraped_tokens = _tokens(scraped_address)
    matched = 0
    for token in row_tokens:
        if token in scraped_tokens:
            matched += 1
            continue
        # Tolerate small spelling differences on longer tokens.
        if len(token) > 4 and any(
            _ratio(token, other) >= 0.85 for other in scraped_tokens if len(other) > 4
        ):
            matched += 1

    return matched / len(row_tokens), len(row_tokens)


def clean_website(url: str) -> str:
    """Normalise to a usable https URL. Returns '' if it isn't one."""
    if is_blank(url):
        return ""
    url = str(url).strip().strip('"').strip("'")
    if url.lower() in {"website", "web site"}:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url.lstrip("/")
    match = re.match(r"^(https?://[^/?#\s]+)([^?#\s]*)", url)
    if not match or "." not in match.group(1):
        return ""
    return f"{match.group(1)}{match.group(2).rstrip('/')}"


# =========================================================
# NEW: the address gate
# =========================================================
def region_agrees(row, result: dict, scraped_address: str) -> Tuple[bool, str]:
    """True when Country OR State agrees between the row and the scraped data.

    The scraped country/state come from the LLM's parse; if it returned nothing
    we fall back to looking for the row's value inside the raw scraped address.
    """
    blob = norm(scraped_address)

    actual_country = norm_country(row.get("country"))
    scraped_country = norm_country(result.get("country"))
    if actual_country:
        if scraped_country and actual_country == scraped_country:
            return True, "country"
        # Alias-aware containment: 'gb' won't appear literally in the address.
        raw_actual = norm(row.get("country"))
        if raw_actual and raw_actual in blob:
            return True, "country"
        for alias, code in COUNTRY_ALIASES.items():
            if code == actual_country and alias in blob:
                return True, "country"

    actual_state = norm_state(row.get("state"))
    scraped_state = norm_state(result.get("state"))
    if actual_state:
        if scraped_state and (
            actual_state == scraped_state or _ratio(actual_state, scraped_state) >= 0.9
        ):
            return True, "state"
        # 'Texas' on the row vs 'TX' in the address blob, and vice versa.
        if actual_state in _tokens(scraped_address) or actual_state in blob:
            return True, "state"

    if not actual_country and not actual_state:
        return False, "no region on row"
    return False, "region mismatch"


def address_gate(row, result: dict, scraped_address: str) -> Tuple[bool, str]:
    """Decide whether scraped address parts may be written to this row.

    Rule: same Country or State on both sides, AND the two addresses are
    approximately the same. Postcode is treated as decisive either way.
    """
    # 1. Postcode is the strongest signal available, either way.
    actual_zip = norm_zip(row.get("zip"))
    scraped_zip = norm_zip(result.get("zip"))
    if actual_zip and scraped_zip:
        if actual_zip == scraped_zip:
            return True, "postcode match"
        # Allow an outward-code match (EC2V vs EC2V7NQ) before rejecting.
        if not (actual_zip.startswith(scraped_zip) or scraped_zip.startswith(actual_zip)):
            return False, f"postcode differs ({actual_zip} vs {scraped_zip})"

    # 2. Country or State must agree.
    ok_region, why_region = region_agrees(row, result, scraped_address)

    # 3. The rest of the address must be approximately corroborated.
    score, comparable = address_overlap(row, scraped_address)

    if not ok_region:
        if why_region == "no region on row":
            # No region to verify, so demand near-total corroboration of the
            # street/city detail that does exist.
            if comparable >= 2 and score >= ADDRESS_SIM_THRESHOLD_NO_REGION:
                return True, f"no region on row, overlap {score:.2f}"
            return False, f"no region on row, overlap {score:.2f} over {comparable} parts"
        return False, why_region

    if comparable == 0:
        # Region agrees and the row carries no street/city detail to check, so
        # this rests on the entity match alone. Flagged for the reviewer.
        return True, f"{why_region} only, no street/city on row to compare"

    if score >= ADDRESS_SIM_THRESHOLD:
        return True, f"{why_region} match, overlap {score:.2f} of {comparable} parts"
    return False, f"{why_region} match but overlap {score:.2f} of {comparable} parts too low"


# =========================================================
# NEW: write-back
# =========================================================
def apply_to_row(df, idx, matched: Business, result: dict) -> dict:
    """Fill blank cells only. Returns a dict describing what happened."""
    row = df.loc[idx]
    written, skipped = {}, []

    if float(result.get("confidence") or 0) < MIN_CONFIDENCE:
        return {
            "status": "low_confidence",
            "written": {},
            "gate": f"confidence {result.get('confidence')} below {MIN_CONFIDENCE}",
        }

    # --- website: no address gate, per your rule ---------------------------- #
    if is_blank(row.get("company_url")):
        url = clean_website(result.get("website") or matched.website)
        if url:
            df.at[idx, "company_url"] = url
            written["company_url"] = url
        else:
            skipped.append("company_url (no usable website on listing)")

    # --- phone: not an address cell, so also ungated ------------------------ #
    if "company_phone" in df.columns and is_blank(row.get("company_phone")):
        phone = (result.get("phone") or matched.phone or "").strip()
        if phone:
            df.at[idx, "company_phone"] = phone
            written["company_phone"] = phone

    # --- address cells: gated ---------------------------------------------- #
    allowed, gate_reason = address_gate(row, result, matched.address)
    if allowed:
        parsed = {
            "street": result.get("street"),
            "city": result.get("city"),
            "zip": result.get("zip"),
            "state": result.get("state"),
            "country": result.get("country"),
        }
        for column, value in parsed.items():
            if column in df.columns and is_blank(row.get(column)) and not is_blank(value):
                value = str(value).strip()
                df.at[idx, column] = value
                written[column] = value
    else:
        skipped.append(f"address cells ({gate_reason})")

    return {
        "status": "updated" if written else "match_no_fill",
        "written": written,
        "gate": gate_reason,
        "skipped": "; ".join(skipped),
    }


# =========================================================
# CONSENT
# =========================================================
async def handle_google_consent(page):
    for text in ["Accept all", "I agree", "Agree", "Accept"]:
        try:
            btn = page.locator(f'button:has-text("{text}")')
            if await btn.count():
                await btn.first.click()
                await page.wait_for_timeout(2000)
                return
        except:
            pass


# =========================================================
# OPEN PANEL
# =========================================================
# NOTE: no longer used. Listings are now opened directly by URL, which is what
# removes the click / go_back / stale-locator loop that caused the hang. Kept
# only so nothing else that might reference it breaks.
async def open_place_panel(page, card):
    for _ in range(3):
        try:
            await card.scroll_into_view_if_needed()
            await page.wait_for_timeout(300)

            link = card.locator("a").first
            if await link.count():
                await link.click()
            else:
                await card.click()

            await page.wait_for_selector("h1.DUwDvf", timeout=6000)
            return True
        except:
            await page.wait_for_timeout(1000)
    return False


# =========================================================
# EXTRACTION
# =========================================================
async def extract_text_by_item(page, item):
    try:
        el = page.locator(f'button[data-item-id="{item}"] .Io6YTe')
        return await el.first.inner_text() if await el.count() else ""
    except:
        return ""


# --- CHANGED: read the href, not the label text ---------------------------- #
async def extract_website(page):
    """The .Io6YTe label is a display string ('example.com', sometimes just
    'Website') and is often truncated. The anchor's href is the real URL, which
    is what belongs in company_url."""
    try:
        anchor = page.locator('a[data-item-id="authority"]')
        if await anchor.count():
            href = await anchor.first.get_attribute("href")
            url = clean_website(href)
            if url:
                return url
            label = page.locator('a[data-item-id="authority"] .Io6YTe')
            if await label.count():
                return clean_website(await label.first.inner_text())
    except:
        pass
    return ""


# =========================================================
# NEW: page factory + asset blocking
# =========================================================
async def _block_assets(route):
    """Abort assets that are never parsed, let everything else through.

    Wrapped in try/except on purpose. A route that can no longer be fulfilled
    (the request was already redirected, or the page navigated away mid-flight)
    raises here, and if the handler dies without abort() or continue_() the
    request is never released. The page then waits on it forever and stays on
    about:blank, which is what a lambda handler cannot recover from.
    """
    try:
        if route.request.resource_type in BLOCKED_RESOURCES:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        try:
            await route.abort()
        except Exception:
            pass


async def make_page(browser):
    """Build a page with explicit timeouts and asset blocking in place."""
    page = await browser.new_page()
    page.set_default_timeout(30000)
    page.set_default_navigation_timeout(45000)
    await page.route("**/*", _block_assets)
    return page


async def rebuild_page(browser, page):
    """Close a page that has stopped navigating and return a fresh one."""
    try:
        await page.unroute("**/*")
    except Exception:
        pass
    try:
        await page.close()
    except Exception:
        pass
    print("Page was not navigating. Rebuilt it.")
    return await make_page(browser)


# =========================================================
# SCRAPER
# =========================================================
# CHANGED: the search now collects every result's place URL from the feed, and
# each listing is opened directly by that URL. The previous version clicked a
# card, read the panel, then called page.go_back() and re-queried the
# [role="article"] locators against a page that had not necessarily re-rendered
# the feed. open_place_panel then retried against a stale DOM behind a bare
# except, with no upper bound on how long a single row could take, which is
# where the run stopped and never moved.
async def collect_place_urls(page, query, max_results: int = MAX_CANDIDATES) -> List[str]:
    """Run the search and read the place URLs out of the results feed."""
    # CHANGED: properly encoded. A company name containing '#', '?', '/' or '&'
    # silently truncated or broke the old URL, which lands on a page that never
    # becomes a Maps search.
    url = f"https://www.google.com/maps/search/{quote_plus(query)}?hl=en"

    try:
        # wait_until="domcontentloaded", not the default "load". Maps streams
        # tiles indefinitely, so the load event can arrive very late or never.
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:
        print("Search navigation failed:", e)
        return []

    # NEW: confirm the navigation actually happened. A timed-out or aborted goto
    # leaves the page on about:blank, and every locator below then reports zero
    # results indefinitely rather than failing.
    if page.url.startswith("about:") or "google.com/maps" not in page.url:
        print("Did not land on Maps, got:", page.url)
        return []

    if "consent.google" in page.url:
        await handle_google_consent(page)

    if "/sorry/" in page.url:
        print("Blocked by Google on:", query)
        return []

    feed = page.locator('div[role="feed"]')

    try:
        await feed.wait_for(timeout=20000)
    except Exception:
        # A single strong result skips the feed and opens the panel directly.
        try:
            if await page.locator("h1.DUwDvf").count():
                return [page.url]
        except Exception:
            pass
        return []

    cards = page.locator('div[role="feed"] a[href*="/place/"]')
    previous, stalled = 0, 0

    while stalled < 2:
        try:
            await feed.evaluate("node => node.scrollBy(0, node.scrollHeight)")
        except Exception:
            break

        await page.wait_for_timeout(1200)

        try:
            current = await cards.count()
        except Exception:
            break

        if max_results and current >= max_results:
            break

        if current == previous:
            stalled += 1
        else:
            stalled, previous = 0, current

    try:
        hrefs = await page.evaluate(
            """
            () => Array.from(
                document.querySelectorAll('div[role="feed"] a[href*="/place/"]')
            ).map(a => a.href)
            """
        )
    except Exception:
        hrefs = []

    unique = list(dict.fromkeys(hrefs or []))
    return unique[:max_results] if max_results else unique


async def scrape_place(page, url: str) -> Optional[Business]:
    """Read one listing by URL. Waits on the heading rather than sleeping a
    fixed interval, so a panel that renders in 700ms costs 700ms."""
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_selector("h1.DUwDvf", timeout=15000)

    name = await page.locator("h1.DUwDvf").first.inner_text()
    address = await extract_text_by_item(page, "address")

    phone_el = page.locator('button[data-item-id^="phone"] .Io6YTe')
    phone = await phone_el.first.inner_text() if await phone_el.count() else ""

    website = await extract_website(page)

    return Business(name, address, phone, website)


async def scrape_candidates(query, page) -> List[Business]:
    results = []

    urls = await collect_place_urls(page, query, max_results=MAX_CANDIDATES)

    for url in urls:
        try:
            # asyncio.wait_for is the hard ceiling. Even if a Playwright call
            # somehow blocks past its own timeout, the row moves on.
            business = await asyncio.wait_for(
                scrape_place(page, url), timeout=LISTING_TIMEOUT
            )
        except asyncio.TimeoutError:
            print("Timed out on listing, skipping:", url)
            continue
        except Exception as e:
            print("Error:", e)
            continue

        if business and business.name:
            results.append(business)

    return results


# =========================================================
# LLM MATCH
# =========================================================
def llm_match(actual_name, actual_address, candidates):

    formatted = "\n".join([
        f"{i+1}. {c.name} | {c.address} | {c.phone} | {c.website}"
        for i, c in enumerate(candidates)
    ])

    prompt = f"""
    You are an expert entity matching and address parsing system.

    ## ACTUAL company_name:
    Name: {actual_name}
    Address: {actual_address}


    ## CANDIDATES:
    {formatted}

    ## YOUR TASK:

    1. Determine if ANY candidate refers to the same real-world company_name as the ACTUAL.
    2. If yes -> select the BEST matching candidate.
    3. If no clear match -> return is_match = false.
    4. Return match_index as the 1-based number of the candidate you selected.
    5. Split the SELECTED CANDIDATE's address into street / city / state / zip /
       country. Copy only what that candidate's address actually says. Do not
       borrow any value from the ACTUAL record, and do not infer a missing part.


    ## MATCHING RULES (VERY IMPORTANT):

    NAME MATCH (PRIMARY SIGNAL)
    - Ignore suffixes: Ltd, Limited, Inc, LLC, etc.
    - Ignore spacing differences:
    "L E B C Group" == "LEBC Group"
    - Minor spelling variations are OK

    ADDRESS MATCH (CRITICAL)
    - Postcode/ZIP must match strongly
    - If postcode differs -> likely NOT the same company_name
    - City should generally match, but small variations allowed

    PHONE MATCH (STRONG SIGNAL)
    - Matching phone numbers = high confidence

    ## DECISION LOGIC:

    - If EXACT match -> confidence >= 0.9
    - If strong match -> confidence 0.75-0.9
    - If weak/uncertain -> is_match = false

    Do NOT guess.
    If unsure -> return is_match = false.

    ## REASON
    - Specify the reason for selection or rejection

    ## OUTPUT (STRICT JSON ONLY - NO TEXT):
    {{
    "is_match": true/false,
    "confidence": float,
    "match_index": int | null,
    "name": string | null,
    "phone": string | null,
    "website": string | null,
    "street": string | null,
    "city": string | null,
    "state": string | null,
    "zip": string | null,
    "country": string | null,
    "reason": string | null
    }}
    """

    response = client.chat.completions.create(
        model=DEPLOYMENT,
        messages=[{"role": "user", "content": prompt}],
        temperature=0,
    )

    content = response.choices[0].message.content
    content = re.sub(r"```json|```", "", content).strip()

    try:
        return json.loads(content)
    except:
        return None


# =========================================================
# MAIN FLOW
# =========================================================
# CHANGED: returns (matched_business, llm_result) so the caller can write the
# parsed address parts, not just the matched listing.
async def fallback_search_and_match(company_name, Zip, actual_address, page):

    query = f"{company_name}, {Zip}"

    candidates = await scrape_candidates(query, page)

    if not candidates:
        return None, {"reason": "no candidates scraped"}

    result = llm_match(company_name, actual_address, candidates)

    if not result:
        return None, {"reason": "LLM returned unparseable output"}

    if not result.get("is_match"):
        return None, result

    # --- CHANGED: index first, name containment second, fuzzy last --------- #
    match_index = None

    raw_index = result.get("match_index")
    if isinstance(raw_index, int) and 1 <= raw_index <= len(candidates):
        match_index = raw_index - 1

    if match_index is None and result.get("name"):
        for i, c in enumerate(candidates):
            if result["name"].lower() in c.name.lower():
                match_index = i
                break

    if match_index is None and result.get("name"):
        scored = [(_ratio(norm(result["name"]), norm(c.name)), i) for i, c in enumerate(candidates)]
        best_score, best_i = max(scored)
        if best_score >= 0.85:
            match_index = best_i

    if match_index is None:
        return None, {**result, "reason": "could not map LLM result to a candidate"}

    matched = candidates[match_index]
    return matched, result


# =========================================================
# NEW: SQLite progress store
# =========================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_rows (
    source           TEXT NOT NULL,
    row_key          TEXT NOT NULL,
    unique_id        TEXT,
    company_name     TEXT,
    input_address    TEXT,
    status           TEXT,
    confidence       TEXT,
    gate             TEXT,
    written_json     TEXT,
    skipped          TEXT,
    reason           TEXT,
    matched_name     TEXT,
    matched_address  TEXT,
    matched_phone    TEXT,
    matched_website  TEXT,
    processed_at     TEXT,
    PRIMARY KEY (source, row_key)
);
"""


def open_db(path: str = DB_PATH) -> sqlite3.Connection:
    """Open (or create) the progress database."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # WAL survives a hard kill mid-write far better than the default journal.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def make_row_key(row, company_name: str, actual_address: str) -> str:
    """Stable identifier for one input row.

    unique_id is used when present. Otherwise a hash of the normalised name and
    address, which is deliberately independent of row order: keying on the
    DataFrame index would mis-resume if the input file is ever re-sorted or
    re-chunked.
    """
    uid = row.get("unique_id")
    if not is_blank(uid):
        return str(uid).strip()

    digest = hashlib.sha1(
        f"{norm(company_name)}|{norm(actual_address)}".encode("utf-8")
    ).hexdigest()
    return f"h:{digest[:16]}"


def load_processed(conn: sqlite3.Connection, source: str) -> Dict[str, dict]:
    """Every row already completed for this input file, keyed by row_key."""
    cursor = conn.execute(
        "SELECT * FROM processed_rows WHERE source = ?", (source,)
    )
    return {record["row_key"]: dict(record) for record in cursor.fetchall()}


def save_processed(
    conn: sqlite3.Connection,
    source: str,
    key: str,
    row,
    company_name: str,
    actual_address: str,
    status: str,
    result: Optional[dict],
    outcome: Optional[dict],
    matched: Optional[Business],
) -> None:
    """Record one finished row and commit immediately.

    Committing per row is the whole point: the cost is a few milliseconds and
    the benefit is that an interrupted run never repeats work it has paid for.
    """
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_rows (
            source, row_key, unique_id, company_name, input_address,
            status, confidence, gate, written_json, skipped, reason,
            matched_name, matched_address, matched_phone, matched_website,
            processed_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            source,
            key,
            None if is_blank(row.get("unique_id")) else str(row.get("unique_id")),
            company_name,
            actual_address,
            status,
            str((result or {}).get("confidence", "")),
            ((outcome or {}).get("gate") or "")[:300],
            json.dumps((outcome or {}).get("written") or {}, ensure_ascii=False),
            ((outcome or {}).get("skipped") or "")[:300],
            str((result or {}).get("reason", ""))[:500],
            matched.name if matched else None,
            matched.address if matched else None,
            matched.phone if matched else None,
            matched.website if matched else None,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def restore_row(df, idx, record: dict) -> None:
    """Replay a stored row back onto the DataFrame.

    Without this, resuming would skip the work but also skip the output, so the
    final workbook would only contain the rows from the last run rather than
    everything done across all runs.
    """
    try:
        written = json.loads(record.get("written_json") or "{}")
    except Exception:
        written = {}

    for column, value in (written or {}).items():
        # Still blank-only. A human may have corrected a cell between runs and
        # that correction must win.
        if column in df.columns and is_blank(df.at[idx, column]):
            df.at[idx, column] = value

    df.at[idx, "enrichment_status"] = record.get("status") or ""
    df.at[idx, "enrichment_confidence"] = record.get("confidence") or ""
    df.at[idx, "enrichment_gate"] = record.get("gate") or ""
    df.at[idx, "enrichment_written"] = ", ".join(written or {})
    df.at[idx, "enrichment_skipped"] = record.get("skipped") or ""
    df.at[idx, "enrichment_reason"] = record.get("reason") or ""
    df.at[idx, "enrichment_matched_name"] = record.get("matched_name") or ""
    df.at[idx, "enrichment_matched_address"] = record.get("matched_address") or ""


async def process_excel(
    file_path,
    output_path="output.xlsx",
    db_path=DB_PATH,
    resume=True,
):

    df = pd.read_excel(file_path, dtype=str)

    # NEW: audit columns so a reviewer can see what was touched and why.
    for column in ("enrichment_status", "enrichment_confidence",
                   "enrichment_gate", "enrichment_written",
                   "enrichment_skipped", "enrichment_reason",
                   "enrichment_matched_name", "enrichment_matched_address"):
        if column not in df.columns:
            df[column] = ""

    log = []

    # NEW: progress store. Scoped by input filename, so several chunks can share
    # one database without colliding.
    source = os.path.basename(str(file_path))
    conn = open_db(db_path)
    already_done = load_processed(conn, source) if resume else {}
    restored = 0

    if already_done:
        print(f"Resuming: {len(already_done)} rows already done for {source}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)

        # CHANGED: page built by make_page, so the same timeouts and asset
        # blocking apply to every rebuild as well as the first page.
        page = await make_page(browser)

        # NEW: consecutive rows that scraped nothing. A page stuck on
        # about:blank produces exactly this pattern.
        dead_streak = 0

        for idx, row in df.iterrows():

            # NEW: only rows with a missing company_url, per the brief.
            if not is_blank(row.get("company_url")):
                df.at[idx, "enrichment_status"] = "skipped_has_url"
                continue
            if is_blank(row.get("company_name")):
                df.at[idx, "enrichment_status"] = "skipped_no_name"
                continue

            company_name = str(row["company_name"])
            Zip = str(row["zip"])
            street = str(row["street"]).strip()
            city = str(row["city"]).strip()
            state = str(row["state"]).strip()
            zip_code = str(row["zip"]).strip()
            country = str(row["country"]).strip()

            actual_address = ", ".join(
                part for part in [street, city, state, zip_code, country]
                if part and part.lower() != "nan"
            )

            # NEW: query on Country, falling back to State, then Zip.
            region = next(
                (r for r in (country, state, zip_code)
                 if r and r.lower() != "nan"),
                "",
            )

            # NEW: resume. The key is computed here because it depends on the
            # assembled address when there is no unique_id.
            key = make_row_key(row, company_name, actual_address)

            if key in already_done:
                restore_row(df, idx, already_done[key])
                restored += 1
                continue

            # NEW: a crashed or closed page would otherwise raise on every
            # remaining row.
            if page.is_closed():
                page = await make_page(browser)

            matched, result = await fallback_search_and_match(
                company_name=company_name,
                Zip=region or Zip,
                actual_address=actual_address,
                page=page,
            )

            # NEW: recover a page that has stopped navigating. Genuine no-match
            # rows still return candidates, so a run of rows that scraped
            # nothing at all points at the page, not the data.
            if (result or {}).get("reason") == "no candidates scraped":
                dead_streak += 1
            else:
                dead_streak = 0

            if dead_streak >= DEAD_PAGE_STREAK:
                page = await rebuild_page(browser, page)
                dead_streak = 0

            if matched is None:
                df.at[idx, "enrichment_status"] = "no_match"
                df.at[idx, "enrichment_reason"] = str((result or {}).get("reason", ""))[:500]
                log.append({
                    "unique_id": row.get("unique_id"),
                    "company_name": company_name,
                    "Input Address": actual_address,
                    "status": "no_match",
                    "Reason": (result or {}).get("reason", ""),
                })

                # NEW: recorded so a rerun does not re-scrape a row that has
                # already been searched and found nothing.
                save_processed(
                    conn, source, key, row, company_name, actual_address,
                    status="no_match", result=result, outcome=None, matched=None,
                )
                continue

            outcome = apply_to_row(df, idx, matched, result)

            df.at[idx, "enrichment_status"] = outcome["status"]
            df.at[idx, "enrichment_confidence"] = str(result.get("confidence", ""))
            df.at[idx, "enrichment_gate"] = outcome["gate"][:300]
            df.at[idx, "enrichment_written"] = ", ".join(outcome["written"]) or ""
            df.at[idx, "enrichment_skipped"] = outcome["skipped"][:300]
            df.at[idx, "enrichment_reason"] = str(result.get("reason", ""))[:500]
            df.at[idx, "enrichment_matched_name"] = matched.name
            df.at[idx, "enrichment_matched_address"] = matched.address

            log.append({
                "unique_id": row.get("unique_id"),
                "company_name": company_name,
                "Input Address": actual_address,
                "Matched Name": matched.name,
                "Matched Address": matched.address,
                "Matched Phone": matched.phone,
                "Matched Website": matched.website,
                "status": outcome["status"],
                "Written": json.dumps(outcome["written"], ensure_ascii=False),
                "Gate": outcome["gate"],
                "Skipped": outcome["skipped"],
                "Reason": result.get("reason", ""),
            })

            # NEW: committed here, per row. This is what makes the run
            # resumable; the workbook write below is only for the reviewer.
            save_processed(
                conn, source, key, row, company_name, actual_address,
                status=outcome["status"], result=result,
                outcome=outcome, matched=matched,
            )

            # Periodic workbook write, so a reviewer can look at partial output
            # mid-run. No longer the resume mechanism.
            if len(log) % 25 == 0:
                with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
                    df.to_excel(writer, sheet_name="enriched", index=False)
                    pd.DataFrame(log).to_excel(writer, sheet_name="audit", index=False)

        await browser.close()

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="enriched", index=False)
        pd.DataFrame(log).to_excel(writer, sheet_name="audit", index=False)

    conn.close()

    print(f"Results saved to {output_path}")
    print(f"Restored from {db_path}: {restored}. Processed this run: {len(log)}.")
    print(df["enrichment_status"].value_counts().to_dict())


async def main():
    await process_excel(
        r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\Org_Data_Enrichment\Stage-5_nomatim\output_chunk2_nomatim.xlsx",
        output_path="row_test_enriched.xlsx",
        db_path=DB_PATH,
        resume=True,
    )


if __name__ == "__main__":
    asyncio.run(main())