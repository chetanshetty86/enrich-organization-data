"""External-service adapters, all async and rate-limited.

Each is a thin, swappable function so you can repoint them (e.g. self-hosted Photon) without touching the
pipeline. Results are cached in the Store by the pipeline, not here, so caching
policy stays in one place.

"""

import asyncio
import logging
import random
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from rapidfuzz import fuzz

from .config import SOCIAL_OR_AGGREGATOR, Settings

# DDGS package moved names over time; support both, degrade gracefully.
try:
    from ddgs import DDGS  # newer
except Exception:  # pragma: no cover
    try:
        from duckduckgo_search import DDGS  # older
    except Exception:
        DDGS = None


class RateLimiter:
    """Enforce a minimum interval between calls to one provider."""

    def __init__(self, min_interval: float) -> None:
        """Initialize RateLimiter with a minimum interval in seconds."""
        self.min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        """Wait until the minimum interval has passed since the last call."""
        async with self._lock:
            gap = self.min_interval - (time.monotonic() - self._last)
            if gap > 0:
                await asyncio.sleep(gap)
            self._last = time.monotonic()


class SearchThrottle:
    """Politeness controller for the search layer.

    Spaces out calls, slows down when the far end complains, and stops calling
    altogether for a cooldown after repeated failures. Callers ask `allowed()`
    first: when the breaker is open it returns False immediately so the row
    carries on without a domain rather than the worker sleeping for minutes.
    """

    def __init__(
        self,
        min_interval: float,
        jitter: float = 0.4,
        failure_threshold: int = 5,
        pause_seconds: float = 600.0,
        max_backoff: float = 120.0,
    ) -> None:
        """Configure the throttle."""
        self.base_interval = min_interval
        self.jitter = jitter
        self.failure_threshold = failure_threshold
        self.pause_seconds = pause_seconds
        self.max_backoff = max_backoff
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._consecutive_failures = 0
        self._paused_until = 0.0
        self.calls = 0
        self.failures = 0
        self.skipped = 0

    async def allowed(self) -> bool:
        """Wait for the next slot; False means the breaker is open, skip."""
        async with self._lock:
            now = time.monotonic()
            if now < self._paused_until:
                self.skipped += 1
                return False
            # Each consecutive failure doubles the wait, up to a ceiling.
            interval = min(
                self.base_interval * (2**self._consecutive_failures),
                self.max_backoff,
            )
            interval += random.uniform(0, interval * self.jitter)
            gap = interval - (now - self._last)
            if gap > 0:
                await asyncio.sleep(gap)
            self._last = time.monotonic()
            self.calls += 1
            return True

    def succeeded(self) -> None:
        """Reset the backoff."""
        self._consecutive_failures = 0

    def failed(self, reason: str = "") -> None:
        """Record a failure and open the breaker once the threshold is hit."""
        self.failures += 1
        if reason == "empty":
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._paused_until = time.monotonic() + self.pause_seconds
            self._consecutive_failures = 0
            logging.warning(
                "Search paused for %.0fs after %d consecutive failures (%s). "
                "Rows continue without search-derived domains.",
                self.pause_seconds,
                self.failure_threshold,
                reason or "unknown",
            )


