"""Offline validation of the data-quality pass. No network, no input file.

Every case below is a real value taken from a full scan of the firmographics
extract, so this doubles as a record of what the source actually contains. The
cases that matter most are the ones asserting that something is NOT changed:

  - accented Latin text (Portuguese, Spanish, Turkish) must survive intact,
  - "Limited" must not become "Ltd",
  - "Khaitan & Co" must not lose its ampersand,
  - a URL query string must not be mistaken for character corruption.

Run:  python -m src.dq_selftest
"""

import logging
import sys
from typing import Any

from .dq_clean import SOURCE_COLUMNS, CleanSettings, clean_row

logger = logging.getLogger(__name__)

S = CleanSettings()


class Checker:
    """Records pass/fail results."""

    def __init__(self) -> None:
        """Start with no failures."""
        self.failures = 0
        self.total = 0

    def check(self, label: str, got: Any, want: Any) -> None:
        """Assert equality and log the outcome."""
        self.total += 1
        if got == want:
            logger.info("PASS  %s", label)
            return
        self.failures += 1
        logger.info("FAIL  %s", label)
        logger.info("        got:  %r", got)
        logger.info("        want: %r", want)


def clean(**kw: str) -> dict[str, Any]:
    """Clean a single synthetic row, defaulting the fields not under test.

    The defaults must be valid: an empty name or id raises its own flags, which
    would swamp whatever the caller is actually asserting.
    """
    row: dict[str, Any] = dict.fromkeys(SOURCE_COLUMNS, "")
    row["unique_id"] = "1"
    row["company_name"] = "Jenner & Block LLP"
    row.update(kw)
    return clean_row(row, S)


def test_sentinels(c: Checker) -> None:
    """Placeholder text becomes empty in every column."""
    for junk in (
        "NULL",
        "Undefined",
        "N/A",
        "n/a",
        "NA",
        "-",
        "None",
        "#NAME?",
        "#N/A",
        "...",
        "//",
        "----",
        "??",
        "Nenhuma",
        "Unknown",
        "0",
    ):
        r = clean(
            city=junk,
            street=junk,
            zip=junk,
            state=junk,
            country=junk,
            company_url=junk,
            company_phone=junk,
        )
        remaining = [
            col
            for col in (
                "city",
                "street",
                "zip",
                "state",
                "country",
                "company_url",
                "company_phone",
            )
            if r[col] != ""
        ]
        c.check(f"{junk!r} emptied everywhere", remaining, [])
    c.check(
        "sentinel name is unusable",
        clean(company_name="N/A")["_dq_severity"],
        "unusable",
    )
    c.check(
        "junk-only name is unusable",
        clean(company_name="...")["_dq_severity"],
        "unusable",
    )


def test_accents_survive(c: Checker) -> None:
    """Correct accented text must not be treated as corruption."""
    for name in (
        "MU\u00d1OZ LOPEZ",
        "URBANPRAXIS - SOCIEDADE DE AVALIA\u00c7\u00c3O DE BENS LDA",
        "COMPA\u00d1IA GOODYEAR DEL PERU S.A.",
        "FACIO Y CA\u00d1AS",
        "Coulthurst\u2019s",
    ):
        flags = [
            f
            for f in clean(company_name=name)["_dq_flags"].split(";")
            if "encoding" in f
        ]
        c.check(f"no encoding flag on {name[:30]!r}", flags, [])
    c.check(
        "cedilla preserved",
        clean(street="Av. Marathon 1315, \u00d1u\u00f1oa")["street"],
        "Av. Marathon 1315, \u00d1u\u00f1oa",
    )


