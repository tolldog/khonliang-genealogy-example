"""Derive and persist dated location hypotheses without changing the source tree."""

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
from itertools import pairwise

from .confidence import GRADE_ORDER, ConfidenceMap
from .gedcom_parser import parse_year
from .place_store import PlaceIngestion, gazetteer_version
from .places import StoredPlace, parse_place, place_site
from .verification import TreeVerifier


@dataclass(frozen=True, slots=True)
class PresenceSettings:
    city: float = 1.0
    county: float = 0.97
    state: float = 0.94
    country: float = 0.90
    child_birth: float = 0.70
    spouse: float = 0.70
    parent: float = 0.60
    sibling: float = 0.60
    relative: float = 0.45
    interpolated: float = 0.50
    migration_window: float = 0.35
    extrapolated: float = 0.30
    extrapolation_years: int = 10
    childhood_years: int = 12
    child_prior_years: int = 1
    parent_window_years: int = 15
    move_km: float = 150.0
    home_radius_km: float = 50.0

    def __post_init__(self):
        for name, value in asdict(self).items():
            if name.endswith(("_years", "_km")):
                if value < 0:
                    raise ValueError(f"{name} must be nonnegative.")
            elif not 0 <= value <= 1:
                raise ValueError(f"{name} must be between 0 and 1.")


@dataclass(frozen=True, slots=True)
class Presence:
    xref: str
    place: StoredPlace
    start_year: int | None
    end_year: int | None
    basis: str
    confidence: float
    source_ref: str
    event_type: str = ""
    date_precision: str = ""
    exact_date: str = ""
    site: str = ""

    @classmethod
    def from_row(cls, row):
        return cls(row['xref'], StoredPlace.from_row(row), row['start_year'], row['end_year'],
                   row['basis'], row['confidence'], row['source_ref'], row['event_type'],
                   row['date_precision'], row['exact_date'], row['site'])


_EVENT_TYPES = {
    "BIRT": "birth", "BAPM": "baptism", "CHR": "baptism", "CHRA": "baptism",
    "MARR": "marriage", "DEAT": "death", "BURI": "burial", "CREM": "burial",
    "RESI": "residence", "CENS": "census", "EMIG": "emigration", "IMMI": "immigration",
    "NATU": "naturalization", "PROB": "probate", "WILL": "probate", "MILI": "military",
}
_MONTHS = {name: i for i, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_DAY = re.compile(r"(\d{1,2}) ([A-Z]{3}) (\d{4})")


def _date_parts(raw, fallback=None):
    raw = " ".join(raw.upper().split())
    years = [int(year) for year in re.findall(r"\b\d{4}\b", raw)]
    if not years:
        return fallback, fallback, "", ""
    year = years[0]
    if raw.startswith("BEF "):
        return None, year - 1, "range", ""
    if raw.startswith("AFT "):
        return year + 1, None, "range", ""
    if raw.startswith("TO "):
        return None, year, "range", ""
    if raw.startswith("FROM ") and len(years) == 1:
        return year, None, "range", ""
    if raw.startswith(("BET ", "FROM ")):
        return min(years), max(years), "range", ""
    if raw.startswith(("ABT ", "CAL ", "EST ", "CIR ", "CA ")):
        return year, year, "about", ""
    if match := _DAY.fullmatch(raw):
        day, month, _ = match.groups()
        if month in _MONTHS:
            try:
                iso = date(year, _MONTHS[month], int(day)).isoformat()
            except ValueError:
                pass  # Julian dates and malformed days are not Gregorian exact dates.
            else:
                return year, year, "day", iso
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}", raw):
        try:
            if "/" in raw:
                month, day, _ = raw.split("/")
                iso = date(year, int(month), int(day)).isoformat()
            else:
                iso = date.fromisoformat(raw).isoformat()
        except ValueError:
            pass
        else:
            return year, year, "day", iso
    return year, year, "month" if raw[:3] in _MONTHS else "year", ""


def _events(person):
    events = [event for event in getattr(person, "events", ()) if event.place]
    tags = {event.tag for event in events}
    for tag, raw, when, year in (
        ("BIRT", person.birth_place, person.birth_date, None),
        ("DEAT", person.death_place, person.death_date, None),
        ("BURI", person.burial_place, "", person.death_year),
    ):
        if tag not in tags and raw:
            yield tag, raw, when, year, "", ""
    if not tags.intersection(("RESI", "CENS")):
        for residence in person.residences:
            if residence.place:
                yield "RESI", residence.place, residence.date, residence.year, "", ""
    for event in events:
        yield event.tag, event.place, event.date, None, event.note, event.type


