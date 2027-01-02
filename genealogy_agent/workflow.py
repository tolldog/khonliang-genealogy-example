"""Coordinate repeatable research without modifying the master tree."""

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from itertools import chain, islice
from pathlib import Path

from requests.exceptions import RequestException

from .confidence import (
    GRADE_ORDER, ConfidenceMap, confidence_order, location_order, verification_priority,
)
from .config import DEFAULT_SOURCE_HIT_MIN_CONFIDENCE
from .evidence_store import EvidenceStore, _EVIDENCE_KINDS
from .external import ExternalHit, links, loc_newspapers, nara, wikitree
from .external.http import PoliteClient, RateLimited
from .fit_judge import Candidate, FitJudge, person_profile, prepare_geography
from .gedcom_parser import GedcomTree, Person
from .graph_clusters import TreeGraph
from . import place_queries, place_spatial
from .places import graph_location
from .presence import Presence, PresenceIndex, PresenceSettings
from .queries import person_card, resolve_person
from .record_clusters import RecordClustering
from .research_avenues import ResearchPlanner
from .surname_lines import lines_for, surname_lines
from .verification import EdgeScore, TreeVerifier


def _limit(limit):
    return None if limit is None else max(0, limit)


_GRADES = frozenset(GRADE_ORDER)
_CONFIDENT_GRADES = frozenset({"moderate", "strong"})
_CONFIDENT_TASKS = frozenset(f"verify_{grade}" for grade in _CONFIDENT_GRADES)
_KIN_PLACE_GAP = "kin_place_gap"
_GRAPH_TASK_KINDS = {
    "name_set_duplicate": "duplicate_profile",
    _KIN_PLACE_GAP: _KIN_PLACE_GAP,
    "shared_record_split": "shared_record_split",
}


def _selected_grades(grades):
    selected = {grades} if isinstance(grades, str) else _GRADES if grades is None else set(grades)
    if unknown := selected - _GRADES:
        raise ValueError(f"Unknown verification grade(s): {', '.join(sorted(unknown))}")
    return selected


@dataclass
class _TaskCandidate:
    kind: str
    person_xref: str
    title: str
    priority: float
    details: dict
    origin: str

    def order(self) -> tuple:
        if self.origin == "graph":
            score, anomaly_score = self.details["confidence_score"], self.details["score"]
        elif self.origin == "verifier":
            score, anomaly_score = self.details["score"], 0
        else:
            score, anomaly_score = self.details["metadata"].get("confidence_score", 0), 0
        return (-self.priority, score, -anomaly_score,
                *location_order(self.details["frontier"], self.details["anchor_distance"]))


class _WikiTreeTransport(PoliteClient):
    def __init__(self, app_id, cache_dir):
        super().__init__(wikitree.WIKITREE_API, 1, cache_dir=cache_dir)
        self.app_id = app_id

    def get_json(self, params=None, **kwargs):
        return super().get_json({**(params or {}), "appId": self.app_id}, **kwargs)


