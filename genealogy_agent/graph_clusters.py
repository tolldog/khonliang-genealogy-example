"""Research clusters and anomaly signals from a GEDCOM snapshot."""

import argparse
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from functools import cached_property
from itertools import islice

from .config import load_config
from .external.links import parse_apid
from .forest import load_forest_from_config
from .gedcom_parser import Citation, GedcomTree, parse_year
from .overlay import SUPPORTED, VerificationOverlay
from .source_quality import classify_source
from .verification import _fold, _place_parts

KINDS = ("place_decade", "shared_record", "name_set")
_Name = tuple[str, str, str]  # folded given name, folded surname, recorded sex
_Location = tuple[str, int]
_Edge = tuple[str, str, str]
_PLACEHOLDERS = {"n", "nn", "n n", "unknown", "unnamed", "unidentified", "vrouw"}
_MAX_RECORD_MEMBERS = 12
ANOMALY_KINDS = ("kin_place_gap", "name_set_duplicate", "shared_record_split")
_GIVEN_VARIANTS = {
    "johann": "john", "johannes": "john", "hans": "john",
    "jakob": "jacob", "maria": "mary", "catharina": "catherine",
    "elisabetha": "elizabeth", "georg": "george",
}
_SURNAME_VARIANTS = {
    "smyth": "smith", "mueller": "muller", "mulle": "muller",
    "bruk": "bruck", "rucke": "rucker", "ruke": "rucker",
}
_COUNTY_LABEL = re.compile(r"\b(?:county|parish|borough|census area)\b", re.IGNORECASE)
_KNOWN_SEXES = frozenset({"M", "F"})


@dataclass
class Cluster:
    id: str
    kind: str
    key: str
    members: list[str]
    surnames: list[str]
    given_names: list[str]
    decades: list[int]
    places: list[str]
    kin_components: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _FamilyNames:
    xref: str
    people: set[str]
    couple: set[str]
    names: Counter[_Name]
    couple_names: Counter[_Name]
    activity: set[int]
    spouse_births: set[int]


@dataclass
class _NameMatch:
    key: str
    members: set[str]
    score: float
    detail: str


def _selected_kinds(kinds, allowed: tuple[str, ...]) -> tuple[str, ...]:
    if kinds is None:
        return allowed
    chosen = (kinds,) if isinstance(kinds, str) else tuple(dict.fromkeys(kinds))
    if unknown := sorted(set(chosen) - set(allowed)):
        raise ValueError(f"Unknown graph kind(s): {', '.join(unknown)}")
    return chosen


def _overlay_rows(overlay: VerificationOverlay):
    for (kind, a, b), assertions in overlay.relationships.items():
        if kind == "parent_child":
            subject, predicate, obj = b, "child_of", a
        else:
            subject, predicate, obj = a, "spouse_of" if kind == "spouse" else "same_as", b
        for assertion in reversed(assertions):
            yield dict(subject=subject, predicate=predicate, obj=obj, status=assertion.status,
                       confidence=assertion.confidence, source=assertion.source)


def _location_parts(place: str, *, query: bool = False) -> tuple[str, ...]:
    parts = _place_parts(place)
    if parts and parts[-1] == "united states":
        local = parts[:-1]
        if (len(local) == 2 and not query
                and not _COUNTY_LABEL.search(place.split(",", 1)[0])):
            return local[-1:]  # A bare city–state pair does not establish a county.
        return local[-2:]
    return parts[-3:-1] if len(parts) >= 4 else parts[-2:]


def _name_part(value: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in _fold(value)).split())


def _usable_name_part(value: str) -> str:
    part = _name_part(value)
    if not part or part in _PLACEHOLDERS or part.split()[0] in _PLACEHOLDERS:
        return ""
    return part


def _fold_given(given: str) -> str:
    return " ".join(_GIVEN_VARIANTS.get(word, word) for word in given.split())


def _fold_surname(surname: str) -> str:
    return _SURNAME_VARIANTS.get(surname, surname)


