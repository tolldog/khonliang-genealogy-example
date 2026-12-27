"""Score GEDCOM relationship claims as research leads, not as proof.

Confidence = sigmoid(logit(0.55) + sum(signal.value * signal.weight)). Values
lie in [-1, 1]; unavailable evidence is 0. Hard conflicts (weight 0, since they
are handled separately) cap confidence at 0.15 and override its grade. They
include a child predating or born in the same year as a parent, a parent under
12 or over 60 (father) / 52 (mother), a mother dead before the birth year, a
father dead more than a year before it, a spouse younger than 10 at marriage,
and a marriage dated after a spouse's death year.

Parent-child signals: parent_age (0.55; +1 at 18–40 maternal/20–50 paternal,
+0.45 outside the ideal but within the limits, -0.5 below 16), place (0.45;
+1 shared state/jurisdiction, +0.35 shared country only, -0.35 incompatible
jurisdictions without any match, comparing events within 15 years), surname
(0.30; +1 exact, +0.45 one edit, -0.55 different, paternal only), sibling_spacing
(0.35; -1 if the nearest sibling is over 20 years away, otherwise +1 within the
observed span ±3 years and -0.45 outside it), documentary_support (1.55; strongest relevant
source tier weight or -1 if all relevant citations are user trees).

Spouse signals: marriage_recorded (0.45; +0.5 each for date and place),
marriage_age (0.50; +1 if both ages are at least 14, +0.5 if only one is known,
-1 if either known age is 10–13), spouse_age_gap (0.40; -1 above 30 years, neutral
otherwise), shared_children (0.30; +1 for one or more linked children), and
marriage_citations (1.55; same tier calculation as documentary_support).

Both edge kinds: census_co_residence (1.05; +1 for an identical year and
normalized place in both residence lists), same_record_page (1.35; +1 for a
matching nonempty page with the same source or Ancestry database ID, reduced
to +0.55 when co-residence is also observed; authored sources excluded).
Tier weights are original 1.0, scholarly 0.8, derivative 0.6, authored 0.15, unknown 0.3.
Overlay research adds or subtracts support, and a refutation is a hard conflict.
The era standard limits high grades when corroboration is insufficient.
"""

import re
import unicodedata
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import date
from html import escape
from itertools import chain
from math import exp, log
from typing import Iterable, Optional

from .gedcom_parser import Citation, Family, GedcomTree, Person, parse_year
from .external.links import parse_apid
from .overlay import SUPPORTED, ResearchAssertion, VerificationOverlay
from .source_quality import SourceClass, classify_source


@dataclass
class Signal:
    name: str
    value: float
    weight: float
    detail: str


@dataclass
class EdgeScore:
    kind: str
    a_xref: str
    b_xref: str
    a_name: str
    b_name: str
    family_xref: str
    score: float
    grade: str
    signals: list[Signal]
    questions: list[str]
    generation: int = 0
    supporting_assertion_id: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


_Edge = tuple[str, str, str, str]
_PRIOR = 0.55
_GRADES = ((0.8, "strong"), (0.6, "moderate"), (0.4, "weak"), (0.0, "doubtful"))
_WEIGHTS = {
    "parent_age": 0.55, "place": 0.45, "surname": 0.30, "sibling_spacing": 0.35,
    "documentary_support": 1.55, "marriage_recorded": 0.45, "marriage_age": 0.50,
    "spouse_age_gap": 0.40, "shared_children": 0.30, "marriage_citations": 1.55,
    "census_co_residence": 1.05, "same_record_page": 1.35,
    "overlay_research": 2.50, "era_standard": 0.45,
}

