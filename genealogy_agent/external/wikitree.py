"""Read-only access to public WikiTree profiles."""

from collections.abc import Iterable
from typing import Any

from ..gedcom_parser import Person, parse_year
from . import ExternalHit
from .http import PoliteClient
from .links import wikitree_url

WIKITREE_API = "https://api.wikitree.com/api.php"
DEFAULT_FIELDS = (
    "Id,Name,FirstName,MiddleName,RealName,LastNameAtBirth,LastNameCurrent,"
    "BirthDate,DeathDate,BirthLocation,DeathLocation,Father,Mother"
)


class WikiTreeClient:
    def __init__(self, http: PoliteClient | None = None):
        self._http = PoliteClient(WIKITREE_API, 1) if http is None else http

    def _request(self, action: str, **params: Any) -> dict:
        rows = self._http.get_json({"action": action, "appId": "khonliang-genealogy", **params})
        return rows[0] if rows else {}

    def get_person(self, key: str | int, fields: str = DEFAULT_FIELDS) -> dict | None:
        return self._request("getPerson", key=key, fields=fields).get("profile")

    def get_ancestors(self, key: str | int, depth: int = 5) -> list[dict]:
        return self._request(
            "getAncestors", key=key, depth=depth, fields=DEFAULT_FIELDS
        ).get("ancestors", [])

    def search_person(
        self, first: str, last: str, birth_year: int | None = None, death_year: int | None = None
    ) -> list[dict]:
        """Use WikiTree searchPerson's FirstName, LastName, BirthDate and DeathDate fields."""
        params = {"FirstName": first, "LastName": last, "fields": DEFAULT_FIELDS}
        if birth_year is not None:
            params["BirthDate"] = f"{birth_year:04d}-00-00"
        if death_year is not None:
            params["DeathDate"] = f"{death_year:04d}-00-00"
        return self._request("searchPerson", **params).get("matches", [])

    @staticmethod
    def compare_with_person(profile: dict, person: Person) -> dict:
        return compare_with_person(profile, person)

    @staticmethod
    def to_hits(profiles: Iterable[dict]) -> list[ExternalHit]:
        return to_hits(profiles)


def _normalize(name: str) -> str:
    return " ".join(name.casefold().split())


def compare_with_person(profile: dict, person: Person) -> dict:
    """Flag visible agreements or conflicts, leaving unavailable comparisons unknown."""
    first = profile.get("FirstName") or ""
    middle = profile.get("MiddleName") or ""
    given_names = {
        _normalize(name)
        for name in (first, f"{first} {middle}".strip(), profile.get("RealName"))
        if name
    }
    surnames = {
        _normalize(name)
        for name in (profile.get("LastNameAtBirth"), profile.get("LastNameCurrent"))
        if name
    }
    name_match = None
    if person.given_name and person.surname and given_names and surnames:
        name_match = (
            _normalize(person.given_name) in given_names and _normalize(person.surname) in surnames
        )

    result = {"name_match": name_match}
    for event, local_year in (("Birth", person.birth_year), ("Death", person.death_year)):
        external_year = parse_year(profile.get(f"{event}Date") or "")
        result[f"{event.lower()}_year_match"] = (
            None if local_year is None or external_year is None else local_year == external_year
        )
    return {
        **result,
        "signals": [
            f"{field}: {'agree' if matches else 'conflict'}"
            for field, matches in result.items() if matches is not None
        ],
    }


def to_hits(profiles: Iterable[dict]) -> list[ExternalHit]:
    """Turn public profile results into candidate evidence, not identity assertions."""
    hits = []
    for profile in profiles:
        key = profile.get("Name")
        if not key:
            continue  # A private search result may expose only a numeric Id.
        name = " ".join(filter(None, (
            profile.get("FirstName"), profile.get("MiddleName"),
            profile.get("LastNameAtBirth") or profile.get("LastNameCurrent"),
        )))
        hits.append(ExternalHit(
            system="wikitree",
            kind="tree_profile",
            external_id=key,
            title=name or key,
            url=wikitree_url(key),
            date=profile.get("BirthDate") or "",
            place=profile.get("BirthLocation") or "",
            metadata=profile,
        ))
    return hits
