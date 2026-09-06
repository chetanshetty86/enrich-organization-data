#!/usr/bin/env python3
"""
verify_company_urls.py
======================

Checks a spreadsheet of companies and URLs on two things:

  1. Is the URL live and working?
  2. Does the page belong to the company named in the spreadsheet?

Where it does not, the script tries to find the correct URL.

Your columns are kept. Where a better URL is confirmed, the URL column is
updated in place and the old value is preserved beside it:

  earlier_url    the previous URL - filled ONLY where the URL column changed
  url_status     OK | REDIRECTED | HTTP 404 | DNS: host not found | PARKED | ...
  name_match     MATCH | LIKELY | REVIEW | MISMATCH | NOT_CHECKED
  match_score    0-100 confidence that the site belongs to the company
  suggested_url  the replacement that was found (kept even after the update)
  notes          the name found on the site, plus how the suggestion was found

Use --no-update to leave the URL column alone and only populate suggested_url.

Company names rarely match a website exactly ("Smith & Jones LLP" vs
"Smith Jones"), so matching is fuzzy: legal forms and sector words are stripped
before comparison, and the domain name is scored alongside on-page signals
(JSON-LD Organization name, og:site_name, <title>, copyright line).

Usage
-----
    pip install pandas openpyxl requests beautifulsoup4 rapidfuzz tldextract
    python verify_company_urls.py firms.xlsx
    python verify_company_urls.py firms.xlsx --limit 50          # trial run
    python verify_company_urls.py firms.xlsx --no-suggest        # check only
    python verify_company_urls.py --self-test                    # offline checks

Only pandas, openpyxl and requests are required; the rest improve accuracy.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import html as html_mod
import json
import os
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import quote_plus, unquote, urlparse, urlunparse

# --------------------------------------------------------------------------
# Optional dependencies (all have fallbacks)
# --------------------------------------------------------------------------
try:
    from rapidfuzz import fuzz as _fuzz

    def _ratio(a: str, b: str) -> float:
        return float(max(_fuzz.token_set_ratio(a, b), _fuzz.token_sort_ratio(a, b)))

    def _partial(a: str, b: str) -> float:
        return float(_fuzz.partial_ratio(a, b))

except ImportError:
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, " ".join(sorted(a.split())),
                               " ".join(sorted(b.split()))).ratio() * 100

    def _partial(a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        short, long = (a, b) if len(a) <= len(b) else (b, a)
        best, step = 0.0, max(1, len(short) // 4)
        for i in range(0, max(1, len(long) - len(short) + 1), step):
            best = max(best, SequenceMatcher(None, short, long[i:i + len(short)]).ratio())
        return best * 100

try:
    from bs4 import BeautifulSoup
    _HAS_BS4 = True
except ImportError:
    _HAS_BS4 = False

try:
    import tldextract as _tldextract
    _HAS_TLDEXTRACT = True
except ImportError:
    _HAS_TLDEXTRACT = False

import pandas as pd
import requests
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except ImportError:
    from requests.packages.urllib3.util.retry import Retry  # type: ignore

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}
MAX_BYTES = 800_000

NAME_COLS = ["company_name", "companyname", "company", "name", "firm", "firm_name",
             "organisation", "organization", "entity", "entity_name"]
URL_COLS = ["company_url", "url", "website", "web", "site", "web_url",
            "company_website", "homepage", "domain", "link"]

OUT_COLS = ["url_status", "name_match", "match_score", "suggested_url", "notes"]

STOPWORDS = {
    "ltd", "limited", "llp", "llc", "lllp", "inc", "incorporated", "corp",
    "corporation", "co", "company", "plc", "pllc", "gmbh", "mbh", "ag", "kg",
    "ohg", "bv", "nv", "cv", "sa", "sas", "sarl", "srl", "spa", "sl", "ab",
    "asa", "oy", "oyj", "aps", "pty", "pte", "sdn", "bhd", "kk", "zrt", "kft",
    "sro", "doo", "ood", "eood", "ad", "tbk", "ug", "eirl",
    "group", "holding", "holdings", "international", "global", "worldwide",
    "partners", "partner", "partnership", "associates", "associate", "the",
    "and", "of", "solutions", "services", "consulting", "consultants",
    "law", "laws", "legal", "lawyers", "lawyer", "attorneys", "attorney",
    "solicitors", "solicitor", "advocates", "advocate", "abogados", "avocats",
    "advogados", "rechtsanwalte", "rechtsanwaelte", "avvocati", "counsel",
    "firm", "office", "offices", "chambers", "barristers", "notaries",
    "studio", "bufete", "kancelaria", "despacho",
}

PARKED_MARKERS = ["this domain is for sale", "domain for sale", "buy this domain",
                  "under construction", "coming soon", "site not configured",
                  "welcome to nginx", "apache2 ubuntu default page", "parked free",
                  "account suspended", "index of /", "future home of"]

NON_COMPANY_HOSTS = {
    "linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "wikipedia.org", "crunchbase.com", "bloomberg.com",
    "glassdoor.com", "indeed.com", "yelp.com", "duckduckgo.com", "google.com",
    "companieshouse.gov.uk", "opencorporates.com", "zoominfo.com", "dnb.com",
    "chambers.com", "legal500.com", "martindale.com", "lawyers.com",
}

TITLE_SPLIT = re.compile(r"\s*[|\u2013\u2014\u00b7\u2022:\-\u2010>\u00bb]\s*")
JUNK_PART = re.compile(r"^(home|homepage|welcome|official site|official website|"
                       r"index|home page|about us|willkommen|accueil|inicio)$", re.I)
COPYRIGHT_RE = re.compile(
    r"(?:\u00a9|&copy;|copyright)\s*(?:\d{4}\s*(?:[-\u2013]\s*\d{4})?)?\s*(?:by\s+)?"
    r"([A-Z0-9][^.|\n\r<>\u00a9]{2,70}?)"
    r"(?=\s*(?:[.|\u00a9<]|all rights|tous droits|alle rechte|todos los|$))", re.I)

MULTI_SUFFIX = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "com.au", "net.au",
    "org.au", "gov.au", "co.nz", "co.za", "org.za", "co.jp", "or.jp", "ne.jp",
    "co.kr", "com.br", "adv.br", "com.mx", "com.ar", "com.cn", "com.hk",
    "com.sg", "com.tw", "com.tr", "co.in", "com.my", "com.ph", "co.il",
    "com.pk", "com.ua", "com.pe", "com.co", "com.ve", "com.ec", "com.uy",
    "com.do", "com.gt", "com.pa", "com.sa", "com.eg", "com.ng", "co.ke",
    "com.vn", "co.th", "com.kw", "com.qa", "com.bh", "com.om", "com.jo",
    "com.lb", "com.cy", "com.mt", "com.gr", "com.pt", "com.pl", "com.ru",
    "co.id", "or.id",
}


# --------------------------------------------------------------------------
# Name normalisation and matching
# --------------------------------------------------------------------------
def strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))


def normalise(text: str) -> str:
    if not text:
        return ""
    t = strip_accents(str(text)).lower().replace("&", " and ").replace("+", " and ")
    tokens = [tok for tok in re.sub(r"[^a-z0-9]+", " ", t).split() if tok]
    kept = [tok for tok in tokens if tok not in STOPWORDS and len(tok) > 1]
    return " ".join(kept or tokens)


def compact(text: str) -> str:
    return normalise(text).replace(" ", "")


def acronym(text: str) -> str:
    tokens = normalise(text).split()
    return "".join(t[0] for t in tokens) if len(tokens) > 1 else ""


def registrable_domain(host: str) -> str:
    host = (host or "").lower().strip().rstrip(".")
    host = host[4:] if host.startswith("www.") else host
    host = host.split(":")[0]
    if not host:
        return ""
    if _HAS_TLDEXTRACT:
        ext = _tldextract.extract(host)
        return ".".join(p for p in (ext.domain, ext.suffix) if p) or host
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_SUFFIX:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def domain_core(host: str) -> str:
    reg = registrable_domain(host)
    return reg.split(".")[0] if reg else ""


def domain_suffix(host: str) -> str:
    reg = registrable_domain(host)
    return reg.split(".", 1)[1] if "." in reg else ""


def name_similarity(a: str, b: str) -> float:
    na, nb = normalise(a), normalise(b)
    if not na or not nb:
        return 0.0
    ca, cb = na.replace(" ", ""), nb.replace(" ", "")
    if na == nb or ca == cb:
        return 100.0
    if len(ca) >= 5 and len(cb) >= 5 and (ca in cb or cb in ca):
        short, long = (ca, cb) if len(ca) < len(cb) else (cb, ca)
        return 92.0 + 6.0 * (len(short) / len(long))
    score = max(_ratio(na, nb), _partial(ca, cb) * 0.95)
    ta, tb = set(na.split()), set(nb.split())
    if ta and tb:
        overlap = len(ta & tb) / min(len(ta), len(tb))
        if overlap == 1.0:
            score = max(score, 90.0)
        elif overlap >= 0.5:
            score = max(score, 60.0 + 30.0 * overlap)
    return float(min(score, 100.0))


def domain_match_score(company: str, host: str) -> float:
    core = re.sub(r"[^a-z0-9]+", "", domain_core(host).lower())
    name_c = compact(company)
    if not core or not name_c:
        return 0.0
    if core == name_c:
        return 100.0
    if len(name_c) >= 5 and (name_c in core or core in name_c):
        return 96.0
    tokens = normalise(company).split()
    for cut in range(len(tokens), 0, -1):
        head = "".join(tokens[:cut])
        if len(head) >= 5 and (head == core or head in core):
            return 94.0 - (len(tokens) - cut) * 2
    acro = acronym(company)
    if len(acro) >= 2:
        if core == acro or (len(core) <= 8 and acro in core):
            return 88.0
        if core.startswith(acro):
            return 70.0  # initialism plus extra words - worth a human look
    return float(min(_partial(name_c, core) * 0.9, 85.0))


# --------------------------------------------------------------------------
# Page name extraction
# --------------------------------------------------------------------------
def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", strip_accents(str(text))).strip(" \t-|\u2013\u2014\u00b7,")[:120]


def _walk_jsonld(node: Any, out: list[str]) -> None:
    wanted = {"organization", "corporation", "legalservice", "localbusiness",
              "professionalservice", "website", "attorney", "lawfirm", "ngo"}
    if isinstance(node, dict):
        types = node.get("@type") or node.get("type") or []
        types = [types] if isinstance(types, str) else types
        if any(str(t).lower() in wanted for t in types):
            for key in ("name", "legalName", "alternateName"):
                if isinstance(node.get(key), str) and node[key].strip():
                    out.append(node[key].strip())
        for val in node.values():
            _walk_jsonld(val, out)
    elif isinstance(node, list):
        for item in node:
            _walk_jsonld(item, out)


def extract_names(page: str) -> list[tuple[str, str]]:
    """[(source, candidate name)] - strongest signals first."""
    out: list[tuple[str, str]] = []
    if not page:
        return out
    metas: dict[str, str] = {}

    if _HAS_BS4:
        soup = BeautifulSoup(page, "html.parser")
        title = soup.title.string if soup.title and soup.title.string else ""
        for tag in soup.find_all("meta"):
            key = (tag.get("property") or tag.get("name") or "").lower()
            if key and tag.get("content"):
                metas.setdefault(key, tag["content"])
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                found: list[str] = []
                _walk_jsonld(json.loads((script.string or "").strip()), found)
                out += [("json-ld", _clean(n)) for n in found]
            except Exception:
                pass
        text = soup.get_text(" ", strip=True)[:20000]
    else:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
        title = m.group(1) if m else ""
        for m in re.finditer(r"<meta\b[^>]*>", page, re.I):
            key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)', m.group(0), re.I)
            val = re.search(r'content\s*=\s*["\']([^"\']*)', m.group(0), re.I)
            if key and val:
                metas.setdefault(key.group(1).lower(), val.group(1))
        for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                             page, re.I | re.S):
            try:
                found = []
                _walk_jsonld(json.loads(m.group(1).strip()), found)
                out += [("json-ld", _clean(n)) for n in found]
            except Exception:
                pass
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))[:20000]

    for key, label in (("og:site_name", "og:site_name"),
                       ("application-name", "meta"), ("author", "meta"),
                       ("publisher", "meta"), ("og:title", "og:title"),
                       ("description", "meta:description")):
        if metas.get(key):
            out.append((label, _clean(metas[key])))

    if title:
        title = _clean(html_mod.unescape(title))
        out.append(("title", title))
        for part in TITLE_SPLIT.split(title):
            part = _clean(part)
            if len(part) > 2 and not JUNK_PART.match(part):
                out.append(("title", part))

    for m in COPYRIGHT_RE.finditer(text):
        cand = _clean(m.group(1))
        if 2 < len(cand) <= 70:
            out.append(("copyright", cand))

    seen, unique = set(), []
    for source, cand in out:
        if cand and cand.lower() not in seen:
            seen.add(cand.lower())
            unique.append((source, cand))
    return unique[:25]


def best_page_name(company: str, page: str) -> tuple[float, str, str]:
    """(score, name found on the page, where it came from)"""
    best = (0.0, "", "")
    for source, cand in extract_names(page):
        weight = 1.0 if source in {"og:site_name", "json-ld", "copyright", "title"} else 0.97
        score = name_similarity(company, cand) * weight
        if score > best[0]:
            best = (score, cand, source)
    return best


def looks_parked(page: str, text_len: int) -> bool:
    low = (page or "")[:6000].lower()
    return any(marker in low for marker in PARKED_MARKERS) or text_len < 250


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
class RateLimiter:
    """Keeps requests to any one host politely spaced out."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        if self.interval <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                gap = now - self._last.get(host, 0.0)
                if gap >= self.interval:
                    self._last[host] = now
                    return
                pause = self.interval - gap
            time.sleep(pause)