def snapshot_hash(tree):
    if tree.source_sha256:
        return tree.source_sha256
    # In-memory trees have no file hash; include events and links, not object identity.
    digest = sha256()
    for table in (tree.persons, tree.families, tree.sources):
        for obj in table.values():
            digest.update(repr(obj).encode())
    return digest.hexdigest()


def _place_path(place):
    return place.country, place.admin1, place.admin2, place.locality


def _direct(tree, normalize, overrides, settings):
    result = defaultdict(list)
    refuted = defaultdict(set)
    for xref, tag, place, year, status, ref in overrides:
        if status == 'refuted':
            refuted[xref, tag].add((_place_path(place), year))

    def add(xref, tag, place, dates, ref, site="", kind=""):
        key = _place_path(place)
        year, end, date_precision, exact_date = dates
        blocked = refuted.get((xref, 'RESI' if tag == 'CENS' else tag), ())
        if place.place_id is None or (key, year) in blocked or (key, None) in blocked:
            return
        kind = _EVENT_TYPES.get(tag, kind.casefold() if kind.casefold() in {
            "military", "census", "residence", "probate",
        } else "other")
        result[xref].append(Presence(
            xref, place, year, end, 'direct', getattr(settings, place.precision, settings.country),
            ref,
            kind, date_precision, exact_date, site,
        ))

    for xref, person in tree.persons.items():
        for i, (tag, raw, when, fallback, note, kind) in enumerate(_events(person)):
            dates = _date_parts(when, fallback)
            site = place_site(raw, note)
            year = dates[0] if dates[1] is not None else None
            add(xref, tag, normalize(raw, year=year), dates, f'gedcom:{tag}:{i}', site, kind)
    for family in tree.families.values():
        if family.marriage_place:
            dates = _date_parts(family.marriage_date)
            year = dates[0] if dates[1] is not None else None
            place = normalize(family.marriage_place, year=year)
            for xref in (family.husband, family.wife):
                if xref in tree.persons:
                    add(xref, 'MARR', place, dates, f'gedcom:MARR:{family.xref}',
                        place_site(family.marriage_place))
    for xref, tag, place, year, status, ref in overrides:
        if status != 'refuted':
            add(xref, tag, place, (year, year, "", ""), ref)
    return result


def _relative(persons, families, direct, settings):
    result = defaultdict(list)
    relatives = defaultdict(dict)
    years = {xref: (_date_parts(p.birth_date)[0], _date_parts(p.death_date)[1])
             for xref, p in persons.items()}

    def add(xref, place, start, end, basis, source):
        born, died = years[xref]
        if start is not None:
            start = max(start, born) if born else start
            end = min(end, died) if died else end
            if start > end:
                return
        result[xref].append(Presence(xref, place, start, end, basis,
                                     getattr(settings, basis), source))

    births = {xref: [p for p in rows if p.source_ref.startswith(('gedcom:BIRT', 'assertion:BIRT'))]
              for xref, rows in direct.items()}
    # Explicit family membership is more reliable than reciprocal pointer completeness.
    linked_children = defaultdict(dict)
    for xref, person in persons.items():
        for family_id in person.family_child:
            linked_children[family_id][xref] = None
    for family in families.values():
        parents = tuple(dict.fromkeys(p for p in (family.husband, family.wife) if p in persons))
        children = tuple(c for c in dict.fromkeys((
            *family.children, *linked_children.get(family.xref, ()),
        )) if c in persons)
        members = (*parents, *children)
        for xref in members:
            relatives[xref].update(dict.fromkeys(member for member in members if member != xref))
        marriage = parse_year(family.marriage_date)
        if len(parents) == 2 and marriage is not None:
            until = min((year for year in (parse_year(family.divorce_date),
                                           years[parents[0]][1], years[parents[1]][1])
                         if year is not None), default=None)
            for xref, spouse in (parents, parents[::-1]):
                for p in direct.get(spouse, ()):
                    if (p.event_type not in {'residence', 'census'} or p.start_year is None
                            or p.end_year is None):
                        continue
                    start = max(p.start_year, marriage)
                    end = min(p.end_year, until) if until is not None else p.end_year
                    if start <= end:
                        add(xref, p.place, start, end, 'spouse', spouse)
        sibling_groups = defaultdict(list)
        for child in children:
            for p in births.get(child, ()):
                bounded = p.start_year is not None and p.end_year is not None
                start = p.start_year - settings.child_prior_years if bounded else None
                for parent in parents:
                    add(parent, p.place, start, p.end_year if bounded else None,
                        'child_birth', child)
                if bounded:
                    sibling_groups[_place_path(p.place)].append(p)
            born = years[child][0]
            if born is None:
                continue
            for parent in parents:
                candidates = (p for p in direct.get(parent, ()) if p.start_year is not None
                              and p.end_year is not None)
                nearest = min(candidates, key=lambda p: (abs(p.start_year - born), -p.confidence),
                              default=None)
                if (nearest is not None and abs(nearest.start_year - born)
                        <= settings.parent_window_years and (years[parent][1] or born) >= born):
                    add(child, nearest.place, born, born + settings.childhood_years,
                        'parent', parent)
        for group in sibling_groups.values():
            if len(group) < 2:
                continue
            ordered = sorted(group, key=lambda p: p.start_year)
            for child in children:
                others = (p for p in ordered if p.xref != child)
                first = next(others, None)
                last = max(others, key=lambda p: p.end_year, default=None)
                if first and last and first.xref != last.xref:
                    add(child, first.place, first.start_year, last.end_year, 'sibling',
                        f'{first.xref},{last.xref}')
    for xref, kin in relatives.items():
        if direct.get(xref) or result.get(xref):
            continue
        born, died = years[xref]
        dated = (p for relative in kin for p in direct.get(relative, ()))
        closest = min(dated, key=lambda p: (
            p.start_year is None or p.end_year is None,
            abs(p.start_year - (born or p.start_year)) if p.start_year is not None else 0,
            -p.confidence, p.xref,
        ), default=None)
        if closest:
            year = closest.start_year
            if (year is not None and closest.end_year is not None
                    and not (born and year < born or died and year > died)):
                add(xref, closest.place, year, year, 'relative', closest.xref)
            else:
                # A relative's location is a search lead, not a claim about the year.
                add(xref, closest.place, None, None, 'relative', closest.xref)
    return result


