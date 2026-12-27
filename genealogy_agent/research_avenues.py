"""Prioritize research leads from the tree without changing its evidence.

Scores are deterministic (given the same tree and current year). Each score adds
0.08 / generation for a scoped ancestor, or zero for whole-tree results:

* Conflict: 0.90 + 0.01 per distinct issue (up to 0.03).
* Immigration: 0.76.
* Dead end: 0.55, +0.08 for known birth year and place, -0.10 for birth
  before 1650, and -0.12 when no life-event or residence place is known.
* Census gap: 0.43 + 0.025 per missing census (up to 0.20).
* Unsourced vital: 0.42, +0.04 if both birth and death are uncited.
* Missing vital: 0.35.

Scores are capped at 1 and rounded to three decimals. Ties prefer the nearer
ancestor, then GEDCOM xref and kind order. Conflicts outrank every other kind.
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Dict, Iterable, List, Optional

from genealogy_agent.confidence import ConfidenceMap, location_order, verification_priority
from genealogy_agent.gedcom_parser import GedcomTree, Person
from genealogy_agent.overlay import VerificationOverlay
from genealogy_agent.surname_lines import surname_lines

AVENUE_KINDS = (
    "conflict", "immigrant", "dead_end", "census_gap", "unsourced_vital", "missing_vital",
    "surname_line",
)

_US_STATES = (
    "Alabama AL;Alaska AK;Arizona AZ;Arkansas AR;California CA;Colorado CO;Connecticut CT;"
    "Delaware DE;District of Columbia DC;Florida FL;Georgia GA;Hawaii HI;Idaho ID;Illinois IL;"
    "Indiana IN;Iowa IA;Kansas KS;Kentucky KY;Louisiana LA;Maine ME;Maryland MD;Massachusetts MA;"
    "Michigan MI;Minnesota MN;Mississippi MS;Missouri MO;Montana MT;Nebraska NE;Nevada NV;"
    "New Hampshire NH;New Jersey NJ;New Mexico NM;New York NY;North Carolina NC;North Dakota ND;"
    "Ohio OH;Oklahoma OK;Oregon OR;Pennsylvania PA;Rhode Island RI;South Carolina SC;"
    "South Dakota SD;Tennessee TN;Texas TX;Utah UT;Vermont VT;Virginia VA;Washington WA;"
    "West Virginia WV;Wisconsin WI;Wyoming WY"
)
_STATE_NAMES = tuple(state.rsplit(" ", 1)[0].lower() for state in _US_STATES.split(";"))
_STATE_CODES = {state.rsplit(" ", 1)[1] for state in _US_STATES.split(";")}
_US_COUNTRY = {"usa", "u s a", "us", "u s", "united states", "united states of america"}

_REGION_RECORDS = {
    "germany": (
        "Archion Protestant Kirchenbücher; Matricula Catholic parish registers",
        "Ortsfamilienbücher (local family books) and parish baptism, marriage and burial indexes",
        "Regional Staatsarchiv emigration, citizenship and residence files",
    ),
    "switzerland": (
        "Parish registers (Kirchenbücher) at the cantonal Staatsarchiv",
        "Bürgerort (place of citizenship) registers and municipal family registers",
    ),
    "france_flanders": (
        "French departmental archives: registres paroissiaux (before 1792) and état civil "
        "(from 1792), including Alsace; Belgian State Archives for Belgian Flanders",
        "Communal population registers and notarial records",
    ),
    "britain_ireland": (
        "Local parish registers (baptisms, marriages and burials) and civil registration indexes",
        "National and county archives: census returns, probate calendars and land records",
    ),
}
_REGION_NAMES = {
    "germany": (
        "germany", "deutschland", "pfalz", "palatinate", "baden", "württemberg", "wurttemberg",
        "kraichgau", "prussia", "preußen", "bavaria", "bayern", "hessen", "hesse", "rhineland",
    ),
    "switzerland": (
        "switzerland", "schweiz", "suisse", "svizzera", "zurich", "zürich", "bern", "berne",
        "aargau", "appenzell", "basel", "fribourg", "genève", "geneva", "glarus", "graubünden",
        "jura", "lucerne", "luzern", "neuchâtel", "nidwalden", "obwalden", "schaffhausen",
        "schwyz", "solothurn", "st gallen", "ticino", "thurgau", "uri", "valais", "vaud", "zug",
    ),
    "france_flanders": (
        "france", "flanders", "flandre", "vlaanderen", "alsace", "belgium", "belgique",
    ),
    "britain_ireland": ("england", "ireland", "scotland", "wales", "united kingdom"),
    "other_foreign": (
        "canada", "mexico", "netherlands", "holland", "austria", "poland", "italy", "spain",
        "portugal", "sweden", "norway", "finland", "denmark", "iceland", "russia", "ukraine",
        "czech republic", "bohemia", "hungary", "greece", "turkey", "romania", "australia",
        "new zealand", "brazil", "argentina", "china", "japan", "india", "philippines",
        "south africa",
    ),
}


def _place_key(place: str) -> str:
    return re.sub(r"[^\w]+", " ", place.lower()).strip()


_REGION_BY_NAME = {
    _place_key(name): region for region, names in _REGION_NAMES.items() for name in names
}


def _region(place: str) -> str:
    parts = [part.strip() for part in place.split(",") if part.strip()]
    for i, part in enumerate(reversed(parts)):
        key = _place_key(part)
        if key in _US_COUNTRY:
            return "us"
        if key in _REGION_BY_NAME:
            return _REGION_BY_NAME[key]
        if key in _STATE_NAMES or part in _STATE_CODES:
            return "us"
        # Some exports use one locality/region phrase without commas.
        if i == 0:
            if any(key.endswith(f" {country}") for country in _US_COUNTRY):
                return "us"
            padded = f" {key} "
            for name, region in _REGION_BY_NAME.items():
                if f" {name} " in padded:
                    return region
            if any(key.endswith(f" {state}") for state in _STATE_NAMES):
                return "us"
            if part.split() and part.split()[-1] in _STATE_CODES:
                return "us"
    return ""


def _years_label(years: Iterable[int]) -> str:
    return ", ".join(map(str, years))


def _census_record(years: List[int]) -> str:
    record = (f"US federal census: {_years_label(years)} (1850+ household members; "
              "1880+ relationships)")
    if 1890 in years:
        record += ". For 1890, check surviving fragments or local substitutes."
    return record


def _event(date_text: str, place: str) -> str:
    return " in ".join(item for item in (date_text, place) if item) or "unrecorded"


_MONTH = {name: i for i, name in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1
)}
_EXACT_DATE = re.compile(r"(\d{1,2})(?:\s+([A-Z]{3})\s+|/(\d{1,2})/)(\d{4})", re.IGNORECASE)


def _exact_day(text: str) -> Optional[tuple[int, int]]:
    """Read month and day only from an unqualified date."""
    match = _EXACT_DATE.fullmatch(text.strip())
    if match is None:
        return None
    day, name, number, year = match.groups()
    month = int(number) if number else _MONTH.get(name.upper(), 0)
    try:
        parsed = date(int(year), month, int(day))
    except ValueError:
        return None
    return parsed.month, parsed.day


def _later_by_more_than(
    left: str, left_year: int, right: str, right_year: int, years: int
) -> bool:
    difference = left_year - right_year
    if difference != years:
        return difference > years
    left_day, right_day = _exact_day(left), _exact_day(right)
    return left_day is not None and right_day is not None and left_day > right_day


def _query(person: Person, place: str, year: Optional[int], subject: str, span: int = 5) -> str:
    first = person.given_name.split(maxsplit=1)
    name = " ".join(part for part in (first[0] if first else "", person.surname) if part)
    locality = ", ".join(part.strip() for part in place.split(",") if part.strip())
    window = f"{year - span}..{year + span}" if year and span else str(year or "")
    return " ".join(part for part in (f'"{name or person.full_name}"', locality, window, subject)
                    if part)


@dataclass
class Avenue:
    kind: str
    person_xref: str
    person_name: str
    generation: Optional[int]
    priority: float
    title: str
    rationale: str
    record_sets: List[str]
    search_queries: List[str]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _Evidence:
    person: Person
    birth: Optional[int]
    death: Optional[int]
    places: List[tuple[str, Optional[int], str]]
    census_years: List[int]

    @classmethod
    def from_person(cls, person: Person) -> "_Evidence":
        birth, death = person.birth_year, person.death_year
        events = [(person.birth_place, birth),
                  *((residence.place, residence.year) for residence in person.residences),
                  (person.death_place, death)]
        places = [(place, year, _region(place)) for place, year in events if place]
        us_years = sorted((year, region == "us") for _, year, region in places
                          if year is not None and region)
        census_years = []
        if birth is not None and any(region == "us" for _, _, region in places):
            for year in range(1850, 1951, 10):
                if year < birth or (death is None and birth <= year - 100):
                    continue
                if death is not None and year > death:
                    continue
                # An exact-year US event wins a tie. Between known foreign and US
                # events the arrival date is unknown, so both locations are plausible.
                before = next(((when, us) for when, us in reversed(us_years) if when <= year),
                              None)
                after = next((us for when, us in us_years if when > year), None)
                if before is None or before[1] or (before[0] < year and after):
                    census_years.append(year)
        return cls(person, birth, death, places, census_years)

    @property
    def place(self) -> str:
        return self.person.birth_place or self.person.death_place or (
            self.places[0][0] if self.places else ""
        )

    @property
    def us_place(self) -> str:
        return next((place for place, _, region in self.places if region == "us"), "")

    @property
    def vitals(self) -> str:
        p = self.person
        return (f"Birth: {_event(p.birth_date, p.birth_place)} ({p.citations.get('BIRT', 0)} "
                f"citations); death: {_event(p.death_date, p.death_place)} "
                f"({p.citations.get('DEAT', 0)} citations).")

    def records(self, place: str) -> List[str]:
        region = _region(place)
        if region != "us":
            return list(_REGION_RECORDS.get(region, (
                "Local civil birth, marriage and death registers; parish registers",
                "Local archive catalogs: household lists, probate and land records",
            )))
        result = []
        if self.census_years:
            result.append(_census_record(self.census_years))
        result.extend(("County probate and wills; county land and deed records",
                       "County marriage registers and local church baptism and burial records",
                       "Find a Grave and BillionGraves; local obituaries and newspaper archives"))
        if (self.death or 0) >= 1900 or (self.death is None and (self.birth or 1800) >= 1800):
            result.append("State death certificates (registration began around 1900–1920 in "
                          "many states; check state coverage)")
        if (self.death or 0) >= 1962 or (self.death is None and (self.birth or 0) >= 1863):
            result.append("Social Security Death Index (SSDI; strongest coverage from 1962)")
        if self.birth and self.person.sex == "M":
            if 1872 <= self.birth <= 1900 and (self.death is None or self.death >= 1917):
                result.append("US World War I draft registration cards (1917–1918)")
            if 1877 <= self.birth <= 1897 and (self.death is None or self.death >= 1942):
                result.append("US World War II Fourth Registration ('Old Man’s Draft', 1942)")
            if 1740 <= self.birth <= 1765 and (self.death is None or self.death >= 1775):
                result.append("National Archives Revolutionary War pension and bounty-land files")
        return result


class ResearchPlanner:
    def __init__(self, tree: GedcomTree, current_year: Optional[int] = None):
        self.tree = tree
        self.current_year = date.today().year if current_year is None else current_year

    def avenues(
        self, root_name: str = "", root_xref: str = "", generations: int = 12,
        kinds: Optional[Iterable[str]] = None, limit: int | None = 50, *,
        confidence: ConfidenceMap | None = None, overlay: VerificationOverlay | None = None,
    ) -> List[Avenue]:
        """Plan work for direct ancestors of a root, or for the whole tree."""
        chosen = set(AVENUE_KINDS if kinds is None else kinds)
        unknown = sorted(chosen.difference(AVENUE_KINDS))
        if unknown:
            raise ValueError(f"Unknown avenue kind(s): {', '.join(unknown)}")
        if generations < 0 or (limit is not None and limit < 0):
            raise ValueError("Generations and limit must be non-negative.")
        root = None
        if root_xref:
            root = self.tree.persons.get(root_xref)
            if root is None:
                raise ValueError(f"Root person '{root_xref}' not found in the tree.")
        if root_name:
            named = self.tree.find_person(root_name)
            if named is None:
                raise ValueError(f"Root person '{root_name}' not found in the tree.")
            if root and root.xref != named.xref:
                raise ValueError("Root name and xref identify different people.")
            root = named
        if not chosen or limit == 0:
            return []
        scope = (self.tree.get_ancestor_generations(root.xref, generations) if root else
                 ((None, person) for person in self.tree.persons.values()))
        checks = (self._conflict, self._immigrant, self._dead_end, self._census_gap,
                  self._unsourced_vital, self._missing_vital)
        selected = [check for kind, check in zip(AVENUE_KINDS, checks) if kind in chosen]
        result = []
        for generation, person in scope:
            evidence = _Evidence.from_person(person)
            for check in selected:
                avenue = check(evidence, generation)
                if avenue:
                    result.append(avenue)
        if "surname_line" in chosen:
            result.extend(self._surname_avenues(root, generations, overlay))
        result.sort(key=lambda avenue: self._order(avenue, confidence))
        return result if limit is None else result[:limit]

    def _surname_avenues(self, root, generations, overlay):
        dead_ends = defaultdict(list)
        for line in surname_lines(self.tree, root=root, generations=generations, overlay=overlay):
            if line["dead_end"]:
                dead_ends[line["oldest_xref"]].append(line)
        for xref, lines in dead_ends.items():
            person = self.tree.persons[xref]
            queries = {}
            for line in lines:
                keys = line["search_keys"]
                dates = "–".join(f"{decade}s" for decade in dict.fromkeys(keys["decade_window"]))
                place = (keys["places"] or [""])[0]
                repeating = " ".join(keys["recurring_given_names"])
                for key in keys["combined_affinal_keys"]:
                    period = "–".join(map(str, dict.fromkeys(key["period"])))
                    pair = f'"{key["line_surname"]}" "{key["affinal_surname"]}"'
                    query = " ".join(filter(None, (pair, key["place"], period)))
                    queries[query + " (wills OR deeds OR witnesses)"] = None
                for surname in keys["surnames"]:
                    query = " ".join(filter(None, (f'"{surname}"', place, dates, repeating)))
                    queries[query + " surname genealogy"] = None
            yield self._avenue(
                _Evidence.from_person(person), lines[0]["root_generation"] if root else None,
                "surname_line", .70, f"Trace the paternal line of {person.full_name}",
                "No father is recorded. Search surname collections using observed spellings.",
                ["One-name studies", "Y-DNA surname projects", "Compiled paternal lineages"],
                list(queries), surname_lines=lines,
            )

    @staticmethod
    def _order(avenue: Avenue, confidence: ConfidenceMap | None) -> tuple:
        base_priority = avenue.priority
        frontier, distance = False, None
        edge_score = 0.0
        if confidence is not None:
            frontier, distance = confidence.person_location(avenue.person_xref)
            avenue.metadata.update(frontier=frontier, anchor_distance=distance)
            edge = confidence.weakest_parent_links.get(avenue.person_xref)
            grade, edge_score = (edge.grade, edge.score) if edge is not None else ("weak", 0.55)
            avenue.priority = verification_priority(grade, edge_score)
            avenue.metadata.update(confidence_grade=grade, confidence_score=edge_score)
        return (-avenue.priority, edge_score, *location_order(frontier, distance),
                -base_priority, avenue.generation or 0, avenue.person_xref,
                AVENUE_KINDS.index(avenue.kind))

    @staticmethod
    def _avenue(
        evidence: _Evidence, generation: Optional[int], kind: str, score: float,
        title: str, rationale: str, records: List[str], queries: List[str], **metadata: Any,
    ) -> Avenue:
        person = evidence.person
        priority = round(min(1, score + (0.08 / generation if generation else 0)), 3)
        return Avenue(kind, person.xref, person.full_name, generation, priority,
                      title, rationale, records, queries, metadata)

    def _conflict(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        issues: List[str] = []
        related = {}
        if e.birth is not None and e.death is not None:
            age = e.death - e.birth
            if _later_by_more_than(p.birth_date, e.birth, p.death_date, e.death, 0):
                issues.append(f"Death ({p.death_date}) precedes birth ({p.birth_date}).")
            elif _later_by_more_than(p.death_date, e.death, p.birth_date, e.birth, 110):
                span = f"about {age} years" if age > 110 else "more than 110 years"
                issues.append(f"Birth ({p.birth_date}) to death ({p.death_date}) spans {span}.")
        if e.birth is not None:
            seen = set()
            for family_xref in p.family_child:
                family = self.tree.families.get(family_xref)
                if family is None:
                    continue
                for role, xref in (("father", family.husband), ("mother", family.wife)):
                    parent = self.tree.persons.get(xref)
                    if parent is None or (role, xref) in seen:
                        continue
                    seen.add((role, xref))
                    born, died = parent.birth_year, parent.death_year
                    label = f"{role} {parent.full_name}"
                    count = len(issues)
                    if born is not None:
                        age = e.birth - born
                        if age <= 0:
                            issues.append(
                                f"Birth ({p.birth_date}) is before or in the same year as "
                                f"{label}'s birth ({parent.birth_date})."
                            )
                        elif age < 13 or (role == "mother" and age > 55):
                            issues.append(f"The {label} (born {parent.birth_date}) was about "
                                          f"{age} at the recorded birth ({p.birth_date}).")
                    if died is not None and _later_by_more_than(
                        p.birth_date, e.birth, parent.death_date, died,
                        1 if role == "father" else 0,
                    ):
                        issues.append(f"Birth ({p.birth_date}) follows the recorded death of "
                                      f"{label} ({parent.death_date}).")
                    if len(issues) != count:
                        related[parent.xref] = parent
        if not issues:
            return None
        people = [p, *related.values()]
        records = []
        for person in people:
            sources = []
            for xref in person.source_xrefs:
                source = self.tree.sources.get(xref)
                sources.append(source.title if source and source.title else xref)
            label = (f"Re-check attached sources and original images for {person.full_name} "
                     f"({sum(person.citations.values())} citations)")
            records.append(f"{label}: {'; '.join(sources)}" if sources else label)
        records.append("Original birth/baptism and death/burial records naming both generations")
        queries = [_query(person, person.birth_place or person.death_place,
                          person.birth_year or person.death_year, "birth baptism death parents")
                   for person in people]
        return self._avenue(e, generation, "conflict", 0.90 + min(0.03, 0.01 * len(issues)),
                            f"Resolve date or relationship conflicts for {p.full_name}",
                            " ".join(issues) + f" {e.vitals} Verify the link before extending it.",
                            records, queries, related_person_xrefs=list(related))

    def _immigrant(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        birthplace_region = _region(p.birth_place)
        if not birthplace_region:
            return None
        outbound = birthplace_region == "us"
        destinations = [(place, year) for place, year, region in e.places
                        if region and (region != "us") == outbound]
        if not destinations:
            return None
        destination, year = min(destinations, key=lambda event: event[1] or float("inf"))
        # For an outbound move the foreign evidence is the destination, not the origin.
        records = [
            "Passenger arrival and departure lists; border crossings where applicable",
            ("Naturalization declarations and petitions in the destination's archives" if outbound
             else "Naturalization declarations and petitions: pre-1906 county/local courts "
                  "(also check state or federal courts); post-1906 federal records and courts "
                  "that retained jurisdiction"),
            f"Emigration permissions and departure registers in the archives of {p.birth_place}",
        ]
        immigration_census = [y for y in e.census_years if 1900 <= y <= 1930]
        if immigration_census and not outbound:
            records.append(f"US federal census immigration columns (year of immigration): "
                           f"{_years_label(immigration_census)}")
        foreign_years = [when for _, when, region in e.places
                         if region not in ("", "us") and when is not None
                         and (year is None or when <= year)]
        if (not outbound and max(foreign_years, default=0) <= 1808
            and (year or e.death or self.current_year) >= 1727
            and any(re.search(r"\b(?i:Pennsylvania)\b|\bPA\b", place)
                    for place, _, region in e.places if region == "us")):
            records.append("Strassburger & Hinke, Pennsylvania German Pioneers (1727–1808 lists)")
        destination_year = f" ({year})" if year else " (undated)"
        return self._avenue(
            e, generation, "immigrant", 0.76, f"Trace {p.full_name}'s migration",
            f"The tree records birth in {p.birth_place} and a residence or death in "
            f"{destination}{destination_year}. {e.vitals}",
            records, [_query(p, destination, year or e.birth, "passenger naturalization", 10),
                      _query(p, p.birth_place, e.birth or year, "emigration departure", 10)],
            birth_place=p.birth_place, destination=destination,
        )

    def _dead_end(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        if self.tree.get_parents(p.xref):
            return None
        score = 0.55
        if e.birth and p.birth_place:
            score += 0.08
        if e.birth and e.birth < 1650:
            score -= 0.10
        if not e.place:
            score -= 0.12
        records = e.records(e.place)
        queries = [_query(p, e.place, e.birth or e.death, "parents baptism marriage")]
        if e.us_place and _region(e.place) != "us":
            records.extend(e.records(e.us_place))
            year = next((y for _, y, region in e.places if region == "us" and y), None)
            queries.append(_query(p, e.us_place, year, "marriage death parents"))
        return self._avenue(e, generation, "dead_end", score,
                            f"Identify the parents of {p.full_name}",
                            f"No parents are linked in the tree. {e.vitals}", records, queries)

    def _census_gap(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        observed = {r.year for r in p.residences}
        missing = [year for year in e.census_years if year not in observed]
        if not missing:
            return None
        years = _years_label(missing)
        return self._avenue(
            e, generation, "census_gap", 0.43 + min(0.20, 0.025 * len(missing)),
            f"Find missing census households for {p.full_name}",
            f"US evidence places this person in {e.us_place}; no RESI/CENS entry is dated "
            f"to {years}. {e.vitals}",
            [_census_record(missing)],
            [_query(p, e.us_place, year, "US census", 0) for year in missing],
            missing_census_years=missing,
        )

    def _unsourced_vital(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        facts = []
        if (p.birth_date or p.birth_place) and not p.citations.get("BIRT"):
            facts.append(("birth", p.birth_place or e.place, e.birth or e.death))
        if (p.death_date or p.death_place) and not p.citations.get("DEAT"):
            facts.append(("death", p.death_place or e.place, e.death or e.birth))
        return self._vital_avenue(e, generation, "unsourced_vital", 0.42, "Source", facts,
                                  "The recorded event facts have no attached citations.")

    def _missing_vital(self, e: _Evidence, generation: Optional[int]) -> Optional[Avenue]:
        p = e.person
        facts = []
        reason = ""
        if e.birth is None:
            facts.append(("birth", p.birth_place or e.place, None))
            reason = "No birth year can be read from the tree."
        elif e.birth < self.current_year - 110 and not p.death_date:
            facts.append(("death", p.death_place or e.place, None))
            reason = "No death date is recorded despite a birth more than 110 years ago."
        return self._vital_avenue(e, generation, "missing_vital", 0.35, "Find", facts, reason)

    def _vital_avenue(
        self, e: _Evidence, generation: Optional[int], kind: str, score: float, action: str,
        facts: List[tuple[str, str, Optional[int]]], reason: str,
    ) -> Optional[Avenue]:
        if not facts:
            return None
        labels = [fact for fact, _, _ in facts]
        places = dict.fromkeys(place for _, place, _ in facts)
        records = list(dict.fromkeys(record for place in places for record in e.records(place)))
        return self._avenue(
            e, generation, kind, score + 0.04 * (len(facts) - 1),
            f"{action} {' and '.join(labels)} evidence for {e.person.full_name}",
            f"{reason} {e.vitals}",
            records, [_query(e.person, place, year, f"{fact} records")
                      for fact, place, year in facts], events=labels,
        )

    def report(self, avenues: List[Avenue], title: str = "") -> str:
        """Render a Markdown summary followed by leads grouped by kind."""
        counts = Counter(a.kind for a in avenues)
        lines = [f"# {title or 'Research avenues'}", "", "| Kind | Count |", "| --- | ---: |"]
        lines.extend(f"| {kind} | {counts[kind]} |" for kind in AVENUE_KINDS if counts[kind])
        lines.extend((f"| Total | {len(avenues)} |", ""))
        if not avenues:
            lines.append("No research avenues found.")
        # The order of the groups follows the ranked list; leads retain their rank within groups.
        for kind in counts:
            lines.extend((f"## {kind.replace('_', ' ').title()}", ""))
            for avenue in avenues:
                if avenue.kind != kind:
                    continue
                generation = f" · generation {avenue.generation}" if avenue.generation else ""
                lines.extend((f"### {avenue.title}", "",
                              f"Priority: {avenue.priority:.3f}{generation}", "",
                              avenue.rationale, "", "Records to check:"))
                lines.extend(f"- {record}" for record in avenue.record_sets)
                lines.extend(("", "Search queries:"))
                lines.extend(f"- {query}" for query in avenue.search_queries)
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def render_avenues(
    tree: GedcomTree, name: str = "", generations: int = 12, kinds: str = "",
    limit: int = 25, format: str = "markdown",
) -> str:
    """Render a filtered plan for the CLI and MCP interfaces."""
    if format not in ("markdown", "json"):
        raise ValueError("Format must be 'markdown' or 'json'.")
    selected = [kind.strip() for kind in kinds.split(",") if kind.strip()]
    planner = ResearchPlanner(tree)
    avenues = planner.avenues(root_name=name, generations=generations,
                              kinds=selected or None, limit=limit)
    if format == "json":
        return json.dumps([avenue.to_dict() for avenue in avenues], indent=2, ensure_ascii=False)
    return planner.report(avenues, title=f"Research avenues: {name}" if name else "")