@dataclass
class Fetched:
    ok: bool = False
    tried: str = ""
    final_url: str = ""
    status: int | None = None
    page: str = ""
    text_len: int = 0
    error: str = ""


def build_session(verify: bool) -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    session.verify = verify
    retry = Retry(total=2, connect=2, read=2, backoff_factor=0.6,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset(["GET", "HEAD"]))
    adapter = HTTPAdapter(max_retries=retry, pool_connections=32, pool_maxsize=32)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def candidate_urls(raw: str) -> list[str]:
    """Clean the cell value; return URL variants to try, in order."""
    if raw is None:
        return []
    url = re.sub(r"\s+", "", str(raw)).strip().strip('"\'<>,;')
    if not url or url.lower() in {"nan", "none", "n/a", "na", "-", "null"}:
        return []
    if url.lower().startswith(("mailto:", "tel:", "ftp:")):
        return []
    if "://" not in url:
        url = "https://" + url.lstrip("/")
    parsed = urlparse(url)
    if not parsed.netloc or "." not in parsed.netloc:
        return []
    tries = [urlunparse(parsed)]
    if parsed.scheme == "https":
        tries.append(urlunparse(parsed._replace(scheme="http")))
    host = parsed.netloc
    tries.append(urlunparse(parsed._replace(
        netloc=host[4:] if host.lower().startswith("www.") else "www." + host)))
    out: list[str] = []
    for candidate in tries:
        if candidate not in out:
            out.append(candidate)
    return out


