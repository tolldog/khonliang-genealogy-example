"""Translate GEDCOM and overlay records into the clustering input vocabulary."""

import json
import re
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

from .names import dm_soundex, given_equivalents, name_match, soundex_codes, usable_name_part
from .surname_lines import lines_for as _lines_for
from .verification import _jurisdiction, _place_parts


def _optional(module):
    name = f"{__package__}.{module}"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


_places = _optional("places")


@dataclass(frozen=True, slots=True)
class StoredPlace:
    place_id: str = ""
    country: str = ""
    state: str = ""
    county: str = ""
    city: str = ""
    precision: str = ""
    lat: float | None = None
    lon: float | None = None
    radius_km: float | None = None
    match_confidence: float | None = None
    coord_basis: str = ""


_COUNTRY_NAMES = {
    "usa": "united states", "us": "united states", "gb": "united kingdom", "uk": "united kingdom",
    "ca": "canada", "au": "australia", "de": "germany", "fr": "france", "nl": "netherlands",
    "be": "belgium", "ie": "ireland", "sr": "suriname", "ch": "switzerland", "mx": "mexico",
}


def _country(country):
    if _places is not None and (code := _places.country_code(country)):
        country = code
    key = country.strip().casefold()
    return _COUNTRY_NAMES.get(key, key)


def place_label(place):
    if place is None:
        return ""
    return ", ".join(filter(None, (place.city, place.county, place.state, place.country)))


@contextmanager
def place_reader(store):
    """Use the place index's gazetteer without changing overlay state."""
    gazetteer = _optional("gazetteer") if _places is not None else None
    path = getattr(store, "gazetteer", None)
    if gazetteer is None or not path or not Path(path).is_file():
        yield normalize_place
        return
    with gazetteer.Gazetteer(path) as geo:
        @lru_cache(32768)
        def normalized(raw, *, year=None):
            if not raw:
                return None
            key = _places.place_with_hints(raw)
            result = geo.resolve(key)
            return StoredPlace(
                country=_country(key.country or result.country),
                state=key.admin1 or result.admin1, county=key.admin2 or result.admin2,
                city=key.locality, precision=_places.precision(key), lat=result.lat,
                lon=result.lon, radius_km=result.radius_km,
                match_confidence=result.match_confidence, coord_basis=result.coord_basis,
            )

        yield normalized


@lru_cache(32768)
def normalize_place(raw, hint_country=None, hint_state=None, year=None):
    if not raw:
        return None
    if _places is not None:
        key = _places.place_with_hints(raw, hint_country, hint_state)
        return StoredPlace(country=_country(key.country), state=key.admin1, county=key.admin2,
                           city=key.locality, precision=_places.precision(key))
    parts = _place_parts(raw)
    if not parts:
        return None
    country, state = _jurisdiction(parts)
    country = _country(country or hint_country or "")
    if not country and parts[-1] in {"canada", "england", "scotland", "united kingdom",
                                     "ireland", "germany", "france", "australia"}:
        country = parts[-1]
    rest = parts[:-1] if country and _country(parts[-1]) == country else parts
    if state and rest and rest[-1] == state:
        rest = rest[:-1]
    locality = rest[-2:]
    if not country and not state:
        # Unresolved text can be displayed but cannot satisfy geographic blocking by itself.
        return StoredPlace(city=", ".join(parts), precision="unknown")
    if not state and len(rest) >= 2:
        state = rest[-1]
        locality = rest[:-1][-2:]
    state = state or hint_state or ""
    city = locality[0] if locality else ""
    county = locality[1] if len(locality) == 2 else ""
    precision = "city" if city else "state" if state else "country"
    return StoredPlace(raw.casefold(), country, state, county, city, precision)


def locatable(place):
    return place is not None and place.precision in {"city", "county"}


def km(a, b):
    dlat, dlon = radians(b.lat - a.lat), radians(b.lon - a.lon)
    chord = sin(dlat / 2) ** 2 + cos(radians(a.lat)) * cos(radians(b.lat)) * sin(dlon / 2) ** 2
    return 12742 * asin(sqrt(min(1, chord)))


def place_proximity(a, b, years_apart):
    if _places is not None:
        def convert(p):
            return _places.StoredPlace(
                country=p.country, admin1=p.state, admin2=p.county, locality=p.city,
                precision=p.precision, lat=p.lat, lon=p.lon, radius_km=p.radius_km or 0,
                coord_basis=p.coord_basis,
            )
        return _places.place_proximity(convert(a), convert(b), years_apart=years_apart)
    if a.lat is not None and b.lat is not None and a.lon is not None and b.lon is not None:
        gap = max(0, km(a, b) - (a.radius_km or 0) - (b.radius_km or 0))
        return (1 + gap / (30 + min(years_apart, 30) * 3)) ** -1.5
    for name, miss in (("country", .03), ("state", .13), ("county", .38), ("city", .67)):
        x, y = getattr(a, name), getattr(b, name)
        if x and y and x.casefold() != y.casefold():
            return miss
    return 1.0


