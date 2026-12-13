"""Live web search backend (Tavily) for External MCP's web_search and web_fetch tools.

Used only for uploaded submissions; dataset cases keep the frozen replay records so their
results stay reproducible. Egress is controlled: searches are limited to standards bodies
and certification registries, results from other domains are dropped, and every result is
turned into a snapshot record (URL, publisher, retrieval date, content hash) in the same
format as the replay records, so citations to it resolve and can be audited later.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol
from urllib.parse import urlsplit

MAX_TEXT_CHARS = 6000
MAX_RESULTS = 5

# Standards bodies and certification registries a claim about an external technical
# authority can be checked against. Subdomains are allowed (e.g. webstore.ansi.org).
AUTHORITATIVE_DOMAINS = (
    "iso.org",
    "iec.ch",
    "ansi.org",
    "ul.com",
    "ulse.org",
    "shopulstandards.com",
    "automate.org",
    "itsdf.org",
    "cencenelec.eu",
    "ieee.org",
    "nist.gov",
    "osha.gov",
    "bsigroup.com",
)


class SearchClient(Protocol):
    """The subset of the Tavily client used here (a fake implements it in tests)."""

    def search(self, query: str, **kwargs: Any) -> dict: ...

    def extract(self, urls: list[str], **kwargs: Any) -> dict: ...


def authoritative(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in AUTHORITATIVE_DOMAINS)


def snapshot(url: str, title: str, text: str, kind: str) -> dict[str, Any]:
    """A retrieval record in the replay catalog's format."""
    text = text[:MAX_TEXT_CHARS]
    return {
        "source_id": "LIVE-" + hashlib.sha256(f"{kind}:{url}".encode()).hexdigest()[:12],
        "publisher": urlsplit(url).hostname or "",
        "url": url,
        "standard": title,
        "retrieved_on": date.today().isoformat(),
        "access": "LIVE_RETRIEVAL",
        "snapshot_kind": kind,
        "text": text,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


class LiveSearch:
    """Search and fetch through `client`; every record is passed to `on_snapshot`."""

    SEARCH_KIND = "LIVE_SEARCH_EXCERPT"
    PAGE_KIND = "LIVE_PAGE_EXTRACT"

    def __init__(self, client: SearchClient, on_snapshot: Callable[[dict[str, Any]], None]) -> None:
        self.client = client
        self.on_snapshot = on_snapshot

    def search(self, query: str) -> list[dict[str, Any]]:
        response = self.client.search(
            query, include_domains=list(AUTHORITATIVE_DOMAINS), max_results=MAX_RESULTS
        )
        records = [
            snapshot(r["url"], r.get("title", ""), r.get("content", ""), self.SEARCH_KIND)
            for r in response.get("results", [])
            if authoritative(r.get("url", ""))
        ]
        for record in records:
            self.on_snapshot(record)
        return records

    def fetch(self, url: str, title: str) -> dict[str, Any] | None:
        """Full-page extract for a URL a search returned; None if nothing was extracted."""
        if not authoritative(url):
            return None
        results = self.client.extract([url]).get("results", [])
        text = results[0].get("raw_content", "") if results else ""
        if not text:
            return None
        record = snapshot(url, title, text, self.PAGE_KIND)
        self.on_snapshot(record)
        return record