def _name_variants(names: set[_Name]) -> dict[_Name, set[_Name]]:
    """Index exact normalized names and one-letter given-name edits of the same known sex."""
    exact = defaultdict(list)
    substitutions = defaultdict(list)
    variants = {name: {name} for name in names}
    for name in names:
        given, surname, sex = name
        for other in exact[given, surname]:
            if not sex or not other[2]:
                variants[name].add(other)
                variants[other].add(name)
        exact[given, surname].append(name)
        if sex not in _KNOWN_SEXES or len(given) < 4:
            continue
        for pos, char in enumerate(given):
            if not char.isalpha():
                continue
            short = given[:pos] + given[pos + 1:]
            shorter = (short, surname, sex)
            if shorter in names:
                variants[name].add(shorter)
                variants[shorter].add(name)
            bucket = substitutions[surname, sex, pos, short]
            for variant in bucket:
                variants[name].add(variant)
                variants[variant].add(name)
            bucket.append(name)
    return variants


def _name_similarity(left: Counter, right: Counter, variants: dict) -> tuple[int, int, int]:
    """Match distinct names one-to-one; count recurrences separately from set overlap."""
    if not left or not right:
        return 0, len(left) + len(right), 0
    if left.keys() == right.keys():
        return len(left), len(left), sum(min(n, right[k]) - 1 for k, n in left.items())
    options = {name: sorted(variants[name] & right.keys(), key=lambda n: (n != name, n))
               for name in left}
    matched = {}

    def assign(name: _Name, seen: set[_Name]) -> bool:
        for candidate in options[name]:
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate not in matched or assign(matched[candidate], seen):
                matched[candidate] = name
                return True
        return False

    for name in sorted(left, key=lambda n: (len(options[n]), n)):
        assign(name, set())
    overlap = len(matched)
    repeats = sum(min(left[a], right[b]) - 1 for b, a in matched.items())
    return overlap, len(left) + len(right) - overlap, repeats


