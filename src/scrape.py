"""Scraping helpers, used ONLY when geocoding can't complete a row (missing street,
or missing phone). Kept deliberately shallow: homepage + a couple of likely
contact/location pages, geo-ranked toward the row's known city/country. We do
NOT do deep site crawls at 200k scale.

What we try to recover:
  - a street line (to feed back through the geocoder for canonical components)
  - a phone number (tel: links / structured data)
  - address blocks near a known city name
"""

import json
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .providers import PHONE_RE, Providers

MULTISPACE = re.compile(r"\s+")

# Wording that marks the principal office. Used both to rank pages and to rank
# the address blocks inside them, so a head office wins over a branch.
HQ_WORDS = [
    "headquarter",
    "headquarters",
    "head office",
    "head-office",
    "main office",
    "principal office",
    "registered office",
    "global headquarters",
    "corporate office",
    "hq",
]
# Wording that marks a secondary site, which should lose to the HQ.
BRANCH_WORDS = [
    "branch",
    "satellite",
    "regional office",
    "other office",
    "additional office",
    "subsidiary",
]

# Postcode shapes. A block carrying one of these is almost certainly an address,
# which lets extraction work without already knowing the city -- the old
# city-proximity rule could never fire on the rows that need it most.
POSTCODE_RES = [
    re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b"),  # UK
    re.compile(r"\b\d{5}(?:-\d{4})?\b"),  # US
    re.compile(r"\b[A-Z]\d[A-Z]\s*\d[A-Z]\d\b"),  # Canada
    re.compile(r"\b\d{4}\s?[A-Z]{2}\b"),  # Netherlands
    re.compile(r"\b\d{2}-\d{3}\b"),  # Poland
    re.compile(r"\b\d{4,6}\b"),  # generic, weakest
]
# Street-type words across the languages present in this source.
STREET_WORDS = re.compile(
    r"\b(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|lane|way|place|"
    r"court|square|sq|terrace|parkway|highway|circle|suite|ste|floor|fl|"
    r"level|unit|tower|building|bldg|po box|p\.o\. box|postbus|"
    r"rue|avenue|boulevard|via|viale|piazza|calle|avenida|carrera|paseo|"
    r"rua|travessa|alameda|strasse|stra\u00dfe|str|platz|weg|allee|"
    r"gata|gatan|vei|vej|katu|utca|ulica|ul|prospekt)\b",
    re.I,
)

LOCATION_WORDS = [
    "contact",
    "contact-us",
    "about",
    "about-us",
    "location",
    "locations",
    "office",
    "offices",
    "find-us",
    "where-we-are",
]
BAD_WORDS = [
    "blog",
    "news",
    "career",
    "job",
    "press",
    "media",
    "investor",
    "insight",
    "event",
    "award",
    "resource",
    "webinar",
    ".pdf",
]


# A street line: either a leading number ("200 Middle Street") or a spelled-out
# or named leading word ("Ten Minot Avenue", "The Linenhall").
_STREET_LINE_RE = re.compile(
    r"(?:\d{1,6}(?:[-/]\d{1,6})?[A-Za-z]?|[A-Z][a-z]+)"
    r"(?:\s+[A-Z0-9][\w'.-]*){0,4}\s+"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Way|"
    r"Place|Pl|Court|Ct|Square|Sq|Terrace|Parkway|Pkwy|Highway|Hwy|Circle|"
    r"Rue|Via|Viale|Piazza|Calle|Avenida|Rua|Strasse|Stra\u00dfe|Str|Platz|Weg)"
    r"\b\.?",
)
_PO_BOX_RE = re.compile(r"P\.?\s?O\.?\s?Box\s+\d+", re.I)
# Page furniture sitting immediately before an address, which the street pattern
# sweeps up on its left ("Contact Info Address 200 Middle Street").
_LABEL_LEAD_RE = re.compile(
    r"^(?:contact|info(?:rmation)?|address(?:es)?|our|office|offices|location|"
    r"map|directions|us|hours|phone|tel|telephone|fax|email|e-mail|main|"
    r"reception|find|visit|get|in|touch|foot)\b[\s:.,-]*",
    re.I,
)
# The tail of an address: what sits immediately before a postcode is normally the
# town and, in the US, the state abbreviation.
_TAIL_RES = [
    re.compile(
        r"([A-Z][\w'.-]*(?:\s+[A-Z][\w'.-]*){0,3},?\s+[A-Z]{2},?\s+\d{5}(?:-\d{4})?)"
    ),
    re.compile(
        r"([A-Z][\w'.-]*(?:\s+[A-Z][\w'.-]*){0,3},?\s+[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})"
    ),
    re.compile(r"([A-Z][\w'.-]*(?:\s+[A-Z][\w'.-]*){0,3},?\s+\d{4,6})"),
]