def test_corruption_flagged(c: Checker) -> None:
    """Genuine corruption is reported, never guessed at."""
    c.check(
        "U+FFFD flagged",
        "street:encoding_loss_replacement_char"
        in clean(street="Gro\ufffder Grasbrook 9")["_dq_flags"],
        True,
    )
    c.check(
        "value left as found",
        clean(street="Gro\ufffder Grasbrook 9")["street"],
        "Gro\ufffder Grasbrook 9",
    )
    c.check(
        "lossy '?' flagged",
        "street:encoding_loss_question_mark"
        in clean(street="ul. Wa?y Jagiello?skie 10/16")["_dq_flags"],
        True,
    )
    c.check(
        "real mojibake flagged",
        "company_name:encoding_mojibake_suspected"
        in clean(company_name="Caf\u00c3\u00a9 Legal Ltd")["_dq_flags"],
        True,
    )
    r = clean(company_url="http://www.pedreschilaw.com/page.php?id=6")
    c.check(
        "query string not flagged",
        "encoding_loss_question_mark" in r["_dq_flags"],
        False,
    )
    c.check(
        "query string preserved",
        r["company_url"],
        "http://www.pedreschilaw.com/page.php?id=6",
    )


def test_invisible_chars(c: Checker) -> None:
    """Zero-width and typographic characters are normalised."""
    c.check(
        "NBSP to space",
        clean(company_name="Simmons\u00a0&\u00a0Simmons Adaptive")["company_name"],
        "Simmons & Simmons Adaptive",
    )
    r = clean(zip="\ufeffPA 15317-8572")
    c.check(
        "BOM stripped and state split",
        (r["zip"], r["state_from_zip"]),
        ("15317-8572", "PA"),
    )
    c.check(
        "soft hyphen deleted",
        clean(company_url="www.goerling-\u00adacker.com")["company_url"],
        "https://www.goerling-acker.com",
    )
    c.check(
        "en dash to hyphen",
        clean(street="Sun Court, 66 \u2013 67 Cornhill")["street"],
        "Sun Court, 66 - 67 Cornhill",
    )
    c.check(
        "line separator removed",
        clean(street="Suite 940\u2028")["street"],
        "Suite 940",
    )


def test_whitespace_and_punctuation(c: Checker) -> None:
    """Whitespace, duplicated punctuation and edge punctuation are tidied."""
    r = clean(
        company_name="White  & Case",
        street="111 Cashel Street,,",
        city="Langenthal   ",
        zip="CA  92660-5946",
    )
    c.check("internal double space", r["company_name"], "White & Case")
    c.check("trailing commas removed", r["street"], "111 Cashel Street")
    c.check("city trimmed", r["city"], "Langenthal")
    c.check("state split from zip", (r["zip"], r["state"]), ("92660-5946", "CA"))
    c.check("duplicated hyphen", clean(zip="02--676")["zip"], "02-676")
    c.check(
        "html entity decoded",
        clean(company_name="Trianel GmbH &amp; Co. KG")["company_name"],
        "Trianel GmbH & Co. KG",
    )


def test_suffixes(c: Checker) -> None:
    """Suffix handling changes presentation only, never the entity form."""
    c.check("LTD. to Ltd", clean(company_name="Acme LTD.")["company_name"], "Acme Ltd")
    c.check(
        "Limited is not rewritten",
        clean(company_name="Acme Limited")["company_name"],
        "Acme Limited",
    )
    c.check(
        "Limited and Ltd share a family",
        clean(company_name="Acme Limited")["company_name_suffix_family"],
        clean(company_name="Acme Ltd")["company_name_suffix_family"],
    )
    c.check(
        "base strips the suffix",
        clean(company_name="Acme Ltd")["company_name_base"],
        "Acme",
    )
    # The reason canonicalisation rewrites in place rather than rebuilding.
    c.check(
        "ampersand kept",
        clean(company_name="Khaitan & Co")["company_name"],
        "Khaitan & Co.",
    )
    c.check(
        "ampersand base",
        clean(company_name="Khaitan & Co")["company_name_base"],
        "Khaitan",
    )
    c.check(
        "comma before suffix kept",
        clean(company_name="Trafton, Matzen, Belleau & Frenette, LLP")["company_name"],
        "Trafton, Matzen, Belleau & Frenette, LLP",
    )
    r = clean(company_name="Trianel wind power plant Borkum GmbH & Co. KG")
    c.check(
        "GmbH & Co. KG intact",
        r["company_name"],
        "Trianel wind power plant Borkum GmbH & Co. KG",
    )
    c.check(
        "GmbH & Co. KG is its own family", r["company_name_suffix_family"], "GMBHCOKG"
    )
    r = clean(company_name="Sunrise Pty Ltd")
    c.check("Pty Ltd base", r["company_name_base"], "Sunrise")
    c.check("Pty Ltd suffix", r["company_name_suffix"], "Pty Ltd")
    c.check(
        "no suffix, no change",
        clean(company_name="Ernst & Young")["company_name"],
        "Ernst & Young",
    )
    c.check(
        "no suffix, no family",
        clean(company_name="Ernst & Young")["company_name_suffix_family"],
        "",
    )


