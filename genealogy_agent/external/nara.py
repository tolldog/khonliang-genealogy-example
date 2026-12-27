"""Read-only National Archives Catalog v2 search. No response caching."""

import os

from . import ExternalHit
from .http import PoliteClient
from .links import nara_url

NARA_SEARCH_API = "https://catalog.archives.gov/api/v2/records/search"
ATTRIBUTION = (
    "This product uses the National Archives Catalog API but is not endorsed or certified "
    "by the National Archives and Records Administration."
)


class MissingCredentials(RuntimeError):
    """The API key has not been configured."""


class NaraClient:
    """Send NARA_API_KEY via the documented x-api-key header [unverified live]."""

    def __init__(self, http: PoliteClient | None = None):
        self._http = (
            PoliteClient(NARA_SEARCH_API, 1, retry_after_cap_s=31 * 86_400)
            if http is None else http
        )

    def search(self, q: str, limit: int = 20) -> list[ExternalHit]:
        """Return transient catalog leads. Do not persist or cache the API response."""
        key = os.getenv("NARA_API_KEY", "").strip()
        if not key:
            raise MissingCredentials("Set NARA_API_KEY to search the National Archives Catalog")
        if limit <= 0:
            return []
        limit = min(limit, 1000)  # Catalog v2 allows at most 1000 results per page.
        payload = self._http.get_json(
            {"q": q, "limit": limit}, headers={"x-api-key": key}, cache_ttl_s=0
        )
        hits = []
        for entry in payload.get("body", {}).get("hits", {}).get("hits", []):
            record = entry.get("_source", {}).get("record", {})
            naid = record.get("naId")
            if not naid:
                continue
            hits.append(ExternalHit(
                system="nara",
                kind="catalog",
                external_id=str(naid),
                title=record.get("title") or f"National Archives record {naid}",
                url=nara_url(naid),
                metadata={"transient": True, "attribution": ATTRIBUTION},
            ))
            if len(hits) == limit:
                break
        return hits