class Providers:
    """Holds the shared HTTP client + limiters.

    Injected into the pipeline so it can be replaced with fakes in tests.
    """

    def __init__(self, settings: Settings) -> None:
        """Initialize Providers with settings."""
        self.s = settings
        self.client = httpx.AsyncClient(
            headers=settings.headers,
            timeout=settings.request_timeout,
            follow_redirects=True,
        )
        self.geo_limiter = RateLimiter(settings.geocode_min_interval)
        self.search_limiter = SearchThrottle(
            settings.search_min_interval,
            jitter=getattr(settings, "search_jitter", 0.4),
            failure_threshold=getattr(settings, "search_failure_threshold", 5),
            pause_seconds=getattr(settings, "search_pause_seconds", 600.0),
        )
        self.http_sem = asyncio.Semaphore(settings.http_concurrency)
        # Present only when --llm is passed AND the AZURE_OPENAI_* variables are
        # set; the pipeline treats None as "no fallback available".
        self.llm: Any = None
        if getattr(settings, "llm_fallback", False):
            from .llm_extract import AddressLLM, LLMConfig

            cfg = LLMConfig()
            if cfg.configured:
                self.llm = AddressLLM(cfg)
                logging.info("LLM fallback enabled (deployment %s)", cfg.deployment)
            else:
                logging.warning(
                    "--llm requested but %s not set; continuing without it",
                    ", ".join(cfg.missing()),
                )

    async def aclose(self) -> None:
        """Close the HTTP client and the LLM client, if any."""
        await self.client.aclose()
        if self.llm is not None:
            await self.llm.aclose()

    # ---------- Geocoding (Nominatim REST) ----------

    async def geocode(self, query: str) -> dict[str, Any] | None:
        """Return canonical address components for a free-text query, or None.

        Works for both real addresses and POIs ('Google, Mountain View').
        """
        if not query or not query.strip():
            return None
        await self.geo_limiter.wait()
        url = f"{self.s.nominatim_base}/search"
        params = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": 1,
            "extratags": 1,
            "limit": 1,
        }
        data = await self._get_json(url, params)
        if not data:
            return None
        top = data[0]
        a = top.get("address", {}) or {}
        house = a.get("house_number", "")
        road = a.get("road") or a.get("pedestrian") or a.get("footway") or ""
        street = " ".join(x for x in [house, road] if x).strip()
        return {
            "street": street or None,
            "city": (
                a.get("city")
                or a.get("town")
                or a.get("village")
                or a.get("municipality")
                or a.get("county")
            ),
            "zip": a.get("postcode"),
            "state": a.get("state") or a.get("region"),
            "country": a.get("country"),
            "phone": (top.get("extratags", {}) or {}).get("phone")
            or (top.get("extratags", {}) or {}).get("contact:phone"),
            "confidence": float(top.get("importance", 0.0) or 0.0),
            "raw_display": top.get("display_name"),
        }

    # ---------- Domain / URL discovery ----------

    async def find_domain(self, company_name: str, hint: str = "") -> str | None:
        """Best-guess official domain for a company.

        DDGS is the primary source (Clearbit's free endpoint is discontinued/unsupported).
        """
        if not company_name:
            return None
        # Optional legacy Clearbit autocomplete (off by default).
        if self.s.use_clearbit_autocomplete:
            dom = await self._clearbit_domain(company_name)
            if dom:
                return dom
        if DDGS is None:
            return None
        if not await self.search_limiter.allowed():
            return None
        query = f"{company_name} official website {hint}".strip()
        try:
            results = await asyncio.to_thread(self._ddgs_text, query, 5)
        except Exception as e:
            # 429s and captcha pages surface here. Recording the failure backs
            # the next attempt off rather than knocking again on the same beat.
            self.search_limiter.failed(type(e).__name__)
            logging.debug("domain search failed for %r: %s", company_name, e)
            return None
        if not results:
            # An empty result set from every pinned engine usually means they
            # all refused, not that the firm has no website.
            self.search_limiter.failed("empty")
            return None
        self.search_limiter.succeeded()
        for r in results:
            href = r.get("href") or r.get("url") or ""
            dom = _clean_domain(href)
            if not dom or _is_junk_domain(dom):
                continue
            # A search hit is not evidence on its own. Taking the first result
            # unchecked assigned salezshark.com (a data vendor) to Thompson
            # Coburn, register.fca.org.uk to Ernst & Young and lawyers.com to
            # VCW Legal -- and the scraper then lifted THOSE sites' phone
            # numbers onto the firm's record.
            if not _domain_matches_name(dom, company_name):
                logging.debug("rejected %s for %r", dom, company_name)
                continue
            return dom
        return None

    def _ddgs_text(self, query: str, n: int) -> list[dict[str, Any]]:
        """Run DDGS text search synchronously against the pinned backends.

        `backend` defaults to "auto" in ddgs, which queries all nine engines for
        every lookup. Naming only the engines that still answer is both gentler
        and faster.
        """
        backend = getattr(self.s, "search_backend", "auto")
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=n, backend=backend))

    async def _clearbit_domain(self, name: str) -> str | None:
        """Fetch domain from Clearbit autocomplete API."""
        try:
            r = await self.client.get(
                "https://autocomplete.clearbit.com/v1/companies/suggest",
                params={"query": name},
            )
            if r.status_code < 400:
                arr = r.json()
                if arr and isinstance(arr, list):
                    return _clean_domain(arr[0].get("domain", ""))
        except Exception:
            logging.exception("Error fetching Clearbit domain")
        return None

    # ---------- Raw fetch (scraping) ----------

    async def fetch(self, url: str) -> httpx.Response | None:
        """Fetch a URL asynchronously, returning the response or None on failure."""
        async with self.http_sem:
            try:
                r = await self.client.get(url)
                return r if r.status_code < 400 else None
            except Exception as e:
                # A timeout or refused connection is routine at this scale, and
                # a full traceback per failed fetch buries the run's own output.
                logging.debug("fetch failed for %s: %s", url, type(e).__name__)
                return None

    async def _get_json(
        self, url: str, params: dict[str, Any], retries: int = 3
    ) -> Any | None:
        """Fetch JSON data from a URL with retries."""
        for attempt in range(retries):
            try:
                r = await self.client.get(url, params=params)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (429, 503):
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                return None
            except Exception:
                await asyncio.sleep(1 + attempt)
        return None