# Minimum birth year, tier label, documentary points, and minimum premium sources.
# A distinct original or scholarly source earns two points; a derivative earns one.
ERA_STANDARDS = (
    (1850, "1850+", 1, 0),
    (1750, "1750–1849", 2, 0),
    (1600, "1600–1749", 3, 1),
    (None, "before 1600", 4, 2),
)
_PREMIUM_TIERS = frozenset({"scholarly", "original"})
_DOCUMENT_POINTS = {"original": 2, "scholarly": 2, "derivative": 1}
_STATES = dict(part.split(":") for part in (
    "al:alabama|ak:alaska|az:arizona|ar:arkansas|ca:california|co:colorado|ct:connecticut|"
    "de:delaware|dc:district of columbia|fl:florida|ga:georgia|hi:hawaii|id:idaho|"
    "il:illinois|in:indiana|ia:iowa|ks:kansas|ky:kentucky|la:louisiana|me:maine|"
    "md:maryland|ma:massachusetts|mi:michigan|mn:minnesota|ms:mississippi|mo:missouri|"
    "mt:montana|ne:nebraska|nv:nevada|nh:new hampshire|nj:new jersey|nm:new mexico|"
    "ny:new york|nc:north carolina|nd:north dakota|oh:ohio|ok:oklahoma|or:oregon|"
    "pa:pennsylvania|ri:rhode island|sc:south carolina|sd:south dakota|tn:tennessee|"
    "tx:texas|ut:utah|vt:vermont|va:virginia|wa:washington|wv:west virginia|"
    "wi:wisconsin|wy:wyoming"
).split("|"))
_STATE_NAMES = frozenset(_STATES.values())
_US = "united states"
_US_ALIASES = frozenset({"us", "u s", "usa", "u s a", _US, "united states of america"})


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(c))


def _place_parts(place: str) -> tuple[str, ...]:
    parts = [part for raw in place.split(",")
             if (part := " ".join(re.sub(r"\bcounty\b|[^\w\s]", " ", _fold(raw)).split()))]
    if not parts:
        return ()
    if parts[-1] in _US_ALIASES:
        parts[-1] = _US
        if len(parts) >= 2:
            parts[-2] = _STATES.get(parts[-2], parts[-2])
    elif parts[-1] in _STATE_NAMES or (len(parts) > 1 and parts[-1] in _STATES):
        parts[-1] = _STATES.get(parts[-1], parts[-1])
        parts.append(_US)
    return tuple(parts)


def _jurisdiction(parts: tuple[str, ...]) -> tuple[str, str]:
    if not parts:
        return "", ""
    country = parts[-1] if len(parts) > 1 or parts[-1] == _US else ""
    region = parts[-2] if country == _US and len(parts) > 1 else ""
    return country, region if region in _STATE_NAMES else ""


def _one_edit(a: str, b: str) -> bool:
    if len(a) > len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(b) - len(a) > 1:
        return False
    mismatch = next((i for i, x in enumerate(a) if x != b[i]), len(a))
    return a[mismatch:] == b[mismatch + 1:]


class _Evidence:
    def __init__(self) -> None:
        self.signals: list[Signal] = []
        self.questions: list[str] = []
        self.conflicted = False
        self.documents: dict[tuple[str, str | int], str] = {}

    def add(self, name: str, value: float, detail: str, question: str = "") -> None:
        self.signals.append(Signal(name, value, _WEIGHTS[name], detail))
        if question:
            self.questions.append(question)

    def conflict(self, name: str, detail: str, question: str) -> None:
        self.conflicted = True
        self.signals.append(Signal(name, -1.0, 0.0, detail))
        self.questions.append(question)