def fetch(session: requests.Session, urls: list[str], timeout: int,
          limiter: RateLimiter) -> Fetched:
    last = Fetched(error="no valid URL")
    first_failure: Fetched | None = None

    def record(failure: Fetched, url: str) -> Fetched:
        # Report the failure of the URL as given, not of the www/http fallbacks.
        nonlocal first_failure
        if first_failure is None and url == urls[0]:
            first_failure = failure
        return failure

    for url in urls:
        limiter.wait(urlparse(url).netloc)
        try:
            resp = session.get(url, timeout=timeout, allow_redirects=True, stream=True)
            body, size = [], 0
            for chunk in resp.iter_content(65536):
                body.append(chunk)
                size += len(chunk)
                if size >= MAX_BYTES:
                    break
            raw = b"".join(body)
            resp.close()
            ctype = resp.headers.get("Content-Type", "").lower()
            page = (raw.decode(resp.encoding or "utf-8", errors="ignore")
                    if "html" in ctype or not ctype else "")
            got = Fetched(ok=resp.status_code < 400, tried=url, final_url=resp.url,
                          status=resp.status_code, page=page,
                          text_len=len(re.sub(r"<[^>]+>", " ", page).strip()))
            if got.ok:
                return got
            got.error = f"HTTP {resp.status_code}"
            last = record(got, url)
        except requests.exceptions.SSLError:
            last = record(Fetched(tried=url, error="SSL certificate error"), url)
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout):
            last = record(Fetched(tried=url, error="timeout"), url)
        except requests.exceptions.TooManyRedirects:
            last = record(Fetched(tried=url, error="too many redirects"), url)
        except requests.exceptions.ConnectionError as exc:
            msg = str(exc)
            last = record(Fetched(tried=url, error="DNS: host not found"
                                  if ("NameResolution" in msg or "getaddrinfo" in msg)
                                  else "connection refused"), url)
        except Exception as exc:
            last = record(Fetched(tried=url, error=f"{type(exc).__name__}"[:60]), url)
    return first_failure or last