def test_casing(c: Checker) -> None:
    """Shouted names are recased without destroying acronyms."""
    c.check(
        "shouted name recased",
        clean(company_name="BEST & FLANAGAN LLP")["company_name"],
        "Best & Flanagan LLP",
    )
    c.check(
        "vowel-poor acronym kept", clean(company_name="DGFLA")["company_name"], "DGFLA"
    )
    c.check(
        "hyphenated acronym kept",
        clean(company_name="CMS-CMNO")["company_name"],
        "CMS-CMNO",
    )
    c.check("short acronym kept", clean(company_name="TSN")["company_name"], "TSN")
    c.check(
        "real word recased", clean(company_name="WALLESS")["company_name"], "Walless"
    )
    c.check(
        "Spanish particle lowercased",
        clean(company_name="FACIO Y CA\u00d1AS")["company_name"],
        "Facio y Ca\u00f1as",
    )
    c.check(
        "Portuguese particle lowercased",
        clean(company_name="LAPA GOES E GOES ADVOGADOS")["company_name"],
        "Lapa Goes e Goes Advogados",
    )
    c.check(
        "all-lowercase recased",
        clean(company_name="keleher & mcleod")["company_name"],
        "Keleher & McLeod",
    )
    c.check(
        "O' handled",
        clean(company_name="STARN O'TOOLE MARCUS & FISHER")["company_name"],
        "Starn O'Toole Marcus & Fisher",
    )
    c.check(
        "possessive not capitalised",
        clean(company_name="Coulthurst's")["company_name"],
        "Coulthurst's",
    )
    # "Mac" is genuinely split in usage, so it is left alone.
    c.check(
        "Mac left alone",
        clean(company_name="macovei and partners")["company_name"],
        "Macovei and Partners",
    )


def test_name_pollution(c: Checker) -> None:
    """Office locations, aliases and stray URLs are extracted, not deleted."""
    r = clean(company_name="Thompson Coburn LLP, St Louis")
    c.check("location extracted", r["company_name_location_hint"], "St Louis")
    c.check(
        "location flagged",
        "company_name:name_has_trailing_location" in r["_dq_flags"],
        True,
    )
    # Stripping is the default, and here it is corroborated: the hint filled an
    # empty city, so removing it from the name loses nothing.
    c.check("location removed from name", r["company_name"], "Thompson Coburn LLP")
    c.check("city took the location", r["city"], "St Louis")
    # The bug this ordering fixed: a trailing location used to hide the suffix
    # from the matcher, leaving it embedded in the supposedly bare name.
    c.check("base is bare", r["company_name_base"], "Thompson Coburn")
    c.check("suffix still identified", r["company_name_suffix"], "LLP")
    keep = CleanSettings(strip_name_location=False)
    row: dict[str, Any] = dict.fromkeys(SOURCE_COLUMNS, "")
    row["unique_id"] = "1"
    row["company_name"] = "Thompson Coburn LLP, St Louis"
    r2 = clean_row(row, keep)
    c.check(
        "--keep-name-location leaves the name",
        r2["company_name"],
        "Thompson Coburn LLP, St Louis",
    )
    c.check("base still bare when kept", r2["company_name_base"], "Thompson Coburn")
    # Not corroborated: the trailing token contradicts a populated city, so it
    # is probably a partner surname and the name must not be edited.
    r3 = clean(company_name="Smith, Johnson", city="Leeds")
    c.check("uncorroborated name left alone", r3["company_name"], "Smith, Johnson")
    c.check("populated city untouched", r3["city"], "Leeds")
    c.check(
        "disagreement flagged",
        "company_name:name_location_disagrees_with_city" in r3["_dq_flags"],
        True,
    )
    # Corroborated by an existing city: safe to strip, city already correct.
    r4 = clean(company_name="Reed Smith, London", city="London")
    c.check("corroborated strip", r4["company_name"], "Reed Smith")
    c.check("city unchanged", r4["city"], "London")
    # Fuzzy corroboration, so "St Louis"/"Saint Louis" still counts.
    r5 = clean(company_name="Thompson Coburn LLP, St Louis", city="Saint Louis")
    c.check("fuzzy corroboration", r5["company_name"], "Thompson Coburn LLP")
    c.check(
        "suffix is not read as a location",
        clean(company_name="Trafton, Matzen, Belleau & Frenette, LLP")[
            "company_name_location_hint"
        ],
        "",
    )
    r = clean(company_name="DLA Piper LLP (US)")
    c.check("alias extracted", r["company_name_alias"], "US")
    c.check("alias kept in the name", r["company_name"], "DLA Piper LLP (US)")
    r = clean(company_name="Ford Harrison https://www.fordharrison.com/LouisWilson")
    c.check("url removed from name", r["company_name"], "Ford Harrison")
    c.check("url recovered to its own column", r["company_domain"], "fordharrison.com")


