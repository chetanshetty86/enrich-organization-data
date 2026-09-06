#!/usr/bin/env python3
"""
select_domain.py — pick one best domain per company row.

For each row it compares `company_name` against `company_url` and
`clearbit_domains` and writes the closest/most accurate domain to a new
`selected_url` column. Where the two sources are within a small margin of each
other, `clearbit_domains` wins. Where nothing credible matches, the cell is
left empty rather than guessed.

Matching is deterministic string/heuristic work — no network calls, no domain
resolution checks. An optional Azure OpenAI pass can adjudicate only the rows
the heuristics flag as uncertain (see --use-llm); it is off by default and can
only ever pick from the candidates already present in the row.

Usage
-----
    python select_domain.py output_chunk*.xlsx
    python select_domain.py input.xlsx --outdir ./out
    python select_domain.py input.xlsx --use-llm --workers 8
    python select_domain.py input.xlsx --review-csv          # flagged rows only

Install
-------
    pip install pandas openpyxl tldextract rapidfuzz
    pip install requests            # optional, only for --use-llm

Credentials (only needed for --use-llm)
---------------------------------------
Put these in a `.env` beside the script, or export them. Never hard-code the
key and never commit the file.

    AZURE_OPENAI_API_KEY=...
    AZURE_OPENAI_ENDPOINT=https://<resource>.services.ai.azure.com
    AZURE_OPENAI_DEPLOYMENT=gpt-4o-mini
    AZURE_OPENAI_API_VERSION=2024-05-01-preview

Note: --use-llm sends company names and address fields to Azure. Confirm that
is acceptable under your data-handling and residency rules before enabling it.

Output
------
A copy of each input workbook with four columns appended:

    selected_url        chosen domain, bare and lower case (no scheme/www/path)
    selected_source     both_agree | company_url | clearbit_domains | llm | none
    match_confidence    0-1 string/country fit score, NOT proof the site is live
    review_flag         close_call, low_confidence_verify, no_plausible_match, ...

Every value is a machine-generated inference, not a retrieved fact. Human
review is required before use in any published or client-facing deliverable.
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from dotenv import load_dotenv
import pandas as pd
import tldextract
from rapidfuzz import fuzz

load_dotenv()

LOG = logging.getLogger("select_domain")

REQUIRED_COLUMNS = ("company_name", "company_url", "clearbit_domains")
NEW_COLUMNS = ("selected_url", "selected_source", "match_confidence", "review_flag")

# ----------------------------------------------------------------- thresholds
EPS = 0.05          # "small difference" band -> resolve to clearbit_domains
MIN_ACCEPT = 0.30   # floor for a strong (exact/prefix) match
WEAK_ACCEPT = 0.62  # floor for a weak (partial/contains/fuzzy) match
WEAK_KEEP = 0.45    # between WEAK_KEEP and WEAK_ACCEPT: keep, but flag for review
SHORT_NAME = 4      # acronym-length names: clearbit needs an exact hit to override

EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), fallback_to_snapshot=True)

# ------------------------------------------------------------------ word sets
LEGAL = {
    "inc", "incorporated", "ltd", "ltda", "limited", "llc", "llp", "lllp", "lp",
    "plc", "pllc", "corp", "corporation", "co", "company", "companies", "gmbh",
    "mbh", "ag", "kgaa", "sa", "sas", "sarl", "srl", "spa", "nv", "bv", "cv",
    "ab", "asa", "oy", "oyj", "aps", "kk", "kg", "ohg", "pty", "pte", "sdn",
    "bhd", "sl", "slu", "sac", "cia", "ev", "gie", "scrl", "pjsc", "jsc",
    "ojsc", "psc", "qsc", "wll", "fzc", "fze", "kft", "zrt", "doo", "dd", "as",
    "sp", "zoo", "sro", "ug", "se", "pc", "gbr", "sgr", "sicav",
}
STOP = {
    "the", "and", "of", "for", "in", "at", "to", "de", "du", "des", "da", "do",
    "la", "le", "les", "el", "los", "las", "der", "die", "das", "den", "und",
    "van", "von", "et", "y", "e", "a", "il",
}
CORP = {
    "group", "groupe", "gruppe", "gruppo", "grupo", "holding", "holdings",
    "international", "internacional", "worldwide", "global", "partners",
    "partnership", "associates", "association", "services", "service",
    "solutions", "enterprises", "ventures", "capital", "investments",
    "investment", "industries", "systems", "technologies", "consulting",
    "management", "trust", "plc", "sgr", "spa",
}
# legal forms that show up glued to the end of a domain label (littlejohnllc)
LABEL_TAIL_LEGAL = (
    "llc", "inc", "ltd", "plc", "llp", "gmbh", "corp", "group", "holdings",
    "holding", "sa", "ag", "bv", "nv", "srl", "spa", "pty", "co",
)
# gripe sites and non-corporate microsites -> candidate is dropped outright
HARD_JUNK = (
    "abuse", "scam", "complaint", "lawsuit", "victim", "classaction", "fraud",
    "christmas", "sucks", "esque", "dating", "casino", "porn",
)
# secondary/satellite sites -> heavily penalised but still eligible
JUNK = (
    "career", "jobs", "recruit", "shop", "store", "blog", "news", "login",
    "portal", "webmail", "gift", "holiday", "fan", "wiki", "review", "forum",
    "coupon", "deals", "download", "support", "help", "status", "cdn",
    "static", "sale", "outlet", "tickets", "museum", "vacations",
) + HARD_JUNK
GENERIC_TLD = {"com", "net", "org", "eu"}
# uncommon for a corporate main site (incl. .us, which loses to .com in the US)
RARE_TLD = {
    "voyage", "vip", "shop", "sh", "so", "tv", "asia", "xyz", "site", "online",
    "club", "live", "link", "app", "dev", "io", "ai", "co", "me", "cc", "one",
    "us", "info", "biz", "world", "life", "today", "group", "agency",
    "digital", "solutions", "ma",
}
COUNTRY_TLD = {
    "UK": {"uk", "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "plc.uk", "sch.uk"},
    "USA": {"edu", "gov", "mil"},
    "Canada": {"ca", "qc.ca", "on.ca"},
    "Germany": {"de"}, "France": {"fr"}, "Netherlands": {"nl"}, "Spain": {"es"},
    "Italy": {"it"}, "Switzerland": {"ch"}, "Austria": {"at"}, "Belgium": {"be"},
    "Sweden": {"se"}, "Norway": {"no"}, "Denmark": {"dk"}, "Finland": {"fi"},
    "Ireland": {"ie"}, "Poland": {"pl"}, "Portugal": {"pt"}, "Greece": {"gr"},
    "Russia": {"ru"}, "Ukraine": {"ua"}, "Turkey": {"tr", "com.tr"},
    "China": {"cn", "com.cn"}, "Hong Kong": {"hk", "com.hk"}, "Japan": {"jp", "co.jp"},
    "South Korea": {"kr", "co.kr"}, "India": {"in", "co.in"}, "Singapore": {"sg", "com.sg"},
    "Malaysia": {"my", "com.my"}, "Indonesia": {"id", "co.id"}, "Thailand": {"th", "co.th"},
    "Australia": {"au", "com.au", "net.au", "org.au", "edu.au", "gov.au"},
    "New Zealand": {"nz", "co.nz", "ac.nz", "org.nz", "govt.nz"},
    "South Africa": {"za", "co.za", "org.za"}, "Brazil": {"br", "com.br"},
    "Mexico": {"mx", "com.mx"}, "Argentina": {"ar", "com.ar"}, "Chile": {"cl"},
    "Colombia": {"com.co"}, "Peru": {"pe", "com.pe"}, "Israel": {"il", "co.il"},
    "United Arab Emirates": {"ae"}, "UAE": {"ae"}, "Saudi Arabia": {"sa", "com.sa"},
    "Qatar": {"qa"}, "Kuwait": {"kw", "com.kw"}, "Bahrain": {"bh", "com.bh"},
    "Czech Republic": {"cz"}, "Hungary": {"hu"}, "Romania": {"ro"},
    "Luxembourg": {"lu"}, "Estonia": {"ee"}, "Latvia": {"lv"}, "Lithuania": {"lt"},
    "Nigeria": {"ng", "com.ng"}, "Kenya": {"ke", "co.ke"}, "Egypt": {"eg", "com.eg"},
    "Vietnam": {"vn", "com.vn"}, "Philippines": {"ph", "com.ph"}, "Taiwan": {"tw", "com.tw"},
    "Pakistan": {"pk", "com.pk"}, "Iceland": {"is"}, "Croatia": {"hr"},
    "Slovakia": {"sk"}, "Slovenia": {"si"}, "Bulgaria": {"bg"}, "Serbia": {"rs"},
    "Cyprus": {"cy", "com.cy"}, "Malta": {"mt", "com.mt"}, "Bermuda": {"bm"},
    "Cayman Islands": {"ky"}, "Jersey": {"je"}, "Guernsey": {"gg"},
    "Isle of Man": {"im"}, "Gibraltar": {"gi"}, "Monaco": {"mc"},
    "Greenland": {"gl"}, "Faroe Islands": {"fo"}, "Liechtenstein": {"li"},
}
ALL_CC = {s for v in COUNTRY_TLD.values() for s in v} - {"edu", "gov", "mil"}
CC_ROOTS = {s.split(".")[-1] for s in ALL_CC} | {
    "pl", "ua", "za", "ar", "br", "mx", "pe", "co", "cl", "ru", "tr", "cn",
    "hk", "jp", "kr", "in", "sg", "my", "id", "th", "au", "nz", "ng", "ke",
    "eg", "vn", "ph", "tw", "pk", "il", "sa", "ae", "qa", "kw", "bh", "cy",
    "mt", "gr", "pt", "es", "it", "fr", "de", "nl", "be", "ch", "at", "se",
    "no", "dk", "fi", "ie", "cz", "hu", "ro", "sk", "si", "hr", "bg", "rs",
    "lt", "lv", "ee", "lu", "is", "ca", "uk", "us", "ma", "by", "kz",
}
# trailing market codes in company names ("MAXIMA LT") are qualifiers, not name
CC_SUFFIX = {
    "lt", "lv", "ee", "uk", "us", "de", "fr", "es", "it", "nl", "be", "pl",
    "se", "no", "dk", "fi", "ie", "pt", "ch", "at", "cz", "sk", "hu", "ro",
    "br", "mx", "ar", "cl", "pe", "co", "za", "au", "nz", "ca", "in", "cn",
    "jp", "kr", "sg", "hk", "tr", "ru", "ua", "ae", "usa", "uae", "eu",
}
EDU_TLD = {"edu", "ac.uk", "edu.au", "ac.nz", "edu.in", "ac.jp", "edu.sg", "edu.hk"}
EDU_WORDS = ("universit", "college", "school", "institute", "academy", "polytechnic")


# --------------------------------------------------------------- name parsing
def fold(s: str) -> str:
    """Strip accents: 'Telefónica' -> 'Telefonica'."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s)