# --------------------------------------------------------------------------
# Finding a replacement URL
# --------------------------------------------------------------------------
def guess_domains(company: str, original: str, limit: int) -> list[str]:
    """Plausible domains built from the company name, most likely first."""
    tokens = normalise(company).split()
    if not tokens:
        return []
    bases = {"".join(tokens), "".join(tokens[:2]), "-".join(tokens), tokens[0]}
    acro = acronym(company)
    if len(acro) >= 3:
        bases.add(acro)
    bases = {b for b in bases if len(b) >= 4}

    suffixes: list[str] = []
    orig = domain_suffix(urlparse(original).netloc) if original else ""
    if orig:
        suffixes.append(orig)
    for suffix in ("com", "co.uk", "net", "org"):
        if suffix not in suffixes:
            suffixes.append(suffix)

    out: list[str] = []
    for suffix in suffixes:
        for base in sorted(bases, key=len, reverse=True):
            url = f"https://{base}.{suffix}"
            if url not in out:
                out.append(url)
            if len(out) >= limit:
                return out
    return out


def search_web(session: requests.Session, company: str, timeout: int) -> list[str]:
    """Free DuckDuckGo HTML endpoint, no API key. Returns candidate homepages."""
    query = quote_plus(f'"{company}" official website')
    urls: list[str] = []
    for endpoint in (f"https://html.duckduckgo.com/html/?q={query}",
                     f"https://lite.duckduckgo.com/lite/?q={query}"):
        try:
            resp = session.get(endpoint, timeout=timeout)
            if resp.status_code >= 400:
                continue
            body = resp.text
            found = [unquote(html_mod.unescape(u))
                     for u in re.findall(r'uddg=([^&"\']+)', body)]
            found += re.findall(r'href="(https?://(?!\S*duckduckgo)[^"]+)"', body)
            for url in found:
                host = registrable_domain(urlparse(url).netloc)
                if not host or host in NON_COMPANY_HOSTS:
                    continue
                home = f"https://{host}"
                if home not in urls:
                    urls.append(home)
                if len(urls) >= 5:
                    return urls
            if urls:
                return urls
        except Exception:
            continue
    return urls