def test_geography(c: Checker) -> None:
    """Countries are canonicalised; unknowns are flagged rather than guessed."""
    c.check(
        "USA",
        (clean(country="USA")["country"], clean(country="USA")["country_iso2"]),
        ("United States", "US"),
    )
    c.check(
        "UK",
        (clean(country="UK")["country"], clean(country="UK")["country_iso2"]),
        ("United Kingdom", "GB"),
    )
    c.check(
        "ampersand form mapped", clean(country="St Kitts & Nevis")["country_iso2"], "KN"
    )
    r = clean(country="Ruritania")
    c.check("unknown flagged", "country:country_unmapped" in r["_dq_flags"], True)
    c.check("unknown value preserved", r["country"], "Ruritania")
    c.check(
        "ambiguous 'Georgia' flagged, not guessed",
        "country:country_unmapped" in clean(country="Georgia")["_dq_flags"],
        True,
    )
    c.check(
        "city-as-state flagged",
        "state:state_looks_like_city" in clean(state="Paris")["_dq_flags"],
        True,
    )
    c.check("genuine state is clean", clean(state="California")["_dq_flags"], "")
    r = clean(zip="Arkansas  72902")
    c.check("full state name split", (r["zip"], r["state"]), ("72902", "Arkansas"))
    c.check("postal country prefix removed", clean(zip="D-10178")["zip"], "10178")
    c.check(
        "locality in zip flagged",
        "zip:zip_has_no_digits" in clean(zip="SAO PAULO")["_dq_flags"],
        True,
    )
    r = clean(state="Ontario", zip="ON  M5H 2N2")
    c.check("present state not overwritten", r["state"], "Ontario")
    c.check("zip prefix still recorded", r["state_from_zip"], "ON")


