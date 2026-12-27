"""Score and cluster dated identity observations without asserting tree changes."""

import json
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from heapq import heappop, heappush
from itertools import product
from math import cos, exp, floor, log, radians, sin

from . import cluster_inputs as inputs

DEFAULT_WEIGHTS = {"spelling": .25, "time": .30, "location": .25, "relatives": .20}
DEFAULT_THRESHOLD = .70
BLOCK_YEARS = 20
BLOCK_KM = 300
MARRIAGE_SLACK = 2
Interval = tuple[int, int]
Name = tuple[str, str, str]
Relative = tuple[str, str, str, Interval | None]


@dataclass(frozen=True, slots=True)
class Spouse:
    given: str
    surname: str
    maiden_surname: str
    implied_birth: Interval | None
    marriage_years: Interval | None
    end_year: int | None
    children: tuple[Relative, ...] = ()
    married_surname: str = ""

    def active(self, year):
        return year is None or (
            (not self.marriage_years or year >= self.marriage_years[0] - MARRIAGE_SLACK)
            and (self.end_year is None or year <= self.end_year + MARRIAGE_SLACK)
        )


@dataclass(frozen=True, slots=True)
class Observation:
    id: str
    kind: str
    names: tuple[Name, ...]
    sex: str = ""
    implied_birth: Interval | None = None
    event_year: Interval | None = None
    place: inputs.StoredPlace | None = None
    relatives: tuple[Relative, ...] = ()
    source: str = ""
    ref: str = ""
    spouses: tuple[Spouse, ...] = ()
    death: Interval | None = None
    record: str = ""
    event_type: str = ""
    presence: tuple[tuple[int, inputs.StoredPlace], ...] = ()
    events: tuple["Observation", ...] = ()
    xrefs: tuple[str, ...] = ()
    linked_xrefs: tuple[str, ...] = ()
    moves: tuple[int, ...] = ()
    title: str = ""
    url: str = ""
    associates: tuple[Name, ...] = ()
    birth_is_hard: bool = True

    @property
    def year(self):
        if self.event_year and self.event_year[1] - self.event_year[0] <= 20:
            return midpoint(self.event_year)
        return None

    def names_at(self, year):
        if not self.names or self.sex != "F" or not self.spouses:
            return self.names
        given, maiden, role = self.names[0]
        spouses = [s for s in self.spouses if s.married_surname]
        if year is None:
            return tuple(dict.fromkeys((*self.names, *((given, s.married_surname, role)
                                                      for s in spouses))))
        dated = [s for s in spouses if s.marriage_years]
        current = max((s for s in dated if s.marriage_years[0] <= year),
                      key=lambda s: s.marriage_years[0], default=None)
        unscoped = {s.married_surname for s in spouses if not s.marriage_years}
        excluded = {s.married_surname.casefold() for s in dated}
        excluded.difference_update(s.casefold() for s in unscoped)
        if current:
            excluded.discard(current.married_surname.casefold())
        aliases = tuple(n for n in self.names[1:] if n[1].casefold() not in excluded)
        forms = (self.names[0], *aliases, *((given, s, role) for s in sorted(unscoped)))
        if current is None:
            return tuple(dict.fromkeys(forms))
        # Maiden names can also be written explicitly after marriage; retain as a variant.
        surname = current.married_surname
        return tuple(dict.fromkeys(((given, surname, role), *forms,
                                   *((g, surname, r) for g, s, r in aliases if s == maiden))))

    def near(self, year):
        if self.presence:
            if year is None:
                year = midpoint(self.implied_birth)
            if year is not None:
                # An explicit move is a boundary, not a gradual drift between coordinates.
                before = self.moves and max((m for m in self.moves if m <= year), default=0)
                after = next((m for m in self.moves if m > year), float("inf"))
                best = min((p for p in self.presence if (before or 0) <= p[0] < after),
                           key=lambda p: abs(p[0] - year), default=None)
                if best is not None:
                    return best[1], abs(best[0] - year)
                if self.moves:
                    return None, 0
        return self.place, 0 if year is None or self.year is None else abs(self.year - year)

    def member(self):
        return {"id": self.id, "kind": self.kind, "ref": self.ref, "source": self.source,
                "names": self.names, "implied_birth": self.implied_birth,
                "event_year": self.event_year, "event_type": self.event_type,
                "place": inputs.place_label(self.place), "xrefs": self.xrefs,
                "linked_xrefs": self.linked_xrefs, "title": self.title, "url": self.url}


def midpoint(years):
    return (years[0] + years[1]) // 2 if years else None


