#!/usr/bin/env python3
"""
fill_address.py — fill empty address cells (street, city, zip, state, country)
from other data already present in the row or elsewhere in the corpus.

Every fill must be *derivable*. Nothing is invented:

  * A postcode is NOT derivable from a street name plus a city or state. One
    city spans many postcodes, so `zip` is never filled from address parts.
  * A street address is NOT derivable from anything else in the row. It is
    unique to the entity, so `street` is never filled.

In practice this fills roughly 1-3% of empty address cells — almost all of them
`country`, some `state` and `city`. That is the honest ceiling without an
external address or geocoding source. See "Rejected methods" at the bottom of
this file for approaches that looked promising and produced wrong answers.

Usage
-----
    python fill_address.py output_chunk*.xlsx
    python fill_address.py new_chunk.xlsx --reference "chunk*.xlsx"
    python fill_address.py input.xlsx --outdir ./out --report

All input files are pooled into one corpus before filling, so postcodes and
city/state pairs seen in any file help every file. Use --reference to pool in
extra files for lookups only, without rewriting them — worth doing when the
new file is small.

Pipeline order with select_domain.py does not matter; each script only touches
its own columns and preserves everything else. Running both gives one workbook
with `selected_url` and the address fills together.

Install
-------
    pip install pandas openpyxl

Output
------
A copy of each input workbook with the address cells filled in place (existing
values are never overwritten), filled cells shaded amber, and two columns
appended:

    address_fields_filled   which fields were filled on this row
    address_fill_method     how each was derived

Every fill is a machine-generated inference from other cells, not a retrieved
fact, and source rows may themselves contain errors. Human review is required
before use in any editorial, research or client-facing deliverable.
"""

from __future__ import annotations

import argparse
import glob
import logging
import re
import sys
from pathlib import Path

import pandas as pd

LOG = logging.getLogger("fill_address")

ADDR = ["street", "city", "zip", "state", "country"]
DERIVABLE = ["city", "state", "country"]        # street and zip are not
PROV_COLUMNS = ("address_fields_filled", "address_fill_method")
MIN_SUPPORT = 2          # a mapping needs corroboration from >= 2 rows