def test_url_and_phone(c: Checker) -> None:
    """URL and phone normalisation, including misplaced values."""
    c.check(
        "scheme kept",
        clean(company_url="https://www.sopherco.com/")["company_url"],
        "https://www.sopherco.com",
    )
    c.check(
        "domain derived",
        clean(company_url="https://www.sopherco.com/")["company_domain"],
        "sopherco.com",
    )
    c.check(
        "scheme added",
        clean(company_url="www.marks-clerk.com ")["company_url"],
        "https://www.marks-clerk.com",
    )
    # The raw string is rejected as a URL and captured as an email. The site is
    # then inferred from the host by promote_recovered, and flagged -- see
    # test_promotion.
    r = clean(company_url="https://Jamie.dawson@advocates.org.uk/")
    c.check("email captured", r["company_email"], "Jamie.dawson@advocates.org.uk")
    c.check(
        "email string not kept as the url",
        "Jamie.dawson" in r["company_url"],
        False,
    )
    c.check(
        "aggregator flagged",
        "company_url:url_is_social_or_aggregator"
        in clean(company_url="https://www.linkedin.com/in/someone")["_dq_flags"],
        True,
    )
    c.check(
        "label removed",
        clean(company_phone="T   +420 222 513 681")["company_phone"],
        "+420 222 513 681",
    )
    c.check(
        "BOM removed",
        clean(company_phone="\ufeff704.335.2735")["company_phone"],
        "704.335.2735",
    )
    r = clean(company_phone="+964 66 257 4970,  +964 66 257 4971")
    c.check("first number kept", r["company_phone"], "+964 66 257 4970")
    c.check("second number preserved", r["company_phone_extra"], "+964 66 257 4971")
    c.check(
        "multiple flagged",
        "company_phone:phone_multiple_values" in r["_dq_flags"],
        True,
    )
    c.check(
        "annotation removed",
        clean(company_phone="250-0788302169 (office);  252 571098")["company_phone"],
        "250-0788302169",
    )
    r = clean(company_phone="http://www.aamcabogados.com")
    c.check("url in phone column emptied", r["company_phone"], "")
    c.check("url recovered", r["company_domain"], "aamcabogados.com")
    c.check(
        "dropped fragment flagged",
        "company_phone:phone_fragment_dropped"
        in clean(company_phone="+54 11 4384  8418 / 8421")["_dq_flags"],
        True,
    )


def test_promotion(c: Checker) -> None:
    """Recovered values land in the core columns, but never displace input."""
    # Office city trailing the firm name fills an empty city.
    r = clean(company_name="Thompson Coburn LLP, St Louis")
    c.check("city filled from name", r["city"], "St Louis")
    c.check(
        "inference is flagged",
        "city:city_inferred_from_company_name" in r["_dq_flags"],
        True,
    )
    # ...but a city that was already there wins, and the mismatch stops the
    # name from being edited too.
    r = clean(company_name="Reed Smith, London", city="Manchester")
    c.check("present city not displaced", r["city"], "Manchester")
    c.check(
        "no inference action", "filled_from_name_location" in r["_dq_actions"], False
    )
    c.check("name kept on mismatch", r["company_name"], "Reed Smith, London")
    # A country in the hint goes to country, not city.
    r = clean(company_name="Baker McKenzie, Germany")
    c.check("country from hint", r["country"], "Germany")
    c.check("city left empty", r["city"], "")
    # A US state in the hint goes to state.
    r = clean(company_name="Some Firm, Texas")
    c.check("state from hint", r["state"], "Texas")
    # Trailing country token is split off a city.
    r = clean(company_name="Curtis Thaxter, Portland USA")
    c.check("city split from country", r["city"], "Portland")
    c.check("country split from city", r["country"], "United States")
    # A domain rescued from the name becomes the URL.
    r = clean(company_name="Ford Harrison https://www.fordharrison.com/LouisWilson")
    c.check(
        "url promoted", r["company_url"], "https://www.fordharrison.com/LouisWilson"
    )
    # A corporate email host stands in for a missing website.
    r = clean(company_url="https://Jamie.dawson@advocates.org.uk/")
    c.check("url from email host", r["company_url"], "https://advocates.org.uk")
    c.check(
        "email inference flagged",
        "company_url:url_inferred_from_email_domain" in r["_dq_flags"],
        True,
    )
    # Consumer mail hosts must not be promoted.
    r = clean(company_url="https://someone@gmail.com/")
    c.check("freemail not promoted", r["company_url"], "")
    # A present URL is never replaced by an inferred one.
    r = clean(company_url="www.realsite.com", company_phone="info@other.com")
    c.check("present url kept", r["company_url"], "https://www.realsite.com")


