"""Per-row orchestration. The router's whole point is to send each row down the
CHEAPEST path that can fill its gaps.

A. URL missing              -> domain finder (cached by company name)
B. only zip/state/country   -> geocode the known street+city  (NO website)
C. street missing, city ok  -> geocode 'company, city' (POI); else scrape
D. sparse / city missing    -> find domain -> scrape HQ, then geocode result
E. phone missing            -> from geocode extratags or a scraped tel: link

Geocoding is also the normalizer: anything we recover (input or scraped) is run
through the geocoder to produce clean zip/state/country components.
"""

from typing import Any

from .config import (
    ADDRESS_FIELDS,
    COL_CITY,
    COL_COUNTRY,
    COL_NAME,
    COL_PHONE,
    COL_STATE,
    COL_STREET,
    COL_URL,
    COL_ZIP,
    FILLABLE_FIELDS,
    Settings,
)
from .matcher import apply_candidate, is_empty, missing_fields, norm, score_confidence
from .providers import _clean_domain
from .scrape import scrape_company
from .store import Store

# Ranked candidates are tried in order; beyond a few the cost outweighs the
# chance of a hit.
MAX_GEOCODE_ATTEMPTS = 4


def _addr_query(row: dict[str, Any]) -> str:
    """Construct an address query string from the row's address components."""
    parts = [
        row.get(COL_STREET),
        row.get(COL_CITY),
        row.get(COL_STATE),
        row.get(COL_ZIP),
        row.get(COL_COUNTRY),
    ]
    return ", ".join(str(p).strip() for p in parts if not is_empty(p))


def _geo_tokens(row: dict[str, Any]) -> list[str]:
    """Extract normalized geo tokens from the row for city, state, and country."""
    toks: list[str] = []
    for f in (COL_CITY, COL_STATE, COL_COUNTRY):
        v = row.get(f)
        if not is_empty(v):
            toks.extend(t for t in norm(v).split() if len(t) >= 3)
    return list(dict.fromkeys(toks))


async def _cached_geocode(prov: Any, store: Store, query: str) -> dict[str, Any] | None:
    """Return cached geocode result or fetch and cache it."""
    if not query:
        return None
    key = norm(query)
    hit = store.cache_get("cache_geocode", key)
    if hit is not None:
        return hit or None  # cached miss stored as {}
    res = await prov.geocode(query)
    store.cache_set("cache_geocode", key, res or {})
    return res


async def _cached_domain(prov: Any, store: Store, name: str, hint: str) -> str | None:
    """Return cached domain or fetch and cache it."""
    key = norm(name)
    hit = store.cache_get("cache_domain", key)
    if hit is not None:
        return hit or None
    dom = await prov.find_domain(name, hint)
    store.cache_set("cache_domain", key, dom or "")
    return dom


