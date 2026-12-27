"""Research clusters and anomaly signals from a GEDCOM snapshot."""

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from functools import cached_property
from itertools import islice

from .config import load_config
from .external.links import parse_apid
from .forest import load_forest_from_config
from .gedcom_parser import Citation, GedcomTree, Person, parse_year
from .verification import _fold, _place_parts

KINDS = ("place_decade", "shared_record", "name_set")
_Name = tuple[str, str]
_Location = tuple[str, int]
_Edge = tuple[str, str, str]
_PLACEHOLDERS = {"n", "nn", "n n", "unknown", "unnamed", "unidentified", "vrouw"}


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


def _location_parts(place: str) -> tuple[str, ...]:
    return tuple(part for part in _place_parts(place) if part != "united states")[-2:]


def _name_part(value: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in _fold(value)).split())


def _full_name(person: Person) -> _Name | None:
    given, surname = _name_part(person.given_name), _name_part(person.surname)
    if any(not part or part.split()[0] in _PLACEHOLDERS or part in _PLACEHOLDERS
           for part in (given, surname)):
        return None
    return given, surname


def _name_variants(names: set[_Name]) -> dict[_Name, set[_Name]]:
    """Index one-letter substitutions, insertions and deletions in either name part."""
    substitutions = defaultdict(list)
    variants = {name: {name} for name in names}
    for name in names:
        for part, word in enumerate(name):
            if len(word) < 4:
                continue
            for pos, char in enumerate(word):
                if not char.isalpha():
                    continue
                short = word[:pos] + word[pos + 1:]
                other = name[1 - part]
                shorter = (short, other) if part == 0 else (other, short)
                if shorter in names:
                    variants[name].add(shorter)
                    variants[shorter].add(name)
                bucket = substitutions[part, other, pos, short]
                for variant in bucket:
                    variants[name].add(variant)
                    variants[variant].add(name)
                bucket.append(name)
    return variants