def interval_gap(a, b):
    return max(0, a[0] - b[1], b[0] - a[1])


def infer_birth(event_type, years, age=None, *, rounded=False):
    if years is None:
        return None
    lo, hi = years
    if event_type == "birth":
        return years
    if age is not None:
        if event_type == "census":
            slack = 1 if age == 0 else 5 if lo < 1850 or rounded or age % 5 == 0 else 2
            return lo - age - slack, hi - max(0, age - slack)
        return lo - age - 1, hi - age
    if event_type == "marriage":
        return lo - 45, hi - 16
    if event_type == "baptism":
        return lo - 1, hi
    if event_type in {"burial", "death"}:
        return lo - 105, hi
    return None


def cannot_link(a, b, excluded=frozenset()):
    if a.record and a.record == b.record and a.id != b.id:
        return "different people in the same record"
    if a.sex and b.sex and a.sex != b.sex:
        return "conflicting sex"
    if (a.ref, b.ref) in excluded or (b.ref, a.ref) in excluded:
        return "refuted identity or known relatives"
    for event, person in ((a, b), (b, a)):
        if not event.event_year:
            continue
        if (person.birth_is_hard and person.implied_birth and event.event_type != "birth"
                and event.event_year[1] < person.implied_birth[0]):
            return "event before the possible birth"
        if (person.death and event.event_year[0] > person.death[1]
                and event.event_type not in {"burial", "probate", "memorial"}):
            return "event after the known death"
    # Aggregate profiles do not have a single event date; use lifespan extrema.
    for event, person in ((a, b), (b, a)):
        if (event.birth_is_hard and event.implied_birth and person.death
                and event.implied_birth[0] > person.death[1]):
            return "birth after the known death"
        if person.death and any(
            row.event_year and row.event_year[0] > person.death[1]
            and row.event_type not in {"burial", "probate", "memorial"}
            for row in event.events
        ):
            return "profile event after the known death"
        if person.birth_is_hard and person.implied_birth and any(
            row.event_year and row.event_type != "birth"
            and row.event_year[1] < person.implied_birth[0]
            for row in event.events
        ):
            return "profile event before the possible birth"
    return ""


def _spelling(a, b):
    left = a.names_at(b.year or a.year)
    right = b.names_at(a.year or b.year)
    if not left or not right:
        return None
    principal = inputs.compare_names(left[0][:2], right[0][:2], a.sex, b.sex)
    best = principal
    for x, y in product(left, right):
        if x is left[0] and y is right[0]:
            continue
        candidate = inputs.compare_names(x[:2], y[:2], a.sex, b.sex)
        if candidate.score > best.score:
            best = candidate
    score = max(principal.score, .1 * principal.score + .9 * best.score)
    return score, tuple(best.reasons) + (("alternate name",) if best != principal else ())


def _time(a, b):
    if not a.implied_birth or not b.implied_birth:
        return None
    gap = interval_gap(a.implied_birth, b.implied_birth)
    era = min(a.implied_birth[0], b.implied_birth[0])
    decay = 7 if era >= 1850 else 10 if era >= 1750 else 14
    return exp(-gap / decay), (f"birth intervals separated by {gap} years",)


def _location(a, b):
    if a.year is not None or b.year is not None:
        year = a.year if a.year is not None else b.year
        left, time_a = a.near(year)
        right, time_b = b.near(year)
        pairs = ((left, right, max(time_a, time_b)),)
    elif a.presence and b.presence:
        # Compare both timelines; a solitary coincident location cannot erase a mismatch.
        earlier, later = (a, b) if len(a.presence) <= len(b.presence) else (b, a)
        pairs = ((p, *later.near(y)) for y, p in earlier.presence)
    else:
        pairs = ((a.place, b.place, 0),)
    similarities = [inputs.place_proximity(x, y, years) for x, y, years in pairs
                    if inputs.locatable(x) and inputs.locatable(y)]
    if not similarities:
        return None
    return sum(similarities) / len(similarities), ("nearest dated presences",)


def _kin(a, year):
    for relative in a.relatives:
        yield relative
    for spouse in a.spouses:
        if not spouse.active(year):
            continue
        for surname in dict.fromkeys((spouse.surname, spouse.maiden_surname)):
            yield "spouse", spouse.given, surname, spouse.implied_birth
        for child in spouse.children:
            if year is None or child[3] is None or child[3][0] <= year:
                yield child