def name_variants(name) -> tuple[dict[str, float], str]:
    """Plausible ways the company name could appear in a domain label.

    Returns ({variant: weight}, primary_form). Weights discount less reliable
    forms (acronyms, single words) so they cannot outrank a full-name match.
    """
    if not isinstance(name, str) or not name.strip():
        return {}, ""
    s = fold(name.lower()).replace("&", " and ")
    parens = re.findall(r"\(([^)]*)\)", s)                # "(RNIB)" -> acronym
    s = re.sub(r"\([^)]*\)", " ", s)
    toks = [t for t in re.sub(r"[^a-z0-9]+", " ", s).split() if t]
    core = [t for t in toks if t not in LEGAL] or toks    # drop Ltd/Inc/GmbH
    no_corp = [t for t in core if t not in CORP] or core  # drop Group/Holdings
    dist = [t for t in no_corp if t not in STOP] or no_corp
    out: dict[str, float] = {}

    def add(v: str, w: float) -> None:
        v = alnum(v)
        if len(v) >= 2 and out.get(v, 0) < w:
            out[v] = w

    if len(core) >= 2 and core[-1] in CC_SUFFIX:
        add("".join(core[:-1]), 1.0)      # "MAXIMA LT" -> maxima
        add("".join(core), 0.90)          # keep maximalt, but demoted
    elif toks == core:
        # only when no legal form was stripped: "Keolis SA" -> keolissa would
        # otherwise prefix-match keolis-sante.fr and beat keolis.com
        add("".join(toks), 1.0)
    add("".join(core), 1.0)
    add("".join(no_corp), 1.0)            # "M&G Investments" -> mandg
    add("".join(dist), 0.99)              # -> mg
    for src, w in ((dist, 0.93), (no_corp, 0.93), (core, 0.90), (toks, 0.90)):
        if len(src) >= 3:                 # acronyms need >=3 tokens to be safe
            add("".join(t[0] for t in src), w)
    if len(dist) >= 2:
        add("".join(dist[:2]), 0.96)
        two = "".join(t[0] for t in dist)
        if len(two) == 2:                 # "General Dynamics" -> gd
            out.setdefault(two, 0.72)     # exact-match-only, see similarity()
    for t in dist:                        # "University of Strathclyde" -> strathclyde
        if len(t) >= 5:
            add(t, 0.88)
    if dist and len(dist[0]) >= 4:
        add(dist[0], 0.88)
    for p in parens:
        pt = alnum(fold(p.lower()))
        if 2 <= len(pt) <= 12:
            add(pt, 0.97)
    return out, "".join(no_corp)


