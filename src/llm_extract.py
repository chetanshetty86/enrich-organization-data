r"""LLM fallback for reading a postal address off a page the rules could not parse.

Deliberately a FALLBACK, not the primary path. Measured on real law firm sites,
the deterministic extractor in `scrape.py` handles pages that publish an address
in JSON-LD, an `<address>` element, or prose a postcode-anchored pattern can
reach. What it cannot generalise to is the long tail -- an address split across
table cells, written out in a sentence, or labelled in a language the patterns do
not cover. That tail is what this module is for, so cost scales with the leftovers
rather than with the corpus.

Two rules govern the output:

  1. EXTRACT, never infer. The model is told to return what the page states and
     to report nothing when the page states nothing. It is not asked which state
     a city is in, or to complete a partial address -- that is how "Portland USA"
     becomes Oregon when the firm is in Maine.
  2. The result is still geocoded. Nothing the model returns is written straight
     into a row; it goes through the same geocoder as every other source, so the
     stored components stay canonical and a hallucinated street fails to resolve
     rather than reaching the workbook.

Credentials come from the environment, never from code:

    AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT,
    AZURE_OPENAI_DEPLOYMENT, AZURE_OPENAI_API_VERSION

A `.env` file at the project root is read if present (it is gitignored). Note
that enabling this sends page text and company names to Azure OpenAI; confirm
that is acceptable under the data-handling policy before a bulk run, and see the
note in src/README.md, which records the original decision to keep firm data out
of third-party models.
"""

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ENV_KEYS = (
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT",
    "AZURE_OPENAI_API_VERSION",
)

# Instruction, not a template to interpolate untrusted text into: the page text
# is passed as a separate user message so that wording inside a scraped page
# cannot be read as an instruction.
SYSTEM_PROMPT = """\
You extract postal addresses from text copied off a company's own website.

Rules:
- Return ONLY what the text states. Never infer, complete or correct anything.
- Do not deduce a state, region or postcode that is not written in the text.
- If several offices appear, return the headquarters or principal/registered
  office. Set "is_headquarters" to true only if the text says so; otherwise false.
- If the text contains no postal address, return {"found": false}.

Reply with JSON only, in this shape:
{
  "found": true,
  "street": "<street line(s) exactly as printed, or null>",
  "city": "<town or city, or null>",
  "zip": "<postcode exactly as printed, or null>",
  "state": "<state/region ONLY if printed, else null>",
  "country": "<country ONLY if printed, else null>",
  "is_headquarters": true,
  "office_count": <how many distinct offices the text lists>
}"""


_UNIT_RE = re.compile(
    r"[,;]?\s*\b(?:suite|ste|unit|apt|apartment|floor|fl|level|lvl|room|rm|"
    r"office|po\s*box|p\.o\.\s*box|postbus|mailbox|box)\b[\s.#:]*[\w-]*",
    re.I,
)
# House numbers written as words, which the geocoder does not match.
_NUMBER_WORD_RE = re.compile(
    r"^(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\s+",
    re.I,
)


def _strip_units(street: str) -> str:
    """Remove suite, floor and PO box designators from a street line."""
    out = _UNIT_RE.sub(" ", street)
    return re.sub(r"\s{2,}", " ", out).strip(" ,.;")


def _strip_building_name(street: str) -> str:
    """Drop a building name sitting before the house number.

    "The Linenhall 32-38 Linenhall Street" -> "32-38 Linenhall Street".
    """
    m = re.search(r"\d", street)
    if not m or m.start() == 0:
        return street
    return street[m.start() :].strip(" ,.")


def _strip_number_word(street: str) -> str:
    """Drop a spelled-out house number ("Ten Minot Avenue" -> "Minot Avenue")."""
    return _NUMBER_WORD_RE.sub("", street).strip()


def load_dotenv(path: str | Path = ".env") -> None:
    """Populate os.environ from a .env file, without overwriting what is set.

    A five-line stand-in for python-dotenv, which is listed in requirements.txt
    but is not installed in the project virtualenv.

    Args:
        path: Path to the .env file. Missing files are ignored.
    """
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


class LLMConfig:
    """Azure OpenAI connection details, read from the environment."""

    def __init__(self) -> None:
        """Read the four AZURE_OPENAI_* variables."""
        load_dotenv()
        self.api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
        self.endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
        self.deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "")
        self.api_version = os.environ.get(
            "AZURE_OPENAI_API_VERSION", "2024-05-01-preview"
        )

    @property
    def configured(self) -> bool:
        """True if enough is set to make a call."""
        return bool(self.api_key and self.endpoint and self.deployment)

    def missing(self) -> list[str]:
        """Which required variables are absent."""
        return [
            k
            for k, v in (
                ("AZURE_OPENAI_API_KEY", self.api_key),
                ("AZURE_OPENAI_ENDPOINT", self.endpoint),
                ("AZURE_OPENAI_DEPLOYMENT", self.deployment),
            )
            if not v
        ]

    @property
    def url(self) -> str:
        """Chat-completions URL for the configured deployment."""
        return (
            f"{self.endpoint}/openai/deployments/{self.deployment}"
            f"/chat/completions?api-version={self.api_version}"
        )