class ResearchWorkflow:
    """One tree and its evidence overlay, shared by the MCP and bus interfaces."""

    def __init__(
        self, tree: GedcomTree, store: EvidenceStore, tree_name: str = "default", *,
        external: dict | None = None, current_year: int | None = None,
        clients: dict | None = None, forest=None, fit_judge=None,
        presence_settings: PresenceSettings | None = None, library_db: str | Path | None = None,
        source_hit_min_confidence: float = DEFAULT_SOURCE_HIT_MIN_CONFIDENCE,
    ):
        if (type(source_hit_min_confidence) not in (int, float)
                or not 0 <= source_hit_min_confidence <= 1):
            raise ValueError("app.review.source_hit_min_confidence must be between 0 and 1.")
        self._source_hit_min_confidence = source_hit_min_confidence
        self.tree = tree
        self.store = store
        self.tree_name = tree_name
        self.planner = ResearchPlanner(tree, current_year, normalize_place=store.normalize_place)
        self._presence = PresenceIndex(tree, store, tree_name, presence_settings,
                                       self.planner.current_year)
        self._external = dict(external or {})
        self._clients = dict(clients or {})
        self._library_db_path = library_db
        self.forest = forest
        self.fit_judge = fit_judge or FitJudge(store=store)

    @classmethod
    def from_config(
        cls, config: dict, tree: GedcomTree, tree_name: str = "default", *, forest=None,
        fit_judge=None,
    ) -> "ResearchWorkflow":
        path = Path(config["app"].get("evidence_db", "data/evidence.db")).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        store = EvidenceStore(str(path), gazetteer=config["app"].get("gazetteer_db"))
        return cls(
            tree, store, tree_name, external=config.get("external"), forest=forest,
            fit_judge=fit_judge or FitJudge.from_config(config, store),
            presence_settings=PresenceSettings(**config["app"].get("presence", {})),
            library_db=config["app"].get("library_db"),
            source_hit_min_confidence=config["app"].get("review", {}).get(
                "source_hit_min_confidence", DEFAULT_SOURCE_HIT_MIN_CONFIDENCE,
            ),
        )

    def for_tree(self, tree: GedcomTree, tree_name: str) -> "ResearchWorkflow":
        """Same store and external settings, bound to another parsed tree."""
        return ResearchWorkflow(
            tree, self.store, tree_name, external=self._external,
            current_year=self.planner.current_year, clients=self._clients,
            forest=self.forest, fit_judge=self.fit_judge,
            presence_settings=self._presence.settings, library_db=self._library_db_path,
            source_hit_min_confidence=self._source_hit_min_confidence,
        )

    def _optional_person(self, name, xref):
        return resolve_person(self.tree, name, xref) if name.strip() or xref.strip() else None

    def _person_ref(self, value):
        value = value.strip()
        if value.startswith("@"):
            if value not in self.tree.persons:
                folded = value.casefold()
                matches = [xref for xref in self.tree.persons if xref.casefold() == folded]
                if len(matches) == 1:
                    value = matches[0]
            return resolve_person(self.tree, xref=value)
        return resolve_person(self.tree, name=value)

    def register_snapshot(self) -> dict:
        # Identity captured at parse time, so a re-pointed current.ged can't mislabel this tree.
        if not self.tree.source_sha256:
            raise ValueError("Load a GEDCOM export from a file before registering a snapshot.")
        return self.store.register_snapshot(
            self.tree.source_path, self.tree_name, len(self.tree.persons),
            len(self.tree.families), self.tree.source_sha256,
        )

    def _verifier(self) -> TreeVerifier:
        return TreeVerifier(
            self.tree, self.planner.current_year, self.store.verification_overlay(self.tree_name),
            place_session=self.store.place_session,
        )

    def _confidence(
        self, root_xref: str, generations: int, verifier: TreeVerifier | None = None,
    ) -> tuple[list[EdgeScore], ConfidenceMap]:
        if verifier is None:
            verifier = self._verifier()
        scores = verifier.verify(root_xref=root_xref, generations=generations)
        root_anchor = root_xref if root_xref and verifier.root_is_anchor(root_xref) else ""
        return scores, ConfidenceMap.build(scores, root_anchor)

    def verify_tree(
        self, name="", xref="", generations=12, grades=None, limit=50, record=True,
    ) -> dict:
        root = self._optional_person(name, xref)
        root_xref = root.xref if root else ""
        selected = _selected_grades(grades)
        verifier = self._verifier()
        scores = verifier.verify(root_xref=root_xref, generations=generations)
        counts = dict(Counter(score.grade for score in scores))
        indices = list(islice(
            (i for i, score in enumerate(scores) if score.grade in selected), max(0, limit),
        ))
        shown = [scores[i] for i in indices]
        run_id = None
        if record:
            snapshot = self.register_snapshot()
            payloads = [score.to_dict() for score in scores]
            run_id = self.store.record_scores(
                payloads, snapshot_id=snapshot["id"],
                confidence_scope=(root_xref, max(0, generations),
                                  bool(root_xref and verifier.root_is_anchor(root_xref))),
            )
            edges = [payloads[i] for i in indices]
        else:
            edges = [score.to_dict() for score in shown]
        markdown = verifier.report(shown, title="Selected relationships")
        if len(shown) != len(scores):
            summary = ", ".join(f"{grade}: {count}" for grade, count in counts.items())
            markdown = f"All {len(scores)} scored relationships: {summary}.\n\n{markdown}"
        return {
            "run_id": run_id,
            "root": {"name": root.full_name, "xref": root.xref} if root else None,
            "histogram": counts,
            "total_edges": len(scores),
            "edges": edges,
            "markdown": markdown,
        }

    def confidence_report(self, name="", xref="", generations=30) -> dict:
        root = self._optional_person(name, xref)
        root_xref = root.xref if root else ""
        _, confidence = self._confidence(root_xref, generations)
        history = self.store.confidence_history(self.tree_name, root_xref, max(0, generations))
        latest = history[0] if history else None
        previous = history[1] if len(history) > 1 else None
        delta = ({metric: latest[metric] - previous[metric]
                  for metric in ("strong_or_moderate", "anchors")} if previous else None)
        frontier = [
            edge.to_dict() | {"frontier": True,
                              "anchor_distance": confidence.anchor_distances[edge.a_xref]}
            for edge in confidence.frontier[:50]
        ]
        anchors = sorted(confidence.anchors)
        histogram = confidence.histogram_by_generation
        lines = ["# Relationship confidence", "",
                 "| Generation | " + " | ".join(GRADE_ORDER) + " |",
                 "| ---: |" + " ---: |" * len(GRADE_ORDER)]
        for generation, counts in histogram.items():
            values = " | ".join(str(counts.get(grade, 0)) for grade in GRADE_ORDER)
            lines.append(f"| {generation} | {values} |")
        lines.extend(["", f"**Anchors:** {len(anchors)}"])
        if anchors:
            shown = ", ".join(f"`{xref}`" for xref in anchors[:50])
            remaining = f" and {len(anchors) - 50} more" if len(anchors) > 50 else ""
            lines.append(shown + remaining)
        lines.extend(["", "## Frontier"])
        for edge in frontier:
            lines.append(f"- Generation {edge['generation']}: {edge['a_name']} → "
                         f"{edge['b_name']} ({edge['grade']}, {edge['score']:.2f})")
        if not frontier:
            lines.append("No frontier relationships.")
        lines.extend(["", "## Trend"])
        if delta is None:
            lines.append("Record two verification runs for this scope to see a trend.")
        else:
            lines.append(
                f"Run {previous['run_id']} → {latest['run_id']}: "
                f"{delta['strong_or_moderate']:+d} strong or moderate links, "
                f"{delta['anchors']:+d} anchors."
            )
        return {
            "histogram_by_generation": histogram, "anchors": anchors, "frontier": frontier,
            "trend": {"latest": latest, "previous": previous, "delta": delta},
            "markdown": "\n".join(lines) + "\n",
        }

    def research_avenues(
        self, name="", xref="", generations=12, kinds=None, limit=25, format="json",
    ) -> dict:
        if format not in ("json", "markdown"):
            raise ValueError("format must be 'json' or 'markdown'.")
        root = self._optional_person(name, xref)
        root_xref = root.xref if root else ""
        verifier = self._verifier() if limit else None
        confidence = self._confidence(root_xref, generations, verifier)[1] if limit else None
        avenues = self.planner.avenues(
            root_xref=root_xref, generations=generations, kinds=kinds, limit=limit,
            confidence=confidence, overlay=verifier.overlay if verifier else None,
        )
        result = {
            "root": root.full_name if root else None, "count": len(avenues),
            "avenues": [avenue.to_dict() for avenue in avenues],
        }
        if format == "markdown":
            result["markdown"] = self.planner.report(
                avenues, title=f"Research avenues: {root.full_name}" if root else "",
            )
        return result

    def surname_lines(self, name="", xref="", generations=12) -> dict:
        root = self._optional_person(name, xref)
        lines = surname_lines(
            self.tree, root=root, generations=generations,
            overlay=self.store.verification_overlay(self.tree_name),
        )
        return {"root": root.full_name if root else None, "count": len(lines), "lines": lines}

    def lines_for(self, xref: str, max_generations: int = 12) -> dict:
        lines = lines_for(
            self.tree, xref, max_generations=max_generations,
            overlay=self.store.verification_overlay(self.tree_name),
        )
        return {"xref": xref, "count": len(lines), "lines": lines}

    def build_presence(self) -> dict:
        return self._presence.build_presence()

    def normalize_place(self, raw, *, hint_country=None, hint_state=None, year=None):
        return self.store.normalize_place(
            raw, hint_country=hint_country, hint_state=hint_state, year=year,
        )

    def _place_ancestors(self, ancestors_of):
        if not ancestors_of:
            return None
        root = self._person_ref(ancestors_of)
        return {p.xref for _, p in self.tree.get_ancestor_generations(
            root.xref, generations=len(self.tree.persons),
        )}

    def people_by_place(self, country=None, admin1=None, admin2=None, locality=None, near=None,
                        start=None, end=None, min_confidence=0.0, include_inferred=True,
                        ancestors_of=None, sort="confidence", limit=50):
        return place_queries.people_by_place(
            self._presence, country=country, admin1=admin1, admin2=admin2, locality=locality,
            near=near, start=start, end=end, min_confidence=min_confidence,
            include_inferred=include_inferred, ancestors=self._place_ancestors(ancestors_of),
            sort=sort, limit=limit,
        )

    def events_by_place(self, event_type=None, country=None, admin1=None, admin2=None,
                        locality=None, near=None, start=None, end=None, min_confidence=0.0,
                        ancestors_of=None, sort="year", limit=50):
        return place_queries.people_by_place(
            self._presence, country=country, admin1=admin1, admin2=admin2, locality=locality,
            near=near, start=start, end=end, min_confidence=min_confidence,
            ancestors=self._place_ancestors(ancestors_of), sort=sort, limit=limit,
            events=True, event_type=event_type,
        )

    def probable_locations(self, xref):
        return place_queries.timeline(self._presence, self._person_ref(xref).xref)

    def nearest_presence(self, xref, year):
        return min((p for p in self.probable_locations(xref)
                    if p["start_year"] is not None and p["end_year"] is not None),
                   key=lambda p: (max(p["start_year"] - year, year - p["end_year"], 0),
                                  -p["confidence"]), default=None)

    def place_summary(self, ancestors_of=None, group="country", by="century"):
        return place_queries.place_summary(
            self._presence, self._place_ancestors(ancestors_of), group, by,
        )

    def library_path(self):
        path = (Path(self._library_db_path) if self._library_db_path else
                Path(self.store._db_path).with_name("library.db"))
        return path.expanduser().resolve()

    def library_store(self):
        if (store := getattr(self, "_library", None)) is not None:
            return store

        from .library_store import LibraryStore

        path = self.library_path()
        if path == Path(self.store._db_path).expanduser().resolve():
            raise ValueError("library_db must be separate from evidence_db.")
        path.parent.mkdir(parents=True, exist_ok=True)
        return self.__dict__.setdefault("_library", LibraryStore(path))

    def library_http(self):
        from .library_plan import IA_SEARCH

        if "library_ia" not in self._clients:
            self._clients["library_ia"] = PoliteClient(IA_SEARCH, 1)
        return self._clients["library_ia"]

    def library_plan(self, ancestors_of=None, min_people=5, max_volumes_per_place=8, *,
                     places=None, xref=None, discover_now=False):
        from .library_plan import plan_library

        return plan_library(self, ancestors_of=ancestors_of, min_people=min_people,
                            max_volumes_per_place=max_volumes_per_place, places=places,
                            xref=xref, discover_now=discover_now)

    def library_enqueue(self, volume_ids=None, all_candidates_above=None):
        from .library_plan import enqueue_library

        return enqueue_library(self, volume_ids, all_candidates_above=all_candidates_above)

    def library_rematch(self, volume_ids=None):
        from .library_plan import rematch_library

        return rematch_library(self, volume_ids)

    def library_status(self):
        return self.library_store().stats()

    def library_dedupe(self, *, dry_run=False):
        from .library_plan import dedupe_library

        if type(dry_run) is not bool:
            raise ValueError("dry_run must be a boolean.")
        return dedupe_library(self.store, self.library_store(), dry_run=dry_run)

    def library_search(self, query, state=None, county=None, kind=None, limit=50):
        from .library_plan import KINDS, positive_int
        from .places import admin1_name, admin2_name

        positive_int(limit, "limit")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonempty FTS search expression.")
        if kind is not None and kind not in KINDS:
            raise ValueError("Unknown library volume kind.")
        return self.library_store().search(
            query.strip(), state=admin1_name("US", state) if state else None,
            county=admin2_name(county) if county else None, kind=kind, limit=limit,
        )

    def library_mentions(self, xref, limit=50):
        from .library_mentions import library_mentions_for
        from .library_plan import positive_int

        positive_int(limit, "limit")
        if not isinstance(xref, str) or not xref.strip():
            raise ValueError("xref must be a person name or GEDCOM xref.")
        return library_mentions_for(self._person_ref(xref).xref, store=self.library_store(),
                                    tree=self.tree_name, limit=limit)

    def library_promote(self, match_id=None, mention_id=None, xref=None, note=""):
        from .library_plan import positive_int

        if match_id is not None:
            if mention_id is not None or xref is not None:
                raise ValueError("Provide match_id or mention_id and xref, not both.")
            positive_int(match_id, "match_id")
            person = None
        else:
            if mention_id is None or not isinstance(xref, str) or not xref.strip():
                raise ValueError("Provide match_id or mention_id and xref.")
            positive_int(mention_id, "mention_id")
            person = self._person_ref(xref).xref
        if not isinstance(note, str):
            raise ValueError("note must be a string.")
        store = self.library_store()
        match = next((row for row in store.matches(self.tree_name, xref=person)
                      if (row["match_id"] == match_id if match_id is not None else
                          row["mention_id"] == mention_id and row["xref"] == person)), None)
        if match is None:
            raise LookupError("Unknown library match for this tree.")
        if match["status"] == "rejected":
            raise ValueError("Cannot promote a rejected library match.")
        volume = store.volume(match["volume_id"])
        label = match["label"] or match["page_no"] + 1
        title = f'{volume["title"]} ({volume["year"]}), p. {label}'
        page_id = f'{volume["external_id"]}/page/n{match["page_no"]}'
        evidence_id = self.store.add_evidence(
            "document", title, url=f"https://archive.org/details/{page_id}",
            system="internet_archive", external_id=f'{page_id}#mention-{match["mention_id"]}',
            date=str(volume["year"]), text=match["snippet"], snippet=match["snippet"],
            persons=[match["xref"]], tree_name=self.tree_name,
            metadata={"library_match_id": match["match_id"], "note": note},
        )
        store.set_match_status(match["mention_id"], self.tree_name, match["xref"], "promoted")
        return {"evidence_id": evidence_id}

    def rank_sources(self, xref):
        presences = [Presence.from_row(row) for row in self.probable_locations(xref)]
        return place_queries.rank_sources(presences, place_queries.source_coverages())

    def coverage_report(self, ancestors_of=None):
        return place_queries.coverage_report(
            self._presence, self._place_ancestors(ancestors_of), place_queries.source_coverages(),
        )

    def home_ranges(self, xref):
        return place_spatial.home_ranges(
            self.probable_locations(xref), self._presence.settings.home_radius_km,
        )

    def migrations(self, ancestors_of=None):
        return place_spatial.migrations(self._presence, self._place_ancestors(ancestors_of))

    def neighbourhoods(self, start, end, radius_km=25, min_people=3):
        return place_spatial.neighbourhoods(self._presence, start, end, radius_km, min_people)

    def _graph(self) -> TreeGraph:
        return TreeGraph(self.tree, self.store.verification_overlay(self.tree_name))

    def graph_clusters(self, kinds=None, min_size=3, place="", decade=None, limit=50) -> list[dict]:
        selected = (kinds,) if isinstance(kinds, str) else tuple(kinds or ())
        geo = "geo_neighbourhood" in selected
        legacy = tuple(kind for kind in selected if kind != "geo_neighbourhood")
        result = []
        if kinds is None or legacy:
            graph = self._graph()
            result.extend(
                cluster.to_dict() | {"search_keys": graph.search_keys(cluster)}
                for cluster in graph.clusters(
                    legacy or None, min_size, place=place, decade=decade, limit=limit,
                )
            )
        if geo and (limit is None or len(result) < limit):
            start = 0 if decade is None else decade // 10 * 10
            end = 9999 if decade is None else start + 9
            location = graph_location(place, query=True)
            for row in self.neighbourhoods(start, end, min_people=max(2, min_size)):
                if not location or any(set(location) <= set(graph_location(p, query=True))
                                       for p in row["places"]):
                    result.append({"kind": "geo_neighbourhood", **row})
                    if limit is not None and len(result) >= limit:
                        break
        return result

    def graph_anomalies(self, kinds=None, limit=100) -> list[dict]:
        return self._graph().anomalies(limit, kinds=kinds)

    def _graph_candidates(
        self, graph: TreeGraph, verifier: TreeVerifier, scores: list[EdgeScore],
        confidence: ConfidenceMap, scope: set[str] | None, finished: set[str], *,
        include_kin_gaps: bool,
    ) -> dict[str, _TaskCandidate]:
        anomalies = {}
        kinds = None if include_kin_gaps else ("name_set_duplicate", "shared_record_split")
        for anomaly in graph.anomalies(limit=None, kinds=kinds):
            persons = anomaly["persons"]
            if scope is not None and scope.isdisjoint(persons):
                continue
            kind = _GRAPH_TASK_KINDS[anomaly["kind"]]
            identity = anomaly["match_key"] if kind == "duplicate_profile" else persons[0]
            key = f"graph:{kind}:{identity}"
            if key not in finished and key not in anomalies:
                # Anomalies arrive in descending anomaly score; keep the strongest duplicate.
                anomalies[key] = anomaly
        if not anomalies:
            return {}

        people = {person for anomaly in anomalies.values() for person in anomaly["persons"]}
        relevant = scores
        if scope is not None:
            # A cross-branch lead inherits confidence from its weakest incident edge, even
            # if that edge was outside the requested ancestor branch.
            indexed = {(e.kind, e.a_xref, e.b_xref, e.family_xref) for e in scores}
            relevant = chain(scores, (verifier.score_edge(*edge) for edge in verifier.edges()
                                      if (edge[1] in people or edge[2] in people)
                                      and edge not in indexed))
        weakest = {}
        for edge in relevant:
            rank = confidence_order(edge)
            for xref in (edge.a_xref, edge.b_xref):
                if xref in people and (xref not in weakest or rank < weakest[xref]):
                    weakest[xref] = rank

        candidates = {}
        for key, anomaly in anomalies.items():
            persons = anomaly["persons"]
            kind = _GRAPH_TASK_KINDS[anomaly["kind"]]
            person_xref = persons[0]
            if kind == _KIN_PLACE_GAP:
                rank = weakest.get(person_xref)
                if rank is None or GRADE_ORDER[rank[0]] in _CONFIDENT_GRADES:
                    continue  # Location gaps alone do not warrant a verification task.
            else:
                rank = min((weakest[xref] for xref in persons if xref in weakest), default=None)
            # Unlinked profiles have no relationship evidence to grade.
            grade, score = (GRADE_ORDER[rank[0]], rank[1]) if rank is not None else ("weak", 0.55)
            priority = verification_priority(grade, score)
            if kind == _KIN_PLACE_GAP:
                priority *= 0.85
            distance = min((confidence.anchor_distances[xref] for xref in persons
                            if xref in confidence.anchor_distances), default=None)
            frontier = any(confidence.anchor_distances.get(xref) == 1 for xref in persons)
            title = f"Review {kind.replace('_', ' ')}: {self.tree.persons[person_xref].full_name}"
            candidates[key] = _TaskCandidate(
                kind, person_xref, title, priority,
                anomaly | {"confidence_grade": grade, "confidence_score": score,
                           "frontier": frontier, "anchor_distance": distance},
                "graph",
            )
        return candidates

    def judge_person_fit(self, person="", *, name="", xref="", tree=None,
                         sources=("tree", "evidence"), records=(), external_hits=(),
                         max_candidates=25, votes=1, record=False) -> list[dict]:
        if tree and tree != self.tree_name:
            selected = self.forest.get_tree(tree) if self.forest is not None else None
            if selected is None:
                raise ValueError(f"Unknown tree: {tree!r}")
            return self.for_tree(selected, tree).judge_person_fit(
                person, name=name, xref=xref, sources=sources, records=records,
                external_hits=external_hits, max_candidates=max_candidates, votes=votes,
                record=record,
            )
        if unknown := set(sources) - {"tree", "evidence", "records", "external"}:
            raise ValueError(f"Unknown fit sources: {', '.join(sorted(unknown))}")
        target = self._person_ref(person) if person else resolve_person(self.tree, name, xref)
        profile = person_profile(self.tree, target, self.tree_name)
        variants = self.store.assertions_for(target.xref, "name_variant", tree_name=self.tree_name)
        profile["name_variants"] = sorted({row["obj"] for row in variants
                                           if row["status"] != "refuted"})
        if profile["name_variants"]:
            # These overlay claims are unchecked strings, not parsed public person fields.
            profile["privacy"] = "private"
        verifier = self._verifier()
        edges = set()
        for family_xref in chain(target.family_child, target.family_spouse):
            family = self.tree.families.get(family_xref)
            if family is None:
                continue
            parents = [p for p in (family.husband, family.wife) if p in self.tree.persons]
            if target.xref in parents:
                if len(parents) == 2:
                    edges.add(("spouse", *parents, family_xref))
                for child in family.children:
                    if child in self.tree.persons:
                        edges.add(("parent_child", target.xref, child, family_xref))
            if family_xref in target.family_child:
                for parent in parents:
                    edges.add(("parent_child", parent, target.xref, family_xref))
        profile["link_grades"] = [
            {"kind": kind, "from": a, "to": b, "grade": verifier.score_edge(
                kind, a, b, family,
            ).grade}
            for kind, a, b, family in sorted(edges)
        ]
        ranges, place_fit = prepare_geography(self, target.xref)
        profile["home_ranges"] = ranges
        candidates = self._fit_candidates(target, profile, sources, records, external_hits)
        ranked = self.fit_judge.rank(profile, candidates, max_candidates=max_candidates,
                                     votes=votes, place_fit=place_fit)
        if record:
            self._record_fit_leads(target.xref, ranked)
        return ranked

    def _fit_candidates(self, target, profile, sources, records, external_hits):
        if "tree" in sources:
            trees = ((name, self.forest.get_tree(name)) for name in self.forest.tree_names
                     ) if self.forest is not None else ((self.tree_name, self.tree),)
            for name, tree in trees:
                for person in tree.persons.values():
                    if (name, person.xref) != (self.tree_name, target.xref):
                        yield Candidate.from_person(tree, person, name)
        names = [target.full_name, *profile["name_variants"]]
        names.extend(" ".join(filter(None, (given, surname or target.surname)))
                     for given, surname in target.aliases)
        pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, names)) + r")(?!\w)",
                             re.IGNORECASE)

        def candidate(source, row):
            if not (row.get("name") or (row.get("metadata") or {}).get("name")):
                for field in ("title", "snippet", "text"):
                    if match := pattern.search(row.get(field) or ""):
                        row = row | {"name": match.group()}
                        break
            return Candidate.from_record(source, row)

        if "evidence" in sources:
            for row in self.store.search_evidence(limit=-1):
                yield candidate("evidence", row)
        for hit in external_hits:
            yield candidate("external", asdict(hit) if isinstance(hit, ExternalHit) else hit)
        for row in records:
            yield candidate("records", row)

    def _record_fit_leads(self, xref, ranked):
        leads = [row for row in ranked if row["fit"] == "same_person" and row["score"] >= 0.75]
        if not leads:
            return
        existing = {row["obj"]: row["id"] for row in self.store.assertions_for(
            xref, "same_as", tree_name=self.tree_name,
        )}
        for row in leads:
            data, source = row["record"], row["source"]
            evidence_ids = ()
            if source == "tree":
                obj = data["xref"] if data["tree"] == self.tree_name else (
                    f'{data["tree"]}:{data["xref"]}'
                )
            elif source == "evidence":
                evidence_ids = (data["id"],)
                obj = f'evidence:{data["id"]}'
            else:
                system = data.get("system") or "fit_judge"
                external_id = data.get("external_id") or row["key"]
                obj = f"{system}:{external_id}"
                if obj not in existing and system != "nara":
                    kind = data.get("kind")
                    evidence_ids = (self.store.add_evidence(
                        kind if isinstance(kind, str) and kind in _EVIDENCE_KINDS else "record",
                        data.get("title") or data["name"],
                        url=data.get("url", ""), system=system, external_id=external_id,
                        date=str(data.get("date") or data.get("birth_date") or ""),
                        place=data.get("place") or data.get("birth_place") or "",
                        text=data.get("text", ""), snippet=data.get("snippet", ""),
                        metadata=data.get("metadata"),
                    ),)
            if obj not in existing:
                existing[obj] = self.store.add_assertion(
                    xref, "same_as", obj, confidence=min(0.6, row["score"]), status="proposed",
                    evidence_ids=evidence_ids, source=f'fit_judge:{row["model"]}',
                    note=f'LLM-only lead; ranking score {row["score"]:.3f}.',
                    tree_name=self.tree_name,
                )
            row["assertion_id"] = existing[obj]

    def fit_review(self, task_id, **options) -> dict:
        task = self.store.get_task(task_id, self.tree_name)
        ranked = self.judge_person_fit(xref=task["person_xref"], **options)
        summary = "\n".join(
            f'{row["score"]:.2f} {row["fit"]}: {row["record"]["name"]} '
            f'({row["source"]}, {row["model"]}, {row["route"]})'
            for row in ranked
        )
        task = self.store.update_task(
            task_id, None, "Fit review (leads only):\n" + (summary or "No candidates."),
            tree_name=self.tree_name,
        )
        from .review import capture_fit_review

        capture_fit_review(self, task, ranked)
        return {"task": task, "candidates": ranked}

    async def review_publish_pending(self, publish, kinds=None, limit=100):
        from .review import publish_pending

        return await publish_pending(self, publish, kinds, limit)

    def review_apply(self, verdict):
        from .review import apply_verdict

        return apply_verdict(self, verdict)

    def review_reverse(self, item_id, verdict_id, reviewer, note=""):
        from .review import reverse_verdict

        return reverse_verdict(self, item_id, verdict_id, reviewer, note)

    def person_support(self, name="", xref="") -> dict:
        person = resolve_person(self.tree, name, xref)
        xref = person.xref
        verifier = self._verifier()
        edges = [verifier.score_edge(*edge) for edge in verifier.edges()
                 if xref == edge[1] or xref == edge[2]]
        edges.sort(key=lambda edge: edge.score)
        assertions = self.store.assertions_for(subject=xref, tree_name=self.tree_name)
        return {
            "person": person_card(self.tree, person),
            "support": verifier.person_support(xref),
            "edges": [edge.to_dict() for edge in edges],
            "links": links.citation_links(person, self.tree),
            "evidence": self.evidence_search(person=xref, limit=None),
            "assertions": assertions,
            "tasks": self.task_list(person=xref, limit=None),
            "external_ids": [row for row in assertions if row["predicate"] == "external_id"],
        }

    def sync_tasks(
        self, name="", xref="", generations=12, limit=200, include_verifier=True, grades=None,
        kin_place_gap_limit=150,
    ) -> dict:
        root = self._optional_person(name, xref)
        root_xref = root.xref if root else ""
        selected = _selected_grades(grades)
        if min(generations, limit, kin_place_gap_limit) < 0:
            raise ValueError("Generations and task limits must be non-negative.")
        existing = self.store.task_sync_state(self.tree_name)
        if not limit:
            return {"created": 0, "updated": 0,
                    "total_open": sum(task["status"] == "open" for task in existing.values())}
        finished = {key for key, task in existing.items() if task["status"] == "done"
                    or (task["status"] == "wontfix" and not task["superseded"])}
        verifier = self._verifier()
        scores, confidence = self._confidence(root_xref, generations, verifier)
        avenues = self.planner.avenues(
            root_xref=root_xref, generations=generations, limit=None, confidence=confidence,
            overlay=verifier.overlay,
        )
        candidates = {
            key: _TaskCandidate(
                avenue.kind, avenue.person_xref, avenue.title, avenue.priority,
                avenue.to_dict() | {key: avenue.metadata[key]
                                    for key in ("frontier", "anchor_distance")},
                "avenue",
            )
            for avenue in avenues
            if (key := f"avenue:{avenue.kind}:{avenue.person_xref}") not in finished
        }
        confirmed = {}
        scope = None
        if include_verifier:
            if root_xref:
                scope = {root_xref}
                scope.update(xref for edge in scores for xref in (edge.a_xref, edge.b_xref))
            by_key = {}
            for edge in scores:
                key = f"verify:{edge.kind}:{edge.a_xref}>{edge.b_xref}"
                if key not in by_key or confidence_order(edge) < confidence_order(by_key[key]):
                    by_key[key] = edge  # One task for a relationship listed in multiple families.
            for key, edge in by_key.items():
                task = existing.get(key)
                assertion_id = edge.supporting_assertion_id
                if (task and task["kind"] in _CONFIDENT_TASKS and edge.grade in _CONFIDENT_GRADES
                        and key not in finished and assertion_id is not None
                        and assertion_id != task["supporting_id"]):
                    confirmed[key] = assertion_id
                if edge.grade not in selected or key in finished:
                    continue
                relation = "parent of" if edge.kind == "parent_child" else "spouse of"
                title = f"Verify {edge.a_name} as {relation} {edge.b_name}"
                person_xref = edge.b_xref if edge.kind == "parent_child" else edge.a_xref
                frontier, distance = confidence.edge_location(edge)
                candidates[key] = _TaskCandidate(
                    f"verify_{edge.grade}", person_xref, title,
                    verification_priority(edge.grade, edge.score),
                    edge.to_dict() | {"frontier": frontier, "anchor_distance": distance},
                    "verifier",
                )

            graph = TreeGraph(self.tree, verifier.overlay)
            candidates.update(
                self._graph_candidates(
                    graph, verifier, scores, confidence, scope, finished,
                    include_kin_gaps=bool(kin_place_gap_limit),
                ),
            )

        counts = Counter()
        queued = []
        for key, task in sorted(candidates.items(), key=lambda item: item[1].order()):
            group = "avenue" if task.origin == "avenue" else task.kind
            cap = min(limit, kin_place_gap_limit) if group == _KIN_PLACE_GAP else limit
            if key not in confirmed:
                if counts[group] >= cap:
                    continue
                counts[group] += 1
            if task.origin == "graph":
                persons = task.details["persons"] if task.kind == "duplicate_profile" else (
                    task.person_xref,
                )
                task.details["search_keys"] = graph.place_search_keys(persons)
            queued.append({"key": key, "kind": task.kind, "person_xref": task.person_xref,
                           "title": task.title, "priority": task.priority, "details": task.details,
                           "origin": task.origin})

        superseded = set()
        if include_verifier:
            regenerated = {task["key"] for task in queued} | confirmed.keys()
            scoped_children = set()
            if scope is not None and generations:
                scoped_children.add(root_xref)
                for edge in scores:
                    if edge.kind == "parent_child":
                        scoped_children.add(edge.b_xref)
                        if edge.generation < generations:
                            scoped_children.add(edge.a_xref)
            for key, task in existing.items():
                if task["status"] != "open" or key in regenerated:
                    continue
                if key.startswith("verify:") and task["kind"].removeprefix("verify_") in selected:
                    person_xref = task["b_xref"] or task["person_xref"]
                    if (scope is None or person_xref in scoped_children
                            or (key.startswith("verify:spouse:") and person_xref in scope
                                and person_xref != root_xref)):
                        superseded.add(key)
                elif key.startswith("graph:"):
                    if scope is None:
                        superseded.add(key)
                        continue
                    persons = (json.loads(task["persons"]) if task["persons"]
                               else [task["person_xref"]])
                    if not scope.isdisjoint(persons):
                        superseded.add(key)
        return self.store.upsert_tasks(
            queued, tree_name=self.tree_name, confirmed=confirmed, superseded=superseded,
        )

    def cluster_records(
        self, mode, scope="all", xref=None, surname=None, place=None, start=None, end=None,
        threshold=None, *, radius_km=25,
    ) -> dict:
        if not 0 < radius_km:
            raise ValueError("radius_km must be positive")
        if scope == "person" and xref:
            xref = self._person_ref(xref).xref
        return RecordClustering(self).cluster_records(
            mode, scope, xref=xref, surname=surname, place=place, start=start, end=end,
            threshold=threshold, radius_km=radius_km,
        )

    def observation_matches(self, xref, limit=25) -> dict:
        return RecordClustering(self).observation_matches(self._person_ref(xref).xref, limit)

    def cluster_tasks(self, sync=True) -> dict:
        return RecordClustering(self).cluster_tasks(sync)

    def family_groups(
        self, xref=None, surname=None, affinal_hops=2, start=None, end=None, *, radius_km=25,
    ) -> dict:
        if bool(xref) == bool(surname):
            raise ValueError("Provide exactly one of xref or surname.")
        if (not 0 < radius_km or affinal_hops < 0
                or (start is not None and end is not None and start > end)):
            raise ValueError("Use a positive radius, nonnegative hops, and an ordered period.")
        if xref:
            xref = self._person_ref(xref).xref
        return {"xref": xref, "surname": surname, "groups": RecordClustering(self).communities(
            xref=xref, surname=surname, affinal_hops=affinal_hops, start=start, end=end,
            radius_km=radius_km,
        )}

    def ancestral_groups(self, xref, max_generations=12) -> dict:
        if max_generations < 0:
            raise ValueError("max_generations must be nonnegative")
        return RecordClustering(self).ancestral_groups(self._person_ref(xref).xref, max_generations)

    def task_list(self, status="open", person="", kind="", origin="", limit=50) -> list[dict]:
        xref = self._person_ref(person).xref if person.strip() else ""
        rows = self.store.list_tasks(status, xref, kind, origin, limit=-1)
        return list(islice((row for row in rows if row["tree_name"] == self.tree_name),
                           _limit(limit)))

    def task_update(self, task_id: int, status: str, note="", evidence_ids=()) -> dict:
        return self.store.update_task(task_id, status, note, evidence_ids, self.tree_name)

    def evidence_add(self, kind: str, title: str, persons=(), **fields) -> dict:
        xrefs = [self._person_ref(person).xref for person in persons]
        evidence_id = self.store.add_evidence(
            kind, title, persons=xrefs, tree_name=self.tree_name, **fields,
        )
        return self.store.get_evidence(evidence_id)

    def evidence_search(self, query="", person="", system="", kind="", limit=50) -> list[dict]:
        if not person.strip():
            return self.store.search_evidence(
                query, system=system, kind=kind, limit=-1 if limit is None else max(0, limit),
            )
        xref = self._person_ref(person).xref
        rows = self.store.search_evidence(query, xref, system, kind, limit=-1)
        return list(islice((row for row in rows if any(
            link["person_xref"] == xref and link["tree_name"] == self.tree_name
            for link in row["person_links"]
        )), _limit(limit)))

    def _client(self, system):
        method = "search_person" if system == "wikitree" else "search"
        if system in self._clients:
            client = self._clients[system]
            if isinstance(client, type) or not hasattr(client, method):
                client = self._clients[system] = client()
            return client
        if system == "nara":
            client = nara.NaraClient()
        else:
            cache_dir = self._external.get("cache_dir", "data/cache")
            if system == "loc":
                client = loc_newspapers.LocNewspapersClient(PoliteClient(
                    loc_newspapers.NEWSPAPER_API, self._external.get("loc_min_interval_s", 3.5),
                    cache_dir=cache_dir, retry_after_floor_s=3600,
                ))
            else:
                client = wikitree.WikiTreeClient(_WikiTreeTransport(
                    self._external.get("wikitree_app_id", "khonliang-genealogy"), cache_dir,
                ))
        self._clients[system] = client
        return client

    def _links(self, person: Person) -> list[dict]:
        found = links.citation_links(person, self.tree)
        pages = (citation.page for citation in person.citation_details)
        memorials = dict.fromkeys(
            mid for text in chain(person.notes, pages) for mid in links.detect_findagrave_ids(text)
        )
        found.extend({"system": "findagrave", "label": "Find a Grave memorial",
                      "url": links.findagrave_url(mid)} for mid in memorials)
        return found

    def external_lookup(
        self, system: str, name="", xref="", query="", limit=10, attach=False,
    ) -> dict:
        if system not in {"links", "wikitree", "loc", "nara"}:
            raise ValueError(f"Unknown external lookup system: {system!r}")
        query = query.strip()
        notes = []
        if system == "links":
            person = resolve_person(self.tree, name, xref)
            hits = self._links(person)[:max(0, limit)]
            if attach:
                notes.append("Deep links are for manual review and were not saved as evidence.")
            return {"system": system, "query": person.full_name, "hits": hits,
                    "attached_ids": [], "notes": notes}

        person = self._optional_person(name, xref)
        if not (query or person):
            raise ValueError("Provide a person or a search query.")
        if attach and system != "nara" and person is None:
            raise ValueError("Provide a person to attach external evidence.")
        if system == "nara":
            if not self._external.get("nara_enabled", True):
                raise ValueError("National Archives Catalog lookup is disabled.")
            notes.extend([nara.ATTRIBUTION, "NARA results are transient and were not saved."])
        birth = person.birth_year if person else None
        death = person.death_year if person else None
        places = (
            tuple(dict.fromkeys(filter(None, (person.birth_place, person.death_place))))
            if person else ()
        )
        full_name = query or person.full_name
        years = [f"{label} {year}" for label, year in (("born", birth), ("died", death)) if year]
        query_text = query or "; ".join([full_name, *years, *places])
        hits = []
        try:
            if limit > 0:
                client = self._client(system)
                if system == "wikitree":
                    if query:
                        first, _, last = query.rpartition(" ")
                    else:
                        first, last = person.given_name, person.surname
                    profiles = client.search_person(first, last, birth, death)
                    hits = wikitree.to_hits(profiles)[:limit]
                    if person and hits:
                        variants = self.store.verification_overlay(self.tree_name).name_variants
                        aliases = variants.get(person.xref, ())
                        for hit in hits:
                            match = wikitree.compare_with_person(
                                hit.metadata, person, surname_variants=aliases,
                            )
                            hit.metadata = {**hit.metadata, "comparison": match}
                elif system == "loc":
                    if birth is not None and death is not None and birth > death:
                        birth, death = death, birth
                    hits = client.search(full_name, places[0] if places else "", birth, death,
                                         limit=limit)[:limit]
                else:
                    hits = client.search(query_text, limit=limit)[:limit]
        except (RateLimited, nara.MissingCredentials, RequestException) as exc:
            raise ValueError(str(exc)) from exc
        attached_ids = []
        if attach and system != "nara":
            attached_ids = [self.store.add_evidence(**hit.to_evidence(
                persons=(person.xref,), tree_name=self.tree_name,
            )) for hit in hits]
        return {"system": system, "query": query_text, "hits": [asdict(hit) for hit in hits],
                "attached_ids": attached_ids, "notes": notes}

    def assertion_add(self, subject, predicate, obj, confidence, evidence_ids=(), note="") -> dict:
        xref = self._person_ref(subject).xref
        if predicate in {"child_of", "spouse_of", "same_as"}:
            obj = self._person_ref(obj).xref
        assertion_id = self.store.add_assertion(
            xref, predicate, obj, confidence=confidence, evidence_ids=evidence_ids, note=note,
            tree_name=self.tree_name,
        )
        assertions = self.store.assertions_for(xref, predicate, tree_name=self.tree_name)
        return next(row for row in assertions if row["id"] == assertion_id)

    def assertion_update(self, assertion_id: int, status: str, note="") -> dict:
        return self.store.set_assertion_status(assertion_id, status, note, self.tree_name)

    def correction_add(
        self, person_xref, field, current, proposed, rationale, evidence_ids=(),
    ) -> dict:
        person = resolve_person(self.tree, xref=person_xref)
        correction_id = self.store.add_correction(
            person.xref, field, current, proposed, rationale, evidence_ids=evidence_ids,
            tree_name=self.tree_name,
        )
        return next(row for row in self.corrections_list(status="") if row["id"] == correction_id)

    def corrections_list(self, status="open") -> list[dict]:
        return [row for row in self.store.list_corrections(status)
                if row["tree_name"] == self.tree_name]

    def correction_update(self, correction_id: int, status: str, note="") -> dict:
        return self.store.set_correction_status(correction_id, status, note, self.tree_name)

    def research_brief(self, name="", xref="") -> str:
        data = self.person_support(name, xref)
        person = data["person"]
        lines = [f'# Research brief: {person["name"]} ({person["xref"]})', ""]
        for event in ("birth", "death"):
            fact = ", ".join(filter(None, (person[f"{event}_date"], person[f"{event}_place"])))
            lines.append(f"- {event.title()}: {fact or 'unrecorded'}")
        for relation in ("parents", "spouses", "children", "siblings"):
            if relatives := person[relation]:
                lines.append(f'- {relation.title()}: {", ".join(r["name"] for r in relatives)}')
        sections = (
            ("Scored relationships", [
                f'{e["a_name"]} / {e["b_name"]} ({e["kind"]}): {e["grade"]} ({e["score"]:.2f})'
                for e in data["edges"]
            ]),
            ("Open tasks", [task["title"] for task in data["tasks"]]),
            ("Linked evidence", [f'#{row["id"]}: {row["title"]}' for row in data["evidence"]]),
            ("Deep links (manual review)", [f'[{link["label"]}]({link["url"]})'
                                           for link in data["links"]]),
        )
        for heading, entries in sections:
            lines.extend(("", f"## {heading}", ""))
            lines.extend(f"- {entry}" for entry in entries or ("None recorded.",))
        lines.extend(("", "## Suggested next lookups", ""))
        suggestions = dict.fromkeys(
            lead for task in data["tasks"]
            for lead in task["details"].get("search_queries", task["details"].get("questions", ()))
        )
        lines.extend(f"- {lead}" for lead in islice(suggestions, 5))
        lines.extend((
            f'- Check WikiTree for profiles of {person["name"]} and corroborate any matches.',
            "- Search Chronicling America for notices or obituaries in known locations.",
        ))
        if self._external.get("nara_enabled", True):
            lines.append("- Review transient NARA catalog leads for relevant archival holdings.")
        return "\n".join(lines) + "\n"