@lru_cache(65536)
def compare_names(a, b, sex_a, sex_b):
    return name_match(*a, *b, a_sex=sex_a or None, b_sex=sex_b or None)


@lru_cache(65536)
def name_blocks(given, surname):
    stripped = re.sub(r"[^\w]", "", usable_name_part(surname))
    if not stripped:
        return frozenset()
    phonetic = {f"s:{code}" for code in soundex_codes(surname)} | {
        f"d:{code}" for code in dm_soundex(surname)
    }
    given_keys = given_equivalents(given)
    typos = {stripped, *(stripped[:i] + stripped[i+1:] for i in range(len(stripped)))} - {""}
    return frozenset(phonetic | {f"t:{g}:{s}" for g in given_keys for s in typos})


_YEAR = re.compile(r"(?<!\d)\d{4}(?!\d)")
_OPEN_DATE = re.compile(r"^\s*(AFT|AFTER|BEF|BEFORE|FROM|TO)\b", re.IGNORECASE)
_PRINCIPAL_ROLES = {"subject", "head", "principal"}
_TAGS = {"birt": "birth", "chr": "baptism", "bapm": "baptism", "christening": "baptism",
         "deat": "death", "buri": "burial", "cens": "census", "resi": "residence",
         "marr": "marriage", "emig": "migration", "immi": "migration", "prob": "probate",
         "immigration": "migration", "emigration": "migration", "relocation": "migration"}
_RELATIONS = {"wife": "spouse", "husband": "spouse", "son": "child", "daughter": "child",
              "father": "parent", "mother": "parent"}
_OTHERS = {"witness", "sponsor", "officiant", "author", "creator", "publisher"}


def _open_side(raw):
    if not isinstance(raw, str) or not (qualifier := _OPEN_DATE.match(raw)):
        return ""
    if len(_YEAR.findall(raw)) != 1:
        return ""
    return "upper" if qualifier[1].lower() in {"aft", "after", "from"} else "lower"


def interval(raw, *, birth=False):
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw, raw
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and all(type(y) is int for y in raw):
        return min(raw), max(raw)
    if not isinstance(raw, str):
        return None
    years = [int(y) for y in _YEAR.findall(raw)]
    if not years:
        return None
    if missing := _open_side(raw):
        year = years[0]
        span = 25 if birth else 105
        return (year, year + span) if missing == "upper" else (year - span, year)
    qualifier = raw.split()[0].upper()
    if len(years) == 1 and qualifier in {"ABT", "CAL", "EST", "CIRCA", "CA"}:
        return years[0] - 2, years[0] + 2
    return min(years), max(years)


def _actual_death(date, years):
    # The synthetic limit of an open-ended "after" range is for scoring, not a known death.
    return None if _open_side(date) == "upper" else years


def _hard_birth(event, date, age):
    return ((event == "birth" and _open_side(date) != "lower")
            or (age is not None and not _open_side(date)))


def _age(raw):
    if type(raw) is int:
        return raw if 0 <= raw <= 120 else None
    match = re.match(r"\s*[<>~]?\s*(\d{1,3})(?!\d)\s*(y|m|d)?", str(raw or ""), re.I)
    if match is None:
        return None
    value = int(match[1])
    if value > 120:
        return None
    return 0 if (match[2] or "").lower() in {"m", "d"} else value


def _sex(raw):
    return {"f": "F", "female": "F", "m": "M", "male": "M"}.get(str(raw).lower(), "")


def _event_type(tag):
    tag = str(tag or "").strip().casefold()
    return _TAGS.get(tag, tag)


def _name(raw):
    if isinstance(raw, str):
        raw = {"name": raw}
    given, surname = raw.get("given", ""), raw.get("surname", "")
    text = str(raw.get("name") or "").strip()
    if text and not (given or surname):
        if "/" in text:
            given, surname, *_ = text.split("/")
        elif "," in text:
            surname, given = text.split(",", 1)
        else:
            parts = text.rsplit(None, 1)
            given, surname = ("", parts[0]) if len(parts) == 1 else parts
    return str(given or "").strip(), str(surname or "").strip(), str(raw.get("role") or "subject")


def _family_people(family):
    return tuple(x for x in (family.husband, family.wife, *family.children) if x)


