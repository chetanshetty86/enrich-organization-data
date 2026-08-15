"""Central configuration.

Override any of these with CLI flags in run.py, or edit here. Everything that touches an external service is tunable so you can dial the job up/down without code changes.
"""

import re
from dataclasses import dataclass, field

# ---- Columns (exact headers in the workbook) ----
COL_ID = "unique_id"
COL_NAME = "company_name"
COL_STREET = "street"
COL_CITY = "city"
COL_ZIP = "zip"
COL_STATE = "state"
COL_COUNTRY = "country"
COL_URL = "company_url"
COL_PHONE = "company_phone"

ADDRESS_FIELDS = [COL_STREET, COL_CITY, COL_ZIP, COL_STATE, COL_COUNTRY]
FILLABLE_FIELDS = ADDRESS_FIELDS + [COL_URL, COL_PHONE]
ALL_COLUMNS = [COL_ID, COL_NAME] + ADDRESS_FIELDS + [COL_URL, COL_PHONE]

# ---- What counts as "no value" -------------------------------------------
# ONE vocabulary, shared by the cleaning pass and the filler. They used to keep
# separate lists, and the filler's was much shorter: it knew "NULL" but not
# "Undefined". So on a raw workbook every "Undefined" city/state/country looked
# like real data -- never filled, echoed straight into the output, and worse,
# concatenated into the geocoder query as "Undefined, Undefined, Undefined".
# Anything added here is honoured by both halves of the project.
SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "null",
        "nulo",
        "undefined",
        "undef",
        "n/a",
        "n\\a",
        "na",
        "n.a.",
        "n.a",
        "none",
        "none.",
        "nil",
        "nan",
        "unknown",
        "not available",
        "not applicable",
        "not provided",
        "no data",
        "missing",
        "blank",
        "empty",
        "tbd",
        "tbc",
        "to be confirmed",
        "nenhuma",
        "nenhum",
        "sem informacao",
        "sin datos",
        "no aplica",
        # Excel error literals -- conversion artefacts, not values.
        "#n/a",
        "#name?",
        "#ref!",
        "#value!",
        "#null!",
        "#div/0!",
        "#num!",
        "0",
        "00",
        "000",
    }
)
# A cell made up entirely of punctuation ("...", "--", "//", "??").
JUNK_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)
# A single character repeated ("xxxx", "----").
JUNK_REPEAT_RE = re.compile(r"^(.)\1{1,}$")


def is_missing_text(value: str) -> bool:
    """True if the text is a placeholder rather than a value.

    Args:
        value: The cell text, already coerced to str.

    Returns:
        True for a known sentinel or a punctuation-only / repeated-character
        cell.
    """
    s = value.strip()
    if s.lower() in SENTINELS:
        return True
    if JUNK_ONLY_RE.match(s):
        return True
    return bool(len(s) > 1 and JUNK_REPEAT_RE.match(s))


@dataclass
class Settings:
    """Configuration settings for the application."""

    # ---- IO ----
    input_path: str = (
        r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop"
        r"\zoominfo_clean\ZI_Info_Final_data\ZI_Clearbit_DDGS"
        r"\clean_companies_joined.xlsx"
    )
    output_path: str = ""  # default: <input>_filled.xlsx (set in run.py)
    checkpoint_db: str = ""  # default: <input>.progress.sqlite (set in run.py)
    sheet_name: str | int = 0
    limit: int | None = None  # process only first N rows (testing)

    # ---- Concurrency / throughput ----
    workers: int = 16  # concurrent rows in flight
    commit_every: int = 200  # flush results to sqlite every N rows

    # ---- Rate limits (seconds between calls, PER provider) ----
    # Public Nominatim requires >= 1s. Self-hosted Photon/Nominatim: set ~0.
    geocode_min_interval: float = 1.1
    # Raised from 1.5s. Combined with a pinned backend list this cuts the
    # request rate to search engines by roughly an order of magnitude.
    search_min_interval: float = 3.0
    # Fraction of the interval added at random, so the cadence is not a fixed
    # metronome.
    search_jitter: float = 0.4
    # ddgs backends to use. "auto" fans out to all nine engines per lookup;
    # these are the ones observed still answering with HTTP 200. Comma-delimited.
    search_backend: str = "yandex,yahoo,duckduckgo"
    # Consecutive failures before search is paused entirely.
    search_failure_threshold: int = 5
    # How long to stop calling search once the breaker trips. Rows still
    # process; they simply get no domain from search during the pause.
    search_pause_seconds: float = 600.0
    http_concurrency: int = 8  # simultaneous website fetches (scraping)

    # ---- Provider endpoints ----
    # Point these at a self-hosted instance for real scale (see README).
    nominatim_base: str = "https://nominatim.openstreetmap.org"
    user_agent: str = "chetan-address-filler/1.0 (contact: chetan.shetty@gmail.com)"
    request_timeout: float = 15.0

    # ---- Feature toggles ----
    fill_url: bool = True  # find company_url when missing
    fill_phone: bool = True  # try to recover phone by scraping
    scrape_enabled: bool = True  # allow website scraping for street/phone
    use_clearbit_autocomplete: bool = False  # legacy/unsupported; off by default
    # Off by default. Enabling it sends page text and company names to Azure
    # OpenAI, which is a data-handling decision, and it costs money per row.
    # It only ever runs where deterministic extraction found nothing.
    llm_fallback: bool = False

    # ---- Matching thresholds ----
    fuzzy_conflict_threshold: int = 80  # <this => present cell conflicts w/ source
    min_geocode_confidence: float = 0.30  # skip low-confidence geocodes for fills

    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Initialize headers with the user agent."""
        self.headers = {"User-Agent": self.user_agent}


SOCIAL_OR_AGGREGATOR = {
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
    # Directories and data vendors that rank well for firm names but are not the
    # firm. Each of these was returned as a "match" during a 50-row trial.
    "lawyers.com",
    "salezshark.com",
    "martindale.com",
    "avvo.com",
    "justia.com",
    "findlaw.com",
    "legal500.com",
    "chambers.com",
    "chambersandpartners.com",
    "lawsociety.org.uk",
    "sra.org.uk",
    "register.fca.org.uk",
    "fca.org.uk",
    "bing.com",
    "google.com",
    "duckduckgo.com",
    "rocketreach.co",
    "apollo.io",
    "lusha.com",
    "signalhire.com",
    "leadiq.com",
    "kaspr.io",
    "cbinsights.com",
    "trustpilot.com",
    "glassdoor.co.uk",
    "companieshouse.gov.uk",
    "opencorporates.com",
    "bloomberglaw.com",
    "law.com",
    "lawyer.com",
    "superlawyers.com",
    "bestlawyers.com",
    "lawjobs.com",
    "linkedin.cn",
    "amazonaws.com",
    "wordpress.com",
    "wixsite.com",
    "godaddysites.com",
    "sites.google.com",
}

# Global settings instance
settings = Settings()