def find_replacement(company: str, original: str, session: requests.Session,
                     args: argparse.Namespace, limiter: RateLimiter) -> tuple[str, str]:
    """Return (url, how it was found). Only returns URLs the page content confirms."""
    original_domain = registrable_domain(urlparse(original).netloc) if original else ""

    # 1. Guessed domains. The domain matches by construction, so it proves
    #    nothing on its own - the page itself must name the company.
    for url in guess_domains(company, original, args.max_guesses):
        if registrable_domain(urlparse(url).netloc) == original_domain:
            continue
        got = fetch(session, [url], args.timeout, limiter)
        if not got.ok or looks_parked(got.page, got.text_len):
            continue
        score, _, _ = best_page_name(company, got.page)
        if score >= args.likely_threshold:
            return got.final_url, f"guessed domain, page confirms ({score:.0f})"

    # 2. Web search fallback.
    if args.search:
        for url in search_web(session, company, args.timeout):
            if registrable_domain(urlparse(url).netloc) == original_domain:
                continue
            got = fetch(session, [url], args.timeout, limiter)
            if not got.ok or looks_parked(got.page, got.text_len):
                continue
            score, _, _ = best_page_name(company, got.page)
            combined = max(score, domain_match_score(company, urlparse(got.final_url).netloc))
            if combined >= args.likely_threshold:
                return got.final_url, f"web search ({combined:.0f})"
    return "", ""