# ---------- domain helpers ----------


def _clean_domain(url_or_domain: str) -> str | None:
    """Clean and extract the domain from a URL or domain string."""
    if not url_or_domain:
        return None
    s = url_or_domain.strip()
    if "://" not in s:
        s = "http://" + s
    host = urlparse(s).netloc.lower().replace("www.", "")
    return host or None


def _is_junk_domain(domain: str) -> bool:
    """Check if a domain is considered junk or an aggregator."""
    return any(domain == j or domain.endswith("." + j) for j in SOCIAL_OR_AGGREGATOR)


# Words that carry no identifying information, so they are excluded when asking
# whether a domain accounts for a firm's name.
_GENERIC_NAME_WORDS = frozenset(
    {
        "law",
        "laws",
        "legal",
        "lawyers",
        "lawyer",
        "attorney",
        "attorneys",
        "advocates",
        "advocate",
        "solicitors",
        "solicitor",
        "barristers",
        "chambers",
        "group",
        "partners",
        "partner",
        "associates",
        "associate",
        "firm",
        "office",
        "offices",
        "practice",
        "international",
        "global",
        "company",
        "co",
        "and",
        "the",
        "of",
        "llp",
        "llc",
        "ltd",
        "limited",
        "inc",
        "plc",
        "pllc",
        "pc",
        "pa",
        "gmbh",
        "sa",
        "spa",
        "srl",
        "bv",
        "nv",
        "ab",
        "as",
        "oy",
        "kg",
        "ag",
        "abogados",
        "advogados",
        "avocats",
        "rechtsanwaelte",
        "estudio",
        "bufete",
        "consulting",
        "consultants",
        "services",
        "solutions",
    }
)


def _name_tokens(name: str) -> list[str]:
    """Identifying words in a company name, lowercased."""
    words = re.findall(r"[A-Za-z0-9]+", name.lower())
    return [w for w in words if len(w) >= 3 and w not in _GENERIC_NAME_WORDS]


def _domain_matches_name(domain: str, name: str) -> bool:
    """True if the domain plausibly belongs to the named company.

    A guard on search results, which are ranked by relevance to a query rather
    than by identity. Accepts on any of four grounds:

      - the name reduces to the domain label, or vice versa
        (thompsoncoburn.com, mckees-law.com)
      - every identifying word in the name appears in the label
        (boiesbattin.com for "Battin Boies")
      - the label carries the name's initials (tmbf-law.com for
        "Trafton, Matzen, Belleau & Frenette")
      - the two are a close fuzzy match

    Rejects register.fca.org.uk for "Ernst & Young", salezshark.com for
    "Thompson Coburn" and nhdlaw.com for "Thompson Bowie & Hatch".
    """
    tokens = _name_tokens(name)
    if not tokens:
        return False
    # The registrable label, e.g. "register" from register.fca.org.uk.
    first_label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())
    # The whole host without dots, so "marks-clerk.co.uk" still reads as one word.
    whole = re.sub(r"[^a-z0-9]", "", domain.lower())
    compact = "".join(tokens)
    if not first_label:
        return False

    for label in (first_label, whole):
        if not compact:
            break
        # Domain fully explained by the name (jenner.com for "Jenner & Block"):
        # no further evidence needed.
        if label in compact:
            return True
        # Name inside a longer domain: only when the domain LEADS with it.
        # A firm's site starts with the firm name (vcwlaw.co.uk, khaitanco.com);
        # a coincidental match sits mid-label, which is how "Bracewell" ended up
        # pointing at melaniebracewell.com -- a comedian.
        if label.startswith(compact):
            return True
    # Coverage in BOTH directions. Requiring every token fails on names that
    # carry an office ("McKees Law, Belfast" vs mckees-law.com); requiring only
    # one lets a long unrelated domain through on a single word
    # (melaniebracewellcomedy.com for "Bracewell"). Half of the name's tokens
    # must match, and they must account for half of the domain label.
    matched = [t for t in tokens if t in first_label]
    if matched and any(first_label.startswith(t) for t in matched):
        token_cover = len(matched) / len(tokens)
        label_cover = sum(len(t) for t in matched) / len(first_label)
        if token_cover >= 0.5 and label_cover >= 0.5:
            return True
    initials = "".join(t[0] for t in tokens)
    # An exact initials domain is specific enough at any length (ey.com for
    # "Ernst & Young"); as a substring it needs 3+ to avoid chance hits.
    if len(initials) >= 2 and initials == first_label:
        return True
    if len(initials) >= 3 and initials in first_label:
        return True
    return bool(fuzz.ratio(compact, first_label) >= 82)


PHONE_RE = re.compile(r"tel:([+0-9()\-\s.]{6,})", re.I)