def parse_domain(raw) -> tuple[str | None, str | None, str | None]:
    """Any URL-ish string -> (registrable_domain, label, suffix) or (None,)*3."""
    if not isinstance(raw, str):
        return None, None, None
    s = fold(raw.strip().lower())
    s = re.sub(r"^[^a-z0-9]+", "", s)                     # leading junk: "/www.x.ro"
    s = re.sub(r"^(https?|ftp)://", "", s)
    s = re.sub(r"^www\d*\.", "", s)
    s = s.split("/")[0].split("?")[0].split("#")[0].split("@")[-1].split(":")[0]
    if "." not in s:
        return None, None, None
    e = EXTRACT(s)
    if not e.domain or not e.suffix:
        return None, None, None
    return f"{e.domain}.{e.suffix}", e.domain, e.suffix


def strip_label_legal(label: str) -> str:
    for t in LABEL_TAIL_LEGAL:
        if label.endswith(t) and len(label) - len(t) >= 4:
            return label[: -len(t)]
    return label


def foreign_cc(suffix: str, country_tlds: set[str]) -> bool:
    """Is this a country-code TLD belonging to some other country?"""
    root = suffix.split(".")[-1]
    if root not in CC_ROOTS:
        return False
    return suffix not in country_tlds and root not in {t.split(".")[-1] for t in country_tlds}