# ------------------------------------------------------------- dialling codes
DIAL = {
    "7": "Russia", "20": "Egypt", "27": "South Africa", "30": "Greece",
    "31": "Netherlands", "32": "Belgium", "33": "France", "34": "Spain",
    "36": "Hungary", "39": "Italy", "40": "Romania", "41": "Switzerland",
    "43": "Austria", "44": "UK", "45": "Denmark", "46": "Sweden",
    "47": "Norway", "48": "Poland", "49": "Germany", "51": "Peru",
    "52": "Mexico", "53": "Cuba", "54": "Argentina", "55": "Brazil",
    "56": "Chile", "57": "Colombia", "58": "Venezuela", "60": "Malaysia",
    "61": "Australia", "62": "Indonesia", "63": "Philippines",
    "64": "New Zealand", "65": "Singapore", "66": "Thailand", "81": "Japan",
    "82": "South Korea", "84": "Vietnam", "86": "China", "90": "Turkey",
    "91": "India", "92": "Pakistan", "93": "Afghanistan", "94": "Sri Lanka",
    "95": "Myanmar", "98": "Iran", "212": "Morocco", "213": "Algeria",
    "216": "Tunisia", "218": "Libya", "220": "Gambia", "221": "Senegal",
    "225": "Ivory Coast", "233": "Ghana", "234": "Nigeria", "251": "Ethiopia",
    "254": "Kenya", "255": "Tanzania", "256": "Uganda", "260": "Zambia",
    "263": "Zimbabwe", "264": "Namibia", "267": "Botswana", "351": "Portugal",
    "352": "Luxembourg", "353": "Ireland", "354": "Iceland", "355": "Albania",
    "356": "Malta", "357": "Cyprus", "358": "Finland", "359": "Bulgaria",
    "370": "Lithuania", "371": "Latvia", "372": "Estonia", "373": "Moldova",
    "374": "Armenia", "375": "Belarus", "376": "Andorra", "377": "Monaco",
    "378": "San Marino", "380": "Ukraine", "381": "Serbia",
    "382": "Montenegro", "385": "Croatia", "386": "Slovenia",
    "387": "Bosnia and Herzegovina", "389": "North Macedonia",
    "420": "Czech Republic", "421": "Slovakia", "423": "Liechtenstein",
    "501": "Belize", "502": "Guatemala", "503": "El Salvador",
    "504": "Honduras", "505": "Nicaragua", "506": "Costa Rica",
    "507": "Panama", "509": "Haiti", "591": "Bolivia", "593": "Ecuador",
    "595": "Paraguay", "598": "Uruguay", "673": "Brunei", "679": "Fiji",
    "852": "Hong Kong", "853": "Macau", "855": "Cambodia", "856": "Laos",
    "880": "Bangladesh", "886": "Taiwan", "960": "Maldives",
    "961": "Lebanon", "962": "Jordan", "963": "Syria", "964": "Iraq",
    "965": "Kuwait", "966": "Saudi Arabia", "967": "Yemen", "968": "Oman",
    "970": "Palestine", "971": "United Arab Emirates", "972": "Israel",
    "973": "Bahrain", "974": "Qatar", "975": "Bhutan", "977": "Nepal",
    "992": "Tajikistan", "993": "Turkmenistan", "994": "Azerbaijan",
    "995": "Georgia", "996": "Kyrgyzstan", "998": "Uzbekistan",
}
CA_AREA = {
    "204", "226", "236", "249", "250", "263", "289", "306", "343", "354",
    "365", "367", "368", "382", "403", "416", "418", "428", "431", "437",
    "438", "450", "468", "474", "506", "514", "519", "548", "579", "581",
    "584", "587", "604", "613", "639", "647", "672", "683", "705", "709",
    "742", "753", "778", "780", "782", "807", "819", "825", "867", "873",
    "879", "902", "905",
}
TOLL_FREE = {"800", "833", "844", "855", "866", "877", "888"}

# postcode shapes that identify exactly one country
ZIP_PATTERNS = [
    (r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$", "UK"),
    (r"^[A-Z]\d[A-Z]\s*\d[A-Z]\d$", "Canada"),
    (r"^\d{4}\s?[A-Z]{2}$", "Netherlands"),
    (r"^L-\s?\d{4}$", "Luxembourg"),
    (r"^\d{2}-\d{3}$", "Poland"),
    (r"^\d{4}-\d{3}$", "Portugal"),
    (r"^\d{5}-\d{3}$", "Brazil"),
    (r"^\d{3}-\d{4}$", "Japan"),
    (r"^\d{5}-\d{4}$", "USA"),
    (r"^[A-Z]{1,2}\d{2}\s?[A-Z\d]{4}$", "Ireland"),
]
# Crown Dependencies use UK-style codes but are not the UK
CROWN = [(r"^JE\d", "Jersey"), (r"^GY\d", "Guernsey"), (r"^IM\d", "Isle of Man")]

US_STATE_ABBR = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut",
    "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida",
    "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska",
    "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico",
}
CA_PROV_ABBR = {
    "AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba",
    "NB": "New Brunswick", "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia", "NT": "Northwest Territories", "NU": "Nunavut",
    "ON": "Ontario", "PE": "Prince Edward Island", "QC": "Quebec",
    "SK": "Saskatchewan", "YT": "Yukon",
}


# -------------------------------------------------------------------- helpers
def norm(v) -> str | None:
    """Trimmed, whitespace-collapsed string, or None if effectively empty."""
    if not isinstance(v, str):
        return None
    v = " ".join(v.split())
    return v or None


def key(v) -> str | None:
    n = norm(v)
    return n.lower() if n else None


def looks_like_zip(v) -> bool:
    """Reject 'Hong Kong', 'Singapore 62' and other non-postcode values."""
    v = norm(v)
    if not v or len(v) > 12:
        return False
    return bool(re.search(r"\d", v)) and not re.search(r"[A-Za-z]{4,}", v)