def _relatives(a, b):
    left = tuple(_kin(a, b.year or a.year))
    right = tuple(_kin(b, a.year or b.year))
    scores = {}
    for (xrel, xg, xs, xb), (yrel, yg, ys, yb) in product(left, right):
        if xrel != yrel or not (xg and yg):
            continue
        match = inputs.compare_names((xg, xs), (yg, ys), "", "").score
        if xb and yb:
            match *= exp(-interval_gap(xb, yb) / 8)
        scores[xrel] = max(match, scores.get(xrel, 0))
    if not scores:
        return None
    # A spouse is particularly discriminating; an absent relation is not negative evidence.
    weights = {role: 2 if role == "spouse" else 1 for role in scores}
    score = sum(value * weights[role] for role, value in scores.items()) / sum(weights.values())
    return score, tuple(f"{role} overlap: {value:.2f}" for role, value in sorted(scores.items()))


@dataclass(frozen=True, slots=True)
class Edge:
    a: str
    b: str
    score: float
    components: dict = field(default_factory=dict)
    blocked: str = ""

    def to_dict(self):
        return {"a": self.a, "b": self.b, "score": self.score, "components": self.components,
                **({"cannot_link": self.blocked} if self.blocked else {})}


def score_pair(a, b, *, weights=DEFAULT_WEIGHTS, excluded=frozenset()):
    blocked = cannot_link(a, b, excluded)
    if blocked:
        return Edge(a.id, b.id, 0, blocked=blocked)
    values = {"spelling": _spelling(a, b), "time": _time(a, b),
              "location": _location(a, b), "relatives": _relatives(a, b)}
    components = {key: {"score": value[0], "reasons": value[1]}
                  for key, value in values.items() if value is not None}
    terms = [(data["score"], weights.get(key, 0)) for key, data in components.items()
             if weights.get(key, 0) > 0]
    score = 0.0
    if terms and all(value > 0 for value, _ in terms):
        score = exp(sum(log(value) * weight for value, weight in terms)
                    / sum(weight for _, weight in terms))
    return Edge(a.id, b.id, score, components)


def _coords(place):
    return place is not None and place.lat is not None and place.lon is not None


def _geo_cell(place):
    lat, lon = radians(place.lat), radians(place.lon)
    scale = 6371 / BLOCK_KM
    return tuple(floor(value * scale) for value in
                 (cos(lat) * cos(lon), cos(lat) * sin(lon), sin(lat)))


_NEIGHBORS = tuple(product((-1, 0, 1), repeat=3))


def _block_data(o):
    names = set(o.names)
    for spouse in o.spouses:
        if spouse.married_surname:
            names.update((g, spouse.married_surname, role) for g, _, role in o.names)
    keys = set().union(*(inputs.name_blocks(given, last) for given, last, _ in names))
    places = {place for _, place in o.presence}
    if o.place is not None:
        places.add(o.place)
    return keys, tuple(sorted(places, key=inputs.place_label))