# -------------------------------------------------------------------- scoring
def similarity(label: str, variants: dict[str, float]) -> tuple[float, str]:
    """Best name match for a domain label, TLD excluded. Returns (score, kind)."""
    raw = alnum(label)
    forms = {raw, strip_label_legal(raw), re.sub(r"\d", "", raw)} - {""}
    best, kind = 0.0, "none"
    for v, w in variants.items():
        for cand in forms:
            if len(v) <= 2 and cand != v:
                continue                  # 2-letter acronyms: exact or nothing
            if cand == v:
                b, k = 1.0, "exact"
            elif cand.startswith(v):
                tail = cand[len(v):]
                r = len(v) / len(cand)
                # word-length tail = same company plus a qualifier; a 1-2 char
                # tail more often means a different company (abbot vs abbott)
                b = 0.62 + 0.36 * r if len(tail) >= 3 else 0.66 + 0.18 * r
                k = "prefix"
            elif v.startswith(cand) or cand.endswith(v) or v.endswith(cand):
                r = min(len(cand), len(v)) / max(len(cand), len(v))
                b, k = 0.58 + 0.30 * (r ** 1.5), "partial"
            elif v in cand or cand in v:
                r = min(len(cand), len(v)) / max(len(cand), len(v))
                b, k = 0.50 + 0.28 * (r ** 1.5), "contains"
            else:
                b, k = 0.68 * (fuzz.ratio(cand, v) / 100), "fuzzy"
            if b * w > best:
                best, kind = b * w, k
    return best, kind


def score(label: str, suffix: str, variants: dict[str, float], country, name_l: str):
    """(score, kind); score is None when the candidate is disqualified."""
    s, kind = similarity(label, variants)
    raw = alnum(label)
    matched = max((len(v) for v in variants if raw.startswith(v)), default=0)
    tail = raw[matched:] if matched else raw
    if any(j in tail for j in HARD_JUNK):
        return None, "disqualified"
    if any(j in tail for j in JUNK):
        s -= 0.25
    if re.search(r"\d", raw) and not re.search(r"\d", name_l):
        s -= 0.12
    cc = COUNTRY_TLD.get(country, set()) if isinstance(country, str) else set()
    if suffix in cc:
        s += 0.12                         # ccTLD matching the company's country
    elif suffix in GENERIC_TLD:
        s += 0.09                         # .com and friends
    elif cc and foreign_cc(suffix, cc):
        s -= 0.13                         # someone else's ccTLD (needs a country)
    elif suffix in RARE_TLD:
        s -= 0.05
    if suffix in EDU_TLD and any(w in name_l for w in EDU_WORDS):
        s += 0.07
    return s, kind


def candidates(row) -> tuple[dict, list[dict]]:
    """Score the row's company_url and each clearbit domain."""
    variants, primary = name_variants(row.get("company_name"))
    name = row.get("company_name")
    name_l = fold(str(name).lower()) if isinstance(name, str) else ""
    country = row.get("country")

    def mk(raw):
        d, lab, suf = parse_domain(raw)
        if not d:
            return None
        if not variants:
            return {"domain": d, "score": 0.0, "kind": "no_name"}
        s, kind = score(lab, suf, variants, country, name_l)
        return None if s is None else {"domain": d, "score": s, "kind": kind}

    url = mk(row.get("company_url"))
    cbs, seen = [], set()
    raw_cb = row.get("clearbit_domains")
    if isinstance(raw_cb, str):
        for part in re.split(r"[,;|]+", raw_cb):
            c = mk(part)
            if c and c["domain"] not in seen:
                seen.add(c["domain"])
                cbs.append(c)
    cbs.sort(key=lambda c: (-c["score"], len(c["domain"])))
    ctx = {"variants": variants, "primary": primary}
    return {"url": url, "clearbit": cbs, **ctx}, cbs