def country_from_phone(phone) -> str | None:
    """Dialling code -> country. None where the code carries no signal."""
    p = norm(phone)
    if not p:
        return None
    digits = re.sub(r"[^\d+]", "", p)
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        return None                      # local format: no country signal
    rest = digits[1:]
    if rest.startswith("1") and len(rest) >= 4:
        area = rest[1:4]
        if area in TOLL_FREE:
            return None                  # shared across US and Canada
        return "Canada" if area in CA_AREA else "USA"
    for n in (3, 2, 1):                  # longest prefix wins
        if rest[:n] in DIAL:
            return DIAL[rest[:n]]
    return None


def parse_zip(z) -> tuple[str | None, str | None]:
    """(country, state) derivable from the postcode string itself."""
    s = norm(z)
    if not s:
        return None, None
    up = " ".join(s.upper().split())
    m = re.match(r"^([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$", up)         # "TX 77380-4910"
    if m:
        ab = m.group(1)
        if ab in US_STATE_ABBR:
            return "USA", US_STATE_ABBR[ab]
        if ab in CA_PROV_ABBR:
            return "Canada", CA_PROV_ABBR[ab]
    m = re.match(r"^([A-Z]{2})\s+([A-Z]\d[A-Z]\s?\d[A-Z]\d)$", up)  # "ON L8N 3J5"
    if m and m.group(1) in CA_PROV_ABBR:
        return "Canada", CA_PROV_ABBR[m.group(1)]
    for pat, ctry in CROWN:
        if re.match(pat, up):
            return ctry, None
    for pat, ctry in ZIP_PATTERNS:
        if re.match(pat, up):
            return ctry, None
    return None, None


# -------------------------------------------------------------------- lookups
def unambiguous_map(df, keys, target, min_support=MIN_SUPPORT) -> dict[str, str]:
    """{key: value} where the corpus agrees on one value, seen >= min_support
    times. A single row is not evidence: one bad row mapped postcode 08017 to
    Madrid, when 08017 is Barcelona."""
    cols = list(keys) + [target]
    if any(c not in df.columns for c in cols):
        return {}
    sub = df.dropna(subset=cols)
    if sub.empty:
        return {}
    k = sub[keys[0]].map(key)
    for extra in keys[1:]:
        k = k + "||" + sub[extra].map(key)
    tmp = pd.DataFrame({"k": k, "v": sub[target].map(norm)}).dropna()
    g = tmp.groupby("k")["v"].agg(["nunique", "count", "first"])
    g = g[(g["nunique"] == 1) & (g["count"] >= min_support)]
    return {kk: r["first"] for kk, r in g.iterrows()}


def build_lookups(corpus: pd.DataFrame, min_support=MIN_SUPPORT) -> dict:
    """Corpus-wide reference maps, computed once over every input row."""
    L = {
        "zip_to": {f: unambiguous_map(corpus, ("zip",), f, min_support)
                   for f in DERIVABLE},
        "city_country_state": unambiguous_map(corpus, ("city", "country"), "state", min_support),
        "city_state_country": unambiguous_map(corpus, ("city", "state"), "country", min_support),
        "city_to_country": unambiguous_map(corpus, ("city",), "country", min_support),
        "state_to_country": unambiguous_map(corpus, ("state",), "country", min_support),
        "name_country": unambiguous_map(corpus, ("_nm",), "country", min_support),
    }
    LOG.info("lookups: %d postcodes, %d city+country pairs, %d states, %d names",
             len(L["zip_to"]["country"]), len(L["city_country_state"]),
             len(L["state_to_country"]), len(L["name_country"]))
    return L