def _gaps(person, known, normalize, settings):
    dated = sorted((p for p in known if p.start_year is not None and p.end_year is not None),
                   key=lambda p: (
        p.start_year, -p.confidence, -p.end_year, p.place.normalized, p.source_ref))
    if not dated:
        return
    # Use the best documented observation at a time, not every same-date hypothesis.
    anchors = [dated[0]]
    for p in dated[1:]:
        if p.start_year != anchors[-1].start_year:
            anchors.append(p)
    xref = person.xref
    for left, right in pairwise(anchors):
        start, end = left.end_year + 1, right.start_year - 1
        if start > end:
            continue
        a, b = (p.place for p in (left, right))
        if a.admin1 and (a.country, a.admin1) == (b.country, b.admin1):
            areas, basis = (a,), 'interpolated'
        elif a.country and b.country and (a.country, a.admin1) != (b.country, b.admin1):
            areas, basis = (a, b), 'migration_window'
        else:
            continue
        for place in areas:
            area = normalize(', '.join(filter(None, (place.admin1, place.country))))
            yield Presence(xref, area, start, end, basis, getattr(settings, basis),
                           f'{left.start_year}:{right.start_year}')
    first, last = anchors[0], anchors[-1]
    span = settings.extrapolation_years
    born, died = _date_parts(person.birth_date)[0], _date_parts(person.death_date)[1]
    for presence, start, end in (
        (first, first.start_year - span, first.start_year - 1),
        (last, last.end_year + 1, last.end_year + span),
    ):
        start = max(start, born) if born is not None else start
        end = min(end, died) if died is not None else end
        if start <= end:
            yield Presence(xref, presence.place, start, end, 'extrapolated',
                           settings.extrapolated, presence.source_ref)


def _overrides(db, tree_name, persons, places):
    for row in db.execute("""
        SELECT a.id, a.subject, a.predicate, a.obj, a.status,
               (SELECT MIN(e.date) FROM assertion_evidence ae JOIN evidence e
                ON e.id=ae.evidence_id WHERE ae.assertion_id=a.id AND e.date <> '') AS date
        FROM assertions a WHERE a.tree_name = ?
          AND a.predicate IN ('birth_place','death_place','residence')
          AND a.status IN ('supported','confirmed','refuted') ORDER BY a.id
    """, (tree_name,)):
        xref, predicate, raw = row['subject'], row['predicate'], row['obj']
        if xref not in persons or not parse_place(raw).parts:
            continue
        tag = {'birth_place': 'BIRT', 'death_place': 'DEAT', 'residence': 'RESI'}[predicate]
        if tag in ('BIRT', 'DEAT'):
            raw_date = persons[xref].birth_date if tag == 'BIRT' else persons[xref].death_date
            start, end, _, _ = _date_parts(raw_date)
            year = start if end is not None else None
        else:
            year = parse_year(row['date'] or '')
        place = places.attach('assertion', row['id'], raw, year=year)
        yield xref, tag, place, year, row['status'], f"assertion:{tag}:{row['id']}"