def assemble_address(block: str) -> str | None:
    """Build a geocodable query out of an address block.

    Contact pages interleave the address with phone, fax and email, so the
    street and the town are rarely adjacent:

        "Contact Info Address 200 Middle Street, Suite 1001 Phone (207)
         774-9000 Fax (207) 775-0612 Email info@... Portland, ME 04101"

    Cleaning that in place does not work -- any regex greedy enough to remove the
    phone number also removes the postcode. So the street line and the
    town/postcode tail are located separately and joined.

    Args:
        block: A candidate address block.

    Returns:
        A query such as "200 Middle Street, Portland, ME 04101", or None.
    """
    street_m = _STREET_LINE_RE.search(block) or _PO_BOX_RE.search(block)
    tail = None
    for pattern in _TAIL_RES:
        for m in pattern.finditer(block):
            # The last match is the one nearest the end, i.e. the real tail.
            tail = m.group(1)
        if tail:
            break
    if not tail:
        return None
    street = street_m.group(0).strip(" ,.") if street_m else None
    if street:
        # Strip page furniture the pattern swept up on its left, repeatedly:
        # "Contact Info Address 200 Middle Street" -> "200 Middle Street".
        prev = None
        while prev != street:
            prev = street
            street = _LABEL_LEAD_RE.sub("", street).strip(" ,.:-")
    if street and street.lower() in tail.lower():
        street = None  # already contained in the tail
    if street:
        # Street match and tail often overlap ("...32-38 Linenhall Street" plus
        # "Linenhall Street Belfast BT2 8BG"). Merge rather than repeat, which
        # would put the street name in the query twice.
        for k in range(min(len(street), len(tail)), 3, -1):
            if street[-k:].lower() == tail[:k].lower():
                tail = tail[k:].lstrip(" ,")
                break
    query = MULTISPACE.sub(" ", f"{street}, {tail}" if street else tail).strip(" ,.")
    # Final sanity gate. The weakest tail pattern is "capitalised words followed
    # by 4-6 digits", which also matches "Copyright 2023". Require either a
    # street-type word or a postcode in a recognised national shape.
    if not STREET_WORDS.search(query) and not any(
        p.search(query) for p in POSTCODE_RES[:5]
    ):
        return None
    return query


def _address_score(text: str, city_hint: str = "") -> int:
    """Rate how likely a text block is to be a postal address, HQ first.

    Args:
        text: Candidate block, already whitespace-normalised.
        city_hint: The row's known city, if any.

    Returns:
        A score; 0 or less means "not an address".
    """
    if not (20 <= len(text) <= 250):
        return 0
    low = text.lower()
    score = 0
    if any(p.search(text) for p in POSTCODE_RES[:5]):
        score += 4  # a specific national postcode shape
    elif POSTCODE_RES[5].search(text):
        score += 1  # any 4-6 digit run, much weaker evidence
    if STREET_WORDS.search(low):
        score += 3
    if re.search(r"\d", text):
        score += 1
    if city_hint and city_hint.lower() in low:
        score += 3
    if any(w in low for w in HQ_WORDS):
        score += 5
    if any(w in low for w in BRANCH_WORDS):
        score -= 4
    # Boilerplate that often carries a place name without being an address.
    if any(w in low for w in ("copyright", "all rights reserved", "privacy policy")):
        score -= 6
    return score


def _host(u: str) -> str:
    """Return the hostname of a URL without 'www.' prefix."""
    try:
        return urlparse(u).netloc.replace("www.", "")
    except Exception:
        return ""


def _bad(u: str) -> bool:
    """Return True if the URL contains any bad words."""
    lu = u.lower()
    return any(w in lu for w in BAD_WORDS)