def choose(row) -> dict:
    """Apply the selection rules to one row. Returns the four new columns."""
    c, cbs = candidates(row)
    url, cb = c["url"], (cbs[0] if cbs else None)
    variants, primary = c["variants"], c["primary"]

    def done(pick, src, flag=""):
        return {
            "selected_url": pick["domain"],
            "selected_source": src,
            "match_confidence": round(min(1.0, max(0.0, pick["score"])), 3),
            "review_flag": flag,
        }

    def empty(pick=None, flag="no_candidate"):
        conf = None if pick is None else round(min(1.0, max(0.0, pick["score"])), 3)
        return {"selected_url": None, "selected_source": "none",
                "match_confidence": conf, "review_flag": flag}

    if not variants:                      # nothing to compare against
        if url:
            return {**done(url, "company_url"), "review_flag": "no_company_name",
                    "match_confidence": None}
        if cb:
            return {**done(cb, "clearbit_domains"), "review_flag": "no_company_name",
                    "match_confidence": None}
        return empty()

    if url and cb:
        if url["domain"] == cb["domain"]:
            return done(url, "both_agree")
        override = cb["score"] >= url["score"] - EPS
        if len(primary) <= SHORT_NAME and cb["kind"] != "exact":
            override = False              # IMG must not become imgur.com
        if cb["score"] < 0.40 <= url["score"]:
            override = False              # weak clearbit, perfectly usable url
        flag = "close_call" if abs(cb["score"] - url["score"]) <= EPS else ""
        win, src = (cb, "clearbit_domains") if override else (url, "company_url")
        strong = win["kind"] in ("exact", "prefix")
        if win["score"] >= (MIN_ACCEPT if strong else WEAK_ACCEPT):
            return done(win, src, flag)
        if win["score"] >= WEAK_KEEP:
            return done(win, src, "low_confidence_verify")
        return empty(win, "no_plausible_match")

    lone = url or cb
    if lone:
        src = "company_url" if url else "clearbit_domains"
        strong = lone["kind"] in ("exact", "prefix")
        if lone["score"] >= (MIN_ACCEPT if strong else WEAK_ACCEPT):
            return done(lone, src, "sole_candidate")
        if not strong and lone["score"] >= WEAK_KEEP:
            return done(lone, src, "low_confidence_verify")
        return empty(lone, "no_plausible_match")
    return empty()


# ------------------------------------------------------- optional LLM arbiter
LLM_FLAGS = ("close_call", "low_confidence_verify", "no_plausible_match")

LLM_SYSTEM = (
    "You match companies to their official website domain. You are given a "
    "company name, its location, and a numbered list of candidate domains. "
    "Pick the ONE candidate most likely to be that company's own primary "
    "website. Rules: choose only from the numbered list; never invent a "
    "domain; prefer the company's main corporate site over a regional branch, "
    "product, campaign or unrelated site; if no candidate plausibly belongs to "
    "this company, choose null. Reply with JSON only, no prose: "
    '{"choice": <number or null>, "reason": "<12 words max>"}'
)


