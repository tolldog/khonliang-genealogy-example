"""Chronicling America newspaper search through the loc.gov JSON API."""

from . import ExternalHit
from .http import PoliteClient

NEWSPAPER_API = "https://www.loc.gov/collections/chronicling-america/"
_MAX_PAGE_SIZE = 1000
_MAX_RESULTS = 100_000


def _text(value: str | list[str] | None) -> str:
    if isinstance(value, list):
        return "; ".join(value)
    return value or ""


class LocNewspapersClient:
    def __init__(self, http: PoliteClient | None = None):
        self._http = (
            PoliteClient(NEWSPAPER_API, 3.5, retry_after_floor_s=3600) if http is None else http
        )

    def search(
        self,
        name: str,
        place: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 20,
    ) -> list[ExternalHit]:
        if limit <= 0:
            return []
        name = name.replace('"', "").strip()
        if not name:
            raise ValueError("A name is required for newspaper search")
        limit = min(limit, _MAX_RESULTS)
        page_size = min(limit, _MAX_PAGE_SIZE)
        params = {
            "fo": "json",
            "at": "results,pagination",
            "q": f'"{name}" {place.strip()}'.rstrip(),
            "c": page_size,
        }
        if year_from is not None or year_to is not None:
            start = 1 if year_from is None else year_from
            end = 9999 if year_to is None else year_to
            if not 1 <= start <= end <= 9999:
                raise ValueError("Expected an ascending newspaper year range within 1–9999")
            params["dates"] = f"{start:04d}/{end:04d}"

        hits = []
        seen = set()
        for page in range(1, _MAX_RESULTS // page_size + 1):
            result = self._http.get_json({**params, "sp": page})
            for item in result.get("results", []):
                item_id = item.get("id")
                if not item_id or item_id in seen:
                    continue
                seen.add(item_id)
                hits.append(ExternalHit(
                    system="loc",
                    kind="newspaper",
                    external_id=item_id,
                    title=item.get("title") or "Newspaper page",
                    url=item.get("url") or item_id,
                    date=item.get("date") or "",
                    place=_text(item.get("location")),
                    snippet=_text(
                        item.get("ocr") or item.get("ocr_text") or item.get("description")
                    ),
                ))
                if len(hits) == limit:
                    return hits
            if not result.get("pagination", {}).get("next"):
                break
        return hits