def tree_inputs(tree, normalize=normalize_place):
    from .record_clusters import Observation, Spouse, infer_birth, midpoint

    rows = defaultdict(list)
    for family in tree.families.values():
        for xref in _family_people(family):
            rows[xref].append(family)
    excluded = set()
    for person in tree.persons.values():
        xref = person.xref
        names = ((person.given_name, person.surname, "subject"),
                 *((g, s, "alias") for g, s in person.aliases))
        relatives = []
        spouses = []
        marital_events = []
        for family in rows[xref]:
            if xref in (family.husband, family.wife):
                other = family.wife if xref == family.husband else family.husband
                spouse = tree.persons.get(other)
                marriage = interval(family.marriage_date)
                if marriage or family.marriage_place:
                    marital_events.append(("marriage", marriage, family.marriage_place, None))
                children = tuple(("child", child.given_name, child.surname,
                                  interval(child.birth_date, birth=True)) for child in
                                 (tree.persons.get(c) for c in family.children) if child)
                if spouse:
                    end = min((years[1] for date in (
                        spouse.death_date, person.death_date, family.divorce_date,
                    ) if (years := _actual_death(date, interval(date)))), default=None)
                    child_year = min((midpoint(c[3]) for c in children if c[3]), default=None)
                    name_start = marriage or ((child_year, child_year) if child_year else None)
                    surnames = person.surname if person.sex == "M" else spouse.surname
                    spouses.append(Spouse(spouse.given_name, surnames, spouse.surname,
                                          interval(spouse.birth_date, birth=True), name_start, end,
                                          children,
                                          spouse.surname if person.sex == "F" else ""))
                else:
                    relatives.extend(children)
            else:
                for other in (family.husband, family.wife):
                    parent = tree.persons.get(other)
                    if parent:
                        relatives.append(
                            ("parent", parent.given_name, parent.surname,
                             interval(parent.birth_date, birth=True)),
                        )
            excluded.update((xref, other) for other in _family_people(family) if other != xref)
        base = dict(kind="tree_person", names=names, sex=_sex(person.sex), ref=xref,
                    source="GEDCOM", relatives=tuple(relatives), spouses=tuple(spouses),
                    xrefs=(xref,))
        tagged = [(_event_type(e.type or e.tag), e.date, e.place, _age(e.age))
                  for e in person.events]
        if not tagged:
            tagged = [(kind, date, place, None) for kind, date, place in (
                ("birth", person.birth_date, person.birth_place),
                ("death", person.death_date, person.death_place),
                ("burial", "", person.burial_place),
                *(("residence", r.date or r.year, r.place) for r in person.residences),
            ) if date or place]
        tagged += marital_events
        death = _actual_death(person.death_date, interval(person.death_date))
        birth = interval(person.birth_date, birth=True)
        hard = _hard_birth("birth", person.birth_date, None)
        events = []
        presence = []
        moves = []
        for i, (kind, date, raw, age) in enumerate(tagged):
            years = interval(date, birth=kind == "birth")
            year = midpoint(years) if not _open_side(date) else None
            place = normalize(raw, year=year)
            events.append(Observation(f"{xref}:{i}", **base, event_type=kind,
                                      implied_birth=infer_birth(kind, years, age),
                                      event_year=years, place=place,
                                      birth_is_hard=_hard_birth(kind, date, age)))
            if place and year:
                presence.append((year, place))
            if year and kind == "migration":
                moves.append(year)
        if not birth:
            estimate = min((e for e in events if e.implied_birth),
                           key=lambda e: (not e.birth_is_hard,
                                          e.implied_birth[1] - e.implied_birth[0]), default=None)
            if estimate is not None:
                birth, hard = estimate.implied_birth, estimate.birth_is_hard
        place = next((e.place for e in events if e.event_type == "birth" and e.place), None)
        if place is None and presence:
            place = min(presence, key=lambda pair: pair[0])[1]
        yield Observation(xref, **base, implied_birth=birth, death=death, place=place,
                          presence=tuple(sorted(presence, key=lambda pair: pair[0])),
                          events=tuple(events), moves=tuple(sorted(set(moves))),
                          birth_is_hard=hard), excluded


def _json(raw, empty):
    return json.loads(raw) if isinstance(raw, str) and raw else raw or empty


def _record_place(row, year, normalize):
    if str(row.get("place_note", "")).startswith("Publication place;"):
        country = _country(row.get("country") or "")
        return StoredPlace(country=country, precision="country") if country else None
    if not row.get("country") and row.get("lat") is None:
        return normalize(row.get("place"), year=year)
    defaults = StoredPlace()
    return StoredPlace(**{k: row.get(k) if row.get(k) is not None else getattr(defaults, k)
                         for k in StoredPlace.__dataclass_fields__} | {
        "country": _country(row.get("country") or ""),
    })