class AddressLLM:
    """Reads an address off page text, rate-limited and fail-soft."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        max_chars: int = 6000,
        min_interval: float = 0.2,
        timeout: float = 40.0,
    ) -> None:
        """Set up the client.

        Args:
            config: Connection details; read from the environment if omitted.
            max_chars: Page text is truncated to this before sending, to bound
                cost per row.
            min_interval: Minimum seconds between calls.
            timeout: Per-request timeout.
        """
        self.cfg = config or LLMConfig()
        self.max_chars = max_chars
        self.min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = 0.0
        self.calls = 0
        self.failures = 0
        self._client = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()

    async def _wait(self) -> None:
        """Space out requests."""
        async with self._lock:
            loop = asyncio.get_running_loop()
            gap = self.min_interval - (loop.time() - self._last)
            if gap > 0:
                await asyncio.sleep(gap)
            self._last = loop.time()

    async def extract(
        self, page_text: str, company_name: str = ""
    ) -> dict[str, Any] | None:
        """Pull the headquarters address out of page text.

        Args:
            page_text: Visible text from the company's own site.
            company_name: Used only to tell the model which company the page is
                expected to describe.

        Returns:
            A dict with street/city/zip/state/country/is_headquarters, or None
            when nothing was found or the call failed. Never raises: a missing
            address must not stop a 875k-row run.
        """
        if not self.cfg.configured or not page_text.strip():
            return None
        await self._wait()
        text = re.sub(r"\s+", " ", page_text)[: self.max_chars]
        payload = {
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Company: {company_name or 'unknown'}\n\nWebsite text:\n{text}"
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": 400,
            "response_format": {"type": "json_object"},
        }
        try:
            self.calls += 1
            r = await self._client.post(
                self.cfg.url,
                headers={
                    "api-key": self.cfg.api_key,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if r.status_code >= 400:
                self.failures += 1
                logger.warning("LLM HTTP %s: %s", r.status_code, r.text[:200])
                return None
            content = r.json()["choices"][0]["message"]["content"]
            data = json.loads(content)
        except Exception as e:
            self.failures += 1
            logger.warning("LLM extract failed: %s: %s", type(e).__name__, e)
            return None

        if not isinstance(data, dict) or not data.get("found"):
            return None
        out: dict[str, Any] = {
            k: (str(data[k]).strip() or None) if data.get(k) is not None else None
            for k in ("street", "city", "zip", "state", "country")
        }
        if not any(out.values()):
            return None
        out["is_headquarters"] = bool(data.get("is_headquarters"))
        out["office_count"] = data.get("office_count")
        return out

    def query_for_geocoder(self, extracted: dict[str, Any]) -> str:
        """The first query in the ladder, or an empty string."""
        queries = self.geocode_queries(extracted)
        return queries[0] if queries else ""

    def geocode_queries(self, extracted: dict[str, Any]) -> list[str]:
        """Progressive geocoder queries, most specific first.

        A single formulation is not enough. Every one of these was rejected by
        the live geocoder while a simpler form of the same address resolved:

          "..., TS18 1SX, England & Wales"    jurisdiction, not a country
          "The Linenhall 32-38 Linenhall St"  building name before the number
          "200 Middle Street, Suite 1001,..." unit designator
          "Ten Minot Avenue, Auburn, ME"      house number spelled out

        So the caller walks the list and keeps the first that resolves. The last
        rung is the postcode alone, which still yields a canonical city, region
        and postcode even when the street cannot be matched.

        Args:
            extracted: Output of `extract`.

        Returns:
            Ordered, de-duplicated query strings.
        """
        street = str(extracted.get("street") or "").strip()
        city = str(extracted.get("city") or "").strip()
        zip_code = str(extracted.get("zip") or "").strip()
        state = str(extracted.get("state") or "").strip()
        country = str(extracted.get("country") or "").strip()

        # "England & Wales" and "Northern Ireland / ..." are jurisdictions. A
        # postcode already pins the country, so drop it rather than risk a miss.
        if "&" in country or "/" in country or zip_code:
            country = ""

        # US/Canadian style puts the region code before the postcode.
        tail = city
        if state and len(state) <= 3:
            tail = f"{city}, {state}" if city else state
        locality = ", ".join(p for p in (tail, zip_code) if p)
        if not locality and state:
            locality = state

        variants = [
            _strip_units(street),
            _strip_building_name(_strip_units(street)),
            _strip_number_word(_strip_building_name(_strip_units(street))),
        ]
        queries: list[str] = []
        for st in variants:
            for loc in (locality, city):
                parts = [p for p in (st, loc, country) if p]
                if len(parts) >= 2:
                    queries.append(", ".join(parts))
        if zip_code and len(zip_code) >= 4:
            queries.append(zip_code)
        # De-duplicate, keep order.
        return list(dict.fromkeys(q for q in queries if q))