# --------------------------------------------------------------------------
# Per-row check
# --------------------------------------------------------------------------
def check_row(company: str, raw_url: str, session: requests.Session,
              args: argparse.Namespace, limiter: RateLimiter) -> dict[str, Any]:
    row: dict[str, Any] = {c: "" for c in OUT_COLS}
    company = str(company or "").strip()
    notes: list[str] = []

    if not company:
        row.update(url_status="SKIPPED", name_match="NOT_CHECKED",
                   notes="company name blank")
        return row

    urls = candidate_urls(raw_url)
    if not urls:
        row.update(url_status="MISSING/INVALID URL", name_match="NOT_CHECKED")
        if args.suggest:
            url, how = find_replacement(company, "", session, args, limiter)
            row["suggested_url"] = url
            notes.append(how if url else "no replacement found")
        row["notes"] = "; ".join(notes)
        return row

    got = fetch(session, urls, args.timeout, limiter)

    if not got.ok:
        row.update(url_status=got.error or "unreachable", name_match="NOT_CHECKED")
        if args.suggest:
            url, how = find_replacement(company, urls[0], session, args, limiter)
            row["suggested_url"] = url
            notes.append(how if url else "no replacement found")
        row["notes"] = "; ".join(notes)
        return row

    final_host = urlparse(got.final_url).netloc
    redirected = registrable_domain(urlparse(urls[0]).netloc) != registrable_domain(final_host)
    parked = looks_parked(got.page, got.text_len)

    row["url_status"] = "PARKED/EMPTY" if parked else "REDIRECTED" if redirected else "OK"
    if redirected:
        notes.append(f"redirects to {registrable_domain(final_host)}")
    if got.tried != urls[0]:
        notes.append(f"reached as {got.tried}")

    domain_score = domain_match_score(company, final_host)
    page_score, page_name, source = best_page_name(company, got.page)
    score = round(max(domain_score, page_score), 1)
    row["match_score"] = score

    if score >= args.match_threshold:
        verdict = "MATCH"
    elif score >= args.likely_threshold:
        # Two independent signals agreeing is as good as one strong one.
        verdict = ("MATCH" if domain_score >= args.likely_threshold
                   and page_score >= args.likely_threshold else "LIKELY")
    elif score >= args.review_threshold:
        verdict = "REVIEW"
    else:
        verdict = "MISMATCH"
    row["name_match"] = verdict

    if page_name:
        notes.insert(0, f"site says '{page_name}' [{source}]")
    elif not parked:
        notes.append("no company name found on page")

    # Replacement, only where the current URL is broken or points elsewhere.
    if args.suggest:
        if verdict in {"MATCH", "LIKELY"} and not parked:
            # Right company, but the stored URL redirects or only worked as a
            # http/www variant - the final URL is the one worth storing.
            if redirected or got.tried != urls[0]:
                row["suggested_url"] = got.final_url
        elif parked or verdict in {"MISMATCH", "REVIEW"}:
            url, how = find_replacement(company, urls[0], session, args, limiter)
            if url:
                row["suggested_url"] = url
                notes.append(how)

    row["notes"] = "; ".join(notes)
    return row