def _persist(scope, presence):
    p = presence.place
    return (*scope, presence.xref, p.place_id, *_place_path(p), p.precision, p.lat, p.lon,
            p.radius_km, p.coord_basis, presence.start_year, presence.end_year, presence.basis,
            presence.confidence, presence.source_ref, presence.event_type, presence.date_precision,
            presence.exact_date, presence.site)


class PresenceIndex:
    def __init__(self, tree, store, tree_name, settings=None, current_year=None):
        self.tree = tree
        self.store = store
        self.scope = tree_name, snapshot_hash(tree)
        self.settings = settings or PresenceSettings()
        self.current_year = current_year
        self.settings_id = json.dumps(asdict(self.settings), sort_keys=True)

    def build_presence(self):
        version = gazetteer_version(self.store.gazetteer)

        def check(db):
            revisions = [tuple(row) for row in db.execute("""
                SELECT * FROM place_revisions WHERE tree IN (?, '', '*') ORDER BY tree
            """, self.scope[:1])]
            identity = json.dumps((3, self.settings_id, self.current_year, version, revisions))
            row = db.execute("""
                SELECT coverage FROM presence_builds
                WHERE (tree,snapshot_hash,input_version) = (?,?,?)
            """, (*self.scope, identity)).fetchone()
            return identity, row

        with self.store._transaction() as db:
            _, row = check(db)
            if row is not None:
                return json.loads(row['coverage'])
        with self.store._transaction(write=True) as db:
            identity, row = check(db)
            if row is not None:
                return json.loads(row['coverage'])
            return self._build(db, version, identity)

    def _build(self, db, version, identity):
        tree, settings = self.tree, self.settings
        with PlaceIngestion(db, self.store.gazetteer, version) as places:
            normalize = places.normalize_place
            for row in db.execute("""
                SELECT DISTINCT e.id,e.date,e.place FROM evidence e
                JOIN evidence_persons ep ON ep.evidence_id=e.id
                LEFT JOIN overlay_places o ON (o.kind,o.record_id)=('evidence',e.id)
                WHERE ep.tree_name=? AND e.place<>'' AND o.record_id IS NULL
            """, self.scope[:1]):
                places.attach('evidence', row['id'], row['place'], year=parse_year(row['date']))
            overrides = list(_overrides(db, self.scope[0], tree.persons, places))
            direct = _direct(tree, normalize, overrides, settings)
            inferred = _relative(tree.persons, tree.families, direct, settings)
            verifier = TreeVerifier(tree, self.current_year,
                                    self.store.verification_overlay(self.scope[0]),
                                    normalize_place=normalize)
            grades = ConfidenceMap.build(verifier.verify()).weakest_parent_links

            def rows():
                for xref, person in tree.persons.items():
                    known = [*direct.get(xref, ()), *inferred.get(xref, ())]
                    if not known:
                        continue
                    seen = set()
                    gaps = _gaps(person, direct.get(xref) or known, normalize, settings)
                    for p in (*known, *gaps):
                        key = p.place.normalized, p.start_year, p.end_year, p.basis
                        if p.basis == 'direct' or key not in seen:
                            seen.add(key)
                            yield _persist(self.scope, p)

            db.execute("DELETE FROM person_presence WHERE (tree,snapshot_hash)=(?,?)", self.scope)
            db.executemany("""
                INSERT INTO person_presence (tree,snapshot_hash,xref,place_id,country,admin1,admin2,
                    locality,precision,lat,lon,radius_km,coord_basis,start_year,end_year,basis,
                    confidence,source_ref,event_type,date_precision,exact_date,site)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, rows())
        db.execute("DELETE FROM presence_grades WHERE (tree,snapshot_hash)=(?,?)", self.scope)
        db.executemany("INSERT INTO presence_grades VALUES (?,?,?,?,?)", (
            (*self.scope, xref, edge.grade, GRADE_ORDER.index(edge.grade))
            for xref, edge in grades.items()
        ))
        raw_placed = {xref for xref, person in tree.persons.items() if any(_events(person))}
        raw_placed.update(xref for family in tree.families.values() if family.marriage_place
                          for xref in (family.husband, family.wife) if xref in tree.persons)
        coverage = {
            'persons': len(tree.persons), 'direct': len(direct),
            'inferred_only': len(inferred.keys() - direct.keys()),
            'no_direct_raw': len(tree.persons) - len(raw_placed),
            'no_direct_raw_inferred': len(inferred.keys() - raw_placed - direct.keys()),
            'unplaced': len(tree.persons) - len(direct.keys() | inferred.keys()),
        }
        db.execute("INSERT OR REPLACE INTO presence_builds VALUES (?,?,?,?)",
                   (*self.scope, identity, json.dumps(coverage)))
        return coverage
