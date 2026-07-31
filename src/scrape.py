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
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .providers import PHONE_RE, Providers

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
    """Return text blocks that plausibly contain a street address. Prefer blocks
    mentioning the known city. These get re-geocoded for clean components.
    """
    lines: list[str] = []
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return lines
    # 1) JSON-LD PostalAddress
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except Exception:
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            addr = node.get("address")
            for a in addr if isinstance(addr, list) else [addr]:
                if isinstance(a, dict):
                    parts = [
                        a.get("streetAddress"),
                        a.get("addressLocality"),
                        a.get("postalCode"),
                        a.get("addressRegion"),
                    ]
                    joined = ", ".join(p for p in parts if p)
                    if joined:
                        lines.append(joined)
    # 2) <address> tags
    for a in soup.find_all("address"):
        t = a.get_text(" ", strip=True)
        if t:
            lines.append(t)
    # 3) text blocks near the known city
    if city_hint:
        for el in soup.find_all(["p", "div", "li", "span"]):
            t = el.get_text(" ", strip=True)
            if city_hint.lower() in t.lower() and 8 <= len(t) <= 200:
                lines.append(t)
    # de-dup, prefer city-matching lines
    uniq = list(dict.fromkeys(lines))
    if city_hint:
        uniq.sort(key=lambda t: city_hint.lower() not in t.lower())
    return uniq[:8]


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

    return out