# --------------------------------------------------------------------------
# Spreadsheet I/O and CLI
# --------------------------------------------------------------------------
def pick_column(columns: Iterable[str], candidates: list[str], label: str) -> str:
    lookup = {re.sub(r"[^a-z0-9]", "", str(c).lower()): c for c in columns}
    for cand in candidates:
        if cand in lookup:
            return lookup[cand]
    for key, original in lookup.items():
        if any(c in key for c in candidates):
            return original
    raise SystemExit(f"Could not find the {label} column. Columns present: "
                     f"{list(columns)}. Pass --{label}-col explicitly.")


def self_test() -> int:
    checks = [
        (name_similarity("Smith & Jones LLP", "Smith Jones") >= 90, "suffix/ampersand"),
        (name_similarity("Freshfields Bruckhaus Deringer", "Freshfields") >= 88, "prefix"),
        (name_similarity("Acme Widgets Ltd", "Globex Industries") < 50, "clear mismatch"),
        (name_similarity("Societe Generale", "Societe Generale SA") >= 95, "legal form"),
        (domain_match_score("Wilson Sons Group", "www.wilsonsons.com.br") >= 90, "domain tokens"),
        (domain_match_score("Acme Widgets Ltd", "globex.io") < 60, "domain mismatch"),
        (registrable_domain("www.news.example.co.uk") == "example.co.uk", "multi-part TLD"),
        (candidate_urls("example.com/about")[0].startswith("https://"), "scheme added"),
        (candidate_urls("mailto:a@b.com") == [], "non-http rejected"),
        ("https://acmewidgets.com" in guess_domains("Acme Widgets Ltd", "", 8), "domain guesses"),
    ]
    page = """<html><head><title>Home | Acme Widgets Ltd</title>
      <meta property="og:site_name" content="Acme Widgets"/>
      <script type="application/ld+json">{"@type":"Organization","name":"Acme Widgets Limited"}</script>
      </head><body><footer>&copy; 2026 Acme Widgets Ltd. All rights reserved.</footer></body></html>"""
    score, name, _ = best_page_name("Acme Widgets Ltd", page)
    checks.append((score >= 95 and "acme" in name.lower(), "page name found"))
    checks.append((best_page_name("Globex Industries", page)[0] < 50, "page name rejected"))

    failed = [label for ok, label in checks if not ok]
    for ok, label in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Check company URLs work, belong to the right company, and "
                    "suggest a replacement where they do not.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("input", nargs="?", help="Input .xlsx or .csv")
    p.add_argument("-o", "--output", help="Output file (default: <input>_checked.xlsx)")
    p.add_argument("--sheet", help="Sheet name (default: first)")
    p.add_argument("--name-col", help="Company name column (auto-detected)")
    p.add_argument("--url-col", help="URL column (auto-detected)")
    p.add_argument("--workers", type=int, default=12)
    p.add_argument("--timeout", type=int, default=20)
    p.add_argument("--delay", type=float, default=0.4,
                   help="Min seconds between requests to one host")
    p.add_argument("--no-suggest", dest="suggest", action="store_false",
                   help="Check only; do not look for replacement URLs")
    p.add_argument("--no-search", dest="search", action="store_false",
                   help="Guess domains only; skip the web-search fallback")
    p.add_argument("--no-update", dest="update", action="store_false",
                   help="Do not overwrite the URL column; only fill suggested_url")
    p.add_argument("--max-guesses", type=int, default=6,
                   help="Domain guesses tried per unmatched row")
    p.add_argument("--match-threshold", type=float, default=88.0)
    p.add_argument("--likely-threshold", type=float, default=72.0)
    p.add_argument("--review-threshold", type=float, default=50.0)
    p.add_argument("--limit", type=int, help="Only check the first N rows")
    p.add_argument("--no-verify-ssl", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--self-test", action="store_true", help="Offline logic checks")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.input or not os.path.exists(args.input):
        print("Error: give an existing input file, or use --self-test.", file=sys.stderr)
        return 2

    if args.input.lower().endswith((".csv", ".txt")):
        df = pd.read_csv(args.input, dtype=str, keep_default_na=False)
    else:
        df = pd.read_excel(args.input, sheet_name=args.sheet or 0, dtype=str).fillna("")

    name_col = args.name_col or pick_column(df.columns, NAME_COLS, "name")
    url_col = args.url_col or pick_column(df.columns, URL_COLS, "url")
    if args.limit:
        df = df.head(args.limit).copy()

    out_path = args.output or f"{os.path.splitext(args.input)[0]}_checked.xlsx"
    if not args.quiet:
        print(f"Rows: {len(df)}   name: '{name_col}'   url: '{url_col}'")

    session = build_session(verify=not args.no_verify_ssl)
    if args.no_verify_ssl:
        requests.packages.urllib3.disable_warnings()  # type: ignore[attr-defined]
    limiter = RateLimiter(args.delay)

    results: dict[Any, dict[str, Any]] = {}
    started = time.time()
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(check_row, row[name_col], row[url_col],
                               session, args, limiter): idx
                   for idx, row in df.iterrows()}
        for done, future in enumerate(cf.as_completed(futures), 1):
            idx = futures[future]
            try:
                results[idx] = future.result()
            except Exception as exc:
                results[idx] = {"url_status": "ERROR", "name_match": "NOT_CHECKED",
                                "match_score": "", "suggested_url": "",
                                "notes": f"{type(exc).__name__}: {exc}"[:150]}
            if not args.quiet and (done % 25 == 0 or done == len(futures)):
                print(f"  {done}/{len(futures)}", flush=True)

    for col in OUT_COLS:
        df[col] = [results.get(idx, {}).get(col, "") for idx in df.index]

    # Write the confirmed replacement into the URL column, keeping the old
    # value in earlier_url. earlier_url stays blank where nothing changed.
    updated_urls, earlier_urls, updated = [], [], 0
    for idx in df.index:
        current = str(df.at[idx, url_col] or "").strip()
        suggestion = str(results.get(idx, {}).get("suggested_url") or "").strip()
        if args.update and suggestion and suggestion.rstrip("/") != current.rstrip("/"):
            updated_urls.append(suggestion)
            earlier_urls.append(current)
            updated += 1
            note = str(df.at[idx, "notes"] or "")
            df.at[idx, "notes"] = f"{note}; url updated" if note else "url updated"
        else:
            updated_urls.append(df.at[idx, url_col])
            earlier_urls.append("")
    df[url_col] = updated_urls
    if "earlier_url" in df.columns:
        df["earlier_url"] = earlier_urls
    else:
        df.insert(df.columns.get_loc(url_col) + 1, "earlier_url", earlier_urls)

    if out_path.lower().endswith(".csv"):
        df.to_csv(out_path, index=False)
    else:
        with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="checked")
            sheet = writer.sheets["checked"]
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            for column in sheet.columns:
                width = max((len(str(c.value)) for c in column[:200] if c.value), default=10)
                sheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 12), 50)

    if not args.quiet:
        print(f"\nDone in {time.time() - started:.0f}s -> {out_path}")
        print(df["name_match"].value_counts().to_string())
        print(f"replacement URLs found: "
              f"{int((df['suggested_url'].astype(str).str.len() > 0).sum())}   "
              f"'{url_col}' updated: {updated}")
        print("Updated URLs and anything below MATCH need human sign-off "
              "(filter on earlier_url to see every change).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())