def test_trailing_fragment_is_not_always_a_place(c: Checker) -> None:
    """An unrecognised legal suffix must not become a city.

    A full-file count found the commonest "cities" recovered from firm names were
    entity forms: "S.A. de C.V." (114 rows), "UAB" (49), "N.A." (24),
    "S. de R.L. de C.V." (21), "Lda." (12), plus practice descriptors such as
    "Solicitors" (10) and "Abogados" (10).
    """
    from .dq_clean import _is_place_like

    for junk in (
        "S.A. de C.V.",
        "S.A.. de C.V..",
        "UAB",
        "N.A.",
        "C.A.",
        "S. de R.L. de C.V.",
        "S.A.P.I. de C.V.",
        "Lda.",
        "Lda",
        "Solicitors",
        "Abogados",
        "Advogados",
        "CPA",
        "Associates",
    ):
        c.check(f"{junk!r} is not a place", _is_place_like(junk), False)
    for place in (
        "St Louis",
        "Portland USA",
        "London",
        "Belfast",
        "Chicago",
        "Kansas City",
        "Sao Paulo",
        "Los Angeles",
    ):
        c.check(f"{place!r} is a place", _is_place_like(place), True)
    # End to end: the suffix is stripped and no city is invented.
    r = clean(company_name="Grupo Industrial Saltillo, S.A. de C.V.")
    c.check("no phantom city", r["city"], "")
    c.check("suffix recognised", r["company_name_suffix"], "S.A. de C.V.")
    c.check("base is bare", r["company_name_base"], "Grupo Industrial Saltillo")
    c.check("UAB not a city", clean(company_name="Vilgerts, UAB")["city"], "")
    c.check(
        "Solicitors not a city",
        clean(company_name="Some Practice, Solicitors")["city"],
        "",
    )


def test_slim_output(c: Checker) -> None:
    """The delivered workbook carries only the nine core columns."""
    from .dq_clean import CORE_COLUMNS as CORE
    from .dq_clean import output_columns, output_headers

    s = CleanSettings()
    cols = output_columns(s)
    heads = output_headers(s)
    c.check("slim is the default", cols, list(CORE))
    c.check("nine columns", len(heads), 9)
    # The delivered header is `company_name`, but the value behind it is the bare
    # name: the full-suffix form is not emitted at all.
    c.check(
        "delivered headers",
        heads,
        [
            "unique_id",
            "company_name",
            "street",
            "city",
            "zip",
            "state",
            "country",
            "company_url",
            "company_phone",
        ],
    )
    c.check("company_name reads from the base key", cols[1], "company_name_base")
    c.check("full name not delivered", "company_name" in cols, False)
    wide = output_columns(CleanSettings(wide=True))
    wide_heads = output_headers(CleanSettings(wide=True))
    c.check("wide is opt-in and larger", len(wide) > len(cols), True)
    c.check(
        "wide keeps both name forms",
        wide[:3],
        ["unique_id", "company_name", "company_name_base"],
    )
    c.check("wide does not rename", wide_heads, wide)


def test_audit_trail(c: Checker) -> None:
    """Originals are preserved and every change is named."""
    r = clean(company_name="  ACME LTD.  ")
    c.check("raw kept verbatim", r["company_name_raw"], "  ACME LTD.  ")
    c.check("cleaned value", r["company_name"], "Acme Ltd")
    c.check("changed columns listed", r["_dq_changed"], "company_name")
    c.check("severity normalised", r["_dq_severity"], "normalised")
    r = clean(
        company_name="Jenner & Block LLP", city="Chicago", country="United States"
    )
    c.check("untouched row is clean", r["_dq_severity"], "clean")
    c.check("no actions on a clean row", r["_dq_actions"], "")


def main() -> int:
    """Run every case and report."""
    c = Checker()
    for test in (
        test_sentinels,
        test_accents_survive,
        test_corruption_flagged,
        test_invisible_chars,
        test_whitespace_and_punctuation,
        test_suffixes,
        test_casing,
        test_name_pollution,
        test_geography,
        test_url_and_phone,
        test_promotion,
        test_trailing_fragment_is_not_always_a_place,
        test_slim_output,
        test_audit_trail,
    ):
        logger.info("\n--- %s ---", test.__name__)
        test(c)
    logger.info("\n%d checks, %d failed", c.total, c.failures)
    logger.info("ALL PASS" if not c.failures else "SOME FAILED")
    return 1 if c.failures else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
