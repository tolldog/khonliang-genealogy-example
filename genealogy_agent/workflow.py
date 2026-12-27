"""Coordinate repeatable research without modifying the master tree."""

from collections import Counter
from dataclasses import asdict
from itertools import chain, islice
from pathlib import Path

from requests.exceptions import RequestException

from .evidence_store import EvidenceStore
from .external import links, loc_newspapers, nara, wikitree
from .external.http import PoliteClient, RateLimited
from .gedcom_parser import GedcomTree, Person
from .queries import person_card, resolve_person
from .research_avenues import ResearchPlanner
from .verification import TreeVerifier


def _limit(limit):
    return None if limit is None else max(0, limit)


_REVIEW_GRADES = {"conflicted", "doubtful", "weak"}
_GRADES = _REVIEW_GRADES | {"moderate", "strong"}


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
        clients: dict | None = None,
    ):
        self.tree = tree
        self.store = store
        self.tree_name = tree_name
        self.verifier = TreeVerifier(tree, current_year)
        self.planner = ResearchPlanner(tree, current_year)
        self._external = dict(external or {})
        self._clients = dict(clients or {})

    @classmethod
    def from_config(
        cls, config: dict, tree: GedcomTree, tree_name: str = "default",
    ) -> "ResearchWorkflow":
        path = Path(config["app"].get("evidence_db", "data/evidence.db")).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(tree, EvidenceStore(str(path)), tree_name, external=config.get("external"))

    def for_tree(self, tree: GedcomTree, tree_name: str) -> "ResearchWorkflow":
        """Same store and external settings, bound to another parsed tree."""
        return ResearchWorkflow(
            tree, self.store, tree_name, external=self._external,
            current_year=self.verifier.current_year, clients=self._clients,
        )

    def _optional_person(self, name, xref):
        return resolve_person(self.tree, name, xref) if name.strip() or xref.strip() else None

    def _person_ref(self, value):
        value = value.strip()
        if value.startswith("@"):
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

    def verify_tree(
        self, name="", xref="", generations=12, grades=None, limit=50, record=True,
    ) -> dict:
        root = self._optional_person(name, xref)
        if isinstance(grades, str):
            selected = {grades}
        else:
            selected = set(grades) if grades is not None else _GRADES
        if unknown := selected - _GRADES:
            raise ValueError(f"Unknown verification grade(s): {', '.join(sorted(unknown))}")
        scores = self.verifier.verify(root_xref=root.xref if root else "", generations=generations)
        counts = dict(Counter(score.grade for score in scores))
        indices = list(islice(
            (i for i, score in enumerate(scores) if score.grade in selected), max(0, limit),
        ))
        shown = [scores[i] for i in indices]
        run_id = None
        if record:
            snapshot = self.register_snapshot()
            payloads = [score.to_dict() for score in scores]
            run_id = self.store.record_scores(payloads, snapshot_id=snapshot["id"])
            edges = [payloads[i] for i in indices]
        else:
            edges = [score.to_dict() for score in shown]
        markdown = self.verifier.report(shown, title="Selected relationships")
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

    def person_support(self, name="", xref="") -> dict:
        person = resolve_person(self.tree, name, xref)
        xref = person.xref
        edges = [self.verifier.score_edge(*edge) for edge in self.verifier.edges()
                 if xref == edge[1] or xref == edge[2]]
        edges.sort(key=lambda edge: edge.score)
        assertions = self.store.assertions_for(subject=xref, tree_name=self.tree_name)
        return {
            "person": person_card(self.tree, person),
            "support": self.verifier.person_support(xref),
            "edges": [edge.to_dict() for edge in edges],
            "links": links.citation_links(person, self.tree),
            "evidence": self.evidence_search(person=xref, limit=None),
            "assertions": assertions,
            "tasks": self.task_list(person=xref, limit=None),
            "external_ids": [row for row in assertions if row["predicate"] == "external_id"],
        }

    def sync_tasks(
        self, name="", xref="", generations=12, limit=200, include_verifier=True,
    ) -> dict:
        root = self._optional_person(name, xref)
        root_xref = root.xref if root else ""
        avenues = self.planner.avenues(root_xref=root_xref, generations=generations, limit=limit)
        candidates = {
            f"avenue:{avenue.kind}:{avenue.person_xref}": (
                avenue.kind, avenue.person_xref, avenue.title, avenue.priority, avenue.to_dict(),
                "avenue",
            )
            for avenue in avenues
        }
        if include_verifier and limit:
            for edge in self.verifier.verify(
                root_xref=root_xref, generations=generations, grades=_REVIEW_GRADES,
            ):
                key = f"verify:{edge.kind}:{edge.a_xref}>{edge.b_xref}"
                priority = 1 - edge.score
                if edge.grade == "conflicted":
                    priority = max(priority, 0.9)
                if key in candidates and candidates[key][3] >= priority:
                    continue  # Keep the most urgent score for a repeated relationship.
                relation = "parent of" if edge.kind == "parent_child" else "spouse of"
                title = f"Verify {edge.a_name} as {relation} {edge.b_name}"
                person_xref = edge.b_xref if edge.kind == "parent_child" else edge.a_xref
                candidates[key] = (
                    f"verify_{edge.grade}", person_xref, title, priority, edge.to_dict(),
                    "verifier",
                )

        existing = {task["key"]: task["status"] for task in self.task_list(status="", limit=None)}
        created = updated = 0
        keys = sorted(candidates, key=lambda key: -candidates[key][3])[:limit]
        for key in keys:
            kind, person_xref, title, priority, details, origin = candidates[key]
            self.store.upsert_task(
                key, kind, person_xref, title, priority=priority, details=details, origin=origin,
                tree_name=self.tree_name,
            )
            if key in existing:
                updated += 1
            else:
                existing[key] = "open"
                created += 1
        return {
            "created": created, "updated": updated,
            "total_open": sum(status == "open" for status in existing.values()),
        }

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