# ------------------------------------------------------------------ filling
def fill_row(row, L: dict) -> dict[str, tuple[str, str]]:
    """{field: (value, method)} for cells this row can justify filling.

    Join keys always come from values *present in the row*, never from values
    inferred earlier in this function - one guess must not seed the next.
    """
    out: dict[str, tuple[str, str]] = {}
    orig = {f: norm(row.get(f)) for f in ADDR}

    def put(field, value, method):
        if orig[field] or field in out or not norm(value):
            return
        if field == "zip" and not looks_like_zip(value):
            return
        out[field] = (norm(value), method)

    phone_country = country_from_phone(row.get("company_phone"))

    # 1. the postcode itself: an embedded state code, or a country-specific shape
    zc, zs = parse_zip(orig["zip"])
    if zs:
        put("state", zs, "postcode_state_code")
    if zc:
        put("country", zc, "postcode_format")

    # 2. the identical postcode elsewhere in the corpus. Short numeric codes are
    #    reused across countries, so those need the row's own country to agree.
    zk = key(orig["zip"])
    if zk:
        short = len(re.sub(r"[^A-Za-z0-9]", "", zk)) < 5
        ref = L["zip_to"]["country"].get(zk)
        mine = orig["country"] or zc
        if not short or (mine and ref and key(mine) == key(ref)):
            for f in DERIVABLE:
                put(f, L["zip_to"][f].get(zk), "exact_postcode_elsewhere")

    # 3. dialling code
    if phone_country:
        put("country", phone_country, "phone_dial_code")

    # 4. place-name pairs within the corpus
    ci, st, co = key(orig["city"]), key(orig["state"]), key(orig["country"])
    if ci and co:
        put("state", L["city_country_state"].get(f"{ci}||{co}"), "city_country_pair")
    if st:
        put("country", L["state_to_country"].get(st), "state_implies_country")
    if ci and st:
        put("country", L["city_state_country"].get(f"{ci}||{st}"), "city_state_pair")
    if ci:
        put("country", L["city_to_country"].get(ci), "city_implies_country")

    # 5. same company elsewhere in the corpus. Country only, and only when the
    #    dialling code independently agrees - a multinational's other offices
    #    are a different address, not this one.
    nm = key(row.get("_nm"))
    if nm and phone_country:
        grp = L["name_country"].get(nm)
        if grp and key(grp) == key(phone_country):
            put("country", grp, "same_company_corroborated")
    return out


# ------------------------------------------------------------------- workbook
METHOD_ROWS = [
    ("Address completion", ""),
    ("", ""),
    ("What was filled", "Empty address cells were filled only where the value is derivable from other data. Filled cells are shaded amber; address_fields_filled and address_fill_method record what changed and why. Existing values were never overwritten."),
    ("Nothing was invented", "A postcode cannot be derived from a street name plus a city or state - one city spans many postcodes - so zip was never filled from address parts. A street address is unique to the entity and derivable from nothing else, so street was never filled."),
    ("", ""),
    ("Fill methods", ""),
    ("postcode_state_code", "The zip field already contained a state or province code: 'TX 77380-4910' yields Texas and USA."),
    ("postcode_format", "The postcode shape identifies exactly one country: UK, Canadian, Dutch, Polish, Portuguese, Brazilian, Japanese, Irish, Luxembourgish or US ZIP+4. Jersey, Guernsey and Isle of Man are recorded separately from the UK."),
    ("exact_postcode_elsewhere", "The identical postcode appears on other corpus rows which agree on one city/state/country, supported at least twice. Codes under five characters also require the row's own country to match."),
    ("phone_dial_code", "The international dialling code identifies the country. North American numbers split into Canada and USA by area code; shared toll-free codes are treated as no signal."),
    ("city_country_pair", "City plus country map to one state across the corpus."),
    ("state_implies_country", "The state or region name belongs to exactly one country in the corpus."),
    ("same_company_corroborated", "Another row with the same company name gives a country, and the dialling code independently agrees."),
    ("", ""),
    ("Methods tested and rejected", ""),
    ("same company name (uncorroborated)", "Propagating an address from another row with the same name put a Milan address on Macquarie Asset Management, whose dialling code is Australian. Multinational offices are different addresses."),
    ("street + city implies zip", "Produced 'Hong Kong' as a postcode and a five-digit Bucharest code where Romanian codes are six, because some street cells hold bare place names."),
    ("city or state implies zip", "A city spans many postcodes. Not derivable, so not attempted."),
    ("", ""),
    ("Verification", "Every fill is a machine-generated inference from other cells, not a retrieved fact, and source rows may themselves contain errors. Human review is required before use in any editorial, research or client-facing deliverable."),
    ("", ""),
    ("Remaining gaps", "Street and postcode make up the large majority of empty address cells and are not recoverable by inference. Closing those needs an external address source - a geocoding API or a national postcode file. Data-residency terms are worth checking before sending address data to any such provider."),
]
HEADS = {"Address completion", "Fill methods", "Methods tested and rejected"}
WIDTHS = {
    "unique_id": 10, "company_name": 38, "street": 24, "city": 16, "zip": 14,
    "state": 18, "country": 16, "company_url": 30, "company_phone": 18,
    "_status": 16, "_filled": 14, "_sources": 12, "_confidence": 12,
    "_flags": 12, "clearbit_domains": 42, "selected_url": 28,
    "selected_source": 17, "match_confidence": 15, "review_flag": 21,
    "address_fields_filled": 22, "address_fill_method": 26,
}
NEW_COLS = set(PROV_COLUMNS) | {
    "selected_url", "selected_source", "match_confidence", "review_flag"}


