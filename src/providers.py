"""External-service adapters, all async and rate-limited.

Each is a thin, swappable function so you can repoint them (e.g. self-hosted Photon) without touching the
pipeline. Results are cached in the Store by the pipeline, not here, so caching
policy stays in one place.

"""

import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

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
        self.search_limiter = RateLimiter(settings.search_min_interval)
        self.http_sem = asyncio.Semaphore(settings.http_concurrency)

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self.client.aclose()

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
        await self.search_limiter.wait()
        query = f"{company_name} official website {hint}".strip()
        try:
            results = await asyncio.to_thread(self._ddgs_text, query, 8)
        except Exception:
            logging.exception("Error during DDGS search")
            return None
        for r in results:
            href = r.get("href") or r.get("url") or ""
            dom = _clean_domain(href)
            if dom and not _is_junk_domain(dom):
                return dom
        return None

    def _ddgs_text(self, query: str, n: int) -> list[dict[str, Any]]:
        """Run DDGS text search synchronously."""
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=n))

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
            except Exception:
                logging.exception("Error fetching URL: %s", url)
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


PHONE_RE = re.compile(r"tel:([+0-9()\-\s.]{6,})", re.I)