def candidate_pairs(observations, *, index_until=None):
    """Yield each pair once using phonetic, birth-decade and geography indexes."""
    countries = defaultdict(list)
    cells = defaultdict(lambda: defaultdict(list))
    cell_countries = defaultdict(set)
    for index, o in enumerate(observations):
        if not o.implied_birth:
            continue
        keys, places = _block_data(o)
        if not keys or not places:
            continue
        geos = {p.country for p in places if p.country}
        cell_places = [(_geo_cell(p), p) for p in places if _coords(p)]
        low, high = o.implied_birth
        occupied = range(low // 10, high // 10 + 1)
        nearby = range((low - BLOCK_YEARS) // 10, (high + BLOCK_YEARS) // 10 + 1)
        candidates = set()
        for key, decade in product(keys, nearby):
            for country in geos:
                candidates.update(countries.get((key, decade, country), ()))
        for (x, y, z), place in cell_places:
            for dx, dy, dz in _NEIGHBORS:
                cell = x + dx, y + dy, z + dz
                entries = cells.get(cell)
                if not entries or cell_countries[cell] <= geos:
                    continue
                for key, decade in product(keys, nearby):
                    for other, target in entries.get((key, decade), ()):
                        if other not in candidates and inputs.km(place, target) <= BLOCK_KM:
                            candidates.add(other)
        for other in sorted(candidates):
            if interval_gap(o.implied_birth, observations[other].implied_birth) <= BLOCK_YEARS:
                yield other, index
        if index_until is not None and index >= index_until:
            continue
        for key, decade in product(keys, occupied):
            for country in geos:
                countries[key, decade, country].append(index)
            for cell, place in cell_places:
                cells[cell][key, decade].append((index, place))
        for cell, place in cell_places:
            cell_countries[cell].add(place.country)


class _Groups:
    def __init__(self, size):
        self.parents = list(range(size))
        self.members = {i: [i] for i in range(size)}

    def root(self, node):
        while node != self.parents[node]:
            self.parents[node] = self.parents[self.parents[node]]
            node = self.parents[node]
        return node

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        if a == b:
            return
        if len(self.members[a]) < len(self.members[b]):
            a, b = b, a
        self.parents[b] = a
        self.members[a].extend(self.members.pop(b))


def identity_clusters(observations, *, threshold=DEFAULT_THRESHOLD, excluded=frozenset()):
    edges = []
    for i, j in candidate_pairs(observations):
        edge = score_pair(observations[i], observations[j], excluded=excluded)
        if not edge.blocked and edge.score >= threshold:
            edges.append((i, j, edge))
    groups = _Groups(len(observations))
    for i, j, edge in sorted(edges, key=lambda row: (-row[2].score, row[2].a, row[2].b)):
        a, b = groups.root(i), groups.root(j)
        if a != b and not any(cannot_link(observations[x], observations[y], excluded)
                              for x, y in product(groups.members[a], groups.members[b])):
            groups.join(a, b)
    internal = defaultdict(list)
    for i, j, edge in edges:
        a, b = groups.root(i), groups.root(j)
        if a == b:
            internal[a].append(edge)
    for root, members in sorted(groups.members.items()):
        obs = [observations[i] for i in sorted(members)]
        kept = internal[root]
        # A weakest-link multiplier penalizes long, tentative chains.
        confidence = (sum(e.score for e in kept) / len(kept) * min(e.score for e in kept)
                      if kept else 0.0)
        yield {"kind": "identity", "members": [o.member() for o in obs],
               "confidence": confidence, "components": {"edges": [e.to_dict() for e in kept]}}


def _split_profile(events, a, b, edge, reason, threshold):
    partitions = [[a.member()], [b.member()]]
    for event in events:
        if event is a or event is b:
            continue
        left, right = score_pair(a, event), score_pair(b, event)
        if max(left.score, right.score) >= threshold and left.score != right.score:
            partitions[int(right.score > left.score)].append(event.member())
    return {"partitions": partitions, "edge": edge.to_dict(), "confidence": edge.score,
            "reason": reason}


def _precise_birth(observation):
    years = observation.implied_birth
    return observation.birth_is_hard and years and years[1] - years[0] <= 12


def merged_identity(profile, *, threshold=DEFAULT_THRESHOLD):
    """Evidence partitions require two informative events, not merely two places."""
    informative = [e for e in profile.events if e.year is not None and (
        _precise_birth(e) or (e.event_type in {"census", "residence"} and _coords(e.place))
    )]
    for i, a in enumerate(informative):
        for b in informative[i + 1:]:
            if a.record and a.record == b.record:
                continue
            if (_precise_birth(a) and _precise_birth(b)
                    and interval_gap(a.implied_birth, b.implied_birth) >= 12):
                edge = score_pair(a, b)
                if edge.blocked or edge.score < threshold:
                    return _split_profile(profile.events, a, b, edge,
                                          "incompatible implied birth ranges", threshold)
            if (a.event_type in {"census", "residence"} and b.event_type == a.event_type
                    and _coords(a.place) and _coords(b.place) and abs(a.year - b.year) <= 1
                    and inputs.km(a.place, b.place) > 500
                    and not any(min(a.year, b.year) <= m <= max(a.year, b.year)
                                for m in profile.moves)):
                return _split_profile(profile.events, a, b, score_pair(a, b),
                                      "conflicting dated residences", threshold)
    return None


def _period(years):
    years = tuple(years)
    return (min(years), max(years)) if years else None


def _in_period(period, start, end):
    return period is None or (
        (start is None or period[1] >= start) and (end is None or period[0] <= end)
    )


@dataclass(frozen=True, slots=True)
class _FamilyUnit:
    ref: str
    partners: tuple
    children: tuple
    year: int | None
    place: str
    period: Interval | None
    presence: tuple

    @property
    def persons(self):
        return self.partners + self.children


class _Communities:
    def __init__(self, tree, profiles, records, tasks, *, radius, start, end):
        self.tree = tree
        self.profiles = profiles
        self.tasks = tasks
        self.birth_units = defaultdict(set)
        self.partner_units = defaultdict(set)
        self.units = {}
        self.by_record = defaultdict(dict)
        self.associates = defaultdict(set)
        for record in records:
            if record.kind == "evidence" and _in_period(record.event_year, start, end):
                for xref in record.linked_xrefs:
                    self.by_record[xref].setdefault(record.ref, record)
                    self.associates[xref].update(record.associates)
        for f in tree.families.values():
            partners = tuple(x for x in (f.husband, f.wife) if x in profiles)
            children = tuple(x for x in f.children if x in profiles)
            year = midpoint(inputs.interval(f.marriage_date))
            if year is not None and end is not None and year > end:
                continue
            samples = {(y, p) for x in partners or children for y, p in profiles[x].presence
                       if (year is None or y >= year - MARRIAGE_SLACK)
                       and _in_period((y, y), start, end)}
            location = inputs.normalize_place(f.marriage_place, year=year)
            if year and location and _in_period((year, year), start, end):
                samples.add((year, location))
            years = [y for y, _ in samples]
            if year:
                years.append(year)
            years.extend(y for x in children if (y := tree.persons[x].birth_year))
            period = _period(years)
            if not _in_period(period, start, end):
                continue
            self.units[f.xref] = _FamilyUnit(
                f.xref, partners, children, year, f.marriage_place, period,
                tuple(sorted(samples, key=lambda pair: (pair[0], inputs.place_label(pair[1])))),
            )
            for x in partners:
                self.partner_units[x].add(f.xref)
            for x in children:
                self.birth_units[x].add(f.xref)
        for xref, profile in profiles.items():
            if self.birth_units[xref] or self.partner_units[xref]:
                continue
            samples = tuple((y, p) for y, p in profile.presence if _in_period((y, y), start, end))
            period = _period(y for y, _ in profile.presence) or profile.implied_birth
            if _in_period(period, start, end):
                self.birth_units[xref].add(xref)
                self.units[xref] = _FamilyUnit(xref, (xref,), (), None, "", period, samples)
        self.edges = defaultdict(dict)
        for xref in profiles:
            for natal, married in product(self.birth_units[xref], self.partner_units[xref]):
                if natal == married:
                    continue
                marriage = self.units[married]
                if marriage.year and not _in_period((marriage.year, marriage.year), start, end):
                    continue
                family = tree.families[married]
                # The continued paternal line is free; entry of the other birth line costs a hop.
                hop = int(xref != family.husband)
                self._edge(natal, married, hop, {"kind": "affinal", "via": xref,
                                                 "marriage": married, "year": marriage.year})
        self._spatial_edges(radius)

    def _edge(self, a, b, hops, edge):
        for x, y in ((a, b), (b, a)):
            current = self.edges[x].get(y)
            if current is None or hops < current[0]:
                self.edges[x][y] = hops, edge

    def _spatial_edges(self, radius):
        if radius <= 0:
            return
        # Follow PlaceIndex's precision cap before considering overlap of uncertainty circles.
        max_uncertainty = max(2 * radius, 30)
        samples = sorted(
            ((p.lat, ref, y, p.lon, p) for ref, u in self.units.items()
             for y, p in u.presence if _coords(p) and inputs.locatable(p)
             and p.radius_km <= max_uncertainty), key=lambda row: row[:4],
        )
        for i, (lat, ref, year, _, place) in enumerate(samples):
            # Latitude strips bound the search; great-circle distance tests the actual overlap.
            lat_delta = (radius + place.radius_km + max_uncertainty) / 110
            j = i + 1
            while j < len(samples):
                next_lat, target, other_year, _, other = samples[j]
                j += 1
                if next_lat - lat > lat_delta:
                    break
                if ref == target or target in self.edges[ref] or abs(year - other_year) > 10:
                    continue
                a, b = self.units[ref], self.units[target]
                if a.period and b.period and interval_gap(a.period, b.period) > 0:
                    continue
                distance = inputs.km(place, other)
                if distance <= radius + place.radius_km + other.radius_km:
                    left = {r for x in a.persons for r in self.associates[x]}
                    right = {r for x in b.persons for r in self.associates[x]}
                    shared = sorted({(g, s) for g, s, _ in left} & {(g, s) for g, s, _ in right})
                    self._edge(ref, target, 0, {"kind": "neighborhood", "distance_km": distance,
                                                "shared_witnesses_or_sponsors": shared,
                                                "period": (min(year, other_year),
                                                           max(year, other_year))})

    def walk(self, root, max_hops):
        seen = set()
        reached = set()
        pending = [(0, False, root)]
        while pending:
            hops, used_radius, ref = heappop(pending)
            state = ref, used_radius
            if state in seen:
                continue
            seen.add(state)
            reached.add(ref)
            for other, (cost, edge) in self.edges[ref].items():
                nearby = edge["kind"] == "neighborhood"
                if hops + cost <= max_hops and not (used_radius and nearby):
                    next_state = other, used_radius or nearby
                    if next_state not in seen:
                        heappush(pending, (hops + cost, next_state[1], other))
        return reached

    def seeds(self, xref):
        return self.partner_units[xref] or self.birth_units[xref]

    def people_paths(self, xref, refs):
        relations = defaultdict(dict)
        for ref in sorted(refs):
            unit = self.units[ref]
            for child in unit.children:
                for parent in unit.partners:
                    role = "father" if self.profiles[parent].sex == "M" else (
                        "mother" if self.profiles[parent].sex == "F" else "parent")
                    relations[child][parent] = role
                    relations[parent][child] = "child"
            for a, b in product(unit.partners, repeat=2):
                if a != b:
                    relations[a][b] = "spouse"
        queue = deque([(xref, ())])
        visited = {}
        while queue:
            current, path = queue.popleft()
            if current in visited:
                continue
            visited[current] = path
            for other, relation in sorted(relations[current].items()):
                if other not in visited:
                    queue.append((other, (*path, {"xref": other, "relation": relation,
                                                 "name": self.tree.persons[other].full_name})))
        return visited

    def payload(self, paths, *, xref="", matching=None):
        units = [self.units[ref] for ref in sorted(paths)]
        people = {x for unit in units for x in unit.persons}
        surnames = {self.tree.persons[x].surname for x in people if self.tree.persons[x].surname}
        variants = self._variants(surnames, people)
        marriages = [{"family": unit.ref, "partners": [{"xref": x,
                      "name": self.tree.persons[x].full_name} for x in unit.partners],
                      "year": unit.year, "place": unit.place}
                     for unit in units if len(unit.partners) == 2]
        edges = [{"a": a, "b": b, **data} for a in sorted(paths)
                 for b, (_, data) in sorted(self.edges[a].items()) if a < b and b in paths]
        places = sorted({inputs.place_label(p) for unit in units for _, p in unit.presence}
                        | {m["place"] for m in marriages if m["place"]})
        centroids = []
        for unit in units:
            coords = {(p.lat, p.lon) for _, p in unit.presence if _coords(p)}
            if coords:
                centroids.append({"family": unit.ref,
                                  "lat": sum(y for y, _ in coords) / len(coords),
                                  "lon": sum(x for _, x in coords) / len(coords)})
        years = _period(year for unit in units for year in unit.period or ())
        people_paths = self.people_paths(xref, paths) if xref else {}
        fragments = self.fragments(people, matching, people_paths)
        return {
            "kind": "affinal_group", "members": [
                {"family": unit.ref, "partners": unit.partners, "children": unit.children,
                 "period": unit.period} for unit in units
            ], "confidence": 1.0 if edges else 0.0, "components": {"edges": edges},
            "surnames": sorted(surnames), "surname_variants": variants,
            "marriages": marriages, "centroids": centroids, "places": places, "period": years,
            "open_tasks": [task for task in self.tasks if task["person_xref"] in people],
            "search_keys": self._search_keys(marriages, places, years), "fragments": fragments,
        }

    def fragments(self, people, matching, paths):
        fragments = []
        for member in sorted(people):
            found = {}
            for match in (matching or {}).get(member, ()):
                found.setdefault(match["observation"]["ref"], match)
            for ref, record in self.by_record[member].items():
                if ref not in found:
                    observation = record.member() | {"names": (), "xrefs": ()}
                    found[ref] = {"observation": observation, "linked_evidence": True}
            for key in sorted(found):
                fragments.append(found[key] | {
                    "matched_xref": member, "path": paths.get(member, ()),
                })
        return fragments

    def _variants(self, surnames, people):
        all_names = {s for x in people for _, s, _ in self.profiles[x].names if s} | surnames
        pending = {name: set(inputs.name_blocks("", name)) for name in all_names}
        groups = []
        while pending:
            root = min(pending)
            keys = pending.pop(root)
            siblings = [name for name in sorted(pending)
                        if keys & pending[name] and inputs.compare_names(
                            ("", root), ("", name), "", "",
                        ).score >= .75]
            groups.append([root, *siblings])
            for name in siblings:
                del pending[name]
        return groups

    def _search_keys(self, marriages, places, period):
        keys = []
        for m in marriages:
            a, b = (self.tree.persons[p["xref"]].surname for p in m["partners"])
            if not a or not b or a.casefold() == b.casefold():
                continue
            keys.append({
                "surnames": sorted((a, b)), "place": m["place"] or (places[0] if places else ""),
                "period": (m["year"] - 10, m["year"] + 25) if m["year"] else period,
                "record_types": ["wills", "deeds", "witnesses", "sponsors", "guardianships"],
            })
        return keys


class RecordClustering:
    def __init__(self, workflow):
        self.workflow = workflow
        tree, store = workflow.tree, workflow.store
        self.tree = tree
        self.profiles = {}
        self.excluded = set()
        evidence, hits, excluded = store.record_cluster_inputs(workflow.tree_name)
        with inputs.place_reader(store) as normalize:
            for person, missing_links in inputs.tree_inputs(tree, normalize):
                self.profiles[person.ref] = person
                self.excluded = missing_links
            self.records = [
                obs for rows, kind in ((evidence, "evidence"), (hits, "source_hit"))
                for row in rows for obs in inputs.record_inputs(row, kind, tree.persons, normalize)
            ]
        self.excluded |= excluded

    def _observation_scores(self, profiles, *, minimum=0):
        if not profiles or not self.records:
            return {}
        wanted = set(profiles)
        candidates = [self.profiles[x] for x in sorted(wanted)]
        count = len(candidates)
        candidates.extend(self.records)
        result = defaultdict(list)
        for i, j in candidate_pairs(candidates, index_until=count):
            if i >= count or j < count:
                continue
            person, record = candidates[i], candidates[j]
            edge = score_pair(person, record, excluded=self.excluded)
            if not edge.blocked and edge.score >= minimum:
                result[person.ref].append({"observation": record.member(), **edge.to_dict()})
        for matches in result.values():
            matches.sort(key=lambda row: (-row["score"], row["observation"]["id"]))
        return result

    def observation_matches(self, xref, limit):
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        return {"xref": xref, "matches": self._observation_scores({xref}).get(xref, [])[:limit]}

    def communities(self, *, xref=None, surname=None, radius_km=25, affinal_hops=2,
                    place=None, start=None, end=None):
        graph = _Communities(
            self.tree, self.profiles, self.records, self.workflow.task_list(limit=None),
            radius=radius_km, start=start, end=end,
        )
        focus = graph.seeds(xref) if xref else set(graph.units)
        seen = set()
        desired = inputs.name_blocks("", surname) if surname else None
        selected = []
        for root in sorted(focus):
            unit = graph.units[root]
            if desired is not None and not any(
                desired & inputs.name_blocks("", self.tree.persons[p].surname)
                for p in unit.persons
            ):
                continue
            if place and not any(place.casefold() in inputs.place_label(p).casefold()
                                 for _, p in unit.presence):
                continue
            paths = graph.walk(root, affinal_hops)
            identity = frozenset(paths)
            if identity not in seen:
                seen.add(identity)
                selected.append(paths)
        people = {person for group in selected for ref in group
                  for person in graph.units[ref].persons}
        matching = self._observation_scores(people, minimum=DEFAULT_THRESHOLD)
        return [graph.payload(paths, xref=xref or "", matching=matching) for paths in selected]

    def ancestral_groups(self, xref, max_generations):
        lines = inputs.lines_for(self.tree, xref, max_generations=max_generations, overlay=(
            self.workflow.store.verification_overlay(self.workflow.tree_name)
        ))
        graph = _Communities(self.tree, self.profiles, self.records,
                             self.workflow.task_list(limit=None), radius=0, start=None, end=None)
        related = graph.people_paths(xref, graph.units)
        groups = []
        line_members = []
        for line in lines:
            junction = line["junction"]
            person = junction["ancestor_xref"]
            variants = {v["spelling"].casefold() for v in line["surname_variants"]}
            surname = self.tree.persons[person].surname
            variants.add(surname.casefold())
            lineage = {g["xref"] for g in line.get("generations", ())} | {person}
            refs = {ref for x in lineage for ref in graph.seeds(x) | graph.birth_units[x]}
            members = {member for ref in refs for member in graph.units[ref].persons
                       if self.tree.persons[member].surname.casefold() in variants} | lineage
            line_members.append((line, person, surname, refs, members))
        matching = self._observation_scores(
            {member for _, _, _, _, members in line_members for member in members},
            minimum=DEFAULT_THRESHOLD,
        )
        for line, person, surname, refs, members in line_members:
            group = graph.payload(refs, xref=xref)
            group["surnames"] = sorted({self.tree.persons[m].surname for m in members})
            group["surname_variants"] = graph._variants(set(group["surnames"]), members)
            group["open_tasks"] = [t for t in graph.tasks if t["person_xref"] in members]
            group["fragments"] = graph.fragments(members, matching, related)
            groups.append({"surname": surname, "junction": line["junction"],
                           "oldest_proven_generation": line["oldest_proven_generation"],
                           "line_search_keys": line["search_keys"], "group": group,
                           "path": related.get(person, ())})
        return {"xref": xref, "count": len(groups), "groups": groups}

    def identity(self, *, xref=None, surname=None, place=None, start=None, end=None,
                 threshold=DEFAULT_THRESHOLD):
        obs = [o for o in (*self.profiles.values(), *self.records)
               if _in_period(o.event_year or _period(e.year for e in o.events if e.year)
                             or o.implied_birth, start, end)]
        select = set()
        surname_keys = inputs.name_blocks("", surname) if surname else ()
        for o in obs:
            if xref and o.id != xref:
                continue
            if surname and not any(surname_keys & inputs.name_blocks("", n[1]) for n in o.names):
                continue
            if place and not any(place.casefold() in inputs.place_label(p).casefold()
                                 for p in (o.place, *(p for _, p in o.presence))):
                continue
            select.add(o.id)
        return [c for c in identity_clusters(obs, threshold=threshold, excluded=self.excluded)
                if (xref or len(c["members"]) > 1)
                and any(member["id"] in select for member in c["members"])]

    def cluster_records(self, mode, scope, *, xref, surname, place, start, end, threshold,
                        radius_km):
        selectors = {"person": xref, "surname_line": surname, "place": place, "all": True}
        if scope not in selectors or not selectors[scope]:
            raise ValueError("Provide xref, surname, or place for the selected cluster scope.")
        if start is not None and end is not None and start > end:
            raise ValueError("start must not be after end")
        if threshold is not None and not 0 <= threshold <= 1:
            raise ValueError("threshold must be between zero and one")
        snapshot = self.workflow.register_snapshot()["sha256"]
        options = {"xref": xref if scope == "person" else None,
                   "surname": surname if scope == "surname_line" else None,
                   "place": place if scope == "place" else None, "start": start, "end": end}
        if mode == "identity":
            options["threshold"] = DEFAULT_THRESHOLD if threshold is None else threshold
            clusters = self.identity(**options)
        elif mode == "community":
            options["radius_km"] = radius_km
            clusters = self.communities(**options)
        else:
            raise ValueError("mode must be identity or community")
        self.workflow.store.replace_record_clusters(
            self.workflow.tree_name, snapshot, mode, json.dumps([scope, options], sort_keys=True),
            clusters,
        )
        return {"mode": mode, "scope": scope, "snapshot_hash": snapshot, "clusters": clusters}

    def cluster_tasks(self, sync):
        tasks = []
        for cluster in self.identity():
            xrefs = sorted(m["ref"] for m in cluster["members"] if m["kind"] == "tree_person")
            for i, a in enumerate(xrefs):
                for b in xrefs[i + 1:]:
                    tasks.append(_task("duplicate_profile", (a, b), cluster["confidence"],
                                       {"persons": [a, b], "components": cluster["components"]}))
        attached = defaultdict(list)
        for record in self.records:
            if record.kind == "evidence" and record.names and len(record.xrefs) == 1:
                attached[record.xrefs[0]].append(record)
        for xref, profile in self.profiles.items():
            extra = attached.get(xref)
            if extra:
                profile = replace(profile, events=(*profile.events, *extra))
            finding = merged_identity(profile)
            if finding:
                tasks.append(_task("merged_identity", (xref,), finding["confidence"], finding))
        tasks.sort(key=lambda row: (-row["priority"], row["key"]))
        if not sync:
            return {"tasks": tasks}
        store = self.workflow.store
        state = store.task_sync_state(self.workflow.tree_name)
        current = {task["key"] for task in tasks}
        stale = {key for key, task in state.items() if key.startswith("record_cluster:")
                 and key not in current and task["status"] == "open"}
        return store.upsert_tasks(tasks, tree_name=self.workflow.tree_name, superseded=stale) | {
            "tasks": tasks,
        }


def _task(kind, xrefs, confidence, details):
    label = "Review possible duplicate profiles" if kind == "duplicate_profile" else (
        "Review possible merged identity")
    return {"key": f"record_cluster:{kind}:{'>'.join(xrefs)}", "kind": kind,
            "person_xref": xrefs[0], "origin": "record_cluster", "priority": 1 - confidence,
            "title": f"{label}: {', '.join(xrefs)}", "details": details}