class TreeGraph:
    """A read-only graph view; overlay changes never mutate the GEDCOM tree."""

    def __init__(
        self, tree: GedcomTree, overlay_assertions: list[dict] | VerificationOverlay | None = None,
        kin_hops: int = 4,
    ):
        if kin_hops < 0:
            raise ValueError("kin_hops must be nonnegative")
        self._tree = tree
        self._kin_hops = kin_hops
        self._names = {}
        self._given = {}
        self._births = {}
        for xref, person in tree.persons.items():
            if (birth := person.birth_year) is not None:
                self._births[xref] = birth
            if given := _usable_name_part(person.given_name):
                self._given[xref] = _fold_given(given)
                if surname := _usable_name_part(person.surname):
                    self._names[xref] = (given, surname)
        self._edges: dict[_Edge, tuple[float, str]] = {}
        self._parents: dict[str, set[str]] = defaultdict(set)
        self._kin: dict[str, set[str]] = defaultdict(set)
        self._relations: dict[str, set[str]] = defaultdict(set)
        self._places: dict[str, set[str]] = defaultdict(set)
        self._decades: dict[str, set[int]] = defaultdict(set)
        self._located: dict[str, set[_Location]] = defaultdict(set)
        self._place_groups: dict[_Location, set[str]] = defaultdict(set)
        self._record_groups: dict[str, set[str]] = defaultdict(set)
        self._nearby: dict[str, set[str]] = {}
        self._fan_keys: dict[_Location, list[str]] = {}
        self._excluded_sources = {
            xref for xref, source in tree.sources.items()
            if (quality := classify_source(source.title)).tier == "authored"
            or quality.category == "compiled_index"
        }
        assertions = (_overlay_rows(overlay_assertions)
                      if isinstance(overlay_assertions, VerificationOverlay)
                      else overlay_assertions or ())
        self._build_kinship(assertions)
        for xref, person in tree.persons.items():
            self._event(xref, "born", person.birth_place, self._births.get(xref))
            self._event(xref, "died", person.death_place, person.death_year)
            for residence in person.residences:
                year = residence.year if residence.year is not None else parse_year(residence.date)
                self._event(xref, "resided", residence.place, year)
            self._cite((xref,), person.citation_details)
        for family in tree.families.values():
            couple = tuple(xref for xref in (family.husband, family.wife) if xref in tree.persons)
            if couple:
                self._cite(couple, family.citation_details)

    def _build_kinship(self, assertions) -> None:
        persons = self._tree.persons
        relations: dict[_Edge, tuple[float, str]] = {}
        # Children linked only person-side (INDI/FAMC without a reciprocal FAM/CHIL).
        famc_children: dict[str, set[str]] = defaultdict(set)
        for xref, person in persons.items():
            for fam_xref in person.family_child:
                famc_children[fam_xref].add(xref)
        for fam_xref, family in self._tree.families.items():
            couple = sorted({xref for xref in (family.husband, family.wife) if xref in persons})
            if len(couple) == 2:
                relations[couple[0], "spouse_of", couple[1]] = (1.0, "gedcom")
            for child in set(family.children) | famc_children.get(fam_xref, set()):
                if child in persons:
                    for parent in couple:
                        if parent != child:
                            relations[parent, "parent_of", child] = (1.0, "gedcom")

        refuted = set()
        for assertion in assertions:
            subject, predicate, obj = (assertion[key] for key in ("subject", "predicate", "obj"))
            status = assertion.get("status")
            if (subject == obj or subject not in persons or obj not in persons
                    or (status not in SUPPORTED and status != "refuted")):
                continue
            if predicate == "child_of":
                edge = (obj, "parent_of", subject)
            elif predicate in {"same_as", "spouse_of"}:
                first, second = sorted((subject, obj))
                edge = (first, predicate, second)
            else:
                continue
            if status == "refuted":
                refuted.add(edge)
            else:
                relations[edge] = (assertion.get("confidence", 1.0),
                                   assertion.get("source") or "overlay")

        for (subject, predicate, obj), provenance in relations.items():
            if (subject, predicate, obj) in refuted:
                continue
            self._edges[subject, predicate, obj] = provenance
            self._kin[subject].add(obj)
            self._kin[obj].add(subject)
            if predicate != "same_as":
                self._relations[subject].add(obj)
                self._relations[obj].add(subject)
            if predicate == "parent_of":
                self._parents[obj].add(subject)

    def _event(self, xref: str, verb: str, place: str, year: int | None) -> None:
        parts = _location_parts(place)
        county = ", ".join(parts)
        if parts:
            self._places[xref].add(county)
            self._edges[xref, f"{verb}_in", f"place:{county}"] = (1.0, "gedcom")
            if len(parts) == 2:
                self._edges[xref, f"{verb}_in", f"place:{parts[-1]}"] = (1.0, "gedcom")
        if year is not None:
            decade = year // 10 * 10
            self._decades[xref].add(decade)
            self._edges[xref, f"{verb}_decade", f"decade:{decade}s"] = (1.0, "gedcom")
            if len(parts) == 2:
                self._located[xref].add((county, decade))
                self._place_groups[county, decade].add(xref)

    def _cite(self, persons: tuple[str, ...], citations: list[Citation]) -> None:
        for citation in citations:
            source = citation.source_xref
            if source:
                for xref in persons:
                    self._edges[xref, "cites_source", source] = (1.0, "gedcom")
            if source in self._excluded_sources:
                continue
            page = " ".join(citation.page.split())
            keys = []
            if source and page:
                keys.append(f"{source}|{page}")
            if (apid := parse_apid(citation.apid)) is not None:
                keys.append(f"APID:{apid[0]}::{apid[1]}")
            for key in keys:
                record = f"record:{key}"
                self._record_groups[key].update(persons)
                for xref in persons:
                    self._edges[xref, "cites", record] = (1.0, "gedcom")
                if source:
                    self._edges[record, "record_source", source] = (1.0, "gedcom")

    def triples(self) -> list[dict]:
        """Return keyword arguments for ``TripleStore.add``."""
        return [dict(subject=a, predicate=p, obj=b, confidence=confidence, source=source)
                for (a, p, b), (confidence, source) in sorted(self._edges.items())]

    def _within_kin_hops(self, xref: str) -> set[str]:
        if xref not in self._nearby:
            seen = {xref}
            frontier = seen
            for _ in range(self._kin_hops):
                reached = {n for person in frontier for n in self._kin.get(person, ())}
                frontier = reached - seen
                if not frontier:
                    break
                seen.update(frontier)
            seen.remove(xref)
            self._nearby[xref] = seen
        return self._nearby[xref]

    def _components(self, members: set[str]) -> dict[str, int]:
        remaining = members.copy()
        components = {}
        component = 0
        while remaining:
            component += 1
            pending = [remaining.pop()]
            while pending:
                xref = pending.pop()
                components[xref] = component
                if remaining:
                    reached = self._within_kin_hops(xref) & remaining
                    remaining.difference_update(reached)
                    pending.extend(reached)
        return components

    @cached_property
    def _shared_records(self) -> dict[str, set[str]]:
        return {key: members for key, members in sorted(self._record_groups.items())
                if len(members) <= _MAX_RECORD_MEMBERS}

    def _birth_decades(self, people: set[str]) -> set[int]:
        return {self._births[p] // 10 * 10 for p in people if p in self._births}

    def _duplicate_children(
        self, xref: str, children: set[str], seen: set[tuple[str, str]],
    ) -> list[_NameMatch]:
        by_name = defaultdict(list)
        for child in children:
            if child in self._given and child in self._births:
                by_name[self._given[child]].append((self._births[child], child))
        matches = []
        for births in by_name.values():
            births.sort()
            for i, (year, first) in enumerate(births):
                for j in range(i + 1, len(births)):
                    other_year, second = births[j]
                    if other_year - year > 2:
                        break
                    pair = (first, second) if first < second else (second, first)
                    if pair not in seen:
                        seen.add(pair)
                        matches.append(_NameMatch(
                            f"{xref}|{'|'.join(pair)}", {first, second}, 0.95,
                            f"Family {xref}: children share a folded given name, "
                            f"with recorded birth years {year} and {other_year}.",
                        ))
        return matches

    @cached_property
    def _name_matches(self) -> list[_NameMatch]:
        folded = {
            xref: (self._given[xref], _fold_surname(surname),
                   sex if (sex := self._tree.persons[xref].sex) in _KNOWN_SEXES else "")
            for xref, (_, surname) in self._names.items()
        }
        families = []
        index = defaultdict(set)
        matches = []
        seen_children = set()
        for xref, family in sorted(self._tree.families.items()):
            couple = {family.husband, family.wife} & self._tree.persons.keys()
            if not couple:
                continue
            children = {child for child in family.children
                        if not couple.isdisjoint(self._parents.get(child, ()))}
            matches.extend(self._duplicate_children(xref, children, seen_children))
            people = couple | children
            for parent in couple:
                people.update(self._parents.get(parent, ()))
            names = Counter(folded[p] for p in people if p in folded)
            couple_names = Counter(folded[p] for p in couple if p in folded)
            if len(names) < 3 and len(couple_names) < 2:
                continue
            for name in names:
                index[name].add(len(families))
            activity = self._birth_decades(children)
            if (marriage := parse_year(family.marriage_date)) is not None:
                activity.add(marriage // 10 * 10)
            families.append(_FamilyNames(
                xref, people, couple, names, couple_names, activity, self._birth_decades(couple),
            ))

        variants = _name_variants(set(index))
        for i, family in enumerate(families):
            candidates = Counter()
            for name in family.names:
                candidates.update({j for alias in variants[name] for j in index[alias] if j < i})
            for j, count in candidates.items():
                if count < 2:
                    continue
                other = families[j]
                score, detail = self._compare_families(family, other, folded, variants)
                if detail:
                    matches.append(_NameMatch(
                        f"{other.xref}|{family.xref}", family.people | other.people, score, detail,
                    ))
        return sorted(matches, key=lambda match: match.key)

    @staticmethod
    def _compare_families(
        family: _FamilyNames, other: _FamilyNames, folded: dict[str, _Name],
        variants: dict[_Name, set[_Name]],
    ) -> tuple[float, str]:
        shared = family.people & other.people
        # Shared profiles are not independent evidence of a duplicate branch.
        common = Counter(folded[p] for p in shared if p in folded)
        left, right = ((family.names - common, other.names - common) if common
                       else (family.names, other.names))
        overlap, union, repeats = _name_similarity(left, right, variants)
        prefix = f"Families {other.xref} and {family.xref}: "
        if overlap >= 3:
            return overlap / union, (f"{prefix}{overlap} matching names ({overlap / union:.0%} "
                                     f"overlap), {repeats} repeated name occurrences.")
        if (family.couple != other.couple
                and len(family.couple_names) == len(other.couple_names) == 2):
            decades = (family.activity & other.activity if family.activity and other.activity
                       else family.spouse_births & other.spouse_births)
            if decades:
                couple_matches, _, _ = _name_similarity(
                    family.couple_names, other.couple_names, variants,
                )
                if couple_matches == 2:
                    return 0.85, f"{prefix}both partners' names match in the {min(decades)}s."
        return 0.0, ""

    def _groups(self, kinds):
        for kind in kinds:
            if kind == "place_decade":
                for (place, decade), members in sorted(self._place_groups.items()):
                    yield kind, f"{place}|{decade}s", members, [place], [decade]
            elif kind == "shared_record":
                for key, members in self._shared_records.items():
                    yield kind, key, members, None, None
            elif kind == "name_set":
                for match in self._name_matches:
                    yield kind, match.key, match.members, None, None
            else:
                raise ValueError(f"Unknown cluster kind: {kind}")

    def _cluster(self, kind, key, members, places, decades) -> Cluster:
        members = sorted(members)
        people = self._tree.persons
        given_names = {}
        surnames = {}
        for xref in members:
            person = people[xref]
            if xref in self._names:
                given, surname = self._names[xref]
                given_names.setdefault(given, person.given_name)
                surnames.setdefault(surname, person.surname)
        if places is None:
            places = sorted({p for xref in members for p in self._places.get(xref, ())})
        if decades is None:
            decades = sorted({d for xref in members for d in self._decades.get(xref, ())})
        return Cluster(
            id=f"{kind}:{key}", kind=kind, key=key, members=members,
            surnames=[surnames[n] for n in sorted(surnames)],
            given_names=[given_names[n] for n in sorted(given_names)],
            decades=decades, places=places,
            kin_components=len(set(self._components(set(members)).values())),
        )

    def clusters(
        self, kinds=None, min_size=3, *, place="", decade=None, limit=None,
    ) -> list[Cluster]:
        chosen = _selected_kinds(kinds, KINDS)
        place_parts = _location_parts(place, query=True)
        place_filter = ", ".join(place_parts)
        decade = decade // 10 * 10 if decade is not None else None

        def matches(members, places, decades):
            if place_filter:
                locations = places if places is not None else (
                    p for xref in members for p in self._places.get(xref, ())
                )
                if len(place_parts) == 1:
                    found = any(place_filter in p.split(", ") for p in locations)
                else:
                    found = place_filter in locations
                if not found:
                    return False
            if decade is None:
                return True
            if decades is not None:
                return decade in decades
            return any(decade in self._decades.get(xref, ()) for xref in members)

        clusters = (
            self._cluster(kind, key, members, places, decades)
            for kind, key, members, places, decades in self._groups(chosen)
            if len(members) >= min_size and matches(members, places, decades)
        )
        return list(islice(clusters, None if limit is None else max(0, limit)))

    def person_clusters(self, xref: str) -> list[Cluster]:
        return [self._cluster(kind, key, members, places, decades)
                for kind, key, members, places, decades in self._groups(KINDS)
                if len(members) >= 3 and xref in members]

    def anomalies(self, limit=50, *, kinds=None) -> list[dict]:
        chosen = _selected_kinds(kinds, ANOMALY_KINDS)
        if not chosen or (limit is not None and limit <= 0):
            return []
        items = []
        for xref, neighbours in self._relations.items() if "kin_place_gap" in chosen else ():
            if not self._places.get(xref):
                continue
            located = self._located.get(xref)
            if not located or all(located.isdisjoint(self._located.get(n, ())) for n in neighbours):
                locations = "; ".join(f"{p} ({d}s)" for p, d in sorted(located or ()))
                detail = (f"No kin neighbour recorded in the same county and decade: {locations}."
                          if locations else "Places recorded, but no dated county to compare "
                                            "with kin neighbours.")
                items.append(dict(kind="kin_place_gap", persons=[xref, *sorted(neighbours)],
                                  detail=detail, score=0.75 if located else 0.60))
        if "name_set_duplicate" in chosen:
            items.extend(dict(kind="name_set_duplicate", persons=sorted(match.members),
                              match_key=match.key, detail=match.detail, score=round(match.score, 3))
                         for match in self._name_matches)
        if "shared_record_split" in chosen:
            items.extend(self._record_anomalies())
        items.sort(key=lambda item: (-item["score"], item["kind"], item["persons"]))
        if limit is None:
            return items
        cap = (limit + len(chosen) - 1) // len(chosen)
        counts = Counter()
        selected = []
        for item in items:
            kind = item["kind"]
            if counts[kind] < cap:
                counts[kind] += 1
                selected.append(item)
                if len(selected) == limit:
                    break
        return selected

    def _record_anomalies(self):
        keys_by_person = defaultdict(list)
        for key, members in self._shared_records.items():
            if len(members) >= 2:
                for xref in members:
                    keys_by_person[xref].append(key)
        record_components = {}
        for xref, keys in keys_by_person.items():
            signature = tuple(keys)
            if signature not in record_components:
                members = set().union(*(self._shared_records[key] for key in keys))
                components = self._components(members)
                record_components[signature] = (components, Counter(components.values()))
            components, counts = record_components[signature]
            others = len(counts) - (counts[components[xref]] == 1)
            if others >= 2:
                people = sorted(p for p in components if p != xref)
                score = 0.73 + min(others - 2, 4) * 0.025 + min(len(keys) - 1, 4) * 0.02
                yield dict(kind="shared_record_split", persons=[xref, *people],
                           detail=f"Co-citers span {others} kin components across "
                                  f"{len(keys)} shared record keys.", score=round(score, 3))

    def place_search_keys(self, persons) -> list[str]:
        """Collect FAN search keys from dated place groups containing any of the people."""
        locations = {location for xref in persons for location in self._located.get(xref, ())
                     if len(self._place_groups[location]) >= 3}
        keys = {}
        for place, decade in sorted(locations):
            location = (place, decade)
            if location not in self._fan_keys:
                cluster = self._cluster("place_decade", f"{place}|{decade}s",
                                        self._place_groups[location], [place], [decade])
                self._fan_keys[location] = self.search_keys(cluster)
            keys.update(dict.fromkeys(self._fan_keys[location]))
        return list(keys)

    def search_keys(self, cluster: Cluster, limit=5) -> list[str]:
        if limit <= 0:
            return []
        contexts = Counter(location for xref in cluster.members
                           for location in self._located.get(xref, ()))
        if cluster.kind == "place_decade":
            allowed = {(p, d) for p in cluster.places for d in cluster.decades}
            contexts = Counter({context: n for context, n in contexts.items()
                                if context in allowed})
        names = {}
        for xref in cluster.members:
            if xref in self._names:
                names.setdefault(self._names[xref], xref)
        if not contexts or len(names) < 3 or len({name[1] for name in names}) < 2:
            return []
        components = self._components(set(cluster.members))
        ordered = sorted(names)
        size = len(ordered)
        keys = []
        for (place, decade), _ in sorted(contexts.items(), key=lambda item: (-item[1], item[0])):
            used = set()
            for i, name in enumerate(ordered):
                rotated = (ordered[(i + offset) % size] for offset in range(1, size))
                other = None
                component = components[names[name]]
                for candidate in rotated:
                    if candidate[1] != name[1]:
                        other = other or candidate
                        if components[names[candidate]] != component:
                            other = candidate
                            break
                rest = (ordered[(i + offset) % size] for offset in range(1, size))
                selected = tuple(sorted((name, other, *islice((n for n in rest if n != other), 2))))
                if selected in used:
                    continue
                used.add(selected)
                terms = " ".join(f'"{self._tree.persons[names[n]].full_name}"' for n in selected)
                keys.append(f'"{place}" {decade}s {terms}')
                if len(keys) == limit:
                    return keys
        return keys


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--tree", help="Tree name (defaults to the forest's default tree)")
    parser.add_argument("--kind", choices=KINDS, action="append")
    parser.add_argument("--kin-hops", type=int, default=4)
    parser.add_argument("--anomalies", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.kin_hops < 0:
        parser.error("--kin-hops must be nonnegative")
    forest = load_forest_from_config(load_config(args.config))
    tree = forest.get_tree(args.tree) if args.tree else forest.default_tree
    if tree is None:
        parser.error(f"Unknown tree: {args.tree}" if args.tree else "No tree configured")
    graph = TreeGraph(tree, kin_hops=args.kin_hops)
    if args.anomalies:
        rows = graph.anomalies()
    else:
        rows = [cluster.to_dict() | {"search_keys": graph.search_keys(cluster)}
                for cluster in graph.clusters(args.kind or KINDS)]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    elif args.anomalies:
        for row in rows:
            print(f"{row['score']:.2f} {row['kind']} ({', '.join(row['persons'])}): "
                  f"{row['detail']}")
    else:
        for row in rows:
            print(f"{row['kind']} {row['key']}: {len(row['members'])} people, "
                  f"{row['kin_components']} kin components")
            for key in row["search_keys"]:
                print(f"  {key}")


if __name__ == "__main__":
    main()
