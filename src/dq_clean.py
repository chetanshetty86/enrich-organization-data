r"""Data-quality correction pass. Run this BEFORE the address filler.

This is a deliberate pre-pass, not part of the enrichment pipeline. The filler
(`pipeline.py`/`matcher.py`) is built on a fill-only-if-empty guarantee and never
touches a value the input provided. Repairing input cells inside it would blur
the given-vs-inferred distinction that `_sources`/`_confidence` exist to record.
So cleaning happens here, once, and writes its own audit trail.

Two rules, mirroring the filler's guardrails:

  1. FIX only what is deterministically safe -- encoding hygiene, whitespace,
     sentinels, punctuation, suffix presentation, casing of shouted names.
  2. FLAG anything judgement-dependent -- irrecoverable character loss, a value
     sitting in the wrong column, a trailing office location in a firm name.
     Flagged cells are cleaned but never reinterpreted; a human decides.

Why the split matters here: the source is a firmographics extract of ~875k real
law firms and companies. A naive "fix the mojibake" pass is actively destructive
on this data -- 36k cells legitimately contain accented Latin characters
(Portuguese, Spanish, Turkish, Icelandic, Welsh) and only a handful are genuinely
corrupt. Likewise `Limited` -> `Ltd` rewrites a legal entity name, so suffix
handling normalises presentation (`LTD.` -> `Ltd`) and records the family in a
separate column rather than collapsing variants in place.

Anything the pass recovers is then promoted into the core columns, still under
fill-only-if-empty: an office city trailing a firm name becomes `city`, a domain
pulled out of a name becomes `company_url`, a corporate email host becomes
`company_url` when nothing better exists. Promotions that are inferences rather
than corrections are flagged as such.

The delivered workbook carries only the nine columns the downstream pipeline
reads, and `company_name` holds the BARE firm name -- legal suffix and trailing
office location removed -- so that "Acme Ltd", "Acme Limited" and
"Acme LLP, Chicago" reduce to comparable values. The full name with its suffix
is preserved in the source file, in `--wide` output and in the issues CSV.

The audit trail lives in two companion files rather than extra columns:
`_dq_issues.csv` lists every flag with its original and cleaned value, and
`_dq_summary.json` counts every action and flag. Use `--wide` to get both name
forms plus the derived and `*_raw` columns in the workbook as well. Nothing here
is publication-ready without human review.

Column headers are also canonicalised to the lowercase names `config.py` expects
(`Company Name` -> `company_name`), so the output feeds `run.py` directly.

Run (from the project root):
    python -m src.dq_clean --input "data/processed/MP Firmographics Aug 27.xlsx"
    python -m src.dq_clean --input <file> --limit 5000 --format csv
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from rapidfuzz import fuzz

from .config import is_missing_text

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Canonical columns (match config.py so the output feeds run.py unchanged)
# --------------------------------------------------------------------------

COL_ID = "unique_id"
COL_NAME = "company_name"
COL_STREET = "street"
COL_CITY = "city"
COL_ZIP = "zip"
COL_STATE = "state"
COL_COUNTRY = "country"
COL_URL = "company_url"
COL_PHONE = "company_phone"

# The bare firm name, suffix and office location removed. Delivered alongside
# the nine source columns because it is the only form that compares reliably
# across "Acme Ltd" / "Acme Limited" / "Acme LLP, Chicago".
COL_NAME_BASE = "company_name_base"

# What the delivered workbook carries. The bare firm name ships in the
# company_name position: the full name with its legal suffix is still computed
# internally -- the suffix matcher, the trailing-location logic and the duplicate
# check all rely on it -- but it is not emitted here. It stays available in
# --wide output, in the issues CSV and in the source file.
CORE_COLUMNS = [
    COL_ID,
    COL_NAME_BASE,
    COL_STREET,
    COL_CITY,
    COL_ZIP,
    COL_STATE,
    COL_COUNTRY,
    COL_URL,
    COL_PHONE,
]
# Internal key -> header written to the delivered file.
SLIM_HEADERS = {COL_NAME_BASE: COL_NAME}
# The columns that exist in the source. These drive input validation, the *_raw
# audit columns and the changed-cell counters, so the derived base is excluded:
# demanding it from the input would reject the very file this pass reads.
TEXT_COLUMNS = [
    COL_NAME,
    COL_STREET,
    COL_CITY,
    COL_ZIP,
    COL_STATE,
    COL_COUNTRY,
    COL_URL,
    COL_PHONE,
]
SOURCE_COLUMNS = [COL_ID, *TEXT_COLUMNS]

# Accepted header spellings -> canonical name. Matched after lowercasing and
# squashing non-alphanumerics, so "Company Name"/"company_name"/"COMPANY-NAME"
# all land on the same key.
HEADER_ALIASES: dict[str, str] = {
    "uniqueid": COL_ID,
    "id": COL_ID,
    "companyname": COL_NAME,
    "company": COL_NAME,
    "firmname": COL_NAME,
    "name": COL_NAME,
    "street": COL_STREET,
    "address": COL_STREET,
    "address1": COL_STREET,
    "streetaddress": COL_STREET,
    "city": COL_CITY,
    "town": COL_CITY,
    "zip": COL_ZIP,
    "zipcode": COL_ZIP,
    "postcode": COL_ZIP,
    "postalcode": COL_ZIP,
    "state": COL_STATE,
    "region": COL_STATE,
    "province": COL_STATE,
    "county": COL_STATE,
    "country": COL_COUNTRY,
    "companyurl": COL_URL,
    "url": COL_URL,
    "website": COL_URL,
    "web": COL_URL,
    "companyphone": COL_PHONE,
    "phone": COL_PHONE,
    "telephone": COL_PHONE,
    "tel": COL_PHONE,
}

DERIVED_COLUMNS = [
    "company_name_suffix",
    "company_name_suffix_family",
    "company_name_alias",
    "company_name_location_hint",
    "company_domain",
    "company_email",
    "company_phone_extra",
    "country_iso2",
    "state_from_zip",
]
META_COLUMNS = ["_dq_severity", "_dq_changed", "_dq_actions", "_dq_flags"]

# --------------------------------------------------------------------------
# Sentinels and junk
# --------------------------------------------------------------------------

# The sentinel vocabulary now lives in config.SENTINELS so that the filler's
# is_empty() and this pass agree on what "missing" means. They previously kept
# separate lists and the filler's omitted "Undefined".


def is_sentinel(value: str) -> bool:
    """True if the value is a placeholder rather than data."""
    return is_missing_text(value)


# --------------------------------------------------------------------------
# Character-level hygiene
# --------------------------------------------------------------------------

# Deleted outright: zero-width and formatting characters that survive Excel
# round-trips and silently break equality checks and geocoder queries.
DELETE_CHARS = {
    0x00AD,  # SOFT HYPHEN     -> "goerling-\xadacker.com"
    0x200B,  # ZERO WIDTH SPACE
    0x200C,
    0x200D,
    0x200E,  # LEFT-TO-RIGHT MARK
    0x200F,
    0x2060,  # WORD JOINER
    0xFEFF,  # BOM             -> "﻿704.335.2735"
}
# Collapsed to a plain space.
SPACE_CHARS = {
    0x00A0,  # NO-BREAK SPACE
    0x1680,
    0x2000,
    0x2001,
    0x2002,
    0x2003,
    0x2004,
    0x2005,
    0x2006,
    0x2007,
    0x2008,
    0x2009,
    0x200A,
    0x202F,
    0x205F,
    0x3000,  # IDEOGRAPHIC SPACE
    0x2028,  # LINE SEPARATOR  -> "Suite 940 "
    0x2029,
    0x0009,
    0x000A,
    0x000B,
    0x000C,
    0x000D,
}
# Typographic forms -> ASCII. Keeps downstream matching and URL handling sane.
PUNCT_MAP = {
    0x2018: "'",
    0x2019: "'",  # RIGHT SINGLE QUOTATION MARK (3.1k cells)
    0x201A: "'",
    0x201B: "'",
    0x2032: "'",
    0x00B4: "'",
    0x02BC: "'",
    0x201C: '"',
    0x201D: '"',
    0x201E: '"',
    0x2033: '"',
    0x2010: "-",
    0x2011: "-",
    0x2012: "-",
    0x2013: "-",  # EN DASH (3.3k cells)
    0x2014: "-",
    0x2015: "-",
    0x2212: "-",
    0x2026: "...",
    0x2044: "/",
    0x00AB: '"',
    0x00BB: '"',
}

_TRANSLATION: dict[int, str | None] = {}
for _cp in DELETE_CHARS:
    _TRANSLATION[_cp] = None
for _cp in SPACE_CHARS:
    _TRANSLATION[_cp] = " "
_TRANSLATION.update(PUNCT_MAP)
# Fullwidth ASCII (U+FF01-U+FF5E) -> halfwidth. Targeted instead of NFKC so
# that CJK text, the masculine ordinal (5o vs 5º) and the degree sign
# survive untouched -- NFKC would flatten all three.
for _cp in range(0xFF01, 0xFF5F):
    _TRANSLATION[_cp] = chr(_cp - 0xFEE0)

# Control characters, excluding the whitespace already mapped above.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
MULTISPACE_RE = re.compile(r"\s{2,}")
# Repeated separators: ",," ".." "--" "//". `://` is protected before this runs.
DUP_PUNCT_RE = re.compile(r"([,.;:&/\\|\-])\1+")
# Punctuation stranded at a cell's edges (",," on "111 Cashel Street,,").
EDGE_PUNCT_RE = re.compile(r"^[\s,;:.\-/\\|&]+|[\s,;:\-/\\|&]+$")
HTML_ENTITY_RE = re.compile(r"&(?:[a-z]+|#\d+|#x[0-9a-f]+);", re.I)

# The replacement character U+FFFD: information was destroyed upstream and is
# unrecoverable, so flag it. "Gro\ufffder Grasbrook" cannot be restored to
# "Gro\u00dfer" without guessing, and guessing is how bad data gets published.
REPLACEMENT_RE = re.compile("\ufffd")
# A "?" wedged inside a word: an accented letter lost to a lossy codepage
# ("Wa?y Jagiello?skie" for "Wa\u0142y Jagiello\u0144skie", "n?4" for "n\u00ba4").
LOSSY_QMARK_RE = re.compile(r"(?<=[A-Za-z])\?(?=[A-Za-z0-9])")
# Classic UTF-8-decoded-as-Latin-1 signatures. Deliberately NARROW, because the
# obvious pattern is wrong on this data: "S\u00c3O PAULO", "AVALIA\u00c7\u00c3O" and
# "K\u00c2ZIM" are all CORRECT Portuguese and Turkish. Only a capital
# A-tilde/A-circumflex followed by a Latin-1 *supplement* character is a real
# mojibake signature; followed by an ASCII letter it is ordinary accented text.
# Matching the loose pattern would "fix" 36k legitimately accented cells.
MOJIBAKE_RE = re.compile(
    "[\u00c3\u00c2\u00c5\u00d0\u00d1][\u0080-\u00bf]"
    "|\u00e2\u0080[\u0080-\u00bf\u2019\u201c\u201d]"
)

URL_IN_TEXT_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

# --------------------------------------------------------------------------
# Legal entity suffixes
# --------------------------------------------------------------------------

# Key: suffix with case folded and dots/spaces removed.
# Value: (canonical presentation, family).
# The family is what makes "Acme Limited" and "Acme Ltd" comparable downstream;
# the canonical presentation is only ever a casing/punctuation correction, so no
# firm's legal name is rewritten into a different form.
SUFFIX_CANON: dict[str, tuple[str, str]] = {
    "llp": ("LLP", "LLP"),
    "lllp": ("LLLP", "LLP"),
    "pllc": ("PLLC", "LLC"),
    "llc": ("LLC", "LLC"),
    "lc": ("LC", "LLC"),
    "ltd": ("Ltd", "LTD"),
    "limited": ("Limited", "LTD"),
    "ltda": ("Ltda", "LTD"),
    "inc": ("Inc.", "INC"),
    "incorporated": ("Incorporated", "INC"),
    "corp": ("Corp.", "CORP"),
    "corporation": ("Corporation", "CORP"),
    "co": ("Co.", "CO"),
    "company": ("Company", "CO"),
    "plc": ("PLC", "PLC"),
    "gmbh": ("GmbH", "GMBH"),
    "mbh": ("mbH", "GMBH"),
    "gmbhcokg": ("GmbH & Co. KG", "GMBHCOKG"),
    "ug": ("UG", "GMBH"),
    "ag": ("AG", "AG"),
    "kg": ("KG", "KG"),
    "kgaa": ("KGaA", "KG"),
    "ohg": ("OHG", "OHG"),
    "eg": ("eG", "EG"),
    "sa": ("S.A.", "SA"),
    "sas": ("SAS", "SAS"),
    "sasu": ("SASU", "SAS"),
    "sarl": ("SARL", "SARL"),
    "eurl": ("EURL", "SARL"),
    "scp": ("SCP", "SCP"),
    "sc": ("S.C.", "SC"),
    "sce": ("S.C.E.", "SC"),
    "aarpi": ("AARPI", "AARPI"),
    "selas": ("SELAS", "SELAS"),
    "selarl": ("SELARL", "SELARL"),
    "spa": ("S.p.A.", "SPA"),
    "srl": ("S.r.l.", "SRL"),
    "srls": ("S.r.l.s.", "SRL"),
    "sl": ("S.L.", "SL"),
    "slp": ("S.L.P.", "SL"),
    "slu": ("S.L.U.", "SL"),
    "sp": ("S.p.", "SP"),
    "spzoo": ("Sp. z o.o.", "SPZOO"),
    "sro": ("s.r.o.", "SRO"),
    "as": ("AS", "AS"),
    "ab": ("AB", "AB"),
    "oy": ("Oy", "OY"),
    "oyj": ("Oyj", "OY"),
    "aps": ("ApS", "APS"),
    "bv": ("B.V.", "BV"),
    "nv": ("N.V.", "NV"),
    "cv": ("C.V.", "CV"),
    "cvba": ("CVBA", "CV"),
    "bvba": ("BVBA", "BV"),
    "pty": ("Pty", "PTY"),
    "ptyltd": ("Pty Ltd", "PTY"),
    "pte": ("Pte", "PTE"),
    "pteltd": ("Pte Ltd", "PTE"),
    "pc": ("P.C.", "PC"),
    "pa": ("P.A.", "PA"),
    "chtd": ("Chtd.", "CHTD"),
    "chartered": ("Chartered", "CHTD"),
    "apc": ("APC", "APC"),
    "aps_law": ("APS", "APS"),
    "lp": ("L.P.", "LP"),
    "lllc": ("LLLC", "LLC"),
    "kk": ("K.K.", "KK"),
    "gk": ("G.K.", "GK"),
    "ky": ("Ky", "KY"),
    "doo": ("d.o.o.", "DOO"),
    "dd": ("d.d.", "DD"),
    "zrt": ("Zrt.", "ZRT"),
    "kft": ("Kft.", "KFT"),
    "bt": ("Bt.", "BT"),
    "ad": ("AD", "AD"),
    "ood": ("OOD", "OOD"),
    "eood": ("EOOD", "OOD"),
    "sagl": ("SAGL", "SA"),
    "sapi": ("S.A.P.I.", "SA"),
    "sab": ("S.A.B.", "SA"),
    "sacv": ("S.A. de C.V.", "SA"),
    "eirl": ("EIRL", "EIRL"),
    "eireli": ("EIRELI", "EIRELI"),
    "spc": ("SPC", "SPC"),
    "psc": ("PSC", "PSC"),
    "wll": ("WLL", "WLL"),
    "fzco": ("FZCO", "FZCO"),
    "fzllc": ("FZ-LLC", "LLC"),
    "jsc": ("JSC", "JSC"),
    "ojsc": ("OJSC", "JSC"),
    "cjsc": ("CJSC", "JSC"),
    "pjsc": ("PJSC", "JSC"),
    "sdnbhd": ("Sdn Bhd", "SDNBHD"),
    "bhd": ("Bhd", "SDNBHD"),
    "tbk": ("Tbk", "TBK"),
    "pt": ("PT", "PT"),
    "oao": ("OAO", "JSC"),
    "zao": ("ZAO", "JSC"),
    "ooo": ("OOO", "OOO"),
    # Forms found only by auditing what leaked into the city column.
    "lda": ("Lda.", "LDA"),
    "uab": ("UAB", "UAB"),
    "na": ("N.A.", "NA"),
    "sadecv": ("S.A. de C.V.", "SADECV"),
    "sderldecv": ("S. de R.L. de C.V.", "SDERL"),
    "sderl": ("S. de R.L.", "SDERL"),
    "sapidecv": ("S.A.P.I. de C.V.", "SAPI"),
    "sabdecv": ("S.A.B. de C.V.", "SAB"),
    "scdecv": ("S.C. de C.V.", "SC"),
    "oyab": ("Oy Ab", "OY"),
    "kda": ("K/S", "KS"),
    "ks": ("K/S", "KS"),
    "sende": ("SENC", "SENC"),
    "senc": ("SENC", "SENC"),
}

# Trailing suffix, optionally repeated (", Inc." / " Pty Ltd" / " GmbH & Co. KG").
# Order matters and is hand-written, not sorted: multi-word forms must be tried
# before the dotted form, which must be tried before a bare word, or
# "GmbH & Co. KG" gets chopped at "KG".
_SUFFIX_ALTS = "|".join(
    (
        r"S\.?\s?A\.?\s?de\s?C\.?\s?V\.?",
        r"GmbH\s?&\s?Co\.?\s?KG",
        r"Sp\.?\s?z\s?o\.?\s?o\.?",
        r"Sdn\.?\s?Bhd\.?",
        r"Pty\.?\s?Ltd\.?",
        r"Pte\.?\s?Ltd\.?",
        r"[A-Za-z]{1,2}(?:\.\s?[A-Za-z]{1,2}){1,3}\.?",
        r"[A-Za-z]{2,12}",
    )
)
TRAILING_SUFFIX_RE = re.compile(
    r"(?:[\s,]+(?P<suffix>" + _SUFFIX_ALTS + r"))\.?\s*$",
)

# --------------------------------------------------------------------------
# Casing
# --------------------------------------------------------------------------

# Lowercased inside a name but never at the start. Multilingual because the
# data is: "Lapa Goes e Goes Advogados", "Bufete de Abogados".
PARTICLES: frozenset[str] = frozenset(
    {
        "a",
        "al",
        "and",
        "as",
        "at",
        "da",
        "das",
        "de",
        "del",
        "della",
        "delle",
        "der",
        "des",
        "di",
        "do",
        "dos",
        "du",
        "e",
        "el",
        "en",
        "et",
        "för",
        "for",
        "i",
        "in",
        "la",
        "las",
        "le",
        "les",
        "lo",
        "los",
        "na",
        "no",
        "of",
        "och",
        "on",
        "op",
        "or",
        "per",
        "s",
        "sur",
        "te",
        "ten",
        "ter",
        "the",
        "til",
        "to",
        "und",
        "van",
        "von",
        "voor",
        "y",
        "zu",
    }
)
ROMAN_RE = re.compile(
    r"^(?=[MDCLXVI]+$)M*(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
VOWEL_RE = re.compile(r"[AEIOUYÀ-ÿ]", re.I)
HAS_DIGIT_RE = re.compile(r"\d")
# A run of four or more consonants is unpronounceable, so the token is an
# initialism rather than a word: "DGFLA", "BFBM" and "KPMG" are left as they
# are, while "BEST", "WALLESS" and "FLANAGAN" get recased. Vowel counting
# cannot separate these -- DGFLA has 1 vowel in 5 characters, WALLESS 2 in 7.
# Known limitation: Germanic clusters ("SCHMIDT", "SCHJODT") trip the rule and
# stay shouted. That is the safe direction to fail -- the value is preserved
# verbatim, and the absence of a recasing action in _dq_actions says so.
CONSONANT_RUN_RE = re.compile(r"[BCDFGHJKLMNPQRSTVWXZ]{4,}")

# Words that are correct in lowercase or mixed case and must survive title-casing.
CASE_LITERALS = {
    "gmbh": "GmbH",
    "mbh": "mbH",
    "kgaa": "KGaA",
    "aps": "ApS",
    "oyj": "Oyj",
    "oy": "Oy",
    "ltda": "Ltda",
    "pty": "Pty",
    "pte": "Pte",
    "bhd": "Bhd",
    "sdn": "Sdn",
}

# --------------------------------------------------------------------------
# Geography
# --------------------------------------------------------------------------

# Variant -> (canonical name, ISO 3166-1 alpha-2). Covers the observed values;
# anything unmapped is flagged `country_unmapped` and left as-is rather than
# guessed at.
COUNTRY_CANON: dict[str, tuple[str, str]] = {
    "usa": ("United States", "US"),
    "us": ("United States", "US"),
    "u.s.": ("United States", "US"),
    "u.s.a.": ("United States", "US"),
    "united states": ("United States", "US"),
    "united states of america": ("United States", "US"),
    "america": ("United States", "US"),
    "uk": ("United Kingdom", "GB"),
    "u.k.": ("United Kingdom", "GB"),
    "united kingdom": ("United Kingdom", "GB"),
    "great britain": ("United Kingdom", "GB"),
    "england": ("United Kingdom", "GB"),
    "scotland": ("United Kingdom", "GB"),
    "wales": ("United Kingdom", "GB"),
    "northern ireland": ("United Kingdom", "GB"),
    "uae": ("United Arab Emirates", "AE"),
    "united arab emirates": ("United Arab Emirates", "AE"),
    "china": ("China", "CN"),
    "prc": ("China", "CN"),
    "hong kong": ("Hong Kong", "HK"),
    "hong kong sar": ("Hong Kong", "HK"),
    "macau": ("Macao", "MO"),
    "macao": ("Macao", "MO"),
    "taiwan": ("Taiwan", "TW"),
    "south korea": ("South Korea", "KR"),
    "korea": ("South Korea", "KR"),
    "republic of korea": ("South Korea", "KR"),
    "north korea": ("North Korea", "KP"),
    "russia": ("Russia", "RU"),
    "russian federation": ("Russia", "RU"),
    "brazil": ("Brazil", "BR"),
    "brasil": ("Brazil", "BR"),
    "germany": ("Germany", "DE"),
    "deutschland": ("Germany", "DE"),
    "france": ("France", "FR"),
    "canada": ("Canada", "CA"),
    "spain": ("Spain", "ES"),
    "españa": ("Spain", "ES"),
    "espana": ("Spain", "ES"),
    "australia": ("Australia", "AU"),
    "italy": ("Italy", "IT"),
    "italia": ("Italy", "IT"),
    "india": ("India", "IN"),
    "chile": ("Chile", "CL"),
    "netherlands": ("Netherlands", "NL"),
    "the netherlands": ("Netherlands", "NL"),
    "holland": ("Netherlands", "NL"),
    "mexico": ("Mexico", "MX"),
    "méxico": ("Mexico", "MX"),
    "poland": ("Poland", "PL"),
    "polska": ("Poland", "PL"),
    "singapore": ("Singapore", "SG"),
    "israel": ("Israel", "IL"),
    "switzerland": ("Switzerland", "CH"),
    "suisse": ("Switzerland", "CH"),
    "schweiz": ("Switzerland", "CH"),
    "colombia": ("Colombia", "CO"),
    "belgium": ("Belgium", "BE"),
    "belgique": ("Belgium", "BE"),
    "portugal": ("Portugal", "PT"),
    "sweden": ("Sweden", "SE"),
    "sverige": ("Sweden", "SE"),
    "peru": ("Peru", "PE"),
    "perú": ("Peru", "PE"),
    "norway": ("Norway", "NO"),
    "norge": ("Norway", "NO"),
    "austria": ("Austria", "AT"),
    "österreich": ("Austria", "AT"),
    "ireland": ("Ireland", "IE"),
    "republic of ireland": ("Ireland", "IE"),
    "eire": ("Ireland", "IE"),
    "turkey": ("Turkey", "TR"),
    "türkiye": ("Turkey", "TR"),
    "turkiye": ("Turkey", "TR"),
    "denmark": ("Denmark", "DK"),
    "danmark": ("Denmark", "DK"),
    "south africa": ("South Africa", "ZA"),
    "czech republic": ("Czechia", "CZ"),
    "czechia": ("Czechia", "CZ"),
    "argentina": ("Argentina", "AR"),
    "malaysia": ("Malaysia", "MY"),
    "japan": ("Japan", "JP"),
    "romania": ("Romania", "RO"),
    "new zealand": ("New Zealand", "NZ"),
    "ecuador": ("Ecuador", "EC"),
    "finland": ("Finland", "FI"),
    "suomi": ("Finland", "FI"),
    "greece": ("Greece", "GR"),
    "hellas": ("Greece", "GR"),
    "hungary": ("Hungary", "HU"),
    "indonesia": ("Indonesia", "ID"),
    "thailand": ("Thailand", "TH"),
    "vietnam": ("Vietnam", "VN"),
    "viet nam": ("Vietnam", "VN"),
    "philippines": ("Philippines", "PH"),
    "nigeria": ("Nigeria", "NG"),
    "kenya": ("Kenya", "KE"),
    "egypt": ("Egypt", "EG"),
    "morocco": ("Morocco", "MA"),
    "saudi arabia": ("Saudi Arabia", "SA"),
    "qatar": ("Qatar", "QA"),
    "kuwait": ("Kuwait", "KW"),
    "bahrain": ("Bahrain", "BH"),
    "oman": ("Oman", "OM"),
    "jordan": ("Jordan", "JO"),
    "lebanon": ("Lebanon", "LB"),
    "pakistan": ("Pakistan", "PK"),
    "bangladesh": ("Bangladesh", "BD"),
    "sri lanka": ("Sri Lanka", "LK"),
    "ukraine": ("Ukraine", "UA"),
    "bulgaria": ("Bulgaria", "BG"),
    "croatia": ("Croatia", "HR"),
    "serbia": ("Serbia", "RS"),
    "slovenia": ("Slovenia", "SI"),
    "slovakia": ("Slovakia", "SK"),
    "lithuania": ("Lithuania", "LT"),
    "latvia": ("Latvia", "LV"),
    "estonia": ("Estonia", "EE"),
    "iceland": ("Iceland", "IS"),
    "luxembourg": ("Luxembourg", "LU"),
    "cyprus": ("Cyprus", "CY"),
    "malta": ("Malta", "MT"),
    "uruguay": ("Uruguay", "UY"),
    "paraguay": ("Paraguay", "PY"),
    "bolivia": ("Bolivia", "BO"),
    "venezuela": ("Venezuela", "VE"),
    "panama": ("Panama", "PA"),
    "costa rica": ("Costa Rica", "CR"),
    "guatemala": ("Guatemala", "GT"),
    "honduras": ("Honduras", "HN"),
    "el salvador": ("El Salvador", "SV"),
    "nicaragua": ("Nicaragua", "NI"),
    "dominican republic": ("Dominican Republic", "DO"),
    "puerto rico": ("Puerto Rico", "PR"),
    "jamaica": ("Jamaica", "JM"),
    "bermuda": ("Bermuda", "BM"),
    "cayman islands": ("Cayman Islands", "KY"),
    "british virgin islands": ("British Virgin Islands", "VG"),
    "bahamas": ("Bahamas", "BS"),
    "barbados": ("Barbados", "BB"),
    "trinidad and tobago": ("Trinidad and Tobago", "TT"),
    "guernsey": ("Guernsey", "GG"),
    "jersey": ("Jersey", "JE"),
    "isle of man": ("Isle of Man", "IM"),
    "gibraltar": ("Gibraltar", "GI"),
    "monaco": ("Monaco", "MC"),
    "liechtenstein": ("Liechtenstein", "LI"),
    "mauritius": ("Mauritius", "MU"),
    "ghana": ("Ghana", "GH"),
    "tanzania": ("Tanzania", "TZ"),
    "uganda": ("Uganda", "UG"),
    "zambia": ("Zambia", "ZM"),
    "zimbabwe": ("Zimbabwe", "ZW"),
    "botswana": ("Botswana", "BW"),
    "namibia": ("Namibia", "NA"),
    "mozambique": ("Mozambique", "MZ"),
    "angola": ("Angola", "AO"),
    "senegal": ("Senegal", "SN"),
    "ivory coast": ("Côte d'Ivoire", "CI"),
    "cote d'ivoire": ("Côte d'Ivoire", "CI"),
    "côte d'ivoire": ("Côte d'Ivoire", "CI"),
    "cameroon": ("Cameroon", "CM"),
    "ethiopia": ("Ethiopia", "ET"),
    "algeria": ("Algeria", "DZ"),
    "tunisia": ("Tunisia", "TN"),
    "libya": ("Libya", "LY"),
    "sudan": ("Sudan", "SD"),
    "iraq": ("Iraq", "IQ"),
    "iran": ("Iran", "IR"),
    "afghanistan": ("Afghanistan", "AF"),
    "kazakhstan": ("Kazakhstan", "KZ"),
    "uzbekistan": ("Uzbekistan", "UZ"),
    "azerbaijan": ("Azerbaijan", "AZ"),
    "georgia country": ("Georgia", "GE"),
    "armenia": ("Armenia", "AM"),
    "belarus": ("Belarus", "BY"),
    "moldova": ("Moldova", "MD"),
    "albania": ("Albania", "AL"),
    "north macedonia": ("North Macedonia", "MK"),
    "macedonia": ("North Macedonia", "MK"),
    "bosnia and herzegovina": ("Bosnia and Herzegovina", "BA"),
    "montenegro": ("Montenegro", "ME"),
    "kosovo": ("Kosovo", "XK"),
    "myanmar": ("Myanmar", "MM"),
    "burma": ("Myanmar", "MM"),
    "cambodia": ("Cambodia", "KH"),
    "laos": ("Laos", "LA"),
    "brunei": ("Brunei", "BN"),
    "nepal": ("Nepal", "NP"),
    "mongolia": ("Mongolia", "MN"),
    "papua new guinea": ("Papua New Guinea", "PG"),
    "fiji": ("Fiji", "FJ"),
    "curacao": ("Curaçao", "CW"),
    "curaçao": ("Curaçao", "CW"),
    "aruba": ("Aruba", "AW"),
    "greenland": ("Greenland", "GL"),
    "faroe islands": ("Faroe Islands", "FO"),
    "andorra": ("Andorra", "AD"),
    "san marino": ("San Marino", "SM"),
    "seychelles": ("Seychelles", "SC"),
    "malawi": ("Malawi", "MW"),
    "rwanda": ("Rwanda", "RW"),
    "madagascar": ("Madagascar", "MG"),
    "belize": ("Belize", "BZ"),
    "suriname": ("Suriname", "SR"),
    "guyana": ("Guyana", "GY"),
    "burundi": ("Burundi", "BI"),
    "burkina faso": ("Burkina Faso", "BF"),
    "niger": ("Niger", "NE"),
    "togo": ("Togo", "TG"),
    "benin": ("Benin", "BJ"),
    "mali": ("Mali", "ML"),
    "chad": ("Chad", "TD"),
    "sierra leone": ("Sierra Leone", "SL"),
    "liberia": ("Liberia", "LR"),
    "gambia": ("Gambia", "GM"),
    "the gambia": ("Gambia", "GM"),
    "mauritania": ("Mauritania", "MR"),
    "guinea": ("Guinea", "GN"),
    "guinea bissau": ("Guinea-Bissau", "GW"),
    "equatorial guinea": ("Equatorial Guinea", "GQ"),
    "gabon": ("Gabon", "GA"),
    "cabo verde": ("Cabo Verde", "CV"),
    "cape verde": ("Cabo Verde", "CV"),
    "syria": ("Syria", "SY"),
    "yemen": ("Yemen", "YE"),
    "somalia": ("Somalia", "SO"),
    "eritrea": ("Eritrea", "ER"),
    "djibouti": ("Djibouti", "DJ"),
    "south sudan": ("South Sudan", "SS"),
    "central african republic": ("Central African Republic", "CF"),
    "republic of the congo": ("Republic of the Congo", "CG"),
    "congo": ("Republic of the Congo", "CG"),
    "democratic republic of the congo": ("DR Congo", "CD"),
    "congo democratic republic of congo": ("DR Congo", "CD"),
    "dr congo": ("DR Congo", "CD"),
    "lesotho": ("Lesotho", "LS"),
    "eswatini": ("Eswatini", "SZ"),
    "swaziland": ("Eswatini", "SZ"),
    "comoros": ("Comoros", "KM"),
    "sao tome and principe": ("Sao Tome and Principe", "ST"),
    "anguilla": ("Anguilla", "AI"),
    "antigua and barbuda": ("Antigua and Barbuda", "AG"),
    "saint kitts and nevis": ("Saint Kitts and Nevis", "KN"),
    "saint lucia": ("Saint Lucia", "LC"),
    "saint vincent and the grenadines": ("Saint Vincent and the Grenadines", "VC"),
    "grenada": ("Grenada", "GD"),
    "dominica": ("Dominica", "DM"),
    "haiti": ("Haiti", "HT"),
    "cuba": ("Cuba", "CU"),
    "turks and caicos": ("Turks and Caicos Islands", "TC"),
    "turks and caicos islands": ("Turks and Caicos Islands", "TC"),
    "montserrat": ("Montserrat", "MS"),
    "sint maarten": ("Sint Maarten", "SX"),
    "bonaire": ("Bonaire", "BQ"),
    "us virgin islands": ("U.S. Virgin Islands", "VI"),
    "tonga": ("Tonga", "TO"),
    "samoa": ("Samoa", "WS"),
    "vanuatu": ("Vanuatu", "VU"),
    "solomon islands": ("Solomon Islands", "SB"),
    "new caledonia": ("New Caledonia", "NC"),
    "french polynesia": ("French Polynesia", "PF"),
    "guam": ("Guam", "GU"),
    "palau": ("Palau", "PW"),
    "marshall islands": ("Marshall Islands", "MH"),
    "micronesia": ("Micronesia", "FM"),
    "nauru": ("Nauru", "NR"),
    "kiribati": ("Kiribati", "KI"),
    "timor leste": ("Timor-Leste", "TL"),
    "east timor": ("Timor-Leste", "TL"),
    "maldives": ("Maldives", "MV"),
    "bhutan": ("Bhutan", "BT"),
    "kyrgyzstan": ("Kyrgyzstan", "KG"),
    "tajikistan": ("Tajikistan", "TJ"),
    "turkmenistan": ("Turkmenistan", "TM"),
    "vatican city": ("Vatican City", "VA"),
    "aland islands": ("Aland Islands", "AX"),
    "svalbard": ("Svalbard and Jan Mayen", "SJ"),
    "reunion": ("Reunion", "RE"),
    "martinique": ("Martinique", "MQ"),
    "guadeloupe": ("Guadeloupe", "GP"),
    "french guiana": ("French Guiana", "GF"),
    "mayotte": ("Mayotte", "YT"),
    "cook islands": ("Cook Islands", "CK"),
    "falkland islands": ("Falkland Islands", "FK"),
}

# US states + Canadian provinces, used only to split a state prefix out of a
# polluted ZIP cell ("CA  90025", "B.C.  V6C 3E1", "Arkansas  72902").
US_STATE_CODES: frozenset[str] = frozenset(
    # fmt: off
    [
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
        "PR",
        "VI",
        "GU",
        "AS",
        "MP",
    ]
    # fmt: on
)
CA_PROVINCE_CODES: frozenset[str] = frozenset(
    # fmt: off
    [
        "AB",
        "BC",
        "MB",
        "NB",
        "NL",
        "NS",
        "NT",
        "NU",
        "ON",
        "PE",
        "QC",
        "SK",
        "YT",
    ]
    # fmt: on
)
US_STATE_NAMES: frozenset[str] = frozenset(
    {
        "alabama",
        "alaska",
        "arizona",
        "arkansas",
        "california",
        "colorado",
        "connecticut",
        "delaware",
        "district of columbia",
        "florida",
        "georgia",
        "hawaii",
        "idaho",
        "illinois",
        "indiana",
        "iowa",
        "kansas",
        "kentucky",
        "louisiana",
        "maine",
        "maryland",
        "massachusetts",
        "michigan",
        "minnesota",
        "mississippi",
        "missouri",
        "montana",
        "nebraska",
        "nevada",
        "new hampshire",
        "new jersey",
        "new mexico",
        "new york",
        "north carolina",
        "north dakota",
        "ohio",
        "oklahoma",
        "oregon",
        "pennsylvania",
        "rhode island",
        "south carolina",
        "south dakota",
        "tennessee",
        "texas",
        "utah",
        "vermont",
        "virginia",
        "washington",
        "west virginia",
        "wisconsin",
        "wyoming",
    }
)
# Single-letter national prefixes on European postcodes ("D-10178", "A-1010").
POSTAL_COUNTRY_PREFIX_RE = re.compile(r"^([ADFLNPEIH])-(?=\d{4,5}\b)")
ZIP_STATE_PREFIX_RE = re.compile(r"^([A-Za-z]{2}|[A-Za-z]\.[A-Za-z]\.)[\s,]+(?=\S)")

# Values that appear in `state` but are really cities. Flag only -- correcting
# them is an editorial judgement about the source, not a formatting fix.
CITY_AS_STATE: frozenset[str] = frozenset(
    {
        "paris",
        "madrid",
        "beijing",
        "santiago",
        "singapore island",
        "brussels",
        "vienna",
        "budapest",
        "prague",
        "warsaw",
        "lisbon",
        "athens",
        "dublin",
        "amsterdam",
        "copenhagen",
        "oslo",
        "stockholm",
        "helsinki",
        "moscow",
        "shanghai",
        "hong kong",
        "tokyo",
        "seoul",
        "mexico city",
        "buenos aires",
        "lima",
        "bogota",
        "bogotá",
        "caracas",
        "montevideo",
        "quito",
    }
)

# --------------------------------------------------------------------------
# Phone / URL
# --------------------------------------------------------------------------

# Leading labels operators typed into the cell: "T +420 222 513 681".
PHONE_LABEL_RE = re.compile(
    r"^(?:t|tel|telephone|telefon|tel[eé]fono|phone|ph|mob|mobile|cell|main|"
    r"office|direct|dir|switchboard|fax|f)\s*[.:]?\s*(?=[+(\d])",
    re.I,
)
PHONE_ANNOTATION_RE = re.compile(r"\((?:[^)\d]{2,})\)")  # "(office)", "(main)"
PHONE_SPLIT_RE = re.compile(r"\s*(?:,|;|\||/{1,2}|\bor\b|\band\b)\s*", re.I)
# Extension markers are legitimate; any other run of letters is not.
PHONE_EXT_RE = re.compile(r"\b(?:ext|extn|x)\b\.?", re.I)
PHONE_LETTERS_RE = re.compile(r"[A-Za-z]{2,}")
DIGIT_RE = re.compile(r"\d")

SOCIAL_OR_AGGREGATOR: frozenset[str] = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "youtube.com",
        "wikipedia.org",
        "bloomberg.com",
        "crunchbase.com",
        "zoominfo.com",
        "dnb.com",
        "glassdoor.com",
        "indeed.com",
        "yelp.com",
        "mapquest.com",
        "yellowpages.com",
        "pitchbook.com",
        "owler.com",
        "bing.com",
        "google.com",
        "maps.google.com",
    }
)


# Consumer mail hosts. An address at one of these says nothing about the
# firm's website, so it must never be promoted into company_url.
FREEMAIL_HOSTS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "hotmail.com",
        "hotmail.co.uk",
        "outlook.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "yahoo.co.uk",
        "yahoo.com.br",
        "ymail.com",
        "aol.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "protonmail.com",
        "proton.me",
        "gmx.de",
        "gmx.net",
        "web.de",
        "t-online.de",
        "mail.ru",
        "yandex.ru",
        "qq.com",
        "163.com",
        "126.com",
        "sina.com",
        "naver.com",
        "hanmail.net",
        "terra.com.br",
        "uol.com.br",
        "bol.com.br",
        "libero.it",
        "tiscali.it",
        "orange.fr",
        "wanadoo.fr",
        "free.fr",
        "sfr.fr",
        "btinternet.com",
        "virginmedia.com",
        "sky.com",
        "rediffmail.com",
        "hushmail.com",
    }
)
HOSTNAME_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$")


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass
class CleanSettings:
    """Knobs for the cleaning pass."""

    input_path: str = ""
    output_path: str = ""
    issues_path: str = ""
    summary_path: str = ""
    sheet_name: str | int = 0
    limit: int | None = None
    output_format: str = "xlsx"  # xlsx | csv | parquet
    # The delivered workbook carries only the nine columns the downstream
    # pipeline consumes. Everything the pass recovered is promoted into those
    # columns first (see promote_recovered), and the reasoning is preserved in
    # the issues CSV and the summary JSON rather than in extra columns.
    wide: bool = False
    # On by default: the location is copied into city/state/country first, and
    # it is only removed from the name when corroborated by the rest of the row,
    # so the redundancy goes without a firm name being edited on a bare guess.
    # company_name_base excludes it regardless. Use --keep-name-location to
    # leave the source name byte-for-byte.
    strip_name_location: bool = True
    # Off by default for the same reason -- "(US)" in "DLA Piper LLP (US)" is
    # part of how the entity is known.
    strip_name_alias: bool = False
    title_case_shouted: bool = True  # normalise ALL-CAPS / all-lower names
    keep_raw_columns: bool = True
    max_issue_rows: int = 500_000
    progress_every: int = 50_000


# --------------------------------------------------------------------------
# Cell-level helpers
# --------------------------------------------------------------------------


class Report:
    """Accumulates actions and flags for one row."""

    def __init__(self) -> None:
        """Start an empty report."""
        self.actions: list[str] = []
        self.flags: list[str] = []

    def act(self, column: str, name: str) -> None:
        """Record a change that was applied."""
        tag = f"{column}:{name}"
        if tag not in self.actions:
            self.actions.append(tag)

    def flag(self, column: str, name: str) -> None:
        """Record a concern for human review."""
        tag = f"{column}:{name}"
        if tag not in self.flags:
            self.flags.append(tag)


# Abbreviations expanded before two places are compared. Cheaper and safer than
# lowering the fuzzy threshold: "St Louis"/"Saint Louis" only scores 84, but
# dropping the threshold to catch it would start accepting genuine mismatches.
PLACE_ABBREVIATIONS = {
    "st": "saint",
    "ste": "sainte",
    "snt": "saint",
    "mt": "mount",
    "ft": "fort",
    "pt": "port",
    "hts": "heights",
    "n": "north",
    "s": "south",
    "e": "east",
    "w": "west",
}


def _expand_place(value: str) -> str:
    """Lowercase a place name and expand its common abbreviations."""
    words = re.split(r"[\s.]+", value.lower().strip())
    return " ".join(PLACE_ABBREVIATIONS.get(w, w) for w in words if w)


def _places_agree(a: str, b: str) -> bool:
    """True if two place names plausibly denote the same place.

    Fuzzy rather than exact so that "St Louis"/"Saint Louis" and
    "Frankfurt"/"Frankfurt am Main" corroborate each other, while "Leeds" and a
    partner surname like "Johnson" do not.
    """
    ea, eb = _expand_place(a), _expand_place(b)
    x, y = _alnum(ea), _alnum(eb)
    if not x or not y:
        return False
    if x == y or x in y or y in x:
        return True
    return bool(fuzz.token_set_ratio(ea, eb) >= 88)


def scrub(value: str, column: str, rep: Report) -> str:
    """Apply the character-level fixes that are always safe.

    Unicode NFC, invisible/control character removal, typographic punctuation to
    ASCII, HTML entity unescaping, whitespace collapse, edge punctuation trim.

    Args:
        value: Raw cell text.
        column: Canonical column name, for flag/action labels.
        rep: Report to record actions and flags on.

    Returns:
        The scrubbed string.
    """
    original = value

    # Corruption detection runs on the raw text, before anything is altered.
    if REPLACEMENT_RE.search(value):
        rep.flag(column, "encoding_loss_replacement_char")
    if MOJIBAKE_RE.search(value):
        rep.flag(column, "encoding_mojibake_suspected")
    # "?" separates a URL query string, so the lossy-codepage test would
    # flag every "index.php?lang=en" in the file.
    if column != COL_URL and LOSSY_QMARK_RE.search(value):
        rep.flag(column, "encoding_loss_question_mark")

    if HTML_ENTITY_RE.search(value):
        value = html.unescape(value)
        rep.act(column, "html_entity_decoded")

    # NFC composes "e" + combining acute into a single codepoint so that
    # visually identical values compare equal downstream.
    composed = unicodedata.normalize("NFC", value)
    if composed != value:
        rep.act(column, "unicode_nfc")
        value = composed

    translated = value.translate(_TRANSLATION)
    if translated != value:
        rep.act(column, "invisible_or_typographic_chars")
        value = translated

    if CONTROL_RE.search(value):
        value = CONTROL_RE.sub(" ", value)
        rep.act(column, "control_chars_removed")

    if MULTISPACE_RE.search(value) or value != value.strip():
        value = MULTISPACE_RE.sub(" ", value).strip()
        rep.act(column, "whitespace_normalised")

    # Protect "://" so DUP_PUNCT_RE does not eat the scheme separator.
    guarded = value.replace("://", "\x00")
    deduped = DUP_PUNCT_RE.sub(r"\1", guarded).replace("\x00", "://")
    if deduped != value:
        rep.act(column, "duplicate_punctuation_collapsed")
        value = deduped

    trimmed = EDGE_PUNCT_RE.sub("", value).strip()
    if trimmed != value:
        rep.act(column, "edge_punctuation_trimmed")
        value = trimmed

    del original  # every mutation above names itself; nothing to infer
    return value


def _token_case(token: str, first: bool) -> str:
    """Title-case a single token while protecting things that must not change."""
    if not token:
        return token
    bare = token.strip("().,'\"")
    if not bare:
        return token
    key = bare.lower().replace(".", "")

    # Legal suffix -> canonical presentation ("LLP", "GmbH", "S.A.").
    if key in SUFFIX_CANON:
        return token.replace(bare, SUFFIX_CANON[key][0])
    if key in CASE_LITERALS:
        return token.replace(bare, CASE_LITERALS[key])
    if HAS_DIGIT_RE.search(bare):
        return token
    # Particles are checked BEFORE the acronym rule, or "FACIO Y CANAS" keeps a
    # capital "Y" and "LAPA GOES E GOES" keeps a capital "E".
    if not first and bare.lower() in PARTICLES:
        return token.replace(bare, bare.lower())
    if ROMAN_RE.match(bare.upper()) and len(bare) > 1:
        return token.replace(bare, bare.upper())
    # Acronyms that must survive shouting: very short ("CMS", "TSN", "DLA"),
    # vowel-free ("DGFLA", "BFBM", "KPMG"), or all-caps hyphen groups of short
    # parts ("CMS-CMNO"). The 3-character cutoff is deliberate -- a 4-letter
    # bound would preserve "BEST" in "BEST & FLANAGAN LLP", which is a word.
    if bare.isupper():
        parts = bare.split("-")
        if (
            len(bare) <= 3
            or not VOWEL_RE.search(bare)
            or CONSONANT_RUN_RE.search(bare)
            or (len(parts) > 1 and all(len(p) <= 5 for p in parts))
        ):
            return token

    out = bare.lower().capitalize()
    # "Mc" reliably takes an internal capital (McLeod, McDonnell, McKees).
    # "Mac" deliberately does NOT: usage is genuinely split (MacDonald but
    # Macovei), and applying it turned "macovei and partners" into
    # "MacOvei and Partners".
    if len(out) > 2 and out.startswith("Mc"):
        out = "Mc" + out[2:].capitalize()
    if "'" in out:
        head, _, tail = out.partition("'")
        if len(head) <= 2 and tail:  # O'Toole, D'Angelo -- not "Coulthurst's"
            out = f"{head}'{tail.capitalize()}"
    if "-" in out:
        out = "-".join(_token_case(p, True) for p in out.split("-"))
    return token.replace(bare, out)


def smart_title(value: str) -> str:
    """Title-case a shouted or lowercased name without wrecking acronyms.

    Args:
        value: The name to recase.

    Returns:
        The recased name.
    """
    tokens = value.split(" ")
    out: list[str] = []
    first = True
    for tok in tokens:
        if not tok:
            continue
        out.append(_token_case(tok, first))
        # "&" and "-" do not consume the "first word" position.
        if tok not in ("&", "-", "and"):
            first = False
    return " ".join(out)


def split_suffix(name: str) -> tuple[str, str, str, list[tuple[int, int, str]]]:
    """Split a trailing legal suffix off a company name.

    Consumes repeated suffixes so that "Acme Pty Ltd" yields base "Acme".

    Args:
        name: The cleaned company name.

    Returns:
        (base, canonical_suffix, family, spans), where spans are
        (start, end, canonical) slices of `name` that may be rewritten in place.
        Empty when no suffix is found.
    """
    base = name
    found: list[str] = []
    families: list[str] = []
    spans: list[tuple[int, int, str]] = []
    for _ in range(4):
        m = TRAILING_SUFFIX_RE.search(base)
        if not m:
            break
        key = _alnum(m.group("suffix"))
        if key not in SUFFIX_CANON:
            break
        canon, family = SUFFIX_CANON[key]
        found.insert(0, canon)
        families.insert(0, family)
        # `base` is always a left slice of `name`, so these offsets are valid in
        # `name` coordinates. The span runs to the end of the current base so it
        # swallows a trailing dot ("LTD." -> "Ltd", not "Ltd.").
        spans.insert(0, (m.start("suffix"), len(base), canon))
        base = base[: m.start()].rstrip(" ,.")
        if not base:  # the whole name was a suffix -- put it back
            return name, "", "", []
    return base, " ".join(found), "+".join(dict.fromkeys(families)), spans


def _alnum(value: str) -> str:
    """Reduce a string to lowercase alphanumerics, for lossless comparison."""
    return re.sub(r"[^a-z0-9]", "", value.lower())


def canonicalise_suffix(name: str, rep: Report) -> tuple[str, str, str, str]:
    """Rewrite a trailing suffix into canonical presentation.

    Only casing and dots change ("LTD." -> "Ltd"); the suffix family is never
    swapped, so "Limited" stays "Limited" and is merely recorded as family LTD.

    Args:
        name: The cleaned company name.
        rep: Report to record the action on.

    Returns:
        (name, base, canonical_suffix, family).
    """
    base, suffix, family, spans = split_suffix(name)
    if not suffix:
        return name, name, "", ""
    # Rewrite the suffix WHERE IT SITS instead of rebuilding the name from
    # base + suffix. Reconstruction looks equivalent but quietly drops whatever
    # separator sat between the two: "Khaitan & Co" came back as "Khaitan Co."
    # and "Frenette, LLP" as "Frenette LLP", both of which alter a real firm's
    # name. Applied right-to-left so earlier offsets stay valid.
    out = name
    for start, end, canon in reversed(spans):
        if out[start:end] != canon:
            out = out[:start] + canon + out[end:]
    if out != name:
        rep.act(COL_NAME, "suffix_presentation_normalised")
    return out, base.rstrip(" ,.&-"), suffix, family


def extract_embedded(value: str, column: str, rep: Report) -> tuple[str, str, str]:
    """Pull a URL or email address out of a field that should hold neither.

    Args:
        value: Cell text.
        column: Canonical column name.
        rep: Report to record flags on.

    Returns:
        (remaining_text, url_found, email_found).
    """
    url = ""
    email = ""
    m = EMAIL_RE.search(value)
    if m:
        email = m.group(0)
        value = value.replace(email, " ")
        rep.flag(column, "contains_email")
    m2 = URL_IN_TEXT_RE.search(value)
    if m2:
        url = m2.group(0).rstrip(".,;")
        value = value.replace(m2.group(0), " ")
        rep.flag(column, "contains_url")
    return MULTISPACE_RE.sub(" ", value).strip(" ,-"), url, email


# --------------------------------------------------------------------------
# Field cleaners
# --------------------------------------------------------------------------


def clean_name(raw: str, rep: Report, s: CleanSettings) -> dict[str, str]:
    """Clean a company name and derive base/suffix/alias/location parts."""
    out = {
        COL_NAME: "",
        "company_name_base": "",
        "company_name_suffix": "",
        "company_name_suffix_family": "",
        "company_name_alias": "",
        "company_name_location_hint": "",
        # Private; consumed by promote_recovered and never emitted.
        "_name_without_location": "",
        "_url": "",
        "_email": "",
    }
    value = scrub(raw, COL_NAME, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_NAME, "sentinel_to_empty")
        rep.flag(COL_NAME, "name_missing")
        return out

    value, url, email = extract_embedded(value, COL_NAME, rep)
    out["_url"], out["_email"] = url, email
    if not value or is_sentinel(value):
        rep.flag(COL_NAME, "name_missing")
        return out

    # Parenthetical: usually an alias or acronym ("(LGG)", "(US)").
    alias_match = re.search(r"\(([^)]{1,60})\)", value)
    if alias_match:
        out["company_name_alias"] = alias_match.group(1).strip()
        rep.flag(COL_NAME, "name_has_parenthetical")
        if s.strip_name_alias:
            value = re.sub(r"\s*\([^)]{1,60}\)", "", value).strip()
            rep.act(COL_NAME, "parenthetical_removed")

    if s.title_case_shouted:
        letters = [c for c in value if c.isalpha()]
        if letters:
            if all(c.isupper() for c in letters) and len(value) > 4:
                value = smart_title(value)
                rep.act(COL_NAME, "recased_from_upper")
            elif all(c.islower() for c in letters):
                value = smart_title(value)
                rep.act(COL_NAME, "recased_from_lower")

    # A trailing ", <Place>" is an office location glued onto the name
    # ("Thompson Coburn LLP, St Louis"). It has to come off BEFORE suffix
    # detection: left in place it hides the "LLP" from the matcher, and
    # company_name_base ends up carrying the suffix it exists to remove.
    working = value
    tail_text = ""
    tail = re.search(r",\s*([A-Z][\w .'À-ſ-]{2,30})$", value)
    if tail:
        candidate = tail.group(1).strip()
        if _is_place_like(candidate):
            out["company_name_location_hint"] = candidate
            rep.flag(COL_NAME, "name_has_trailing_location")
            tail_text = value[tail.start() :]
            working = value[: tail.start()].strip(" ,")

    canon, base, suffix, family = canonicalise_suffix(working, rep)
    out["company_name_base"] = base
    out["company_name_suffix"] = suffix
    out["company_name_suffix_family"] = family
    # The location stays on the displayed name for now. Whether it comes off is
    # decided in promote_recovered, which can see the address columns and so can
    # tell a corroborated city from a partner surname.
    out[COL_NAME] = canon + tail_text
    out["_name_without_location"] = canon

    if len(out[COL_NAME]) < 2:
        rep.flag(COL_NAME, "name_too_short")
    return out


def clean_street(raw: str, rep: Report) -> tuple[str, str, str]:
    """Clean a street line; returns (street, url_found, email_found)."""
    value = scrub(raw, COL_STREET, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_STREET, "sentinel_to_empty")
        return "", "", ""
    value, url, email = extract_embedded(value, COL_STREET, rep)
    if is_sentinel(value):
        return "", url, email
    # "Mail: 13 Weizmann Street" -- a label, not part of the address.
    value = re.sub(r"^(?:mail|address|addr|street)\s*:\s*", "", value, flags=re.I)
    if not DIGIT_RE.search(value) and len(value) < 4:
        rep.flag(COL_STREET, "street_implausible")
    return value.strip(), url, email


def clean_city(raw: str, rep: Report) -> str:
    """Clean a city value."""
    value = scrub(raw, COL_CITY, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_CITY, "sentinel_to_empty")
        return ""
    if value.isupper() and len(value) > 4:
        value = smart_title(value)
        rep.act(COL_CITY, "recased_from_upper")
    return value


def clean_state(raw: str, rep: Report) -> str:
    """Clean a state value and flag city-as-state."""
    value = scrub(raw, COL_STATE, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_STATE, "sentinel_to_empty")
        return ""
    if value.lower() in CITY_AS_STATE:
        rep.flag(COL_STATE, "state_looks_like_city")
    return value


def clean_zip(raw: str, rep: Report) -> tuple[str, str]:
    """Clean a postcode; returns (zip, state_split_out_of_zip).

    The ZIP column in this source frequently carries a state prefix
    ("CA  90025", "B.C.  V6C 3E1"). That prefix is moved to `state_from_zip`
    rather than being silently discarded.
    """
    value = scrub(raw, COL_ZIP, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_ZIP, "sentinel_to_empty")
        return "", ""

    state_out = ""
    m = ZIP_STATE_PREFIX_RE.match(value)
    if m:
        code = m.group(1).replace(".", "").upper()
        if code in US_STATE_CODES or code in CA_PROVINCE_CODES:
            state_out = code
            value = value[m.end() :].strip()
            rep.act(COL_ZIP, "state_prefix_split_out")
    if not state_out:
        for name in US_STATE_NAMES:
            if value.lower().startswith(name + " "):
                state_out = name.title()
                value = value[len(name) :].strip()
                rep.act(COL_ZIP, "state_prefix_split_out")
                break

    m2 = POSTAL_COUNTRY_PREFIX_RE.match(value)
    if m2:
        value = value[m2.end() :]
        rep.act(COL_ZIP, "postal_country_prefix_removed")

    if value and not DIGIT_RE.search(value):
        # "SAO PAULO", "MIRE DE TIBAES" -- a locality parked in the ZIP column.
        rep.flag(COL_ZIP, "zip_has_no_digits")
    return value.strip(), state_out


def clean_country(raw: str, rep: Report) -> tuple[str, str]:
    """Clean a country value; returns (canonical_name, iso2)."""
    value = scrub(raw, COL_COUNTRY, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_COUNTRY, "sentinel_to_empty")
        return "", ""
    key = value.lower().strip(" .")
    # "St Kitts & Nevis" and "Saint Kitts and Nevis" are the same country.
    key = key.replace("&", "and").replace("  ", " ").strip()
    key = re.sub(r"^st\.? ", "saint ", key)
    hit = COUNTRY_CANON.get(key)
    if hit is None:
        hit = COUNTRY_CANON.get(re.sub(r"[^a-z ]", "", key))
    if hit is None:
        hit = COUNTRY_CANON.get(re.sub(r"\s+", " ", key.replace("-", " ")))
    if hit:
        canon, iso2 = hit
        if canon != value:
            rep.act(COL_COUNTRY, "country_canonicalised")
        return canon, iso2
    rep.flag(COL_COUNTRY, "country_unmapped")
    return value, ""


def clean_url(raw: str, rep: Report) -> tuple[str, str, str]:
    """Clean a URL; returns (url, domain, email_found)."""
    value = scrub(raw, COL_URL, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_URL, "sentinel_to_empty")
        return "", "", ""

    email = ""
    m = EMAIL_RE.search(value)
    if m:
        # "https://Jamie.dawson@advocates.org.uk/" -- an address, not a site.
        email = m.group(0)
        rep.flag(COL_URL, "url_is_email")
        return "", "", email

    value = value.replace(" ", "")
    if "://" not in value:
        value = "https://" + value.lstrip("/")
        rep.act(COL_URL, "scheme_added")

    m2 = re.match(r"^(?P<scheme>[A-Za-z]+)://(?P<host>[^/?#]+)(?P<rest>.*)$", value)
    if not m2:
        rep.flag(COL_URL, "url_unparseable")
        return value, "", email
    scheme = m2.group("scheme").lower()
    host = m2.group("host").lower().rstrip(".")
    rest = m2.group("rest").rstrip("/")
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", host.split(":")[0]):
        rep.flag(COL_URL, "url_host_implausible")
    domain = host.split(":")[0].removeprefix("www.")
    if any(domain == j or domain.endswith("." + j) for j in SOCIAL_OR_AGGREGATOR):
        rep.flag(COL_URL, "url_is_social_or_aggregator")
    rebuilt = f"{scheme}://{host}{rest}"
    if rebuilt != value:
        rep.act(COL_URL, "url_normalised")
    return rebuilt, domain, email


def clean_phone(raw: str, rep: Report) -> tuple[str, str, str, str]:
    """Clean a phone cell; returns (primary, extras, url_found, email_found).

    Formatting is normalised but the number is deliberately NOT rewritten into
    E.164 -- that needs country context this pass does not have, and a wrong
    reformat is worse than an untidy number.
    """
    value = scrub(raw, COL_PHONE, rep)
    if is_sentinel(value):
        if raw.strip():
            rep.act(COL_PHONE, "sentinel_to_empty")
        return "", "", "", ""

    value, url, email = extract_embedded(value, COL_PHONE, rep)
    if not value or is_sentinel(value):
        if url or email:
            rep.flag(COL_PHONE, "phone_column_held_contact_url")
        return "", "", url, email

    labelled = PHONE_LABEL_RE.sub("", value)
    if labelled != value:
        rep.act(COL_PHONE, "label_removed")
        value = labelled
    annotated = PHONE_ANNOTATION_RE.sub(" ", value)
    if annotated != value:
        rep.act(COL_PHONE, "annotation_removed")
        value = annotated

    parts = [p.strip(" .,-") for p in PHONE_SPLIT_RE.split(value)]
    numbers = [p for p in parts if p and len(DIGIT_RE.findall(p)) >= 5]
    if not numbers:
        rep.flag(COL_PHONE, "phone_no_usable_digits")
        return "", "", url, email
    # Fragments too short to be a number ("... / 8421") are dropped, so say so
    # rather than losing them quietly; the full text stays in company_phone_raw.
    if len(numbers) < len([p for p in parts if p]):
        rep.flag(COL_PHONE, "phone_fragment_dropped")
    if len(numbers) > 1:
        rep.flag(COL_PHONE, "phone_multiple_values")
        rep.act(COL_PHONE, "split_into_primary_and_extra")

    primary = MULTISPACE_RE.sub(" ", numbers[0]).strip()
    if PHONE_LETTERS_RE.search(PHONE_EXT_RE.sub("", primary)):
        rep.flag(COL_PHONE, "phone_has_unexpected_characters")
    if len(DIGIT_RE.findall(primary)) < 6:
        rep.flag(COL_PHONE, "phone_too_short")
    extras = "; ".join(MULTISPACE_RE.sub(" ", n).strip() for n in numbers[1:])
    return primary, extras, url, email


# --------------------------------------------------------------------------
# Row assembly
# --------------------------------------------------------------------------


# Words naming a practice or profession, never an office location. A trailing
# ", Solicitors" or ", Abogados" is part of how the firm describes itself.
NON_PLACE_WORDS: frozenset[str] = frozenset(
    {
        "solicitors",
        "solicitor",
        "abogados",
        "abogado",
        "advogados",
        "advogado",
        "avocats",
        "avocat",
        "attorneys",
        "attorney",
        "lawyers",
        "lawyer",
        "barristers",
        "barrister",
        "advocates",
        "advocate",
        "avvocati",
        "rechtsanwaelte",
        "rechtsanwalte",
        "anwaelte",
        "notaires",
        "notaries",
        "notary",
        "notarios",
        "escribanos",
        "cpa",
        "cpas",
        "accountants",
        "auditores",
        "auditors",
        "contadores",
        "consultores",
        "consultants",
        "consulting",
        "asociados",
        "associates",
        "associati",
        "associes",
        "partners",
        "partnership",
        "chambers",
        "counsel",
        "counsellors",
        "attorneysatlaw",
        "patentanwaelte",
        "sociedade",
        "sociedad",
        "societe",
        "studio",
        "bufete",
        "estudio",
        "cabinet",
        "kanzlei",
        "despacho",
        "firm",
        "office",
        "offices",
        "group",
    }
)
# Connector words inside an entity form ("S.A. de C.V.").
_FORM_CONNECTORS: frozenset[str] = frozenset(
    {"de", "del", "da", "do", "y", "e", "and", "of", "la", "el", "en", "des"}
)


def _is_place_like(candidate: str) -> bool:
    """Could this trailing name fragment be an office location?

    Rejecting only fragments already in SUFFIX_CANON was not enough: every
    entity form absent from that table ("UAB", "S. de R.L. de C.V.") was read as
    a city. The discriminator is capitalisation. Entity forms and professional
    acronyms are written in capitals or as dotted initials; a place name in this
    source is title case ("Portland USA", "St Louis", "Belfast").

    Args:
        candidate: Text captured after the final comma in a company name.

    Returns:
        True if it is plausibly a location.
    """
    if _alnum(candidate) in SUFFIX_CANON:
        return False
    words = [w for w in re.split(r"[\s.]+", candidate) if w]
    meaningful = [w for w in words if w.lower() not in _FORM_CONNECTORS]
    if not meaningful:
        return False
    # "UAB", "N.A.", "CPA", "S.A. de C.V." -> all capitals once connectors go.
    if all(w.isupper() for w in meaningful):
        return False
    return all(w.lower() not in NON_PLACE_WORDS for w in meaningful)


def _place_location_hint(out: dict[str, Any], hint: str, rep: Report) -> bool:
    """Route an office location lifted from a company name to the right column.

    "Thompson Coburn LLP, St Louis" carries a city; "Curtis Thaxter, Portland
    USA" carries a city and a country. Only empty columns are filled.

    Args:
        out: The row being assembled, mutated in place.
        hint: The location text extracted from the company name.
        rep: Report to record actions and flags on.

    Returns:
        True if the hint is corroborated -- it either filled an empty column or
        agrees with what was already there. False means it contradicts a
        populated column, so it is probably not a place at all (a partner
        surname in "Smith, Johnson") and the name must be left alone.
    """
    tokens = hint.split()
    # A trailing country token is split off first ("Portland USA").
    if len(tokens) > 1:
        tail = tokens[-1].lower().strip(" .,")
        tail_hit = COUNTRY_CANON.get(tail)
        if tail_hit:
            if not out[COL_COUNTRY]:
                out[COL_COUNTRY], out["country_iso2"] = tail_hit
                rep.act(COL_COUNTRY, "filled_from_name_location")
            hint = " ".join(tokens[:-1]).strip(" ,")
            if not hint:
                return True

    key = hint.lower().strip(" .").replace("&", "and")
    hit = COUNTRY_CANON.get(key)
    if hit:
        if not out[COL_COUNTRY]:
            out[COL_COUNTRY], out["country_iso2"] = hit
            rep.act(COL_COUNTRY, "filled_from_name_location")
            return True
        return _places_agree(out[COL_COUNTRY], hit[0])
    if key in US_STATE_NAMES:
        if not out[COL_STATE]:
            out[COL_STATE] = hint
            rep.act(COL_STATE, "filled_from_name_location")
            return True
        return _places_agree(out[COL_STATE], hint)
    if not out[COL_CITY]:
        out[COL_CITY] = hint
        rep.act(COL_CITY, "filled_from_name_location")
        # An inference, not a correction: the trailing token in a firm name is
        # usually the office city but occasionally a practice or a person.
        rep.flag(COL_CITY, "city_inferred_from_company_name")
        return True
    if _places_agree(out[COL_CITY], hint):
        return True
    # The name's trailing token is not this row's city. Could be a second
    # office, could be a partner surname. Either way, do not edit the name.
    rep.flag(COL_NAME, "name_location_disagrees_with_city")
    return False


def promote_recovered(out: dict[str, Any], rep: Report, s: CleanSettings) -> None:
    """Move values recovered elsewhere in the row into the core columns.

    The delivered workbook is only the nine core columns, so anything this pass
    salvaged -- a domain pulled out of the name, an office city trailing the
    firm name, a second phone number -- has to land in a core column or be lost.

    Fill-only-if-empty still holds throughout: nothing the input provided is
    displaced, matching the guarantee the downstream filler relies on.

    Args:
        out: The row being assembled, mutated in place.
        rep: Report to record actions and flags on.
        s: Cleaning settings, for the location-stripping choice.
    """
    if out["company_name_location_hint"]:
        corroborated = _place_location_hint(out, out["company_name_location_hint"], rep)
        # Only remove the location from the name once something else in the row
        # backs it up. The bare firm name in company_name_base never carries it
        # either way.
        if corroborated and s.strip_name_location and out["_name_without_location"]:
            out[COL_NAME] = out["_name_without_location"]
            rep.act(COL_NAME, "trailing_location_removed")

    if not out[COL_URL] and out["company_domain"]:
        out[COL_URL] = f"https://{out['company_domain']}"
        rep.act(COL_URL, "filled_from_domain")

    # An email host can stand in for a missing website, but only a corporate
    # one -- promoting "gmail.com" would be worse than leaving the cell empty.
    if not out[COL_URL] and out["company_email"]:
        host = out["company_email"].rpartition("@")[2].lower().strip(" .")
        if host and host not in FREEMAIL_HOSTS and HOSTNAME_RE.match(host):
            out[COL_URL] = f"https://{host}"
            out["company_domain"] = host
            rep.act(COL_URL, "filled_from_email_domain")
            rep.flag(COL_URL, "url_inferred_from_email_domain")

    if not out[COL_PHONE] and out["company_phone_extra"]:
        parts = [p for p in out["company_phone_extra"].split("; ") if p]
        if parts:
            out[COL_PHONE] = parts[0]
            out["company_phone_extra"] = "; ".join(parts[1:])
            rep.act(COL_PHONE, "filled_from_secondary_phone")


def clean_row(raw_row: dict[str, Any], s: CleanSettings) -> dict[str, Any]:
    """Clean one row and attach its audit trail.

    Args:
        raw_row: Row keyed by canonical column names, values as read.
        s: Cleaning settings.

    Returns:
        A dict with cleaned core columns, derived columns, `*_raw` originals
        (when enabled), and the `_dq_*` metadata columns.
    """
    rep = Report()
    raw: dict[str, str] = {}
    for col in SOURCE_COLUMNS:
        v = raw_row.get(col)
        raw[col] = "" if v is None else str(v)

    out: dict[str, Any] = {COL_ID: raw[COL_ID].strip()}
    if not out[COL_ID]:
        rep.flag(COL_ID, "id_missing")

    name_parts = clean_name(raw[COL_NAME], rep, s)
    street, street_url, street_email = clean_street(raw[COL_STREET], rep)
    city = clean_city(raw[COL_CITY], rep)
    state = clean_state(raw[COL_STATE], rep)
    zip_value, state_from_zip = clean_zip(raw[COL_ZIP], rep)
    country, iso2 = clean_country(raw[COL_COUNTRY], rep)
    url, domain, url_email = clean_url(raw[COL_URL], rep)
    phone, phone_extra, phone_url, phone_email = clean_phone(raw[COL_PHONE], rep)

    # A URL recovered from the wrong column only fills company_url if it is
    # empty -- same fill-only-if-empty rule the downstream filler follows.
    if not url:
        for found, origin in (
            (name_parts["_url"], COL_NAME),
            (street_url, COL_STREET),
            (phone_url, COL_PHONE),
        ):
            if found:
                url, domain, _ = clean_url(found, Report())
                rep.act(COL_URL, f"recovered_from_{origin}")
                break

    email = name_parts["_email"] or url_email or street_email or phone_email

    out[COL_NAME] = name_parts[COL_NAME]
    out[COL_STREET] = street
    out[COL_CITY] = city
    out[COL_ZIP] = zip_value
    out[COL_STATE] = state
    out[COL_COUNTRY] = country
    out[COL_URL] = url
    out[COL_PHONE] = phone

    out["company_name_base"] = name_parts["company_name_base"]
    out["company_name_suffix"] = name_parts["company_name_suffix"]
    out["company_name_suffix_family"] = name_parts["company_name_suffix_family"]
    out["company_name_alias"] = name_parts["company_name_alias"]
    out["company_name_location_hint"] = name_parts["company_name_location_hint"]
    # Private; promote_recovered may adopt it, and it is never emitted.
    out["_name_without_location"] = name_parts["_name_without_location"]
    out["company_domain"] = domain
    out["company_email"] = email
    out["company_phone_extra"] = phone_extra
    out["country_iso2"] = iso2
    out["state_from_zip"] = state_from_zip

    # state_from_zip only becomes state when state is genuinely absent.
    if not out[COL_STATE] and state_from_zip:
        out[COL_STATE] = state_from_zip
        rep.act(COL_STATE, "filled_from_zip_prefix")

    promote_recovered(out, rep, s)

    changed = [c for c in TEXT_COLUMNS if raw[c].strip() != str(out[c])]
    if not out[COL_NAME]:
        severity = "unusable"
    elif rep.flags:
        severity = "review"
    elif changed:
        severity = "normalised"
    else:
        severity = "clean"

    out["_dq_severity"] = severity
    out["_dq_changed"] = ",".join(changed)
    out["_dq_actions"] = ";".join(rep.actions)
    out["_dq_flags"] = ";".join(rep.flags)

    if s.keep_raw_columns:
        for col in TEXT_COLUMNS:
            out[f"{col}_raw"] = raw[col]
    return out


def output_columns(s: CleanSettings) -> list[str]:
    """Internal keys to emit, in order.

    Slim by default: the nine columns the downstream pipeline reads, with the
    bare firm name standing in for company_name. `--wide` keeps both name forms
    under their own headers and adds the derived, audit and `*_raw` columns.
    """
    if not s.wide:
        return list(CORE_COLUMNS)
    cols = [COL_ID, COL_NAME, *CORE_COLUMNS[1:]] + DERIVED_COLUMNS + META_COLUMNS
    if s.keep_raw_columns:
        cols += [f"{c}_raw" for c in TEXT_COLUMNS]
    return cols


def output_headers(s: CleanSettings) -> list[str]:
    """Headers to write, aligned with output_columns.

    Only the slim file renames: in --wide output both name forms are present, so
    renaming the base would collide with the full name's own column.
    """
    cols = output_columns(s)
    if s.wide:
        return cols
    return [SLIM_HEADERS.get(c, c) for c in cols]


# --------------------------------------------------------------------------
# IO
# --------------------------------------------------------------------------


def map_headers(header: tuple[Any, ...]) -> dict[int, str]:
    """Map sheet column indexes to canonical names.

    Args:
        header: The header row as read from the sheet.

    Returns:
        {column_index: canonical_name} for recognised headers.

    Raises:
        SystemExit: If a required column cannot be found.
    """
    mapping: dict[int, str] = {}
    for i, cell in enumerate(header):
        if cell is None:
            continue
        key = re.sub(r"[^a-z0-9]", "", str(cell).strip().lower())
        canon = HEADER_ALIASES.get(key)
        if canon and canon not in mapping.values():
            mapping[i] = canon
    # Validated against SOURCE_COLUMNS, not CORE_COLUMNS: the latter includes
    # company_name_base, which this pass derives rather than reads.
    missing = [c for c in SOURCE_COLUMNS if c not in mapping.values()]
    if missing:
        sys.exit(
            f"Input is missing required column(s): {missing}\n"
            f"Headers seen: {[str(h) for h in header if h is not None]}"
        )
    return mapping


def iter_input_rows(
    path: str, sheet: str | int, limit: int | None
) -> Iterator[dict[str, Any]]:
    """Stream rows from the workbook, keyed by canonical column name.

    Uses openpyxl read-only mode so a 57MB / 875k-row sheet does not have to be
    held in memory.

    Args:
        path: Workbook path.
        sheet: Sheet name or index.
        limit: Stop after this many data rows.

    Yields:
        One dict per row.
    """
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[sheet] if isinstance(sheet, str) and sheet else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        try:
            header = next(rows)
        except StopIteration:
            return
        mapping = map_headers(header)
        for n, row in enumerate(rows):
            if limit is not None and n >= limit:
                break
            if all(c is None for c in row):
                continue
            yield {
                canon: row[i] if i < len(row) else None for i, canon in mapping.items()
            }
    finally:
        wb.close()


class IssueWriter:
    """Streams one CSV line per (row, column, issue) for reviewers."""

    def __init__(self, path: str, cap: int) -> None:
        """Open the issues CSV and write its header."""
        self.cap = cap
        self.written = 0
        self.actions_written = 0
        self.suppressed = 0
        # Held open for the whole run and closed in run()'s finally block, so
        # this cannot be a context manager.
        self._fh = Path(path).open(  # noqa: SIM115
            "w", newline="", encoding="utf-8-sig"
        )
        self._w = csv.writer(self._fh)
        self._w.writerow(
            ["unique_id", "column", "kind", "issue", "raw_value", "cleaned_value"]
        )

    def add(
        self, row: dict[str, Any], raw_row: dict[str, Any], tag: str, kind: str
    ) -> None:
        """Record one issue for one row.

        Args:
            row: The cleaned row.
            raw_row: The row as read, so the report keeps the original value even
                when the `*_raw` audit columns are switched off.
            tag: "column:issue".
            kind: "action" (applied) or "flag" (needs review).
        """
        # Flags are the reason a human opens this file, so they are never
        # capped. Only "action" rows -- changes already applied and countable
        # from the summary -- are dropped when the cap is reached.
        if kind != "flag" and self.actions_written >= self.cap:
            self.suppressed += 1
            return
        column, _, issue = tag.partition(":")
        raw = raw_row.get(column)
        self._w.writerow(
            [
                row.get(COL_ID, ""),
                column,
                kind,
                issue,
                "" if raw is None else str(raw),
                row.get(column, ""),
            ]
        )
        self.written += 1
        if kind != "flag":
            self.actions_written += 1

    def close(self) -> None:
        """Close the underlying file."""
        self._fh.close()


class OutputWriter:
    """Writes cleaned rows in the requested format, streaming where possible."""

    def __init__(
        self,
        path: str,
        columns: list[str],
        fmt: str,
        headers: list[str] | None = None,
    ) -> None:
        """Open the output target.

        Args:
            path: Destination file.
            columns: Internal keys to read from each row, in order.
            fmt: xlsx | csv | parquet.
            headers: Header labels to write, aligned with `columns`. Defaults to
                the keys themselves; supplied so the delivered file can label the
                bare firm name `company_name`.
        """
        self.columns = columns
        self.headers = headers or list(columns)
        self.fmt = fmt
        self.path = path
        self._rows: list[dict[str, Any]] = []
        self._wb: Any = None
        self._ws: Any = None
        self._fh: Any = None
        self._csv: Any = None
        if fmt == "xlsx":
            self._wb = openpyxl.Workbook(write_only=True)
            self._ws = self._wb.create_sheet("cleaned")
            self._ws.append(self.headers)
        elif fmt == "csv":
            self._fh = Path(path).open(  # noqa: SIM115
                "w", newline="", encoding="utf-8-sig"
            )
            # csv.writer rather than DictWriter: the headers are not always the
            # dict keys, so rows are selected by key and written positionally.
            self._csv = csv.writer(self._fh)
            self._csv.writerow(self.headers)
        elif fmt == "parquet":
            pass  # buffered, written on close
        else:
            sys.exit(f"Unsupported --format: {fmt}")

    def write(self, row: dict[str, Any]) -> None:
        """Write one cleaned row."""
        if self.fmt == "xlsx":
            self._ws.append([row.get(c, "") for c in self.columns])
        elif self.fmt == "csv":
            self._csv.writerow([row.get(c, "") for c in self.columns])
        else:
            self._rows.append({c: row.get(c, "") for c in self.columns})

    def close(self) -> None:
        """Flush and close the output."""
        if self.fmt == "xlsx":
            self._wb.save(self.path)
        elif self.fmt == "csv":
            self._fh.close()
        else:
            try:
                import pandas as pd
            except ImportError:
                sys.exit("--format parquet needs pandas + pyarrow installed")
            frame = pd.DataFrame(self._rows, columns=self.columns)
            frame.columns = self.headers
            frame.to_parquet(self.path, index=False)


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


@dataclass
class Stats:
    """Counters for the summary report."""

    rows: int = 0
    severity: Counter[str] = field(default_factory=Counter)
    actions: Counter[str] = field(default_factory=Counter)
    flags: Counter[str] = field(default_factory=Counter)
    changed_cells: Counter[str] = field(default_factory=Counter)
    emptied_cells: Counter[str] = field(default_factory=Counter)
    filled_after: Counter[str] = field(default_factory=Counter)
    duplicate_ids: int = 0
    duplicate_entities: int = 0
    issues_written: int = 0
    # Rows the issues CSV could not hold. Reported rather than dropped quietly:
    # a truncated report that looks complete is worse than no report.
    issues_suppressed: int = 0


def run(s: CleanSettings) -> Stats:
    """Execute the cleaning pass end to end.

    Args:
        s: Cleaning settings.

    Returns:
        Collected statistics.
    """
    stats = Stats()
    cols = output_columns(s)
    writer = OutputWriter(s.output_path, cols, s.output_format, output_headers(s))
    issues = IssueWriter(s.issues_path, s.max_issue_rows)
    seen_ids: set[str] = set()
    seen_entities: set[tuple[str, str]] = set()

    try:
        for raw_row in iter_input_rows(s.input_path, s.sheet_name, s.limit):
            row = clean_row(raw_row, s)
            stats.rows += 1

            # Duplicate detection needs the whole stream, so it happens here
            # rather than in clean_row -- and before the flags are emitted, so
            # duplicates reach the issues CSV like every other flag.
            extra_flags: list[str] = []
            uid = row[COL_ID]
            if uid:
                if uid in seen_ids:
                    stats.duplicate_ids += 1
                    extra_flags.append(f"{COL_ID}:duplicate_id")
                else:
                    seen_ids.add(uid)
            ent = (_alnum(row["company_name_base"]), _alnum(row[COL_CITY]))
            if ent[0]:
                if ent in seen_entities:
                    stats.duplicate_entities += 1
                    extra_flags.append(f"{COL_NAME}:duplicate_entity")
                else:
                    seen_entities.add(ent)
            if extra_flags:
                row["_dq_flags"] = ";".join(
                    filter(None, [row["_dq_flags"], *extra_flags])
                )
                if row["_dq_severity"] in ("normalised", "clean"):
                    row["_dq_severity"] = "review"

            stats.severity[row["_dq_severity"]] += 1
            for tag in filter(None, row["_dq_actions"].split(";")):
                stats.actions[tag] += 1
                issues.add(row, raw_row, tag, "action")
            for tag in filter(None, row["_dq_flags"].split(";")):
                stats.flags[tag] += 1
                issues.add(row, raw_row, tag, "flag")

            for col in TEXT_COLUMNS:
                before = str(raw_row.get(col) or "").strip()
                after = str(row[col])
                if before != after:
                    stats.changed_cells[col] += 1
                    if before and not after:
                        stats.emptied_cells[col] += 1
                if after:
                    stats.filled_after[col] += 1

            writer.write(row)
            if stats.rows % s.progress_every == 0:
                logger.info(
                    "  %s rows | review=%s unusable=%s",
                    f"{stats.rows:,}",
                    f"{stats.severity['review']:,}",
                    f"{stats.severity['unusable']:,}",
                )
    finally:
        stats.issues_written = issues.written
        stats.issues_suppressed = issues.suppressed
        writer.close()
        issues.close()

    if stats.issues_suppressed:
        logger.warning(
            "\n  NOTE: every FLAG is listed in the issues CSV. %s 'action' rows "
            "hit --max-issue-rows and were not listed; their totals are still "
            "complete in the summary's actions_applied.",
            f"{stats.issues_suppressed:,}",
        )

    write_summary(s, stats)
    return stats


def write_summary(s: CleanSettings, stats: Stats) -> None:
    """Write the JSON summary report."""
    payload = {
        "input": s.input_path,
        "output": s.output_path,
        "issues_csv": s.issues_path,
        "issue_rows_written": stats.issues_written,
        "action_rows_suppressed_by_cap": stats.issues_suppressed,
        "all_flags_listed": True,
        "rows": stats.rows,
        "severity": dict(stats.severity.most_common()),
        "cells_changed_by_column": dict(stats.changed_cells.most_common()),
        "cells_emptied_by_column": dict(stats.emptied_cells.most_common()),
        "cells_populated_after_clean": dict(stats.filled_after.most_common()),
        "duplicate_unique_ids": stats.duplicate_ids,
        "duplicate_name_city_pairs": stats.duplicate_entities,
        "actions_applied": dict(stats.actions.most_common()),
        "flags_raised": dict(stats.flags.most_common()),
        "settings": {
            "strip_name_location": s.strip_name_location,
            "delivered_columns": len(CORE_COLUMNS),
            "strip_name_alias": s.strip_name_alias,
            "title_case_shouted": s.title_case_shouted,
        },
        "note": (
            "Encoding corruption and misplaced values are FLAGGED, not repaired. "
            "Every cleaned cell requires human review before publication."
        ),
    }
    Path(s.summary_path).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def parse_args(argv: list[str] | None = None) -> CleanSettings:
    """Parse CLI arguments into CleanSettings."""
    s = CleanSettings()
    p = argparse.ArgumentParser(
        description="Correct data-quality issues in a firmographics workbook."
    )
    p.add_argument("--input", required=True, help="Source .xlsx")
    p.add_argument("--output", default="", help="Cleaned output path")
    p.add_argument("--sheet", default="", help="Sheet name (default: first)")
    p.add_argument("--limit", type=int, default=None, help="Process first N rows only")
    p.add_argument("--format", default="xlsx", choices=["xlsx", "csv", "parquet"])
    p.add_argument(
        "--keep-name-location",
        action="store_true",
        help="Keep a trailing office location in company_name. By default it is "
        "removed once corroborated by the row's city/state/country.",
    )
    p.add_argument(
        "--strip-name-alias",
        action="store_true",
        help="Also remove a parenthetical alias from company_name",
    )
    p.add_argument(
        "--no-recase",
        action="store_true",
        help="Leave ALL-CAPS and all-lowercase names as they are",
    )
    p.add_argument(
        "--no-raw-columns", action="store_true", help="Omit the *_raw audit columns"
    )
    p.add_argument(
        "--wide",
        action="store_true",
        help="Emit the derived, audit and *_raw columns as well as the core nine",
    )
    p.add_argument("--max-issue-rows", type=int, default=s.max_issue_rows)
    a = p.parse_args(argv)

    s.input_path = a.input
    stem = Path(a.input).with_suffix("")
    ext = {"xlsx": ".xlsx", "csv": ".csv", "parquet": ".parquet"}[a.format]
    s.output_path = a.output or f"{stem}_dq_cleaned{ext}"
    # The reports travel with the output, not the input. Keying them off the
    # input stem means a --limit probe silently overwrites the reports from a
    # full run that wrote its workbook elsewhere.
    report_stem = Path(s.output_path).with_suffix("")
    s.issues_path = f"{report_stem}_dq_issues.csv"
    s.summary_path = f"{report_stem}_dq_summary.json"
    s.sheet_name = a.sheet or 0
    s.limit = a.limit
    s.output_format = a.format
    s.strip_name_location = not a.keep_name_location
    s.strip_name_alias = a.strip_name_alias
    s.title_case_shouted = not a.no_recase
    s.keep_raw_columns = not a.no_raw_columns
    s.wide = a.wide
    s.max_issue_rows = a.max_issue_rows
    return s


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = parse_args(argv)
    if not Path(s.input_path).exists():
        sys.exit(f"Input not found: {s.input_path}")

    logger.info("Cleaning %s", s.input_path)
    stats = run(s)
    logger.info(
        "\nDone. %s rows -> %s",
        f"{stats.rows:,}",
        s.output_path,
    )
    for sev in ("clean", "normalised", "review", "unusable"):
        if stats.severity.get(sev):
            logger.info("  %-11s %s", sev, f"{stats.severity[sev]:,}")
    logger.info("  issues csv  %s", s.issues_path)
    logger.info("  summary     %s", s.summary_path)
    logger.info(
        "\nFlagged cells are cleaned but NOT reinterpreted -- review before use."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