def _candidate_links(base: str, html: str, geo: list[str]) -> list[str]:
    """Same-host links that look like contact/location pages, geo first."""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    host = _host(base)
    scored: list[tuple[str, int]] = []
    for a in soup.find_all("a", href=True):
        full = urljoin(base, a["href"])
        if _host(full) != host or _bad(full):
            continue
        blob = (full + " " + a.get_text(" ", strip=True)).lower()
        score = sum(10 for w in LOCATION_WORDS if w in blob)
        if any(g in blob for g in geo):
            score += 50
        # A page that names itself the head office is the one to read first.
        if any(w in blob for w in HQ_WORDS):
            score += 40
        if score:
            scored.append((full, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    seen: set[str] = set()
    out: list[str] = []
    for u, _ in scored:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:4]


def extract_phone(html: str) -> str | None:
    """Extract a phone number from the given HTML content."""
    m = PHONE_RE.search(html or "")
    if m:
        return m.group(1).strip()
    # JSON-LD telephone
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.find_all("script", type="application/ld+json"):
            data = json.loads(tag.string or "")
            for node in data if isinstance(data, list) else [data]:
                if isinstance(node, dict) and node.get("telephone"):
                    return str(node["telephone"]).strip()
    except Exception:
        pass
    return None


def extract_address_lines(html: str, city_hint: str = "") -> list[str]:
    """Return candidate address blocks, best first.

    Ranked rather than in document order, so a headquarters block is returned
    ahead of a branch office and the caller can simply take the first that
    geocodes. Structured markup outranks prose because it is unambiguous.

    Args:
        html: Page source.
        city_hint: The row's known city, if any. No longer required -- a block
            qualifies on a postcode shape or a street-type word, so this works
            on exactly the rows that have no city yet.

    Returns:
        Up to 8 candidate lines, highest-scoring first.
    """
    scored: dict[str, int] = {}

    def offer(text: str, bonus: int) -> None:
        t = MULTISPACE.sub(" ", text).strip(" ,;|")
        if not t:
            return
        total = _address_score(t, city_hint) + bonus
        if total > 0:
            scored[t] = max(scored.get(t, 0), total)
            # A tightened "street, town, postcode" form geocodes far more often
            # than the surrounding prose, so offer it too and rank it higher.
            tight = assemble_address(t)
            if tight and tight != t:
                scored[tight] = max(scored.get(tight, 0), total + 4)

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    # 1) JSON-LD. An address hanging off the Organization itself is the HQ;
    #    one under a sub-location or branch is not.
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except Exception:
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("@type", "")).lower()
            org_level = any(
                k in node_type
                for k in (
                    "organization",
                    "legalservice",
                    "localbusiness",
                    "corporation",
                )
            )
            addr = node.get("address")
            for a in addr if isinstance(addr, list) else [addr]:
                if not isinstance(a, dict):
                    continue
                # Order matters: postcode BEFORE region. Verified against
                # the live geocoder -- "Belfast, NIR, BT2 8BG, GB" returns
                # nothing, "Belfast, BT2 8BG, NIR" resolves correctly. Short
                # codes are dropped entirely; the geocoder returns the canonical
                # region anyway, so there is nothing to gain by risking it.
                region = a.get("addressRegion")
                country = a.get("addressCountry")
                if not isinstance(country, str):
                    country = None
                parts = [
                    a.get("streetAddress"),
                    a.get("addressLocality"),
                    a.get("postalCode"),
                    region if isinstance(region, str) and len(region) > 3 else None,
                    country if country and len(country) > 3 else None,
                ]
                joined = ", ".join(str(p) for p in parts if p)
                if joined:
                    # Structured and organisation-level: the strongest signal.
                    offer(joined, 12 if org_level else 8)

    # 2) <address> elements: semantic markup, weaker than JSON-LD.
    for el in soup.find_all("address"):
        offer(el.get_text(" ", strip=True), 6)

    # 3) Prose blocks, judged on their own content.
    for el in soup.find_all(["p", "div", "li", "span", "td"]):
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        # A heading naming the head office lifts the block beneath it.
        bonus = 0
        prev = el.find_previous(["h1", "h2", "h3", "h4", "strong", "b"])
        if prev is not None:
            head = prev.get_text(" ", strip=True).lower()
            if any(w in head for w in HQ_WORDS):
                bonus += 5
            elif any(w in head for w in BRANCH_WORDS):
                bonus -= 4
        offer(text, bonus)

    return [t for t, _ in sorted(scored.items(), key=lambda kv: -kv[1])][:8]


async def scrape_company(
    prov: Providers, domain: str, geo: list[str], city_hint: str = ""
) -> dict[str, list[str] | str | None | None]:
    """Fetch homepage + a few contact/location pages; return recovered
    {'address_lines': [...], 'phone': str|None, 'url': homepage}.
    """
    out: dict[str, list[str] | str | None | None] = {
        "address_lines": [],
        "phone": None,
        "url": None,
        # Visible text of the pages already fetched, so an LLM fallback can read
        # them without paying for the download again.
        "page_text": None,
    }
    if not domain:
        return out
    home = await prov.fetch(f"https://{domain}")
    if home is None:
        return out
    out["url"] = str(home.url)
    html = home.text

    pages_html: list[str] = [html]
    for link in _candidate_links(str(home.url), html, geo):
        resp = await prov.fetch(link)
        if resp is not None:
            pages_html.append(resp.text)

    for h in pages_html:
        if out["phone"] is None:
            out["phone"] = extract_phone(h)
        extracted_lines = extract_address_lines(h, city_hint)
        if isinstance(out["address_lines"], list):
            out["address_lines"].extend(extracted_lines)
        else:
            out["address_lines"] = extracted_lines

    if isinstance(out["address_lines"], list):
        out["address_lines"] = list(dict.fromkeys(out["address_lines"]))[:12]
    else:
        out["address_lines"] = []

    texts: list[str] = []
    for h in pages_html:
        try:
            texts.append(BeautifulSoup(h, "html.parser").get_text(" ", strip=True))
        except Exception:  # noqa: S110 - a malformed page is not fatal
            continue
    out["page_text"] = MULTISPACE.sub(" ", " ".join(texts))[:20000] or None

    return out