class AzureArbiter:
    """Adjudicates only the uncertain rows via Azure OpenAI chat completions."""

    def __init__(self, cache_path: Path | None = None, timeout: int = 30, retries: int = 3):
        self.key = os.environ.get("AZURE_OPENAI_API_KEY", "").strip()
        self.endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
        self.deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini").strip()
        self.version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-05-01-preview").strip()
        if not self.key or not self.endpoint:
            raise RuntimeError(
                "AZURE_OPENAI_API_KEY / AZURE_OPENAI_ENDPOINT not set. Add them to "
                ".env or the environment, or drop --use-llm."
            )
        self.url = (f"{self.endpoint}/openai/deployments/{self.deployment}"
                    f"/chat/completions?api-version={self.version}")
        self.timeout, self.retries = timeout, retries
        self.cache_path = cache_path
        self.cache: dict[str, dict] = {}
        if cache_path and cache_path.exists():
            try:
                self.cache = json.loads(cache_path.read_text())
                LOG.info("loaded %d cached LLM decisions", len(self.cache))
            except (OSError, ValueError):
                LOG.warning("could not read cache %s, starting fresh", cache_path)
        self.calls = self.failures = 0

    # -- transport ---------------------------------------------------------
    def _post(self, payload: dict) -> dict:
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "api-key": self.key}
        last = None
        for attempt in range(self.retries):
            try:
                try:
                    import requests
                    r = requests.post(self.url, data=body, headers=headers,
                                      timeout=self.timeout)
                    if r.status_code in (429, 500, 502, 503, 504):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    r.raise_for_status()
                    return r.json()
                except ImportError:
                    import urllib.error
                    import urllib.request
                    req = urllib.request.Request(self.url, data=body, headers=headers)
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        return json.loads(resp.read())
            except Exception as exc:                      # noqa: BLE001
                last = exc
                if attempt < self.retries - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Azure OpenAI call failed: {last}")

    # -- decision ----------------------------------------------------------
    @staticmethod
    def _prompt(row, cands: list[str]) -> str:
        loc = ", ".join(
            str(row.get(f)) for f in ("city", "state", "country")
            if isinstance(row.get(f), str) and row.get(f).strip()
        )
        lines = [f"Company: {row.get('company_name')}"]
        if loc:
            lines.append(f"Location: {loc}")
        lines.append("Candidates:")
        lines += [f"{i}. {d}" for i, d in enumerate(cands, 1)]
        return "\n".join(lines)

    def decide(self, row, cands: list[str]) -> tuple[str | None, str]:
        """Return (chosen_domain_or_None, reason)."""
        prompt = self._prompt(row, cands)
        key = str(hash((self.deployment, prompt)))
        if key in self.cache:
            hit = self.cache[key]
            return hit.get("domain"), hit.get("reason", "cached")
        payload = {
            "messages": [{"role": "system", "content": LLM_SYSTEM},
                         {"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 80,
            "response_format": {"type": "json_object"},
        }
        data = self._post(payload)
        self.calls += 1
        text = data["choices"][0]["message"]["content"]
        parsed = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()).strip())
        choice, reason = parsed.get("choice"), str(parsed.get("reason", ""))[:120]
        domain = None
        if isinstance(choice, (int, float)) and 1 <= int(choice) <= len(cands):
            domain = cands[int(choice) - 1]              # never trust free text
        self.cache[key] = {"domain": domain, "reason": reason}
        return domain, reason

    def save(self) -> None:
        if self.cache_path:
            try:
                self.cache_path.write_text(json.dumps(self.cache))
            except OSError as exc:
                LOG.warning("could not write cache: %s", exc)


def arbitrate(df: pd.DataFrame, arbiter: AzureArbiter, workers: int, cap: int) -> pd.DataFrame:
    """Send only flagged rows to the LLM; heuristic result stands otherwise."""
    df = df.copy()
    df["heuristic_url"] = df["selected_url"]
    df["llm_reason"] = None

    targets = df.index[df["review_flag"].isin(LLM_FLAGS)].tolist()[:cap]
    if not targets:
        LOG.info("no rows needed LLM adjudication")
        return df

    def work(i):
        row = df.loc[i]
        _, cbs = candidates(row)
        cands, seen = [], set()
        for c in ([_ for _ in [candidates(row)[0]["url"]] if _] + cbs):
            if c["domain"] not in seen:
                seen.add(c["domain"])
                cands.append(c["domain"])
        if not cands:
            return i, None, None
        try:
            return i, *arbiter.decide(row, cands)
        except Exception as exc:                          # noqa: BLE001
            arbiter.failures += 1
            LOG.debug("row %s LLM failed: %s", i, exc)
            return i, None, None

    LOG.info("sending %d uncertain rows to %s", len(targets), arbiter.deployment)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, domain, reason in pool.map(work, targets):
            if domain is None:
                continue
            prev = df.at[i, "selected_url"]
            df.at[i, "selected_url"] = domain
            df.at[i, "llm_reason"] = reason
            df.at[i, "review_flag"] = f"llm_{df.at[i, 'review_flag']}"
            if domain != prev:
                df.at[i, "selected_source"] = "llm"
    arbiter.save()
    changed = (df["selected_url"].fillna("") != df["heuristic_url"].fillna("")).sum()
    LOG.info("LLM calls %d, failures %d, rows changed %d",
             arbiter.calls, arbiter.failures, changed)
    if arbiter.failures:
        LOG.warning("%d rows could not be adjudicated; heuristic result kept",
                    arbiter.failures)
    return df


