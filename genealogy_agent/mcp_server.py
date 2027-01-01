"""
Genealogy MCP server — extends khonliang's MCP server with tree-specific tools.

Exposes GEDCOM tree queries, ancestor chains, migration timelines, gap analysis,
and web search to external LLMs like Claude Code.

Usage:
    python -m genealogy_agent.mcp_server
    python -m genealogy_agent.mcp_server --transport http --port 8080
"""

import argparse
import json
import logging
from functools import wraps

import requests
from khonliang.gateway.blackboard import Blackboard
from khonliang.knowledge.store import KnowledgeStore
from khonliang.knowledge.triples import TripleStore
from khonliang.mcp import KhonliangMCPServer

from genealogy_agent.config import load_config
from genealogy_agent.gedcom_parser import GedcomTree
from genealogy_agent.review import OWNER
from genealogy_agent.workflow import ResearchWorkflow

logger = logging.getLogger(__name__)


class GenealogyMCPServer(KhonliangMCPServer):
    """MCP server with genealogy-specific tree tools.

    Extends the generic khonliang MCP server with GEDCOM tree queries,
    ancestor/descendant chains, migration timelines, and gap analysis.
    Also exposes feedback, heuristic, and personality tools.
    """

    def __init__(
        self, tree: GedcomTree, feedback_store=None,
        heuristic_pool=None, personality_registry=None,
        forest=None, cross_matcher=None, match_agent=None,
        importer=None, *, workflow: ResearchWorkflow | None = None, bus_url: str = "", **kwargs
    ):
        super().__init__(**kwargs)
        self.add_guide(
            "genealogy_guide", "genealogy research workflow, evidence standards, and tree tools",
        )
        self.tree = tree
        self.feedback_store = feedback_store
        self.heuristic_pool = heuristic_pool
        self.personality_registry = personality_registry
        self.forest = forest
        self.cross_matcher = cross_matcher
        self.match_agent = match_agent
        self.importer = importer
        self.workflow = workflow
        self.bus_url = bus_url.rstrip("/")

    def create_app(self):
        app = super().create_app()
        self._register_tree_tools(app)
        self._register_training_tools(app)
        self._register_forest_tools(app)
        self._register_workflow_tools(app)
        if self.bus_url:
            self._register_review_tools(app)
        self._register_genealogy_guide(app)
        return app

    def _register_review_tools(self, app) -> None:
        def request(operation, args):
            response = requests.post(
                f"{self.bus_url}/v1/request",
                json={"agent_id": OWNER, "operation": operation, "args": args, "timeout": 120,
                      "response_mode": "raw"},
                timeout=125,
            )
            response.raise_for_status()
            result = response.json()
            return result.get("result", result)

        @app.tool()
        def review_publish_pending(tree: str = "", kinds: list[str] | None = None,
                                   limit: int = 100) -> dict:
            """Ask the genealogy review owner to publish open proposals."""
            args = {"tree": tree, "limit": limit}
            if kinds is not None:
                args["kinds"] = kinds
            return request("review_publish_pending", args)

        @app.tool()
        def review_apply(verdict: dict) -> dict:
            """Deliver a Store verdict to the genealogy review owner."""
            return request("review_apply", {"verdict": verdict})

        @app.tool()
        def review_reverse(item_id: str, verdict_id: str, reviewer: str, note: str = "") -> dict:
            """Restore the proposal's state before a verdict."""
            return request("review_reverse", {"item_id": item_id, "verdict_id": verdict_id,
                                              "reviewer": reviewer, "note": note})

    def _register_genealogy_guide(self, app) -> None:
        """Register the genealogy_guide tool advertised via add_guide().

        add_guide() only lists the guide in the catalog; without this the
        catalog would point at a tool that does not exist.
        """
        @app.tool()
        def genealogy_guide(topic: str = "workflow") -> str:
            """Genealogy research workflow, evidence standards, and tool catalog.

            topic: workflow | evidence | tools | matching | integrations (default: workflow).
            Matching and integrations depend on server configuration.
            """
            sections = self._genealogy_guide_sections()
            if topic in sections:
                return sections[topic]
            return (
                f"Unknown topic '{topic}'. Available: {', '.join(sections)}.\n\n"
                + sections["workflow"]
            )

    def _genealogy_guide_sections(self) -> "dict[str, str]":
        """Guide content, reflecting only the tools THIS server registered.

        Forest / matching / import-export / training tools are conditional on
        their components (self.forest, cross_matcher, importer, feedback_store,
        heuristic_pool, personality_registry) — the guide must not point at tools
        that aren't registered (the same broken-discovery bug this fix closes).
        """
        has_forest = bool(self.forest)
        has_match = bool(self.cross_matcher and self.forest)
        has_import = bool(self.importer and self.forest)
        has_workflow = self.workflow is not None
        training = []
        if self.feedback_store:
            training.append("feedback_stats")
        if self.heuristic_pool:
            training.append("heuristic_list")
        if self.personality_registry:
            training.append("personality_list")

        # --- workflow ---
        wf = [
            "# Genealogy research workflow\n",
            "1. Orient: `tree_summary` (size, families, date range)"
            + ("; `forest_list` (all loaded trees)" if has_forest else "") + ".",
            "2. Find people: `tree_search <name>` then `tree_person <name>` for full "
            "detail (parents/spouses/children/siblings).",
            "3. Trace lines: `tree_ancestors` / `tree_descendants` (set generations); "
            "`tree_migration` follows a line's places over time.",
            "4. Inspect: `tree_gaps` surfaces missing/uncertain relationships; "
            "`research_avenues` prioritizes concrete record sets and searches for a line. "
            "`surname_lines` lists paternal spellings and search keys for dead ends. "
            "`tree_context <name>` returns the raw LLM context for one person (what "
            "the agent sees) — it takes a person NAME, not a free-text query.",
        ]
        if has_workflow:
            wf.extend([
                "5. Start a session: `research_brief` or `person_support`; run `verify_tree` "
                "to prioritize weak or conflicting relationships. Use `confidence_report` to see "
                "anchors, frontier links, and trends. Use `snapshot_register` to save the export.",
                "6. Plan work: `graph_clusters` finds groups and `graph_anomalies` flags "
                "suspect patterns. `tasks_sync` queues leads, `task_list` shows open work, "
                "`task_update` records progress, and `fit_review` adds ranked identity leads.",
                "Location research: `people_by_place`, `events_by_place`, `probable_locations`, "
                "`nearest_presence`, `place_summary`, `home_ranges`, `migrations`, "
                "`neighbourhoods`, `rank_sources`, and `coverage_report`.",
                "7. Gather and review: `external_lookup` finds leads (see topic=integrations); "
                "`evidence_add` and `evidence_search` manage evidence. `judge_person_fit` ranks "
                "candidate records as leads, not confirmations. Use `assertion_add` "
                "and `assertion_update` to record and review claims.",
                "8. Correct the master tree in Ancestry: build a worklist with `correction_add` "
                "and `corrections_list`, then use `correction_update` after manual review.",
            ])
        n = len(wf)
        if has_match:
            wf.append(f"{n}. Resolve identities across trees: `match_scan <tree_a> "
                      "<tree_b>` proposes candidates; `match_confirm <xref_a> "
                      "<xref_b>` records a reviewed match as a same_as triple "
                      "(topic=matching).")
            n += 1
        if has_import:
            wf.append(f"{n}. Import/export: `import_gedcom <path>` / "
                      "`export_gedcom <tree_name>`.")
        wf.append("\nReserve strong claims for corroborated evidence — see topic=evidence.")

        # --- tools (only what's registered) ---
        tools = [
            "# Tool catalog (this server)\n",
            "TREE: tree_summary, tree_search, tree_person, tree_ancestors, "
            "tree_descendants, tree_migration, tree_context (raw context for one "
            "person by name), tree_gaps, research_avenues (prioritized record leads), "
            "surname_lines (paternal spellings and dead ends), lines_for (ancestral junctions).",
        ]
        if has_forest:
            forest_line = "FOREST: forest_list, forest_search"
            if has_match:
                forest_line += ", match_scan, match_confirm"
            if has_import:
                forest_line += ", import_gedcom, export_gedcom"
            tools.append(forest_line + ".")
        if has_workflow:
            tools.append(
                "RESEARCH WORKFLOW: verify_tree, confidence_report, graph_clusters, "
                "graph_anomalies, person_support, tasks_sync, task_list, task_update, "
                "evidence_add, evidence_search, external_lookup, assertion_add, assertion_update, "
                "correction_add, corrections_list, correction_update, "
                "research_brief, snapshot_register, judge_person_fit, fit_review."
            )
            tools.append(
                "PLACE RESEARCH: people_by_place, events_by_place, probable_locations, "
                "nearest_presence, place_summary, home_ranges, migrations, neighbourhoods, "
                "rank_sources, coverage_report."
            )
        if training:
            tools.append("TRAINING / introspection: " + ", ".join(training) + ".")
        # Base khonliang tools: catalog/coding_guide/response_modes are always
        # registered; knowledge_search and the triple_* tools only when their
        # stores are configured.
        base = ["catalog", "coding_guide", "response_modes"]
        if getattr(self, "knowledge_store", None):
            base.append("knowledge_search")
        if getattr(self, "triple_store", None):
            base.append("the triple_* graph tools")
        tools.append("Plus base khonliang tools: " + ", ".join(base) + ".")

        sections = {
            "workflow": "\n".join(wf),
            "evidence": (
                "# Evidence standards\n\n"
                "- Prefer PRIMARY sources (created at the event: vital records, "
                "census, church registers) over derivative/compiled trees.\n"
                "- A conclusion needs CORROBORATION — two independent sources beat "
                "one. Flag single-source or tree-only claims as tentative.\n"
                "- Distinguish DIRECT evidence (a record states the fact) from "
                "INDIRECT (inferred across records); record which.\n"
                "- Resolve conflicts explicitly, don't silently pick one; `tree_gaps` "
                "marks where evidence is thin.\n"
                "- Cite a source for every asserted relationship/date/place. A "
                "cross-tree identity claim must rest on corroborating dates/places/"
                "relationships, not name similarity alone."
            ),
            "tools": "\n".join(tools),
        }
        if has_match:
            sections["matching"] = (
                "# Cross-tree entity resolution (matching)\n\n"
                "The same person can appear in several trees with variant names/"
                "dates. Workflow:\n"
                "1. `forest_list` / `forest_search` to see trees and candidates.\n"
                "2. `match_scan <tree_a> <tree_b>` proposes candidate matches with "
                "scores and the evidence behind each.\n"
                "3. Review: a match needs more than name similarity — corroborating "
                "dates/places/relationships (topic=evidence). The GRA (Generative "
                "Reviewer Adjudicator) pipeline adjudicates uncertain matches.\n"
                "4. `match_confirm <xref_a> <xref_b>` records a reviewed match; leave "
                "uncertain ones unmerged rather than assert a false identity."
            )
        if has_workflow:
            sections["integrations"] = (
                "# External research integrations\n\n"
                "`external_lookup` supports `links` (manual links, no network), "
                "`wikitree` (WikiTree profiles), `loc` (Library of Congress newspapers), "
                "and `nara` (National Archives catalog, when configured).\n\n"
                "Never automate access to Ancestry, Find a Grave, or FamilySearch records: "
                "return links for manual review only. NARA results are transient and are "
                "never automatically saved, even with `attach=true`."
            )
        return sections

    def _register_tree_tools(self, app) -> None:
        tree = self.tree

        @app.tool()
        def tree_summary() -> str:
            """Get a summary of the family tree (person count, families, date range)."""
            return tree.get_summary()

        @app.tool()
        def tree_search(query: str) -> str:
            """Search for persons in the family tree by name."""
            results = tree.search_persons(query)
            if not results:
                return f"No persons found matching: {query}"
            lines = [f"Found {len(results)} persons:"]
            for p in results:
                lines.append(f"  {p.display}")
            return "\n".join(lines)

        @app.tool()
        def tree_person(name: str) -> str:
            """Get detailed information about a person including family."""
            person = tree.find_person(name)
            if not person:
                return f"Person '{name}' not found in the tree."

            data = person.to_dict()
            data["parents"] = [p.to_dict() for p in tree.get_parents(person.xref)]
            data["spouses"] = [s.to_dict() for s in tree.get_spouses(person.xref)]
            data["children"] = [c.to_dict() for c in tree.get_children(person.xref)]
            data["siblings"] = [s.to_dict() for s in tree.get_siblings(person.xref)]
            return json.dumps(data, indent=2)

        @app.tool()
        def tree_ancestors(name: str, generations: int = 4) -> str:
            """Get the ancestor chain for a person."""
            person = tree.find_person(name)
            if not person:
                return f"Person '{name}' not found."

            ancestors = tree.get_ancestors(person.xref, generations=generations)
            if not ancestors:
                return f"No ancestors found for {person.full_name}."

            lines = [f"Ancestors of {person.full_name} ({len(ancestors)}):"]
            for a in ancestors:
                lines.append(f"  {a.display}")
            return "\n".join(lines)

        @app.tool()
        def tree_descendants(name: str, generations: int = 3) -> str:
            """Get descendants of a person."""
            person = tree.find_person(name)
            if not person:
                return f"Person '{name}' not found."

            descendants = tree.get_descendants(person.xref, generations=generations)
            if not descendants:
                return f"No descendants found for {person.full_name}."

            lines = [f"Descendants of {person.full_name} ({len(descendants)}):"]
            for d in descendants:
                lines.append(f"  {d.display}")
            return "\n".join(lines)

        @app.tool()
        def tree_migration(name: str, generations: int = 10) -> str:
            """Trace migration patterns through a person's ancestor line."""
            person = tree.find_person(name)
            if not person:
                return f"Person '{name}' not found."

            from genealogy_agent.queries import migration_timeline

            moves = migration_timeline(tree, person, generations=generations)

            lines = [f"Migration timeline for {person.full_name}'s line:\n"]
            for m in moves:
                yr = str(m["year"]) if m["year"] else "????"
                bp = m["birth_place"] or "?"
                dp = m["death_place"] or ""
                line = f"  {yr}  {m['name']}  b. {bp}"
                if dp and dp != bp:
                    line += f"  d. {dp}"
                lines.append(line)
            return "\n".join(lines)

        @app.tool()
        def tree_context(name: str) -> str:
            """Get the raw LLM context for a person (what the agent sees)."""
            person = tree.find_person(name)
            if not person:
                return f"Person '{name}' not found."
            return tree.build_context(person.xref, depth=2)

        @app.tool()
        def tree_gaps(name: str = "") -> str:
            """Analyze the tree for gaps and research opportunities."""
            from genealogy_agent.tree_analysis import TreeAnalyzer

            analyzer = TreeAnalyzer(tree)
            if name:
                return analyzer.summary(root_name=name)
            return analyzer.summary()

        @app.tool()
        def research_avenues(
            name: str = "", generations: int = 12, kinds: str = "",
            limit: int = 25, format: str = "markdown",
        ) -> str:
            """Prioritize record searches for direct ancestors, or the whole tree.

            kinds: comma-separated conflict, immigrant, dead_end, census_gap,
            unsourced_vital, missing_vital, surname_line (empty selects all).
            format: markdown or json.
            """
            from genealogy_agent.research_avenues import render_avenues

            try:
                if self.workflow is None:
                    return render_avenues(tree, name, generations, kinds, limit, format)
                selected = [kind.strip() for kind in kinds.split(",") if kind.strip()]
                result = self.workflow.research_avenues(
                    name=name, generations=generations, kinds=selected or None, limit=limit,
                    format=format,
                )
                return (result["markdown"] if format == "markdown" else
                        json.dumps(result["avenues"], indent=2, ensure_ascii=False))
            except (LookupError, ValueError) as exc:
                return str(exc)

        @app.tool()
        def surname_lines(name: str = "", xref: str = "", generations: int = 12) -> str:
            """Trace paternal lines with observed surnames, places, dates, and search keys."""
            from genealogy_agent.queries import resolve_person
            from genealogy_agent.surname_lines import surname_lines as find_lines

            try:
                if self.workflow is not None:
                    result = self.workflow.surname_lines(name, xref, generations)
                else:
                    root = resolve_person(tree, name, xref) if name or xref else None
                    lines = find_lines(tree, root=root, generations=generations)
                    result = {"root": root.full_name if root else None,
                              "count": len(lines), "lines": lines}
                return json.dumps(result, ensure_ascii=False)
            except (LookupError, ValueError) as exc:
                return str(exc)

        @app.tool()
        def lines_for(xref: str, max_generations: int = 12) -> str:
            """Find the paternal surname lines and junctions in a person's ancestry."""
            from genealogy_agent.surname_lines import lines_for as find_ancestral_lines

            try:
                if self.workflow is not None:
                    result = self.workflow.lines_for(xref, max_generations)
                else:
                    lines = find_ancestral_lines(tree, xref, max_generations=max_generations)
                    result = {"xref": xref, "count": len(lines), "lines": lines}
                return json.dumps(result, ensure_ascii=False)
            except ValueError as exc:
                return str(exc)

        @app.resource("tree://summary")
        def tree_summary_resource() -> str:
            """Family tree summary statistics."""
            return tree.get_summary()

    def _register_training_tools(self, app) -> None:
        feedback_store = self.feedback_store
        heuristic_pool = self.heuristic_pool
        personality_registry = self.personality_registry

        if feedback_store:
            @app.tool()
            def feedback_stats() -> str:
                """Get total interactions and a breakdown of feedback ratings."""
                stats = feedback_store.get_stats()
                return json.dumps(stats, indent=2, default=str)

        if heuristic_pool:
            @app.tool()
            def heuristic_list() -> str:
                """List learned heuristic rules extracted from interaction outcomes."""
                rules = heuristic_pool.get_heuristics(min_confidence=0.0)
                if not rules:
                    return "No heuristics learned yet."
                lines = [f"Learned rules ({len(rules)}):"]
                for h in rules:
                    lines.append(
                        f"  [{h.confidence:.0%}] {h.rule} "
                        f"(samples={h.sample_count})"
                    )
                return "\n".join(lines)

        if personality_registry:
            @app.tool()
            def personality_list() -> str:
                """List available personalities for @mention routing."""
                personalities = personality_registry.list_enabled()
                if not personalities:
                    return "No personalities configured."
                lines = ["Available personalities:"]
                for p in personalities:
                    aliases = ", ".join(p.aliases) if p.aliases else "none"
                    lines.append(
                        f"  @{p.id} — {p.name} ({p.description}) "
                        f"[weight={p.voting_weight:.0%}, aliases={aliases}]"
                    )
                return "\n".join(lines)


    def _register_workflow_tools(self, app) -> None:
        # Tools read self.workflow per call so import_gedcom can swap in a refreshed tree.
        if self.workflow is None:
            return

        def workflow_tool(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                try:
                    return fn(*args, **kwargs)
                except (LookupError, ValueError) as exc:
                    return str(exc)

            return app.tool()(wrapped)

        def json_result(result) -> str:
            return json.dumps(result, indent=2, ensure_ascii=False)

        def csv(value: str) -> list[str]:
            return [part.strip() for part in value.split(",") if part.strip()]

        def ids(value: str) -> list[int]:
            try:
                return [int(part) for part in csv(value)]
            except ValueError as exc:
                raise ValueError("evidence_ids must contain comma-separated integers.") from exc

        from .source_queue import SourceQueue

        @workflow_tool
        def source_plan(person: str = "", task_id: int = 0, sources: str = "") -> str:
            """Preview historical archive searches for a person or research task."""
            queue = SourceQueue(self.workflow)
            return json_result(queue.plan_searches(person, task_id=task_id,
                                                   sources=csv(sources) or None))

        @workflow_tool
        def source_enqueue(person: str = "", task_id: int = 0, sources: str = "",
                           kinds: str = "", limit: int = 25) -> str:
            """Queue archive searches for a person, task, or the least-confident open tasks."""
            queue = SourceQueue(self.workflow)
            return json_result(queue.enqueue(person, task_id=task_id, sources=csv(sources) or None,
                                             kinds=csv(kinds) or None, limit=limit))

        @workflow_tool
        def source_queue_status() -> str:
            """Show per-source queue counts, daily budget, and earliest next run."""
            return json_result(SourceQueue(self.workflow).status())

        @workflow_tool
        def source_hits(person: str = "", task_id: int = 0, search_id: int = 0,
                        limit: int = 50) -> str:
            """List archive leads and manual links by person, task, or search."""
            return json_result(SourceQueue(self.workflow).hits(
                person=person, task_id=task_id, search_id=search_id, limit=limit))

        @workflow_tool
        def source_hit_promote(hit_id: int, note: str = "") -> str:
            """Add a selected archive lead and its citation to the evidence overlay."""
            return json_result({"evidence_id": SourceQueue(self.workflow).promote(hit_id, note)})

        @workflow_tool
        def library_plan(ancestors_of: str | None = None, min_people: int = 5,
                         max_volumes_per_place: int = 8,
                         places: list[dict[str, str | None]] | None = None,
                         xref: str | None = None, discover_now: bool = False) -> str:
            """Queue book discovery by density, person and line, or explicit places.

            A place has country, state, and optional county. Only explicit lists of
            up to five places can use discover_now to search immediately.
            """
            return json_result(self.workflow.library_plan(
                ancestors_of, min_people, max_volumes_per_place,
                places=places, xref=xref, discover_now=discover_now))

        @workflow_tool
        def library_enqueue(volume_ids: list[int] | None = None,
                            all_candidates_above: float | None = None) -> str:
            """Queue selected volumes or candidates meeting a score threshold (default 0.6)."""
            return json_result(self.workflow.library_enqueue(volume_ids, all_candidates_above))

        @workflow_tool
        def library_rematch(volume_ids: list[int] | None = None) -> str:
            """Refresh matches after a tree reload without downloading or re-extracting pages."""
            return json_result(self.workflow.library_rematch(volume_ids))

        @workflow_tool
        def library_status() -> str:
            """Report local library volume, page, and mention counts."""
            return json_result(self.workflow.library_status())

        @workflow_tool
        def library_dedupe(dry_run: bool = False) -> str:
            """Find and consolidate duplicate scans; set dry_run to preview the changes."""
            return json_result(self.workflow.library_dedupe(dry_run=dry_run))

        @workflow_tool
        def library_search(query: str, state: str | None = None, county: str | None = None,
                           kind: str | None = None, limit: int = 50) -> str:
            """Search indexed library pages with an FTS expression and optional place filters."""
            return json_result(self.workflow.library_search(query, state, county, kind, limit))

        @workflow_tool
        def library_mentions(xref: str, limit: int = 50) -> str:
            """List ranked library mention matches for a tree person."""
            return json_result(self.workflow.library_mentions(xref, limit))

        @workflow_tool
        def library_promote(match_id: int | None = None, mention_id: int | None = None,
                            xref: str | None = None, note: str = "") -> str:
            """Promote a library match to evidence using match_id or mention_id and xref."""
            return json_result(self.workflow.library_promote(match_id, mention_id, xref, note))

        def validate_format(format: str) -> None:
            if format not in ("markdown", "json"):
                raise ValueError("Format must be 'markdown' or 'json'.")

        @workflow_tool
        def people_by_place(
            country: str | None = None, admin1: str | None = None, admin2: str | None = None,
            locality: str | None = None, near: tuple[float, float, float] | None = None,
            start: int | None = None, end: int | None = None, min_confidence: float = 0,
            include_inferred: bool = True, ancestors_of: str | None = None,
            sort: str = "confidence", limit: int = 50,
        ) -> str:
            """Find people by known or probable location; near is latitude, longitude, km."""
            return json_result(self.workflow.people_by_place(
                country, admin1, admin2, locality, near, start, end, min_confidence,
                include_inferred, ancestors_of, sort, limit,
            ))

        @workflow_tool
        def events_by_place(
            event_type: str | None = None, country: str | None = None, admin1: str | None = None,
            admin2: str | None = None, locality: str | None = None,
            near: tuple[float, float, float] | None = None, start: int | None = None,
            end: int | None = None, min_confidence: float = 0, ancestors_of: str | None = None,
            sort: str = "year", limit: int = 50,
        ) -> str:
            """Find documented life events by type, place/radius, and period."""
            return json_result(self.workflow.events_by_place(
                event_type, country, admin1, admin2, locality, near, start, end, min_confidence,
                ancestors_of, sort, limit,
            ))

        @workflow_tool
        def place_summary(ancestors_of: str = "", group: str = "country",
                          by: str = "century") -> str:
            """Count people and ancestor-years by region and period, direct versus inferred."""
            return json_result(self.workflow.place_summary(ancestors_of, group, by))

        @workflow_tool
        def probable_locations(xref: str) -> str:
            """Show documented and inferred presences for one person, in time order."""
            return json_result(self.workflow.probable_locations(xref))

        @workflow_tool
        def nearest_presence(xref: str, year: int) -> str:
            """Find the best dated location hypothesis for a year."""
            return json_result(self.workflow.nearest_presence(xref, year))

        @workflow_tool
        def rank_sources(xref: str) -> str:
            """Rank source coverage against a person's places and dates."""
            return json_result(self.workflow.rank_sources(xref))

        @workflow_tool
        def coverage_report(ancestors_of: str = "") -> str:
            """Show ancestor-years covered by each research source."""
            return json_result(self.workflow.coverage_report(ancestors_of))

        @workflow_tool
        def home_ranges(xref: str) -> str:
            """Show dated spatial home ranges, including uncertainty radii."""
            return json_result(self.workflow.home_ranges(xref))

        @workflow_tool
        def migrations(ancestors_of: str = "") -> str:
            """Find well-separated chronological home ranges for a line or tree."""
            return json_result(self.workflow.migrations(ancestors_of))

        @workflow_tool
        def neighbourhoods(start: int, end: int, radius_km: float = 25,
                           min_people: int = 3) -> str:
            """Find co-located families and neighbours in a period for FAN research."""
            return json_result(self.workflow.neighbourhoods(start, end, radius_km, min_people))

        @workflow_tool
        def verify_tree(
            name: str = "", generations: int = 12, grades: str = "",
            limit: int = 30, format: str = "markdown", record: bool = True,
        ) -> str:
            """Score relationships for research triage; record=False previews without saving.

            grades: comma-separated conflicted, doubtful, weak, moderate, strong (empty for all).
            format: markdown or json.
            """
            validate_format(format)
            scores = self.workflow.verify_tree(
                name=name, generations=generations, grades=csv(grades) or None, limit=limit,
                record=record,
            )
            return scores["markdown"] if format == "markdown" else json_result(scores)

        @workflow_tool
        def judge_person_fit(
            name: str = "", xref: str = "", tree: str = "", sources: str = "tree,evidence",
            records: list[dict] | None = None, external_hits: list[dict] | None = None,
            max_candidates: int = 25, votes: int = 1, record: bool = False,
        ) -> str:
            """Rank identity leads for a person and optionally save proposed assertions."""
            return json_result(self.workflow.judge_person_fit(
                name=name, xref=xref, tree=tree, sources=csv(sources), records=records or (),
                external_hits=external_hits or (), max_candidates=max_candidates,
                votes=votes, record=record,
            ))

        @workflow_tool
        def fit_review(task_id: int, tree: str = "", max_candidates: int = 25,
                       votes: int = 1) -> str:
            """Append ranked identity leads for a task to its notes."""
            workflow = self.workflow
            if tree and tree != workflow.tree_name:
                selected = self.forest.get_tree(tree) if self.forest is not None else None
                if selected is None:
                    raise ValueError(f"Unknown tree: {tree!r}")
                workflow = workflow.for_tree(selected, tree)
            return json_result(workflow.fit_review(task_id, max_candidates=max_candidates,
                                                   votes=votes))

        @workflow_tool
        def confidence_report(
            name: str = "", xref: str = "", generations: int = 30, format: str = "markdown",
        ) -> str:
            """Review grade counts by generation, anchors, frontier links, and recent trends."""
            validate_format(format)
            report = self.workflow.confidence_report(name=name, xref=xref, generations=generations)
            return report["markdown"] if format == "markdown" else json_result(report)

        @workflow_tool
        def graph_clusters(
            kinds: str = "", min_size: int = 3, place: str = "",
            decade: int | None = None, limit: int = 50,
        ) -> str:
            """Find graph clusters and FAN search keys in the GEDCOM and its research overlay.

            kinds: place_decade, shared_record, name_set, geo_neighbourhood (last is opt-in).
            """
            return json_result(self.workflow.graph_clusters(
                kinds=csv(kinds) or None, min_size=min_size, place=place,
                decade=decade, limit=limit,
            ))

        @workflow_tool
        def graph_anomalies(kinds: str = "", limit: int = 100) -> str:
            """Find possible identity, location, and co-citation anomalies.

            kinds: comma-separated name_set_duplicate, kin_place_gap, shared_record_split.
            """
            return json_result(self.workflow.graph_anomalies(kinds=csv(kinds) or None, limit=limit))

        @workflow_tool
        def person_support(name: str = "", xref: str = "", format: str = "json") -> str:
            """Review a person's support, relationships, and overlay as JSON or a Markdown brief."""
            validate_format(format)
            if format == "markdown":
                return self.workflow.research_brief(name=name, xref=xref)
            return json_result(self.workflow.person_support(name=name, xref=xref))

        @workflow_tool
        def cluster_records(
            mode: str, scope: str = "all", xref: str = "", surname: str = "", place: str = "",
            start: int | None = None, end: int | None = None, threshold: float | None = None,
            radius_km: float = 25,
        ) -> str:
            """Build identity or community research clusters for a tree snapshot."""
            return json_result(self.workflow.cluster_records(
                mode, scope, xref, surname, place, start, end, threshold, radius_km=radius_km,
            ))

        @workflow_tool
        def observation_matches(xref: str, limit: int = 25) -> str:
            """Rank source and overlay observations against this person's profile."""
            return json_result(self.workflow.observation_matches(xref, limit))

        @workflow_tool
        def cluster_tasks(sync: bool = True) -> str:
            """Find duplicate profiles and possible merged identities; optionally queue tasks."""
            return json_result(self.workflow.cluster_tasks(sync))

        @workflow_tool
        def family_groups(
            xref: str = "", surname: str = "", affinal_hops: int = 2,
            start: int | None = None, end: int | None = None, radius_km: float = 25,
        ) -> str:
            """Find local and marriage-linked families, candidate records and FAN search keys."""
            return json_result(self.workflow.family_groups(
                xref, surname, affinal_hops, start, end, radius_km=radius_km,
            ))

        @workflow_tool
        def ancestral_groups(xref: str, max_generations: int = 12) -> str:
            """Show ancestral surname groups, junctions, and candidate extensions for a person."""
            return json_result(self.workflow.ancestral_groups(xref, max_generations))

        @workflow_tool
        def tasks_sync(
            name: str = "", generations: int = 12, limit: int = 200, grades: str = "",
            kin_place_gap_limit: int = 150,
        ) -> str:
            """Queue research avenues and relationship checks, least confident first.

            grades: comma-separated conflicted, doubtful, weak, moderate, strong (empty for all).
            """
            return json_result(self.workflow.sync_tasks(
                name=name, generations=generations, limit=limit, grades=csv(grades) or None,
                kin_place_gap_limit=kin_place_gap_limit,
            ))

        @workflow_tool
        def task_list(
            status: str = "open", person: str = "", kind: str = "", origin: str = "",
            limit: int = 30,
        ) -> str:
            """List research tasks by status, person, kind, or origin."""
            return json_result(self.workflow.task_list(
                status=status, person=person, kind=kind, origin=origin, limit=limit,
            ))

        @workflow_tool
        def task_update(task_id: int, status: str, note: str = "", evidence_ids: str = "") -> str:
            """Update a research task with a status, note, or comma-separated evidence IDs."""
            return json_result(self.workflow.task_update(task_id, status, note, ids(evidence_ids)))

        @workflow_tool
        def evidence_add(
            kind: str, title: str, persons: str = "", url: str = "", system: str = "manual",
            external_id: str = "", date: str = "", place: str = "", text: str = "",
            snippet: str = "",
        ) -> str:
            """Save evidence in the overlay; persons is a comma-separated list of GEDCOM xrefs."""
            return json_result(self.workflow.evidence_add(
                kind, title, persons=csv(persons), url=url, system=system,
                external_id=external_id, date=date, place=place, text=text, snippet=snippet,
            ))

        @workflow_tool
        def evidence_search(
            query: str = "", person: str = "", system: str = "", kind: str = "", limit: int = 30,
        ) -> str:
            """Search saved evidence by text, person, system, or kind."""
            return json_result(self.workflow.evidence_search(
                query=query, person=person, system=system, kind=kind, limit=limit,
            ))

        @workflow_tool
        def external_lookup(
            system: str, name: str = "", xref: str = "", query: str = "", limit: int = 10,
            attach: bool = False,
        ) -> str:
            """Find leads in links, wikitree, loc, or nara; NARA results are never auto-saved."""
            return json_result(self.workflow.external_lookup(
                system, name=name, xref=xref, query=query, limit=limit, attach=attach,
            ))

        @workflow_tool
        def assertion_add(
            subject: str, predicate: str, obj: str, confidence: float,
            evidence_ids: str = "", note: str = "",
        ) -> str:
            """Record a claim; name_variant takes a recorded surname and source evidence IDs."""
            return json_result(self.workflow.assertion_add(
                subject, predicate, obj, confidence, ids(evidence_ids), note,
            ))

        @workflow_tool
        def assertion_update(assertion_id: int, status: str, note: str = "") -> str:
            """Set the review status of an existing claim."""
            return json_result(self.workflow.assertion_update(assertion_id, status, note))

        @workflow_tool
        def correction_add(
            person_xref: str, field: str, current: str, proposed: str, rationale: str,
            evidence_ids: str = "",
        ) -> str:
            """Propose a manual Ancestry correction with optional comma-separated evidence IDs."""
            return json_result(self.workflow.correction_add(
                person_xref, field, current, proposed, rationale, ids(evidence_ids),
            ))

        @workflow_tool
        def corrections_list(status: str = "open") -> str:
            """List proposed corrections by status."""
            return json_result(self.workflow.corrections_list(status=status))

        @workflow_tool
        def correction_update(correction_id: int, status: str, note: str = "") -> str:
            """Mark a proposed correction reviewed or manually applied in Ancestry."""
            return json_result(self.workflow.correction_update(correction_id, status, note))

        @workflow_tool
        def research_brief(name: str = "", xref: str = "") -> str:
            """Start a research session with a person's summary, leads, and suggested next steps."""
            return self.workflow.research_brief(name=name, xref=xref)

        @workflow_tool
        def snapshot_register() -> str:
            """Register the current GEDCOM snapshot; repeat calls reuse the same snapshot."""
            return json_result(self.workflow.register_snapshot())

    def _register_forest_tools(self, app) -> None:
        forest = self.forest
        cross_matcher = self.cross_matcher
        importer = self.importer

        if forest:
            @app.tool()
            def forest_list() -> str:
                """List all loaded family trees with person and family counts."""
                return forest.get_summary()

            @app.tool()
            def forest_search(query: str, tree_name: str = "") -> str:
                """Search for persons across all trees (or a specific tree)."""
                if tree_name:
                    qp = forest.find_person(query, tree_name=tree_name)
                    if qp:
                        return json.dumps(qp.to_dict(), indent=2)
                    return f"No person matching '{query}' in tree '{tree_name}'."
                results = forest.search_all(query)
                if not results:
                    return f"No persons found matching: {query}"
                lines = [f"Found {len(results)} persons across {len(forest)} trees:"]
                for qp in results[:30]:
                    lines.append(f"  {qp.display}")
                return "\n".join(lines)

        if cross_matcher and forest:
            @app.tool()
            def match_scan(tree_a: str, tree_b: str, min_score: float = 0.6) -> str:
                """Use heuristics to find potential person matches between two trees."""
                candidates = cross_matcher.scan(tree_a, tree_b, min_score=min_score)
                if not candidates:
                    return (f"No matches found between '{tree_a}' and '{tree_b}' "
                            f"above {min_score:.0%}.")
                lines = [f"Found {len(candidates)} match candidates:"]
                for c in candidates[:20]:
                    lines.append(f"  {c.display}")
                return "\n".join(lines)

            @app.tool()
            def match_confirm(xref_a: str, xref_b: str) -> str:
                """Confirm a match between qualified xrefs as a same_as triple."""
                ts = self.triple_store
                if not ts:
                    return "Triple store not configured."
                ts.add(
                    subject=xref_a, predicate="same_as",
                    obj=xref_b, confidence=1.0, source="mcp_confirmed",
                )
                ts.remove(subject=xref_a, predicate="possible_match", obj=xref_b)
                return f"Confirmed: {xref_a} = {xref_b}"

        if importer and forest:
            @app.tool()
            def import_gedcom(path: str, name: str = "") -> str:
                """Check and import a GEDCOM file, returning the status and any issues."""
                result = importer.import_file(path, name=name or None)
                if self.workflow is not None and result.status != "rejected":
                    imported = self.workflow.for_tree(
                        forest.get_tree(result.tree_name), result.tree_name,
                    )
                    imported.register_snapshot()
                    if result.tree_name == self.workflow.tree_name:
                        self.workflow = imported
                return result.display

            @app.tool()
            def export_gedcom(tree_name: str, path: str = "") -> str:
                """Export a tree back to GEDCOM format."""
                if not path:
                    path = f"data/{tree_name}_export.ged"
                try:
                    output = importer.export_gedcom(tree_name, path)
                    return f"Exported to {output}"
                except ValueError as e:
                    return str(e)


def main():
    parser = argparse.ArgumentParser(description="Genealogy MCP server")
    parser.add_argument(
        "--transport", choices=["stdio", "http"], default="stdio"
    )
    parser.add_argument("--config", default=None, help="Config file path")
    parser.add_argument("--bus", default="", help="Bus HTTP URL for Store review tools")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    config = load_config(args.config)

    from khonliang.training import FeedbackStore, HeuristicPool
    from genealogy_agent.forest import load_forest_from_config
    from genealogy_agent.cross_matcher import CrossMatcher
    from genealogy_agent.importer import GedcomImporter
    from genealogy_agent.personalities import create_genealogy_registry

    forest = load_forest_from_config(config)
    tree = forest.default_tree
    tree_name = forest.default_name
    if tree is None or tree_name is None:
        parser.error("No tree configured; set app.gedcom or app.gedcoms.")
    workflow = ResearchWorkflow.from_config(config, tree, tree_name=tree_name, forest=forest)
    workflow.register_snapshot()

    knowledge_db = config["app"].get("knowledge_db", "data/knowledge.db")
    store = KnowledgeStore(knowledge_db)
    triples = TripleStore(knowledge_db)
    board = Blackboard()

    # Training components
    feedback_store = None
    heuristic_pool = None
    personality_registry = None
    if config.get("training", {}).get("feedback_enabled", True):
        feedback_store = FeedbackStore(db_path=knowledge_db)
    if config.get("training", {}).get("heuristics_enabled", True):
        heuristic_pool = HeuristicPool(db_path=knowledge_db)
    if config.get("personalities", {}).get("enabled", True):
        personality_registry = create_genealogy_registry()

    # Multi-tree components
    cross_matcher = CrossMatcher(forest, workflow.store)
    importer = GedcomImporter(forest, cross_matcher=cross_matcher)

    server = GenealogyMCPServer(
        tree=tree,
        knowledge_store=store,
        triple_store=triples,
        blackboard=board,
        feedback_store=feedback_store,
        heuristic_pool=heuristic_pool,
        personality_registry=personality_registry,
        forest=forest,
        cross_matcher=cross_matcher,
        importer=importer,
        workflow=workflow,
        bus_url=args.bus,
    )

    app = server.create_app()

    if args.transport == "stdio":
        logger.info("Starting genealogy MCP server (stdio)")
        app.run(transport="stdio")
    else:
        logger.info(f"Starting genealogy MCP server (http://{args.host}:{args.port})")
        app.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