def write_workbook(df, filled_cells, path, font="Arial", highlight=True):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cols = list(df.columns)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(cols)
    for i, c in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(name=font, size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2E75B6" if c in NEW_COLS else "1F3864")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=Side(style="thin", color="BFBFBF"))
    for rec in df.itertuples(index=False):
        ws.append(["" if pd.isna(v) else v for v in rec])

    amber = PatternFill("solid", fgColor="FFF2CC")
    blue = PatternFill("solid", fgColor="DDEBF7")
    sel = cols.index("selected_url") + 1 if "selected_url" in cols else None
    conf = cols.index("match_confidence") + 1 if "match_confidence" in cols else None
    for r in range(2, ws.max_row + 1):
        for cix in range(1, len(cols) + 1):
            cell = ws.cell(row=r, column=cix)
            cell.font = Font(name=font, size=10, bold=cix == sel)
            cell.alignment = Alignment(vertical="top")
            if cix == sel:
                cell.fill = blue
        if conf:
            ws.cell(row=r, column=conf).number_format = "0.000"
        if highlight:
            for f in filled_cells.get(r - 2, ()):
                ws.cell(row=r, column=cols.index(f) + 1).fill = amber
    for i, c in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = WIDTHS.get(c, 16)
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{ws.max_row}"
    ws.row_dimensions[1].height = 30

    ms = wb.create_sheet("Address fills")
    for a, b in METHOD_ROWS:
        ms.append([a, b])
    for r in range(1, ms.max_row + 1):
        a, b = ms.cell(row=r, column=1), ms.cell(row=r, column=2)
        bold = (a.value or "") in HEADS
        a.font = Font(name=font, size=11 if bold else 10, bold=bold or not b.value)
        b.font = Font(name=font, size=10)
        for cell in (a, b):
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    ms.column_dimensions["A"].width = 34
    ms.column_dimensions["B"].width = 118
    wb.save(path)


# ------------------------------------------------------------------- pipeline
def expand(patterns) -> list[Path]:
    out = []
    for pat in patterns:
        hits = [Path(p) for p in sorted(glob.glob(pat))]
        if not hits and Path(pat).exists():
            hits = [Path(pat)]
        if not hits:
            LOG.warning("no files matched: %s", pat)
        out += hits
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Fill derivable empty address cells across one or more workbooks.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="input .xlsx path(s); globs allowed")
    ap.add_argument("--outdir", default="./output", type=Path)
    ap.add_argument("--reference", nargs="*", default=[],
                    help="extra files pooled into the lookup corpus but not rewritten")
    ap.add_argument("--min-support", type=int, default=MIN_SUPPORT,
                    help="rows that must agree before a mapping is trusted")
    ap.add_argument("--suffix", default="_addr", help="added to each output filename")
    ap.add_argument("--no-highlight", action="store_true",
                    help="do not shade filled cells")
    ap.add_argument("--report", action="store_true",
                    help="also write a CSV of every filled row for review")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    paths = expand(args.inputs)
    if not paths:
        LOG.error("no input files")
        return 2

    frames = {}
    for p in paths:
        df = pd.read_excel(p)
        df = df.rename(columns={
                        "Street": "street",
                        "City": "city",
                        "Zip": "zip",
                        "State": "state",
                        "Country": "country",
                    })
        missing = [c for c in ADDR if c not in df.columns]
        if missing:
            LOG.error("%s: missing address column(s): %s", p.name, ", ".join(missing))
            return 2
        frames[p] = df
        LOG.info("read %s (%d rows)", p.name, len(df))

    pool = [df.assign(_src=str(p)) for p, df in frames.items()]
    for p in expand(args.reference):
        if p not in frames:
            ref = pd.read_excel(p)
            ref = ref.rename(columns={
                "Street": "street",
                "City": "city",
                "Zip": "zip",
                "State": "state",
                "Country": "country",
            })
            if all(c in ref.columns for c in ADDR):
                pool.append(ref.assign(_src=str(p)))
                LOG.info("reference %s (%d rows, lookups only)", p.name, len(ref))
    corpus = pd.concat(pool, ignore_index=True)
    corpus["_nm"] = corpus.get("company_name", pd.Series(dtype=object)).map(key)
    LOG.info("corpus: %d rows from %d file(s)", len(corpus), len(pool))
    L = build_lookups(corpus, args.min_support)

    args.outdir.mkdir(parents=True, exist_ok=True)
    grand = {f: 0 for f in ADDR}
    for p, df in frames.items():
        df = df.copy()
        for c in PROV_COLUMNS:
            df = df.drop(columns=[c], errors="ignore")
        df["_nm"] = df.get("company_name", pd.Series(dtype=object)).map(key)

        before = {f: int(df[f].isna().sum()) for f in ADDR}
        filled_cells, fields_col, method_col = {}, [], []
        for i, row in df.iterrows():
            fills = fill_row(row, L)
            if not fills:
                fields_col.append(None)
                method_col.append(None)
                continue
            for f, (v, _m) in fills.items():
                df.at[i, f] = v
            filled_cells[df.index.get_loc(i)] = set(fills)
            fields_col.append(", ".join(sorted(fills)))
            method_col.append(", ".join(sorted({m for _, m in fills.values()})))
        df["address_fields_filled"] = fields_col
        df["address_fill_method"] = method_col
        df = df.drop(columns=["_nm"])

        counts = {f: sum(1 for s in filled_cells.values() if f in s) for f in ADDR}
        for f in ADDR:
            grand[f] += counts[f]
        dest = args.outdir / f"{p.stem}{args.suffix}.xlsx"
        write_workbook(df, filled_cells, dest, highlight=not args.no_highlight)
        LOG.info("%s -> %s", p.name, dest.name)
        LOG.info("  %d rows touched, %d cells filled  %s",
                 len(filled_cells), sum(counts.values()),
                 {k: v for k, v in counts.items() if v})
        LOG.info("  still empty: %s",
                 {f: before[f] - counts[f] for f in ADDR})
        if args.report:
            keep = df["address_fields_filled"].notna()
            cols = [c for c in (["unique_id", "company_name", "company_phone"]
                                + ADDR + list(PROV_COLUMNS)) if c in df.columns]
            rp = args.outdir / f"{p.stem}{args.suffix}_report.csv"
            df.loc[keep, cols].to_csv(rp, index=False)
            LOG.info("  report -> %s (%d rows)", rp.name, int(keep.sum()))

    LOG.info("done: %d file(s), %d cells filled in total %s",
             len(frames), sum(grand.values()), {k: v for k, v in grand.items() if v})
    if not grand["zip"] and not grand["street"]:
        LOG.info("street and zip filled 0 by design - see the 'Address fills' "
                 "sheet for why, and use a geocoding source to close those gaps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