class TreeVerifier:
    """Verify recorded parent-child and spouse edges in a parsed GEDCOM tree."""

    def __init__(
        self, tree: GedcomTree, current_year: Optional[int] = None,
        overlay: VerificationOverlay | None = None,
    ):
        self.tree = tree
        self.overlay = overlay
        self.current_year = current_year if current_year is not None else date.today().year
        self._source_classes = {
            xref: classify_source(source.title) for xref, source in tree.sources.items()
        }
        self._unknown_source = classify_source("")
        self._children = {xref: dict.fromkeys(child for child in family.children
                                              if child in tree.persons)
                          for xref, family in tree.families.items()}
        for person in tree.persons.values():
            for family_xref in person.family_child:
                if family_xref in self._children:
                    self._children[family_xref][person.xref] = None

    def _citation_class(self, citation: Citation) -> SourceClass:
        return self._source_classes.get(citation.source_xref, self._unknown_source)

    def _edge_depths(self, root_name: str, root_xref: str, generations: int) -> dict[_Edge, int]:
        persons = self.tree.persons
        families = self.tree.families
        depths: dict[_Edge, int] = {}

        def add_family(family: Family, children: Iterable[str], depth: int) -> None:
            father, mother = family.husband, family.wife
            if father in persons and mother in persons:
                depths.setdefault(("spouse", father, mother, family.xref), depth)
            parents = tuple(parent for parent in (father, mother) if parent in persons)
            for child in children:
                for parent in parents:
                    depths.setdefault(("parent_child", parent, child, family.xref), depth)

        if not (root_name or root_xref):
            for family in families.values():
                add_family(family, self._children[family.xref], 0)
            return depths
        if not root_xref:
            root = self.tree.find_person(root_name)
            root_xref = root.xref if root else ""
        if root_xref not in persons or generations <= 0:
            return depths

        families_by_child = defaultdict(list)
        for family in families.values():
            for child in self._children[family.xref]:
                families_by_child[child].append(family)
        seen = {root_xref}
        queue = deque([(root_xref, 0)])
        while queue:
            child, depth = queue.popleft()
            for family in families_by_child.get(child, ()):
                add_family(family, (child,), depth + 1)
                if depth + 1 < generations:
                    for parent in (family.husband, family.wife):
                        if parent in persons and parent not in seen:
                            seen.add(parent)
                            queue.append((parent, depth + 1))
        return depths

    def edges(self, root_name: str = '', root_xref: str = '', generations: int = 12) -> list[_Edge]:
        """Return recorded edges, ordered by generation and then GEDCOM identifiers."""
        depths = self._edge_depths(root_name, root_xref, generations)
        return sorted(depths, key=lambda edge: (depths[edge], edge))

    def score_edge(self, kind: str, a_xref: str, b_xref: str, family_xref: str = '') -> EdgeScore:
        """Score one edge; infer its family if the caller omits the family xref."""
        if kind not in {"parent_child", "spouse"}:
            raise ValueError(f"Unknown relationship kind: {kind}")
        a, b = self.tree.persons[a_xref], self.tree.persons[b_xref]
        if family_xref:
            family = self.tree.families[family_xref]
        else:
            families = self.tree.families.values()
            if kind == "spouse":
                candidates = (f for f in families if (f.husband, f.wife)
                              in ((a_xref, b_xref), (b_xref, a_xref)))
            else:
                candidates = (f for f in families if a_xref in (f.husband, f.wife)
                              and b_xref in self._children[f.xref])
            family = min(candidates, key=lambda f: f.xref, default=None)
            family_xref = family.xref if family else ""

        evidence = _Evidence()
        era_basis = ""
        if kind == "parent_child":
            self._parent_child(a, b, family, evidence)
            year = b.birth_year
            if year is None:
                if a.birth_year is not None:
                    year, era_basis = a.birth_year + 12, "parent birth year plus 12"
                elif a.death_year is not None:
                    year, era_basis = a.death_year, "parent death year"
                elif b.death_year is not None:
                    year, era_basis = b.death_year, "child death year"
        else:
            self._spouses(a, b, family, evidence)
            year = min((y for y in (a.birth_year, b.birth_year) if y is not None), default=None)
            if year is None:
                marriage = parse_year(family.marriage_date) if family else None
                if marriage is not None:
                    year, era_basis = marriage, "marriage year"
                else:
                    year = min((y for y in (a.death_year, b.death_year) if y is not None),
                               default=None)
                    era_basis = "earlier known death year"
        self._shared_records(a, b, evidence)
        assertion_id = self._overlay_research(kind, a_xref, b_xref, evidence)
        maximum = self._era_standard(year, evidence, era_basis)
        evidence.questions = list(dict.fromkeys(evidence.questions))
        logit = log(_PRIOR / (1 - _PRIOR))
        logit += sum(signal.value * signal.weight for signal in evidence.signals)
        score = min(1 / (1 + exp(-logit)), maximum)
        if evidence.conflicted:
            score, grade = min(score, 0.15), "conflicted"
        else:
            grade = next(grade for threshold, grade in _GRADES if score >= threshold)
        return EdgeScore(kind, a_xref, b_xref, a.full_name, b.full_name, family_xref,
                         score, grade, evidence.signals, evidence.questions,
                         supporting_assertion_id=None if evidence.conflicted else assertion_id)

    def _overlay_research(self, kind: str, a: str, b: str, evidence: _Evidence) -> int | None:
        if self.overlay is None:
            return None
        assertions = self.overlay.relationships.get(self.overlay.edge_key(kind, a, b), ())
        corrections = dict.fromkeys(chain(self.overlay.corrections.get(a, ()),
                                          self.overlay.corrections.get(b, ())))
        if not assertions and not corrections:
            return None
        detail = []
        value = 0.0
        support_id = None
        refuted = False
        for assertion in assertions:
            confidence = max(0.0, min(1.0, assertion.confidence))
            description = f"Assertion {assertion.id} ({assertion.status})"
            if assertion.evidence_ids:
                description += f", evidence {', '.join(map(str, assertion.evidence_ids))}"
            if assertion.note:
                description += f": {assertion.note}"
            detail.append(description)
            if assertion.status == "refuted":
                refuted = True
            elif assertion.status in SUPPORTED:
                value += confidence
                self._overlay_documents(evidence, assertion)
                if support_id is None or assertion.id > support_id:
                    support_id = assertion.id
            elif confidence >= 0.5:
                value += 0.15 * confidence
            elif confidence < 0.3:
                value -= 0.15 * (1 - confidence)
        detail.extend(f"Open correction {correction}" for correction in corrections)
        if refuted:
            evidence.conflict("overlay_research", "; ".join(detail),
                              "Resolve the refuted assertion before relying on this link.")
        else:
            value = min(1.0, value) - 0.25 * len(corrections)
            evidence.add("overlay_research", max(-1.0, value), "; ".join(detail))
        return support_id

    def _overlay_documents(self, evidence: _Evidence, assertion: ResearchAssertion) -> None:
        for evidence_id in assertion.evidence_ids:
            tier = self.overlay.evidence_tiers[evidence_id]
            evidence.documents[("overlay", evidence_id)] = (
                "derivative" if tier == "unknown" else tier
            )
        # An adjudicated assertion counts once even without an attached source, but
        # it cannot substitute for original or scholarly material.
        if not assertion.evidence_ids:
            evidence.documents[("adjudication", "")] = "derivative"

    @staticmethod
    def _era_standard(year: int | None, evidence: _Evidence, basis: str = "") -> float:
        if year is None:
            evidence.add("era_standard", 0, "No related year: no era standard applied.")
            return 1.0
        minimum, label, required, required_premium = next(
            rule for rule in ERA_STANDARDS if rule[0] is None or year >= rule[0]
        )
        counts = Counter(evidence.documents.values())
        premium = sum(counts[tier] for tier in _PREMIUM_TIERS)
        points = 2 * premium + counts["derivative"]
        met = points >= required and premium >= required_premium
        detail = (f"{label}: standard {'met' if met else 'not met'} "
                  f"({points}/{required} documentary points, "
                  f"{premium} original or scholarly source(s), {required_premium} required).")
        if basis:
            detail += f" Era estimated from {basis} ({year})."
        evidence.add("era_standard", 0 if met else -1, detail)
        if minimum is None and not premium:
            return 0.59
        return 1.0 if met else 0.79

    def root_is_anchor(self, xref: str) -> bool:
        """Evaluate the root's vital evidence instead of a link from a descendant."""
        person = self.tree.persons[xref]
        assertions = self.overlay.vitals.get(xref, ()) if self.overlay else ()
        if any(assertion.status == "refuted" for assertion in assertions):
            return False
        if any(assertion.status in SUPPORTED for assertion in assertions):
            return True
        evidence = _Evidence()
        dated_vitals = set()
        if person.birth_year is not None:
            dated_vitals.add("BIRT")
        if person.death_year is not None:
            dated_vitals.add("DEAT")
        for citation in person.citation_details:
            if citation.tag in dated_vitals:
                self._document_class(evidence, citation)
        return (any(tier in _PREMIUM_TIERS for tier in evidence.documents.values())
                and self._era_standard(person.birth_year, evidence) >= 0.8)

    def _parent_child(self, parent: Person, child: Person, family: Optional[Family],
                      evidence: _Evidence) -> None:
        pname, cname = parent.full_name, child.full_name
        father = family.husband == parent.xref if family else parent.sex == "M"
        mother = family.wife == parent.xref if family else parent.sex == "F"
        role = "father" if father else "mother" if mother else "parent"
        birth, born, died = child.birth_year, parent.birth_year, parent.death_year
        lower, upper = (20, 50) if father else (18, 40) if mother else (18, 50)
        max_age = 60 if father else 52 if mother else None
        if birth is not None and born is not None:
            age = birth - born
            question = (f"Do birth or baptism records confirm {cname} ({birth}) and {pname} "
                        f"({born}), or is a same-name relative in the wrong generation?")
            if age <= 0:
                detail = f"Child born {birth}; parent born {born}."
                evidence.conflict("parent_born_too_late", detail, question)
            elif age < 12 or (max_age is not None and age > max_age):
                evidence.conflict("parent_age_conflict", f"Recorded {role} was {age} at birth.",
                                  question)
            else:
                value = 1.0 if lower <= age <= upper else -0.5 if age < 16 else 0.45
                evidence.add("parent_age", value, f"Recorded {role} was {age} at birth.",
                             question if value < 1 else "")
        else:
            evidence.add("parent_age", 0, "Missing a birth year.",
                         f"Which birth or baptism records establish the ages of {pname} and "
                         f"{cname}?")
        if (died is not None and birth is not None
                and ((mother and died < birth) or (father and died < birth - 1))):
            detail = f"Recorded {role} died {died}; birth {birth}."
            evidence.conflict("parent_died_too_early", detail,
                              f"Do a death record for {pname} and a birth or baptism record for "
                              f"{cname} confirm these dates, or do they name a different {role}?")

        self._place_evidence(evidence, parent, child, born, died, birth)
        if father:
            ps, cs = ("".join(c for c in _fold(s) if c.isalnum())
                      for s in (parent.surname, child.surname))
            if ps and cs:
                value = 1.0 if ps == cs else 0.45 if _one_edit(ps, cs) else -0.55
                detail = f"Recorded surnames: {parent.surname}, {child.surname}."
                evidence.add("surname", value, detail,
                             f"Does a birth, baptism, or adoption record explain the surname "
                             f"difference between {pname} and {cname}?" if value < 1 else "")
        if family and birth is not None:
            sibling_years = [year for xref in self._children[family.xref] if xref != child.xref
                             and (year := self.tree.persons[xref].birth_year) is not None]
            if sibling_years:
                first, last = min(sibling_years), max(sibling_years)
                gap = min(abs(birth - year) for year in sibling_years)
                value = -1.0 if gap > 20 else 1.0 if first - 3 <= birth <= last + 3 else -0.45
                detail = f"Birth {birth}; sibling span {first}–{last}, nearest gap {gap} years."
                evidence.add("sibling_spacing", value, detail,
                             f"Do baptisms or civil birth records show {cname} ({birth}) and the "
                             f"recorded siblings ({first}–{last}) share the same {role}?"
                             if value < 0 else "")
        citations = [c for c in child.citation_details if c.tag == "BIRT"]
        citations.extend(c for c in parent.citation_details if c.tag in {"NAME", "RESI", "CENS"})
        if not citations:
            general = [c for c in chain(child.citation_details, parent.citation_details)
                       if c.tag == "INDI"]
            if general and all(self._citation_class(c).category == "user_tree" for c in general):
                citations = general
            else:
                citations = [c for c in general if self._citation_class(c).tier == "scholarly"]
        self._documents(evidence, "documentary_support", citations,
                        f"Which birth, baptism, or household record identifies {pname} as "
                        f"{cname}'s {role}?")

    @staticmethod
    def _place_evidence(evidence: _Evidence, parent: Person, child: Person,
                        born: Optional[int], died: Optional[int], birth: Optional[int]) -> None:
        child_place = _place_parts(child.birth_place)
        country, state = _jurisdiction(child_place)
        if birth is None or not child_place:
            return
        positive = negative = 0.0
        comparable = []
        dated_places = chain(((born, parent.birth_place), (died, parent.death_place)),
                             ((r.year, r.place) for r in parent.residences))
        for year, place in dated_places:
            if year is None or abs(year - birth) > 15 or not place:
                continue
            parts = _place_parts(place)
            other_country, other_state = _jurisdiction(parts)
            if state and other_state:
                value = 1.0 if state == other_state else -0.35
            elif parts == child_place and parts != (_US,):
                value = 1.0
            elif country and other_country:
                value = 0.35 if country == other_country else -0.35
            elif parts == (country,) or child_place == (other_country,):
                value = 0.35
            else:
                continue
            positive, negative = max(positive, value), min(negative, value)
            comparable.append(f"{place} ({year})")
        if comparable:
            value = positive or negative
            question = (f"Which local birth or residence records put {parent.full_name} near "
                        f"{child.birth_place} when {child.full_name} was born in {birth}?")
            detail = f"Birth: {child.birth_place}; parent: {', '.join(comparable)}."
            evidence.add("place", value, detail, question if value < 1 else "")

    def _spouses(self, a: Person, b: Person, family: Optional[Family], evidence: _Evidence) -> None:
        aname, bname = a.full_name, b.full_name
        question = f"Which marriage license, register, or bond identifies both {aname} and {bname}?"
        date_text = family.marriage_date if family else ""
        place = family.marriage_place if family else ""
        detail = f"Recorded marriage: {date_text or 'unknown date'}, {place or 'unknown place'}."
        evidence.add("marriage_recorded", (bool(date_text) + bool(place)) / 2, detail,
                     question if not (date_text and place) else "")
        marriage = parse_year(date_text)
        a_birth, b_birth = a.birth_year, b.birth_year
        if marriage is not None:
            ages = []
            impossible_age = False
            for person, born in ((a, a_birth), (b, b_birth)):
                died = person.death_year
                if born is not None:
                    age = marriage - born
                    ages.append(age)
                    if age < 10:
                        impossible_age = True
                        evidence.conflict("marriage_age_conflict",
                                          f"{person.full_name}: born {born}, marriage {marriage}.",
                                          f"Does the marriage register from {marriage} identify a "
                                          f"different person than {person.full_name}, born {born}?")
                if died is not None and died < marriage:
                    evidence.conflict("marriage_after_death",
                                      f"{person.full_name}: died {died}, marriage {marriage}.",
                                      f"Do the death and marriage registers distinguish "
                                      f"{person.full_name} from a same-name spouse?")
            if ages and not impossible_age:
                value = -1.0 if min(ages) < 14 else len(ages) / 2
                detail = f"Known ages at marriage: {', '.join(map(str, ages))}."
                evidence.add("marriage_age", value, detail, question if value < 1 else "")
        if a_birth is not None and b_birth is not None and (gap := abs(a_birth - b_birth)) > 30:
            evidence.add("spouse_age_gap", -1, f"Birth years differ by {gap} years.",
                         f"Does the marriage register give ages or parents confirming that "
                         f"{aname} ({a_birth}) and {bname} ({b_birth}) are the spouses?")
        if family and (count := len(self._children[family.xref])):
            evidence.add("shared_children", 1, f"Family links {count} child(ren) to both spouses.")
        citations = [c for c in family.citation_details if c.tag == "MARR"] if family else []
        self._documents(evidence, "marriage_citations", citations, question)

    def _document_class(self, evidence: _Evidence, citation: Citation) -> SourceClass:
        source = self._citation_class(citation)
        ids = parse_apid(citation.apid)
        key = ("database", ids[0]) if ids else ("gedcom", citation.source_xref)
        if ((points := _DOCUMENT_POINTS.get(source.tier, 0)) and key[1]
                and points > _DOCUMENT_POINTS.get(evidence.documents.get(key), 0)):
            evidence.documents[key] = source.tier
        return source

    def _documents(self, evidence: _Evidence, signal: str, citations: list[Citation],
                   question: str) -> None:
        if citations:
            classes = [self._document_class(evidence, citation) for citation in citations]
            if all(source.category == "user_tree" for source in classes):
                evidence.add(signal, -1, "Only user-tree citations support this claim.",
                             question + " Only user-tree citations support this claim.")
                return
            best = max(classes, key=lambda source: source.weight)
            detail = f"Best of {len(citations)} relevant citation(s): {best.label} ({best.tier})."
            evidence.add(signal, best.weight, detail,
                         question if best.weight < 1 else "")
        else:
            evidence.add(signal, 0, "No relevant event citations.", question)

    def _page_keys(self, person: Person) -> Iterable[tuple[str, str, str]]:
        for citation in person.citation_details:
            page = " ".join(citation.page.casefold().split())
            if not page or self._citation_class(citation).tier == "authored":
                continue
            if citation.source_xref:
                yield "source", citation.source_xref, page
            ids = parse_apid(citation.apid)
            if ids:
                yield "database", ids[0], page

    def _shared_records(self, a: Person, b: Person, evidence: _Evidence) -> None:
        residences = {(r.year, _place_parts(r.place)) for r in a.residences if r.year and r.place}
        shared = min(((r.year, r.place) for r in b.residences if r.year and r.place
                      and (parts := _place_parts(r.place))
                      and (r.year, parts) in residences), default=None)
        if shared:
            year, place = shared
            evidence.add("census_co_residence", 1, f"Both have a residence in {place} ({year}).")
        matches = set(self._page_keys(a)).intersection(self._page_keys(b))
        if matches:
            namespace, collection, page = min(matches)
            evidence.add("same_record_page", 0.55 if shared else 1,
                         f"Shared {namespace} {collection}, page: {page}.")
        elif shared:
            year, place = shared
            evidence.questions.append(f"Does the {year} census or household register for {place} "
                                      f"list {a.full_name} and {b.full_name} together?")
        else:
            first = max(a.birth_year or 0, b.birth_year or 0)
            last = min(a.death_year or self.current_year, b.death_year or self.current_year,
                       self.current_year)
            year = min((r.year for r in chain(a.residences, b.residences)
                        if r.year is not None and first <= r.year <= last), default=None)
            if year is not None:
                evidence.questions.append(f"Does a census or household register around {year} "
                                          f"list {a.full_name} and {b.full_name} together?")

    def verify(self, root_name: str = '', root_xref: str = '', generations: int = 12,
               min_score: Optional[float] = None, max_score: Optional[float] = None,
               grades: Optional[Iterable[str]] = None,
               limit: Optional[int] = None) -> list[EdgeScore]:
        """Score and filter edges; ties break by generation and then GEDCOM identifiers."""
        depths = self._edge_depths(root_name, root_xref, generations)
        selected = {grades} if isinstance(grades, str) else None if grades is None else set(grades)
        scores = []
        for edge, depth in depths.items():
            score = self.score_edge(*edge)
            score.generation = depth
            if ((min_score is None or score.score >= min_score)
                    and (max_score is None or score.score <= max_score)
                    and (selected is None or score.grade in selected)):
                scores.append(score)
        scores.sort(key=lambda s: (s.score, s.generation, s.kind, s.a_xref, s.b_xref,
                                   s.family_xref))
        return scores if limit is None else scores[:max(0, limit)]

    def person_support(self, xref: str) -> dict:
        """Summarize a person's own citations, source diversity, residence and media counts."""
        person = self.tree.persons[xref]
        classes = [self._citation_class(c) for c in person.citation_details]
        return {
            "xref": xref,
            "name": person.full_name,
            "citations": dict(sorted(person.citations.items())),
            "by_category": dict(sorted(Counter(c.category for c in classes).items())),
            "by_tier": dict(sorted(Counter(c.tier for c in classes).items())),
            "distinct_sources": len(set(person.source_xrefs)),
            "residences": len(person.residences),
            "media_count": person.media_count,
        }

    def report(self, scores: Iterable[EdgeScore], title: str = '') -> str:
        """Render the grade histogram and review the supplied edges from weakest to strongest."""
        ordered = sorted(scores, key=lambda s: s.score)
        counts = Counter(s.grade for s in ordered)
        lines = [f"# {_markdown(title or 'Relationship verification')}", "", "| Grade | Edges |",
                 "| --- | ---: |"]
        lines.extend(f"| {grade} | {counts[grade]} |"
                     for grade in ("conflicted", "doubtful", "weak", "moderate", "strong"))
        lines.extend(("", "## Edges, weakest first"))
        if not ordered:
            lines.extend(("", "No relationships matched the selection."))
        for score in ordered:
            relation = "parent of" if score.kind == "parent_child" else "spouse of"
            heading = f"### {_markdown(score.a_name)} — {relation} — {_markdown(score.b_name)}"
            summary = f"{score.grade} ({score.score:.2f}), family {_markdown(score.family_xref)}"
            lines.extend(("", heading, summary))
            lines.extend(f"- **{s.name}**: {_markdown(s.detail)}" for s in score.signals)
            if score.questions:
                lines.append("\n**Research questions**")
                lines.extend(f"- {_markdown(q)}" for q in score.questions)
        return "\n".join(lines) + "\n"

    def to_triples(self, scores: Iterable[EdgeScore]) -> list[dict]:
        """Return arguments accepted by khonliang's TripleStore.add (which takes ``obj``)."""
        return [
            {
                "subject": score.b_xref if score.kind == "parent_child" else score.a_xref,
                "predicate": "child_of" if score.kind == "parent_child" else "spouse_of",
                "obj": score.a_xref if score.kind == "parent_child" else score.b_xref,
                "confidence": score.score,
                "source": "verifier:v1",
            }
            for score in scores
        ]


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_\[\]|])", r"\\\1", escape(" ".join(text.split()), quote=False))