async def process_row(
    row: dict[str, Any], prov: Any, store: Store, s: Settings
) -> dict[str, Any]:
    """Returns the row (mutated) plus meta keys: _status, _filled, _sources,
    _confidence, _flags.
    """
    filled: list[str] = []
    sources: list[str] = []
    flags: list[str] = []
    confidence = 0.0

    miss = missing_fields(row, FILLABLE_FIELDS)
    if not miss:
        return _meta(row, "already_complete", filled, sources, confidence, flags)

    name = row.get(COL_NAME)
    country_hint = "" if is_empty(row.get(COL_COUNTRY)) else str(row[COL_COUNTRY])
    city_hint = "" if is_empty(row.get(COL_CITY)) else str(row[COL_CITY])
    domain: str | None = None

    # ---- A. URL ----
    if s.fill_url and is_empty(row.get(COL_URL)) and not is_empty(name):
        # City as well as country: the cleaned name no longer carries a legal
        # suffix or an office location, so the query needs the place back to
        # distinguish same-named firms.
        domain = await _cached_domain(
            prov, store, str(name), f"{city_hint} {country_hint}".strip()
        )
        if domain:
            row[COL_URL] = f"https://{domain}"
            filled.append(COL_URL)
            sources.append("search")

    addr_missing = [f for f in ADDRESS_FIELDS if is_empty(row.get(f))]

    if addr_missing:
        street_present = not is_empty(row.get(COL_STREET))
        city_present = not is_empty(row.get(COL_CITY))

        candidate: dict[str, Any] | None = None
        src: str = ""

        # ---- B. components-only: geocode the known address ----
        if street_present and city_present:
            candidate = await _cached_geocode(prov, store, _addr_query(row))
            src = "geocode"

        # ---- C. street missing but city known: POI geocode, then scrape ----
        elif city_present and not is_empty(name):
            poi = await _cached_geocode(
                prov, store, f"{name}, {city_hint}, {country_hint}"
            )
            if poi and poi.get("street"):
                candidate, src = poi, "geocode_poi"
            elif s.scrape_enabled:
                candidate, src = await _scrape_then_geocode(
                    prov, store, row, name, country_hint, city_hint, domain
                )
            else:
                candidate, src = poi, "geocode_poi"

        # ---- D. sparse: find domain, scrape HQ, geocode result ----
        else:
            if s.scrape_enabled:
                candidate, src = await _scrape_then_geocode(
                    prov, store, row, name, country_hint, city_hint, domain
                )
            else:
                candidate, src = None, "none"

        if src == "ambiguous_multi_office":
            # The site had addresses in more than one country and named no head
            # office. Nothing is filled; the row is marked for a human.
            flags.append("website_addresses_ambiguous")

        if candidate:
            uncorroborated = src == "scrape+geocode" and all(
                is_empty(row.get(f)) for f in (COL_CITY, COL_COUNTRY)
            )
            got, conflicts = apply_candidate(
                row, candidate, src, s.fuzzy_conflict_threshold
            )
            if uncorroborated and got:
                # Taken from the firm's website with nothing in the row to check
                # it against. Plausible, not verified.
                flags.append("address_from_website_uncorroborated")
            hard_conflict = any(c in (COL_CITY, COL_COUNTRY) for c in conflicts)
            if candidate.get("confidence", 1.0) >= s.min_geocode_confidence or got:
                filled += got
                if got:
                    sources.append(src)
                confidence = max(confidence, score_confidence(candidate, row))
            # a candidate often carries a phone; use it before any extra call
            if (
                s.fill_phone
                and not hard_conflict
                and is_empty(row.get(COL_PHONE))
                and candidate.get("phone")
            ):
                row[COL_PHONE] = str(candidate["phone"]).strip()
                filled.append(COL_PHONE)
                sources.append(src)
            if conflicts:
                flags.append("conflict:" + "+".join(conflicts))

    # ---- E. phone ----
    if s.fill_phone and is_empty(row.get(COL_PHONE)):
        phone: str | None = None
        # reuse geocode extratags if present in cache for this address
        geo = await _cached_geocode(prov, store, _addr_query(row))
        if geo and geo.get("phone"):
            phone = geo["phone"]
        elif s.scrape_enabled and (domain or not is_empty(name)):
            if domain is None and not is_empty(name):
                domain = await _cached_domain(prov, store, str(name), country_hint)
            if domain:
                data = await scrape_company(prov, domain, _geo_tokens(row), city_hint)
                phone = data.get("phone")
                if data.get("url") and is_empty(row.get(COL_URL)):
                    row[COL_URL] = data["url"]
                    filled.append(COL_URL)
                    sources.append("scrape")
        if phone:
            row[COL_PHONE] = phone
            filled.append(COL_PHONE)
            sources.append("scrape/geocode")

    remaining = missing_fields(row, FILLABLE_FIELDS)
    if flags and any(f.startswith("conflict") for f in flags):
        status = "review_conflict"
    elif not remaining:
        status = "filled_complete"
    elif filled:
        status = "filled_partial"
    else:
        status = "unresolved"

    return _meta(row, status, filled, sorted(set(sources)), confidence, flags)