# ---------------------------------------------------------------- excel output
METHOD_ROWS = [
    ("How selected_url was populated", ""),
    ("", ""),
    ("Purpose", "One domain per row, chosen by comparing company_name against company_url and clearbit_domains."),
    ("Method", "Deterministic string matching. No live domain checks and no verification that the site resolves."),
    ("Output format", "Bare registrable domain, lower case; scheme, www. and path removed (www.dofasco.ca/en -> dofasco.ca)."),
    ("", ""),
    ("Selection rules", ""),
    ("1", "The name is normalised: accents folded, legal forms (Ltd, Inc, GmbH, SpA) and corporate words (Group, Holdings, International) removed, plus acronym and bracketed-abbreviation variants."),
    ("2", "Each candidate is scored on name match, country vs top-level domain fit, digits or extra words in the domain, and whether it looks like a microsite rather than a main site."),
    ("3", f"Where the two sources differ by {EPS} or less, the clearbit_domains value is taken."),
    ("4", "Where only one source has a value, it is used if the name match is credible."),
    ("5", "Where nothing credible matches, the cell is left empty rather than guessed."),
    ("", ""),
    ("Guards", ""),
    ("Short / acronym names", f"For names of {SHORT_NAME} characters or fewer, clearbit only overrides company_url on an exact match (stops IMG -> imgur.com)."),
    ("Non-corporate domains", "Domains containing abuse, scam, complaint, lawsuit, christmas and similar are disqualified."),
    ("Foreign country domains", "A country-code domain not matching the company's country is penalised, but only where the country is known."),
    ("Padded domains", "A domain that is the name plus extra words scores below a clean match, so branch and campaign sites lose to the main site."),
    ("", ""),
    ("review_flag values", ""),
    ("(blank)", "Both sources present, one clearly better."),
    ("both_agree (source)", "Both sources resolved to the same domain - highest confidence."),
    ("close_call", f"The sources scored within {EPS}; clearbit was taken per the tie rule. Spot check."),
    ("sole_candidate", "Only one source had a value and it passed the credibility bar."),
    ("low_confidence_verify", "Only a weak name match was available. Kept, but verify."),
    ("no_plausible_match", "A value existed but did not credibly match the name, so the cell was left empty."),
    ("no_candidate", "Both source fields were empty."),
    ("no_company_name", "No name to compare against; the available value was carried across as-is."),
    ("llm_*", "Row was adjudicated by the LLM pass; the prefix keeps the original heuristic flag."),
    ("", ""),
    ("match_confidence", "Score of the chosen domain (0-1). String and country fit only - not evidence the domain resolves or is the live site."),
    ("", ""),
    ("Assumptions and limits", ""),
    ("", "Domains were not tested for reachability. clearbit_domains was assumed more likely to resolve, but this was not verified."),
    ("", "Multi-entity groups are ambiguous: a national subsidiary and a global parent can both be defensible."),
    ("", "Values are machine-generated inferences, not retrieved facts. Human review is required before use in any editorial, research or client-facing deliverable."),
    ("", "The helper columns can be deleted if only selected_url is needed."),
]
HEAD_BOLD = {
    "How selected_url was populated", "Selection rules", "Guards",
    "review_flag values", "Assumptions and limits",
}
WIDTHS = {
    "unique_id": 10, "company_name": 38, "street": 24, "city": 16, "zip": 14,
    "state": 18, "country": 16, "company_url": 30, "company_phone": 18,
    "_status": 16, "_filled": 14, "_sources": 12, "_confidence": 12,
    "_flags": 12, "clearbit_domains": 42, "selected_url": 28,
    "selected_source": 17, "match_confidence": 15, "review_flag": 21,
    "heuristic_url": 26, "llm_reason": 34,
}