def record_inputs(row, kind, people, normalize=normalize_place):
    from .record_clusters import Observation, Spouse, infer_birth, midpoint

    metadata = _json(row.get("metadata") or row.get("raw"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    row = metadata | {k: v for k, v in row.items() if v is not None and v != ""}
    event = _event_type(row.get("event_type") or row.get("kind"))
    date = row.get("event_year") or row.get("date")
    years = interval(date, birth=event == "birth") or interval(row.get("year"))
    year = midpoint(years) if not _open_side(date) else None
    place = _record_place(row, year, normalize)
    links = tuple(x for x in row.get("xrefs", ()) if x in people)
    participants = _json(row.get("persons") or row.get("names"), [])
    if not isinstance(participants, list):
        participants = []
    participants = [p if isinstance(p, dict) else {"name": p} for p in participants]
    if not participants and any(row.get(key) for key in ("name", "given", "surname")):
        participants = [row]
    ref = f"{kind}:{row['id']}"
    source = row.get("source") or row.get("system") or "overlay"
    others = tuple(n for p in participants
                   if (n := _name(p))[2].casefold() in {"witness", "sponsor"})
    details = {"title": row.get("title", ""), "url": row.get("url", ""), "associates": others}
    named = [(i, raw, n) for i, raw in enumerate(participants)
             if (n := _name(raw))[2].casefold() not in _OTHERS and any(n[:2])]
    if not named and kind == "evidence":
        # A link is useful attribution; it is not an independent transcription of the name.
        yield Observation(f"{ref}:0", kind, (), event_year=years, place=place,
                          source=source, ref=ref, event_type=event, linked_xrefs=links, **details)
    inferred_index = None
    if len(links) == 1:
        person = people[links[0]]
        plausible = [i for i, raw, (given, last, role) in named
                     if role.casefold() in _PRINCIPAL_ROLES and not raw.get("xref")
                     and compare_names((given, last), (person.given_name, person.surname),
                                       _sex(raw.get("sex")), _sex(person.sex)).score >= .7]
        if len(plausible) == 1:
            inferred_index = plausible[0]
    for i, raw, (given, last, role) in named:
        role = role.casefold()
        born = raw.get("implied_birth") or raw.get("birth")
        explicit_birth = interval(born, birth=True)
        age = _age(raw.get("age", row.get("age")))
        hard = _open_side(born) != "lower" if explicit_birth else _hard_birth(event, date, age)
        birth = explicit_birth or infer_birth(
            event, years, age, rounded=bool(raw.get("rounded_age")),
        )
        if birth is None and years:
            birth = years[0] - 105, years[1]
        relative_rows = [*_json(row.get("relatives"), []), *_json(raw.get("relatives"), [])]
        if role in {"subject", "head", "principal"}:
            relative_rows.extend(p for p in participants if p is not raw
                                 and str(p.get("role", "")).casefold() in _RELATIONS)
        if role in {"wife", "husband", "spouse"}:
            relative_rows.extend(
                p | {"role": "spouse"} for p in participants
                if p is not raw and p.get("role") in {"subject", "head", "principal"}
            )
        relatives = []
        spouses = []
        for relative in relative_rows:
            rg, rs, rel = _name(relative)
            rel = _RELATIONS.get(rel.casefold(), rel.casefold())
            b = interval(relative.get("implied_birth") or relative.get("birth")) or infer_birth(
                event, years, _age(relative.get("age")),
            )
            if rel == "spouse":
                spouses.append(Spouse(rg, rs, relative.get("maiden_surname", ""), b,
                                      interval(relative.get("marriage_years")),
                                      midpoint(interval(relative.get("end_year")))))
            elif rel and (rg or rs):
                relatives.append((rel, rg, rs, b))
        aliases = tuple(_name(alias) for alias in raw.get("aliases", ()))
        xrefs = (raw["xref"],) if raw.get("xref") in people else ()
        if not xrefs and i == inferred_index:
            xrefs = links
        yield Observation(f"{ref}:{i}", kind, ((given, last, role), *aliases),
                          _sex(raw.get("sex")), birth, years, place, tuple(relatives),
                          source, ref,
                          tuple(spouses), _actual_death(date, years) if event == "death" else None,
                          ref, event, xrefs=xrefs, linked_xrefs=links, birth_is_hard=hard,
                          **details)


def lines_for(tree, xref, *, max_generations, overlay):
    return _lines_for(tree, xref, max_generations=max_generations, overlay=overlay)
