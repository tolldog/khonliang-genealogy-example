"""Source-specific mappings for archive records and publication metadata."""

import re
from dataclasses import asdict, dataclass
from typing import Callable

from ..gedcom_parser import parse_year
from ..places import place_with_hints, precision


@dataclass(frozen=True)
class NormalizedRecord:
    external_id: str
    url: str
    event_type: str | None
    year: int | None
    precise_date: str
    persons: tuple[dict[str, str], ...] = ()
    place_id: str | int | None = None
    country: str | None = None
    state: str | None = None
    county: str | None = None
    city: str | None = None
    precision: str | None = None
    lat: float | None = None
    lon: float | None = None
    radius_km: float | None = None
    match_confidence: float | None = None
    place_note: str | None = None


def _text_place(raw, *, hint_country=None, hint_state=None, year=None):
    key = place_with_hints(raw, hint_country, hint_state)
    return {'country': key.country or None, 'admin1': key.admin1 or None,
            'admin2': key.admin2 or None, 'locality': key.locality or None,
            'precision': precision(key) or None}


def _person(name, role):
    return {'name': str(name).strip(), 'role': str(role or 'mentioned')}


def _normalize(hit, normalizer, *, event, country=None, state=None, persons=(), publication=False):
    year = parse_year(hit.date)
    precise = hit.date if re.fullmatch(r'\d{4}-\d{2}-\d{2}', hit.date) else ''
    place = (normalizer or _text_place)(hit.place, hint_country=country, hint_state=state,
                                       year=year) if hit.place or country or state else {}
    if not isinstance(place, dict):
        place = asdict(place)
    return NormalizedRecord(
        hit.external_id, hit.url, event, year, precise, tuple(persons), place.get('place_id'),
        place.get('country'), place.get('admin1'), place.get('admin2'), place.get('locality'),
        place.get('precision'), place.get('lat'), place.get('lon'), place.get('radius_km'),
        place.get('match_confidence'),
        'Publication place; event place unknown.' if publication and hit.place else None)


def open_archives(hit, normalizer):
    row = hit.metadata
    people = []
    if row.get('personname'):
        people.append(_person(row['personname'], row.get('relationtype')))
    people.extend(_person(relative['name'], relative.get('role'))
                  for relative in row.get('relatives', []) if relative.get('name'))
    unique = {(person['name'], person['role']): person for person in people}
    return _normalize(hit, normalizer, event=row.get('eventtype') or 'record',
                      country=row.get('country'), state=row.get('state'), persons=unique.values())


def loc_newspapers(hit, normalizer):
    return _normalize(hit, normalizer, event='publication', country='US',
                      state=hit.metadata.get('state'), publication=True)


def internet_archive(hit, normalizer):
    authors = [_person(author, 'author') for author in hit.metadata.get('authors', [])]
    return _normalize(hit, normalizer, event='publication', persons=authors, publication=True)


def ddb(hit, normalizer):
    return _normalize(hit, normalizer, event='publication', country='DE', publication=True)


def nara(hit, normalizer):
    return NormalizedRecord('', hit.url, None, None, '')


def delpher(hit, normalizer):
    return _normalize(hit, normalizer, event='publication', country='NL', publication=True)


def trove(hit, normalizer):
    return _normalize(hit, normalizer, event='publication', country='AU', publication=True)


def europeana(hit, normalizer):
    creators = [_person(creator, 'creator') for creator in hit.metadata.get('creators', [])]
    return _normalize(hit, normalizer, event='catalog', persons=creators,
                      country=hit.metadata.get('country'))


def google_books(hit, normalizer):
    authors = [_person(author, 'author') for author in hit.metadata.get('authors', [])]
    return _normalize(hit, normalizer, event='publication', persons=authors, publication=True)


NORMALIZERS: dict[str, Callable[..., NormalizedRecord]] = {
    'open_archives': open_archives, 'loc_newspapers': loc_newspapers,
    'internet_archive': internet_archive, 'ddb': ddb, 'nara': nara, 'delpher': delpher,
    'trove': trove, 'europeana': europeana, 'google_books': google_books,
}