def write_workbook(df: pd.DataFrame, path: Path, font: str = "Arial") -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cols = list(df.columns)
    new = set(NEW_COLUMNS) | {"heuristic_url", "llm_reason"}
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(cols)
    for i, c in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(name=font, size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2E75B6" if c in new else "1F3864")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=Side(style="thin", color="BFBFBF"))

    for rec in df.itertuples(index=False):
        ws.append(["" if pd.isna(v) else v for v in rec])

    sel = cols.index("selected_url") + 1
    conf = cols.index("match_confidence") + 1
    fill = PatternFill("solid", fgColor="DDEBF7")
    for r in range(2, ws.max_row + 1):
        for cix in range(1, len(cols) + 1):
            cell = ws.cell(row=r, column=cix)
            cell.font = Font(name=font, size=10, bold=cix == sel)
            cell.alignment = Alignment(vertical="top")
            if cix == sel:
                cell.fill = fill
        ws.cell(row=r, column=conf).number_format = "0.000"

    for i, c in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = WIDTHS.get(c, 16)
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{ws.max_row}"
    ws.row_dimensions[1].height = 30

    ms = wb.create_sheet("Method & Flags")
    for a, b in METHOD_ROWS:
        ms.append([a, b])
    for r in range(1, ms.max_row + 1):
        a, b = ms.cell(row=r, column=1), ms.cell(row=r, column=2)
        bold = (a.value or "") in HEAD_BOLD
        a.font = Font(name=font, size=11 if bold else 10, bold=bold or not b.value)
        b.font = Font(name=font, size=10)
        for cell in (a, b):
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    ms.column_dimensions["A"].width = 32
    ms.column_dimensions["B"].width = 118
    wb.save(path)


# ------------------------------------------------------------------- pipeline
def load_env(path: Path | None) -> None:
    """Read KEY=VALUE lines from a .env without overwriting real env vars."""
    for p in ([path] if path else [Path(".env"), Path(__file__).with_name(".env")]):
        if p and p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            LOG.debug("loaded env from %s", p)
            return


def process(src: Path, outdir: Path, arbiter: AzureArbiter | None,
            workers: int, cap: int, review_csv: bool) -> pd.DataFrame:
    LOG.info("reading %s", src.name)
    df = pd.read_excel(src)
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise SystemExit(f"{src.name}: missing required column(s): {', '.join(missing)}")
    for c in NEW_COLUMNS:
        if c in df.columns:
            LOG.warning("%s: overwriting existing column %s", src.name, c)
            df = df.drop(columns=[c])

    res = pd.DataFrame(list(df.apply(choose, axis=1)), index=df.index)
    out = pd.concat([df, res[list(NEW_COLUMNS)]], axis=1)
    if arbiter is not None:
        out = arbitrate(out, arbiter, workers, cap)

    # Replace company_url with selected_url
    out["company_url"] = out["selected_url"]

    outdir.mkdir(parents=True, exist_ok=True)
    dest = outdir / f"{src.stem}_selected.xlsx"
    write_workbook(out, dest)

    filled = int(out["selected_url"].notna().sum())
    counts = out["selected_source"].value_counts()
    flags = out["review_flag"].value_counts()
    LOG.info("%s -> %s", src.name, dest.name)
    LOG.info("  filled %d / %d  (agree %d, url %d, clearbit %d, llm %d, empty %d)",
             filled, len(out), counts.get("both_agree", 0), counts.get("company_url", 0),
             counts.get("clearbit_domains", 0), counts.get("llm", 0), counts.get("none", 0))
    LOG.info("  to review %d  (close_call %d, low_confidence %d, emptied %d)",
             int(flags.get("close_call", 0) + flags.get("low_confidence_verify", 0)),
             int(flags.get("close_call", 0)), int(flags.get("low_confidence_verify", 0)),
             int(flags.get("no_plausible_match", 0)))

    if review_csv:
        keep = out["review_flag"].isin(LLM_FLAGS) | out["review_flag"].str.startswith(
            "llm_", na=False)
        cols = [c for c in ("unique_id", "company_name", "country", "company_url",
                            "clearbit_domains", "selected_url", "selected_source",
                            "match_confidence", "review_flag", "heuristic_url",
                            "llm_reason") if c in out.columns]
        rpath = outdir / f"{src.stem}_review.csv"
        out.loc[keep, cols].to_csv(rpath, index=False)
        LOG.info("  review queue -> %s (%d rows)", rpath.name, int(keep.sum()))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Populate a selected_url column from company_url and clearbit_domains.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="input .xlsx path(s); globs allowed")
    ap.add_argument("--outdir", default="./output", type=Path, help="output directory")
    ap.add_argument("--use-llm", action="store_true",
                    help="adjudicate flagged rows with Azure OpenAI (sends data off-box)")
    ap.add_argument("--workers", type=int, default=4, help="parallel LLM requests")
    ap.add_argument("--max-llm-calls", type=int, default=2000,
                    help="per-file cap on LLM requests")
    ap.add_argument("--cache", default="llm_cache.json", type=Path,
                    help="LLM decision cache (reused across runs)")
    ap.add_argument("--env-file", type=Path, default=None, help="path to a .env")
    ap.add_argument("--review-csv", action="store_true",
                    help="also write a CSV of rows needing human review")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    paths: list[Path] = []
    for pattern in args.inputs:
        hits = [Path(p) for p in sorted(glob.glob(pattern))] or (
            [Path(pattern)] if Path(pattern).exists() else [])
        if not hits:
            LOG.error("no such file: %s", pattern)
            return 2
        paths += hits

    arbiter = None
    if args.use_llm:
        load_env(args.env_file)
        try:
            arbiter = AzureArbiter(cache_path=args.cache)
        except RuntimeError as exc:
            LOG.error("%s", exc)
            return 2
        LOG.warning("LLM pass enabled: company names and locations will be sent "
                    "to Azure OpenAI (%s)", arbiter.deployment)

    for p in paths:
        process(p, args.outdir, arbiter, args.workers, args.max_llm_calls,
                args.review_csv)
    LOG.info("done: %d file(s)", len(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