def _name_similarity(left: Counter, right: Counter, variants: dict) -> tuple[int, int, int]:
    """Match distinct names one-to-one; count recurrences separately from set overlap."""
    if min(len(left), len(right)) < 3 or 2 * min(len(left), len(right)) < max(
        len(left), len(right)
    ):
        return 0, 1, 0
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

    def __init__(self, tree: GedcomTree, overlay_assertions: list[dict] | None = None):
        self._tree = tree
        self._names = {xref: name for xref, person in tree.persons.items()
                       if (name := _full_name(person)) is not None}
        self._edges: dict[_Edge, tuple[float, str]] = {}
        self._parents: dict[str, set[str]] = defaultdict(set)
        self._kin: dict[str, set[str]] = defaultdict(set)
        self._relations: dict[str, set[str]] = defaultdict(set)
        self._places: dict[str, set[str]] = defaultdict(set)
        self._decades: dict[str, set[int]] = defaultdict(set)
        self._located: dict[str, set[_Location]] = defaultdict(set)
        self._place_groups: dict[_Location, set[str]] = defaultdict(set)
        self._record_groups: dict[str, set[str]] = defaultdict(set)
        self._build_kinship(overlay_assertions or ())
        for xref, person in tree.persons.items():
            self._event(xref, "born", person.birth_place, person.birth_year)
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
        for family in self._tree.families.values():
            couple = sorted({xref for xref in (family.husband, family.wife) if xref in persons})
            if len(couple) == 2:
                relations[couple[0], "spouse_of", couple[1]] = (1.0, "gedcom")
            for child in family.children:
                if child in persons:
                    for parent in couple:
                        if parent != child:
                            relations[parent, "parent_of", child] = (1.0, "gedcom")

        refuted = set()
        for assertion in assertions:
            subject, predicate, obj = (assertion[key] for key in ("subject", "predicate", "obj"))
            status = assertion.get("status")
            if (subject == obj or subject not in persons or obj not in persons
                    or status not in {"supported", "confirmed", "refuted"}):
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
            page = " ".join(citation.page.split())
            keys = []
            if source and page:
                keys.append(f"{source}|{page}")
            if (apid := parse_apid(citation.apid)) is not None:
                keys.append(f"APID:{apid[0]}::{apid[1]}")
            if source:
                for xref in persons:
                    self._edges[xref, "cites_source", source] = (1.0, "gedcom")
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
                neighbours = self._kin.get(xref)
                if neighbours:
                    reached = neighbours & remaining
                    remaining.difference_update(reached)
                    pending.extend(reached)
        return components

    @cached_property
    def _name_matches(self) -> list[tuple[str, str, set[str], float, int]]:
        families = []
        index = defaultdict(set)
        for xref, family in sorted(self._tree.families.items()):
            couple = {family.husband, family.wife} & self._tree.persons.keys()
            if not couple:
                continue
            people = couple | {child for child in family.children
                               if not couple.isdisjoint(self._parents.get(child, ()))}
            for parent in couple:
                people.update(self._parents.get(parent, ()))
            names = Counter(self._names[p] for p in people if p in self._names)
            if len(names) >= 3:
                for name in names:
                    index[name].add(len(families))
                families.append((xref, people, names))
        variants = _name_variants(set(index))
        matches = []
        for i, (xref, people, names) in enumerate(families):
            candidates = Counter()
            for name in names:
                candidates.update({j for alias in variants[name] for j in index[alias] if j < i})
            for j, count in candidates.items():
                if count < 3:
                    continue
                other_xref, other_people, other_names = families[j]
                shared = people & other_people
                # Shared profiles are not independent evidence of a duplicate branch.
                if shared:
                    common = Counter(self._names[p] for p in shared if p in self._names)
                    left, right = other_names - common, names - common
                else:
                    left, right = other_names, names
                overlap, union, repeats = _name_similarity(left, right, variants)
                if overlap >= 3 and 2 * overlap >= union:
                    matches.append((other_xref, xref, people | other_people,
                                    overlap / union, repeats))
        return sorted(matches, key=lambda match: match[:2])

    def _groups(self, kinds):
        for kind in kinds:
            if kind == "place_decade":
                for (place, decade), members in sorted(self._place_groups.items()):
                    yield kind, f"{place}|{decade}s", members, [place], [decade]
            elif kind == "shared_record":
                for key, members in sorted(self._record_groups.items()):
                    yield kind, key, members, None, None
            elif kind == "name_set":
                for first, second, members, _, _ in self._name_matches:
                    yield kind, f"{first}|{second}", members, None, None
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

    def clusters(self, kinds=KINDS, min_size=3) -> list[Cluster]:
        if isinstance(kinds, str):
            kinds = (kinds,)
        return [self._cluster(kind, key, members, places, decades)
                for kind, key, members, places, decades in self._groups(dict.fromkeys(kinds))
                if len(members) >= min_size]

    def person_clusters(self, xref: str) -> list[Cluster]:
        return [self._cluster(kind, key, members, places, decades)
                for kind, key, members, places, decades in self._groups(KINDS)
                if len(members) >= 3 and xref in members]

    def anomalies(self, limit=50) -> list[dict]:
        if limit <= 0:
            return []
        items = []
        for xref, neighbours in self._relations.items():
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
        for first, second, members, similarity, repeats in self._name_matches:
            items.append(dict(kind="name_set_duplicate", persons=sorted(members),
                              detail=f"Families {first} and {second}: name overlap "
                                     f"{similarity:.0%}, {repeats} repeated name occurrences.",
                              score=round(similarity, 3)))
        keys_by_person = defaultdict(list)
        for key, members in sorted(self._record_groups.items()):
            if len(members) >= 2:
                for xref in members:
                    keys_by_person[xref].append(key)
        record_components = {}
        for xref, keys in keys_by_person.items():
            signature = tuple(keys)
            if signature not in record_components:
                members = set().union(*(self._record_groups[key] for key in keys))
                components = self._components(members)
                record_components[signature] = (components, Counter(components.values()))
            components, counts = record_components[signature]
            others = len(counts) - (counts[components[xref]] == 1)
            if others >= 2:
                people = sorted(p for p in components if p != xref)
                items.append(dict(kind="shared_record_split", persons=[xref, *people],
                                  detail=f"Co-citers span {others} kin components across "
                                         f"{len(keys)} shared record keys.", score=0.85))
        items.sort(key=lambda item: (-item["score"], item["kind"], item["persons"]))
        return items[:limit]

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
    parser.add_argument("--anomalies", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    forest = load_forest_from_config(load_config(args.config))
    tree = forest.get_tree(args.tree) if args.tree else forest.default_tree
    if tree is None:
        parser.error(f"Unknown tree: {args.tree}" if args.tree else "No tree configured")
    graph = TreeGraph(tree)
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