async def _scrape_then_geocode(
    prov: Any,
    store: Store,
    row: dict[str, Any],
    name: Any,
    country: Any,
    city: Any,
    domain: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """Scrape the site for a street line, then geocode it for clean components.

    The site is whichever is already known: the row's own company_url first, a
    domain found earlier in this row second, and only then a fresh search. The
    row's URL used to be ignored here, so a row that already carried a website
    still paid for a DDGS lookup -- and got whatever that returned instead of
    the address on the site it already pointed at.

    Address candidates arrive ranked with any headquarters block first, so the
    first one that geocodes is the one to keep.
    """
    if domain is None and not is_empty(row.get(COL_URL)):
        domain = _clean_domain(str(row[COL_URL]))
    if domain is None and not is_empty(name):
        domain = await _cached_domain(prov, store, str(name), str(country))
    if not domain:
        return None, "none"
    data = await scrape_company(prov, domain, _geo_tokens(row), str(city))
    if data.get("url") and is_empty(row.get(COL_URL)):
        row[COL_URL] = data["url"]
    lines = data.get("address_lines") or []
    # Capped: at the public Nominatim rate, geocoding every candidate would cost
    # more than ten seconds for a single row.
    results: list[dict[str, Any]] = []
    for line in list(lines)[:MAX_GEOCODE_ATTEMPTS]:
        geo = await _cached_geocode(prov, store, line)
        if geo and (geo.get("street") or geo.get("zip")):
            results.append(geo)
    if not results and getattr(prov, "llm", None) is not None:
        # Deterministic extraction found nothing usable on a page that did
        # download. This is the tail the rules cannot generalise to -- an address
        # in a sentence, split across table cells, or labelled in another
        # language -- so ask the model, then geocode what it returns.
        page_text = data.get("page_text")
        if isinstance(page_text, str) and page_text:
            extracted = await prov.llm.extract(page_text, str(name or ""))
            if extracted:
                for query in prov.llm.geocode_queries(extracted)[:MAX_GEOCODE_ATTEMPTS]:
                    geo = await _cached_geocode(prov, store, query)
                    if geo and (geo.get("street") or geo.get("zip")):
                        return geo, "llm+geocode"

    if not results:
        return None, "none"

    # A global firm's site lists every office and marks none of them as the head
    # office, so the best-scoring block is effectively arbitrary. Scraping ey.com
    # this way produced "244 Kwattaweg, Paramaribo" -- an EY office, but in
    # Suriname. Where the recovered addresses sit in different countries and
    # nothing identifies a headquarters, decline rather than pick one.
    countries = {
        str(r.get("country")).strip().lower() for r in results if r.get("country")
    }
    if len(countries) > 1:
        return None, "ambiguous_multi_office"

    # Corroborate against whatever the row already knew. With nothing to check
    # against, the address is still returned but the caller flags it.
    for field in (COL_COUNTRY, COL_CITY):
        known = row.get(field)
        if (
            not is_empty(known)
            and results[0].get(field)
            and not _agrees_loosely(str(known), str(results[0][field]))
        ):
            return None, "ambiguous_multi_office"
    return results[0], "scrape+geocode"


def _agrees_loosely(a: str, b: str) -> bool:
    """True if two place strings plausibly denote the same place."""
    x, y = norm(a), norm(b)
    return bool(x and y and (x in y or y in x))


def _meta(
    row: dict[str, Any],
    status: str,
    filled: list[str],
    sources: list[str],
    confidence: float,
    flags: list[str],
) -> dict[str, Any]:
    """Return a copy of the row with added metadata keys."""
    out = dict(row)
    out["_status"] = status
    out["_filled"] = ",".join(filled)
    out["_sources"] = ",".join(sources)
    out["_confidence"] = confidence
    out["_flags"] = ";".join(flags)
    return out
