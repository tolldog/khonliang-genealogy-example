"""Expose local GEDCOM queries and research planning on the khonliang bus."""

import asyncio
import functools
import logging
import os
import sqlite3
from pathlib import Path
from threading import Lock

from khonliang_bus import BaseAgent, Skill, Welcome, WelcomeEntryPoint, handler

from genealogy_agent.config import load_config
from genealogy_agent.evidence_store import _PREDICATES
from genealogy_agent.fit_judge import FitJudge
from genealogy_agent.forest import TreeForest, load_forest_from_config
from genealogy_agent.gedcom_parser import GedcomTree, Person
from genealogy_agent.queries import migration_timeline, person_card, resolve_person
from genealogy_agent.review import OWNER, verdict_tree
from genealogy_agent.review import error as review_error
from genealogy_agent.source_queue import SourceQueue, SourceWorker
from genealogy_agent.tree_analysis import TreeAnalyzer
from genealogy_agent.workflow import ResearchWorkflow

log = logging.getLogger(__name__)


def _source_worker_done(task: asyncio.Task) -> None:
    if not task.cancelled():
        error = task.exception()
        if error is None:
            log.error("Background source queue stopped unexpectedly")
        else:
            log.error("Background source queue stopped", exc_info=error)


def _text(description: str, **schema) -> dict:
    return {"type": "string", "description": description, **schema}


def _integer(default: int, description: str) -> dict:
    return {"type": "integer", "description": description, "default": default, "minimum": 0}


def _list(description: str, item_type: str = "string") -> dict:
    return {
        "description": f"{description} Accepts an array or a comma-separated string.",
        "anyOf": [{"type": "array", "items": {"type": item_type}}, {"type": "string"}],
    }


def _records(description: str) -> dict:
    return {"type": "array", "items": {"type": "object"}, "description": description}


def _required_id(description: str) -> dict:
    return {"type": "integer", "description": description, "minimum": 1, "required": True}


def _boolean(default: bool, description: str) -> dict:
    return {"type": "boolean", "description": description, "default": default}


def _threaded(fn=None, *, workflow=False):
    """Run a synchronous handler body in a worker thread.

    Tree and planner work can take seconds on large trees; running it on the event loop
    starves the bus websocket keepalive and the agent gets disconnected under load.
    """
    if fn is None:
        return functools.partial(_threaded, workflow=workflow)

    @functools.wraps(fn)
    async def wrapper(self, args: dict) -> dict:
        if workflow:
            context = await self._workflow(args)
            return await asyncio.to_thread(fn, self, args, context)
        return await asyncio.to_thread(fn, self, args)

    return wrapper


def _get_text(args: dict, key: str, default: str = "") -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string.")
    return value.strip()


def _get_integer(args: dict, key: str, default: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{key} must be a nonnegative integer.")
    return value


def _get_boolean(args: dict, key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean.")
    return value


def _get_list(args: dict, key: str, item_type: type = str) -> list | None:
    if key not in args:
        return None
    value = args[key]
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        if item_type is str:
            return items
        try:
            value = [int(item) for item in items]
        except ValueError:
            value = None
    if isinstance(value, list):
        if item_type is str and all(isinstance(item, str) for item in value):
            return value
        if item_type is int and all(type(item) is int and item > 0 for item in value):
            return value
    label = "strings" if item_type is str else "positive integers"
    raise ValueError(f"{key} must be a list of {label} or a comma-separated string.")


def _get_record_list(args: dict, key: str) -> list[dict]:
    value = args.get(key, [])
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError(f"{key} must be an array of record objects.")
    return value


def _get_id(args: dict, key: str) -> int:
    value = _get_integer(args, key, 0)
    if not value:
        raise ValueError(f"{key} must be a positive integer.")
    return value


def _counts(tree: GedcomTree) -> dict:
    return {
        "persons": len(tree.persons), "families": len(tree.families), "sources": len(tree.sources),
    }


_TREE = dict(tree=_text("Name of a configured tree; omit to use the default tree."))
_YEAR_PLACE = {"type": "integer", "minimum": 0, "required": True}
_XREF_PLACE = dict(**_TREE, xref=_text("Person GEDCOM xref or name.", required=True))
_ANCESTOR_PLACE = dict(**_TREE, ancestors_of=_text("Scope to ancestors of this name or xref."))
_QUERY_PLACE = dict(
    **_ANCESTOR_PLACE,
    country=_text("Country name or ISO code."), admin1=_text("State or province."),
    admin2=_text("County or equivalent."), locality=_text("City or locality."),
    start={"type": "integer", "minimum": 0}, end={"type": "integer", "minimum": 0},
    near={"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3,
          "description": "Latitude, longitude, and radius in km."},
    min_confidence={"type": "number", "minimum": 0, "maximum": 1},
    sort=_text("Sort by confidence, year, or grade."), limit=_integer(50, "Result limit."),
)
_PERSON = dict(
    **_TREE,
    name=_text("Person's name; use xref when names are ambiguous."),
    xref=_text("Exact GEDCOM person ID, such as @I1@; takes precedence over name."),
)
_SOURCE_SUBJECT = dict(
    **_TREE, person=_text("GEDCOM person ID."),
    task_id=_integer(0, "Research task ID."),
)
_SOURCE_PLAN = dict(**_SOURCE_SUBJECT, sources=_list("Source IDs to consider."))
_GENERATIONS = _integer(12, "Maximum generations back when a root is specified.")
_LIMIT = _integer(50, "Maximum results to return.")
_EVIDENCE_IDS = _list("IDs of supporting evidence.", "integer")
_NOTE = _text("Research note.")
_TASK_STATUSES = ["open", "in_progress", "blocked", "done", "wontfix"]
_ASSERTION_STATUSES = ["proposed", "supported", "refuted", "confirmed", "needs_review"]
_CORRECTION_STATUSES = ["open", "approved", "applied_in_ancestry", "rejected"]
_EVIDENCE_TEXT = {
    "url": _text("URL for the source."),
    "system": _text("System or site providing the source."),
    "external_id": _text("Record ID in the source system."),
    "date": _text("Date recorded by the source."),
    "place": _text("Place recorded by the source."),
    "text": _text("Source text or transcription."),
    "snippet": _text("Short excerpt or summary."),
}


class GenealogyAgent(BaseAgent):
    """Research GEDCOM trees and maintain an overlay without changing the exports."""

    agent_type = "genealogy"
    module_name = "genealogy_agent.bus_agent"
    WELCOME = Welcome(
        role="Genealogy research over local GEDCOM family trees",
        mission="Trace family history and prioritize concrete next steps from recorded evidence.",
        entry_points=(
            WelcomeEntryPoint("research_brief", "Start a research session for a person."),
            WelcomeEntryPoint("verify_tree", "Assess which relationships need stronger evidence."),
            WelcomeEntryPoint("confidence_report", "See confidence, anchors, and progress."),
            WelcomeEntryPoint("task_list", "Find open research tasks to pick up."),
            WelcomeEntryPoint("research_avenues", "Find evidence gaps and records to search next."),
            WelcomeEntryPoint("surname_lines", "Find paternal surname lines and search keys."),
        ),
    )

    def __init__(self, agent_id: str, bus_url: str, config_path: str = ""):
        super().__init__(agent_id, bus_url, config_path)
        self._config = load_config(config_path or None)
        self._config_dir = Path(
            config_path or os.environ.get("CONFIG_FILE", "config.yaml")
        ).absolute().parent
        self._forest: TreeForest | None = None
        self._forest_lock = Lock()
        self._workflows: dict[str, ResearchWorkflow] = {}
        self._workflow_lock = asyncio.Lock()
        self._review_publish_lock = asyncio.Lock()

    async def start(self) -> None:
        config = self._config.get("source_queue", {})
        task = None
        visualizer = None
        try:
            if config.get("enabled", False):
                workflow = await self._workflow({})
                local_judge = FitJudge.from_config(
                    {"ollama": self._config.get("ollama", {})}, workflow.store,
                )

                def workflow_for_source(tree_name):
                    selected = workflow.for_tree(self._select_tree(tree_name), tree_name)
                    selected.fit_judge = local_judge
                    return selected

                worker = SourceWorker(
                    workflow.store, stale_s=config.get("stale_minutes", 5) * 60,
                    workflow_for=workflow_for_source,
                )
                task = asyncio.create_task(worker.run(), name="genealogy-source-queue")
                task.add_done_callback(_source_worker_done)

            if self._config.get("visualizer", {}).get("enabled", False):
                from genealogy_agent.spacetime_server import start_visualizer

                loop = asyncio.get_running_loop()

                def current_workflow():
                    return asyncio.run_coroutine_threadsafe(self._workflow({}), loop).result()

                try:
                    visualizer = start_visualizer(current_workflow, self._config)
                except OSError:
                    log.exception("Space-time visualizer failed to start; continuing without it")

            await super().start()
        finally:
            if task is not None:
                task.cancel()
            try:
                if visualizer is not None:
                    await asyncio.to_thread(visualizer.shutdown)
            finally:
                if visualizer is not None:
                    visualizer.server_close()
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)

    def register_skills(self) -> list[Skill]:
        specs = [
            ("tree_summary", "Summarize people, families, and sources in a tree.", _TREE),
            ("tree_search", "Find people by name, place, date, or occupation.", dict(
                **_TREE,
                query=_text("Text to match against records.", required=True, minLength=1),
                limit=_integer(25, "Maximum people to return."),
            )),
            ("tree_person", "Show a person's record and immediate family.", _PERSON),
            ("judge_person_fit", "Rank candidate records as identity leads, not confirmations.",
             dict(**_PERSON, sources=_list("Candidate sources; defaults to tree and evidence."),
                  records=_records("Ad-hoc candidate records."),
                  external_hits=_records("Previously retrieved external hits."),
                  max_candidates=_integer(25, "Maximum candidates to judge."),
                  votes=_integer(1, "Judgments per candidate."),
                  record=_boolean(False, "Save high-scoring leads as proposed assertions."))),
            ("fit_review", "Append ranked identity leads for a task to its notes.",
             dict(**_TREE, task_id=_required_id("Task to review."),
                  max_candidates=_integer(25, "Maximum candidates to judge."),
                  votes=_integer(1, "Judgments per candidate."))),
            ("review_publish_pending", "Publish open proposals to the Store review queue.", dict(
                **_TREE, kinds=_list("Review kinds to publish."),
                limit=_integer(100, "Maximum proposals to publish."),
            )),
            ("review_apply", "Apply a verdict delivered by the Store review queue.", {
                "verdict": {"type": "object", "required": True},
            }),
            ("review_reverse", "Restore a proposal's state before an applied verdict.", {
                "item_id": _text("Review item ID.", required=True),
                "verdict_id": _text("Original review verdict ID.", required=True),
                "reviewer": _text("Reviewer recording the reversal.", required=True),
                "note": _NOTE,
            }),
            ("tree_ancestors", "List ancestors with their distance from the root.", dict(
                **_PERSON, generations=_integer(4, "Maximum generations back."),
            )),
            ("tree_descendants", "List descendants of a person.", dict(
                **_PERSON, generations=_integer(3, "Maximum generations forward."),
            )),
            ("tree_migration", "Trace birth and death locations across an ancestral line.", dict(
                **_PERSON, generations=_integer(10, "Maximum generations back."),
            )),
            ("tree_gaps", "Count and summarize missing data and anomalies.", dict(
                **_TREE, name=_text("Optional name to scope the dead-end lines."),
            )),
            ("research_avenues", "Rank research leads with record sets and search queries.", dict(
                **_PERSON,
                generations=_integer(12, "Maximum generations back when a root is specified."),
                kinds=_list(
                    "Filter by kind: conflict, immigrant, dead_end, census_gap, "
                    "unsourced_vital, missing_vital, or surname_line. Omit to include all kinds."
                ),
                limit=_integer(25, "Maximum avenues to return."),
                format=_text("Also include a Markdown report if requested.",
                             default="json", enum=["json", "markdown"]),
            )),
            ("surname_lines", "Trace paternal surname spellings and dead ends.", dict(
                **_PERSON, generations=_GENERATIONS,
            )),
            ("lines_for", "Find paternal surname lines feeding one person's ancestry.", dict(
                **_TREE, xref=_text("Person's GEDCOM xref.", required=True),
                max_generations=_GENERATIONS,
            )),
            ("forest_list", "List configured trees and their record counts.", _TREE),
            ("reload", "Re-read GEDCOM files and register their snapshots.", _TREE),
            ("verify_tree", "Score relationships; use record=false to skip saving scores.", dict(
                **_PERSON,
                generations=_GENERATIONS,
                grades=_list("Filter by grade: strong, moderate, weak, doubtful, or conflicted."),
                limit=_LIMIT,
                record=_boolean(True, "Save the verification run to the overlay."),
            )),
            ("confidence_report", "Show confidence, anchors, and recorded trends.", dict(
                **_PERSON,
                generations=_integer(30, "Maximum generations back when a root is specified."),
            )),
            ("people_by_place", "Filter people by known or probable location.", dict(
                **_QUERY_PLACE, include_inferred=_boolean(True, "Include inferred locations."),
            )),
            ("events_by_place", "Filter documented life events by place and time.", dict(
                **_QUERY_PLACE, event_type=_text("Event type, e.g. census or baptism."),
            )),
            ("probable_locations", "Show probable locations for a person.", _XREF_PLACE),
            ("nearest_presence", "Find the closest presence to a year.",
             dict(**_XREF_PLACE, year=_YEAR_PLACE)),
            ("home_ranges", "Show home ranges for a person.", _XREF_PLACE),
            ("rank_sources", "Rank sources by location and era.", _XREF_PLACE),
            ("place_summary", "Count people and ancestor-years by place.", dict(
                **_ANCESTOR_PLACE, group=_text("Region level."), by=_text("Time bucket."),
            )),
            ("coverage_report", "Report ancestor-years each source covers.", _ANCESTOR_PLACE),
            ("migrations", "Find migrations between home ranges.", _ANCESTOR_PLACE),
            ("neighbourhoods", "Find co-located families in a time period.", dict(
                **_TREE, start=_YEAR_PLACE, end=_YEAR_PLACE,
                radius_km={"type": "number", "minimum": 0},
                min_people=_integer(3, "Minimum number of neighbours."),
            )),
            ("graph_clusters", "Find place, record, and name clusters with FAN search keys.", dict(
                **_TREE,
                kinds=_list("Kinds: place_decade, shared_record, name_set, geo_neighbourhood."),
                min_size=_integer(3, "Minimum number of people in each cluster."),
                place=_text("Optional county or region filter."),
                decade={"type": "integer", "minimum": 0, "description": "Optional decade filter."},
                limit=_integer(50, "Maximum clusters to return."),
            )),
            ("graph_anomalies", "Find possible identity, location, and record anomalies.", dict(
                **_TREE,
                kinds=_list("Filter by name_set_duplicate, kin_place_gap, or shared_record_split."),
                limit=_integer(100, "Maximum anomalies to return."),
            )),
            ("person_support", "Show evidence, relationship scores, and tasks for a person.",
             _PERSON),
            ("cluster_records", "Rebuild identity or community research clusters.", dict(
                **_TREE, mode=_text("Identity or community.", required=True,
                                   enum=["identity", "community"]),
                scope=_text("Cluster scope.", default="all",
                            enum=["all", "person", "surname_line", "place"]),
                xref=_text("GEDCOM person ID."), surname=_text("Surname line."),
                place=_text("Place to scope to."), start=_integer(0, "First year."),
                end=_integer(0, "Last year."),
                threshold={"type": "number", "minimum": 0, "maximum": 1},
                radius_km=_integer(25, "Maximum distance in km for a community link."),
            )),
            ("observation_matches", "Pre-rank candidate records against a person.", dict(
                **_TREE, xref=_text("GEDCOM person ID.", required=True),
                limit=_integer(25, "Maximum ranked candidates."),
            )),
            ("cluster_tasks", "Find or queue duplicate profile and merged identity tasks.", dict(
                **_TREE, sync=_boolean(True, "Queue tasks instead of a read-only preview."),
            )),
            ("family_groups", "Find local and marriage-linked family groups.", dict(
                **_TREE, xref=_text("GEDCOM person ID."), surname=_text("Surname line."),
                affinal_hops=_integer(2, "Maximum number of steps into spouses' birth lines."),
                radius_km=_integer(25, "Maximum distance in km for a community link."),
                start=_integer(0, "First year."), end=_integer(0, "Last year."),
            )),
            ("ancestral_groups", "Find ancestral surname groups and candidate extensions.", dict(
                **_TREE, xref=_text("GEDCOM person ID.", required=True),
                max_generations=_integer(12, "Maximum generations back."),
            )),
            ("tasks_sync", "Generate or refresh research tasks without resetting status.", dict(
                **_PERSON,
                generations=_GENERATIONS,
                limit=_integer(200, "Maximum leads per verification kind or avenues overall."),
                kin_place_gap_limit=_integer(150, "Maximum kin location gaps to queue per sync."),
                include_verifier=_boolean(True, "Include relationship and graph verification."),
                grades=_list("Verification grades to queue; omit to include all grades."),
            )),
            ("task_list", "List research tasks by status, person, kind, or origin.", dict(
                **_TREE,
                status=_text("Task status; use an empty string for all.",
                             default="open", enum=["", *_TASK_STATUSES]),
                person=_text("Person's name or GEDCOM xref."),
                kind=_text("Task kind."),
                origin=_text("Task origin."),
                limit=_LIMIT,
            )),
            ("task_update", "Change a task's status and optionally add a note or evidence.", dict(
                **_TREE,
                task_id=_required_id("Research task ID."),
                status=_text("New task status.", required=True, enum=_TASK_STATUSES),
                note=_NOTE,
                evidence_ids=_EVIDENCE_IDS,
            )),
            ("evidence_add", "Save a source and optionally link it to people.", dict(
                **_TREE,
                kind=_text(
                    "Evidence category.", required=True,
                    enum=["record", "newspaper", "grave", "tree_profile", "catalog",
                          "document", "note"],
                ),
                title=_text("Title of the source or note.", required=True),
                persons=_list("Names or GEDCOM xrefs of people linked to the source."),
                **_EVIDENCE_TEXT,
                metadata={"type": "object", "description": "Additional source metadata."},
            )),
            ("evidence_search", "Search stored evidence.", dict(
                **_TREE,
                query=_text("Text to match against evidence."),
                person=_text("Person's name or GEDCOM xref."),
                system=_text("System or site providing the source."),
                kind=_text("Evidence category."),
                limit=_LIMIT,
            )),
            ("external_lookup", "Find deep links or search external genealogy sources.", dict(
                **_PERSON,
                system=_text("Source to query.", required=True,
                             enum=["links", "wikitree", "loc", "nara"]),
                query=_text("Explicit search query; otherwise derive it from the person."),
                limit=_integer(10, "Maximum hits to return."),
                attach=_boolean(False, "Save results for the person where supported."),
            )),
            ("assertion_add", "Add a proposed claim about a person to the overlay.", dict(
                **_TREE,
                subject=_text("Subject's name or GEDCOM xref.", required=True),
                predicate=_text("Assertion predicate.", required=True, enum=sorted(_PREDICATES)),
                obj=_text("Value of the claim.", required=True),
                confidence={"type": "number", "description": "Confidence in the claim.",
                            "required": True},
                evidence_ids=_EVIDENCE_IDS,
                note=_NOTE,
            )),
            ("assertion_update", "Set the review status of an assertion.", dict(
                **_TREE,
                assertion_id=_required_id("Assertion ID."),
                status=_text("New assertion status.", required=True, enum=_ASSERTION_STATUSES),
                note=_NOTE,
            )),
            ("correction_add", "Queue a proposed manual correction to the Ancestry tree.", dict(
                **_TREE,
                person_xref=_text("Exact GEDCOM xref of the person.", required=True),
                field=_text("Name of the field to correct.", required=True),
                current=_text("Current value in Ancestry.", required=True),
                proposed=_text("Proposed replacement value.", required=True),
                rationale=_text("Why the correction is needed.", required=True),
                evidence_ids=_EVIDENCE_IDS,
            )),
            ("corrections_list", "List proposed Ancestry corrections.", dict(
                **_TREE,
                status=_text("Correction status; use an empty string for all.",
                             default="open", enum=["", *_CORRECTION_STATUSES]),
            )),
            ("correction_update", "Update approval or manual application status.", dict(
                **_TREE,
                correction_id=_required_id("Correction ID."),
                status=_text("New correction status.", required=True, enum=_CORRECTION_STATUSES),
                note=_NOTE,
            )),
            ("research_brief", "Prepare a Markdown research brief for a person.", _PERSON),
            ("snapshot_register", "Register the current GEDCOM export in the overlay.", _TREE),
            ("source_plan", "Preview historical archive searches.", _SOURCE_PLAN),
            ("source_enqueue", "Queue archive searches for a person, task, or open tasks.",
             dict(**_SOURCE_PLAN, kinds=_list("Open task kinds."), limit=_LIMIT)),
            ("source_queue_status", "Show queue counts and source budgets.", _TREE),
            ("source_hits", "List archive leads and manual links.", dict(
                **_SOURCE_SUBJECT, search_id=_integer(0, "Search ID."), limit=_LIMIT)),
            ("source_hit_promote", "Add an archive lead to evidence.", dict(
                **_TREE, hit_id=_required_id("Lead ID."), note=_NOTE)),
            ("library_plan", "Queue discovery of public-domain-era books.", dict(
                **_ANCESTOR_PLACE,
                min_people=_integer(5, "Minimum distinct people.") | {"minimum": 1},
                max_volumes_per_place=_integer(8, "Volumes per place.") | {"minimum": 1},
                places=_records("Explicit places with country, state, and optional county."),
                xref=_text("Person name or xref; include places for this person and their lines."),
                discover_now=_boolean(False, "Search now for up to five explicit places."),
            )),
            ("library_enqueue", "Queue selected volumes or candidates meeting a threshold.", dict(
                **_TREE, volume_ids=_list("Positive library volume IDs.", "integer"),
                all_candidates_above={"type": "number", "minimum": 0, "maximum": 1,
                                      "description": "Defaults to 0.6 if no IDs are supplied."},
            )),
            ("library_rematch", "Refresh matches for a reloaded tree without downloading.", dict(
                **_TREE, volume_ids=_list("Positive volume IDs; omit to rematch all.", "integer"),
            )),
            ("library_status", "Report local library counts.", _TREE),
            (
                "library_dedupe",
                "Find duplicate library scans and keep one copy.",
                {**_TREE, "dry_run": _boolean(False, "Preview without applying changes.")},
            ),
            ("library_search", "Search indexed library pages.", dict(
                **_TREE, query=_text("FTS search expression.", required=True),
                state=_text("Filter by state."), county=_text("Filter by county."),
                kind=_text("Filter by publication kind."),
                limit=_integer(50, "Maximum pages.") | {"minimum": 1},
            )),
            ("library_mentions", "List ranked library mentions for a tree person.", dict(
                **_XREF_PLACE, limit=_integer(50, "Maximum matches.") | {"minimum": 1},
            )),
            ("library_promote", "Promote a library match to evidence.", dict(
                **_TREE, match_id={"type": "integer", "minimum": 1},
                mention_id={"type": "integer", "minimum": 1},
                xref=_text("Person GEDCOM xref or name; required with mention_id."), note=_NOTE,
            )),
        ]
        mutating = {
            "reload", "verify_tree", "tasks_sync", "task_update", "evidence_add", "external_lookup",
            "assertion_add", "assertion_update", "correction_add", "correction_update",
            "snapshot_register", "source_enqueue", "source_hit_promote",
            "cluster_records", "cluster_tasks", "fit_review",
            "library_plan", "library_enqueue", "library_rematch", "library_promote", "library_dedupe",
            "review_publish_pending", "review_apply", "review_reverse",
        }
        long_running = {
            "verify_tree", "tasks_sync", "external_lookup", "confidence_report", "research_avenues",
            "graph_clusters", "graph_anomalies", "surname_lines", "lines_for",
            "people_by_place", "events_by_place", "probable_locations", "nearest_presence",
            "home_ranges", "migrations", "neighbourhoods", "place_summary", "rank_sources",
            "coverage_report",
            "cluster_records", "cluster_tasks", "observation_matches", "family_groups",
            "ancestral_groups", "library_plan", "library_dedupe", "review_publish_pending",
        }
        skills = []
        for name, description, parameters in specs:
            metadata: dict = {"read_only": name not in mutating}
            if name == "verify_tree":
                # The bus metadata is static; with default arguments this skill writes.
                metadata["read_only_when"] = {"record": False}
            elif name == "cluster_tasks":
                metadata["read_only_when"] = {"sync": False}
            elif name == "library_dedupe":
                metadata["read_only_when"] = {"dry_run": True}
            skills.append(Skill(
                name, description, parameters, metadata=metadata, strict_args=True,
                default_timeout_s=120 if name in long_running else None,
            ))
        return skills

    def _load_forest(self) -> TreeForest:
        app = self._config["app"]
        if app.get("gedcoms"):
            paths = {
                name: str(self._config_dir / path) for name, path in app["gedcoms"].items()
            }
            app = {**app, "gedcoms": paths}
        elif app.get("gedcom"):
            app = {**app, "gedcom": str(self._config_dir / app["gedcom"])}
        return load_forest_from_config({**self._config, "app": app})

    @property
    def _trees(self) -> TreeForest:
        if self._forest is None:
            with self._forest_lock:
                if self._forest is None:
                    self._forest = self._load_forest()
        return self._forest

    def _reload_forest(self, name: str) -> bool:
        """Reload under the same lock as the lazy loader; return whether all trees changed."""
        with self._forest_lock:
            if not name or self._forest is None:
                self._forest = self._load_forest()
                return True
            self._forest.load(name, self._select_tree(name).source_file)
            return False

    def _select_tree(self, name: str) -> GedcomTree:
        forest = self._trees
        if name:
            tree = forest.get_tree(name)
            if tree is None:
                available = ", ".join(forest.tree_names) or "none"
                raise LookupError(f"Tree {name!r} not found. Available trees: {available}.")
            return tree
        tree = forest.default_tree
        if tree is None:
            raise LookupError("No tree configured; set app.gedcom or app.gedcoms.")
        return tree

    async def _workflow_for(self, name: str) -> ResearchWorkflow:
        """Get or create a workflow while holding the workflow lock."""
        if self._forest is None:
            await asyncio.to_thread(lambda: self._trees)
        tree = self._select_tree(name)
        tree_name = name or self._trees.default_name
        workflow = self._workflows.get(tree_name)
        if workflow is None:
            existing = next(iter(self._workflows.values()), None)
            if existing is not None:
                workflow = existing.for_tree(tree, tree_name)
            else:
                workflow = await asyncio.to_thread(
                    ResearchWorkflow.from_config, self._config, tree, tree_name, forest=self._trees,
                )
            self._workflows[tree_name] = workflow
        return workflow

    async def _workflow(self, args: dict) -> ResearchWorkflow:
        async with self._workflow_lock:
            return await self._workflow_for(_get_text(args, "tree"))

    def _select_person(self, args: dict) -> tuple[GedcomTree, Person]:
        tree = self._select_tree(_get_text(args, "tree"))
        return tree, resolve_person(tree, _get_text(args, "name"), _get_text(args, "xref"))

    def _list_trees(self, name: str) -> list[dict]:
        forest = self._trees
        names = [name] if name else forest.tree_names
        return [
            {
                "name": key,
                "is_default": key == forest.default_name,
                **_counts(self._select_tree(key)),
            }
            for key in names
        ]

    @handler("tree_summary")
    @_threaded
    def tree_summary(self, args: dict) -> dict:
        tree = self._select_tree(_get_text(args, "tree"))
        return {"summary": tree.get_summary(), **_counts(tree)}

    @handler("tree_search")
    @_threaded
    def tree_search(self, args: dict) -> dict:
        query = _get_text(args, "query")
        if not query:
            raise ValueError("Provide a non-empty search query.")
        limit = _get_integer(args, "limit", 25)
        tree = self._select_tree(_get_text(args, "tree"))
        people = [p.to_dict() for p in tree.search_persons(query)[:limit]]
        return {"count": len(people), "people": people}

    @handler("tree_person")
    @_threaded
    def tree_person(self, args: dict) -> dict:
        tree, person = self._select_person(args)
        return person_card(tree, person)

    @handler("tree_ancestors")
    @_threaded
    def tree_ancestors(self, args: dict) -> dict:
        generations = _get_integer(args, "generations", 4)
        tree, person = self._select_person(args)
        if hasattr(tree, "get_ancestor_generations"):
            ancestors = [
                {**ancestor.to_dict(), "generation": generation}
                for generation, ancestor in tree.get_ancestor_generations(person.xref, generations)
            ]
        else:
            ancestors = [p.to_dict() for p in tree.get_ancestors(person.xref, generations)]
        return {"root": person.full_name, "ancestors": ancestors}

    @handler("tree_descendants")
    @_threaded
    def tree_descendants(self, args: dict) -> dict:
        generations = _get_integer(args, "generations", 3)
        tree, person = self._select_person(args)
        descendants = tree.get_descendants(person.xref, generations)
        return {"root": person.full_name, "descendants": [p.to_dict() for p in descendants]}

    @handler("tree_migration")
    @_threaded
    def tree_migration(self, args: dict) -> dict:
        generations = _get_integer(args, "generations", 10)
        tree, person = self._select_person(args)
        timeline = migration_timeline(tree, person, generations)
        return {"root": person.full_name, "timeline": timeline}

    @handler("tree_gaps")
    @_threaded
    def tree_gaps(self, args: dict) -> dict:
        name = _get_text(args, "name")
        tree = self._select_tree(_get_text(args, "tree"))
        analyzer = TreeAnalyzer(tree)
        if name:
            resolve_person(tree, name=name)
            dead_ends = analyzer.find_dead_ends_for(name)
        else:
            dead_ends = analyzer.find_dead_ends()
        anomalies = analyzer.find_date_anomalies()
        counts = {
            "dead_ends": len(dead_ends),
            "date_anomalies": len(anomalies),
            "missing_data": len(analyzer.find_missing_data()),
            "incomplete_families": len(analyzer.find_incomplete_families()),
        }
        lines = [
            "=== Tree Analysis ===",
            f"Total persons: {len(tree.persons)}",
            f"Total families: {len(tree.families)}",
            f"\nDead-end lines: {counts['dead_ends']}",
        ]
        lines.extend(f"  - {gap.description}" for gap in dead_ends[:10])
        if anomalies:
            lines.append(f"\nDate anomalies: {counts['date_anomalies']}")
            lines.extend(f"  [{gap.severity}] {gap.description}" for gap in anomalies[:10])
        lines.extend([
            f"\nMissing data: {counts['missing_data']} persons",
            f"Incomplete families: {counts['incomplete_families']}",
        ])
        return {"summary": "\n".join(lines), **counts}

    @handler("research_avenues")
    async def research_avenues(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.research_avenues,
            name=_get_text(args, "name"),
            xref=_get_text(args, "xref"),
            generations=_get_integer(args, "generations", 12),
            limit=_get_integer(args, "limit", 25),
            kinds=_get_list(args, "kinds"),
            format=_get_text(args, "format", "json"),
        )

    @handler("surname_lines")
    @_threaded(workflow=True)
    def surname_lines(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.surname_lines(
            name=_get_text(args, "name"), xref=_get_text(args, "xref"),
            generations=_get_integer(args, "generations", 12),
        )

    @handler("lines_for")
    @_threaded(workflow=True)
    def lines_for(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.lines_for(
            _get_text(args, "xref"), max_generations=_get_integer(args, "max_generations", 12),
        )

    @handler("forest_list")
    @_threaded
    def forest_list(self, args: dict) -> dict:
        trees = self._list_trees(_get_text(args, "tree"))
        return {"count": len(trees), "trees": trees}

    @handler("reload")
    async def reload(self, args: dict) -> dict:
        name = _get_text(args, "tree")
        async with self._workflow_lock:
            if await asyncio.to_thread(self._reload_forest, name):
                self._workflows.clear()
            else:
                self._workflows.pop(name, None)
            trees = self._list_trees(name)
            for tree_info in trees:
                workflow = await self._workflow_for(tree_info["name"])
                await asyncio.to_thread(workflow.register_snapshot)
        totals = {
            key: sum(tree[key] for tree in trees) for key in ("persons", "families", "sources")
        }
        return {"count": len(trees), "trees": trees, **totals}

    @handler("judge_person_fit")
    async def judge_person_fit(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        candidates = await asyncio.to_thread(
            workflow.judge_person_fit, name=_get_text(args, "name"), xref=_get_text(args, "xref"),
            sources=_get_list(args, "sources") if "sources" in args else ("tree", "evidence"),
            records=_get_record_list(args, "records"),
            external_hits=_get_record_list(args, "external_hits"),
            max_candidates=_get_integer(args, "max_candidates", 25),
            votes=_get_integer(args, "votes", 1), record=_get_boolean(args, "record", False),
        )
        return {"candidates": candidates}

    @handler("fit_review")
    async def fit_review(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.fit_review, _get_id(args, "task_id"),
            max_candidates=_get_integer(args, "max_candidates", 25),
            votes=_get_integer(args, "votes", 1),
        )

    @handler("review_publish_pending")
    async def review_publish_pending(self, args: dict) -> dict:
        if self.agent_id != OWNER:
            raise ValueError(f"Review publishing requires Bus agent ID {OWNER}.")
        workflow = await self._workflow(args)

        async def publish(items):
            reply = await self.request(agent_type="store", operation="review_publish",
                                       args={"items": items})
            return reply.get("result", reply)

        async with self._review_publish_lock:
            return await workflow.review_publish_pending(
                publish, _get_list(args, "kinds"), _get_integer(args, "limit", 100),
            )

    async def _review_workflow(self, item_id):
        names = await asyncio.to_thread(lambda: self._trees.tree_names)
        tree = verdict_tree(item_id, names)
        if tree is None:
            raise ValueError("Review item addresses an unknown tree.")
        return await self._workflow({"tree": tree})

    @handler("review_apply")
    async def review_apply(self, args: dict) -> dict:
        verdict = args.get("verdict")
        if not isinstance(verdict, dict):
            return review_error("permanent", "A verdict object is required.")
        try:
            workflow = await self._review_workflow(verdict.get("item_id"))
            return await asyncio.to_thread(workflow.review_apply, verdict)
        except ValueError as exc:
            return review_error("permanent", str(exc))
        except (sqlite3.Error, OSError):
            log.exception("Cannot open review workflow")
            return review_error("unavailable", "Review storage is unavailable.")

    @handler("review_reverse")
    async def review_reverse(self, args: dict) -> dict:
        try:
            item_id = _get_text(args, "item_id")
            workflow = await self._review_workflow(item_id)
            return await asyncio.to_thread(
                workflow.review_reverse, item_id, _get_text(args, "verdict_id"),
                _get_text(args, "reviewer"), _get_text(args, "note"),
            )
        except ValueError as exc:
            return review_error("permanent", str(exc))
        except (sqlite3.Error, OSError):
            log.exception("Cannot open review workflow")
            return review_error("unavailable", "Review storage is unavailable.")

    @handler("verify_tree")
    async def verify_tree(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.verify_tree,
            name=_get_text(args, "name"),
            xref=_get_text(args, "xref"),
            generations=_get_integer(args, "generations", 12),
            grades=_get_list(args, "grades"),
            limit=_get_integer(args, "limit", 50),
            record=_get_boolean(args, "record", True),
        )

    @handler("confidence_report")
    async def confidence_report(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.confidence_report,
            name=_get_text(args, "name"),
            xref=_get_text(args, "xref"),
            generations=_get_integer(args, "generations", 30),
        )

    @_threaded
    def _place_command(self, request: tuple) -> dict:
        workflow, method, args = request
        return {"results": getattr(workflow, method)(**args)}

    async def _run_place_command(self, args, method):
        workflow = await self._workflow(args)
        return await self._place_command((workflow, method, {
            key: value for key, value in args.items() if key != "tree"
        }))

    @handler("people_by_place")
    async def people_by_place(self, args: dict) -> dict:
        return await self._run_place_command(args, "people_by_place")

    @handler("events_by_place")
    async def events_by_place(self, args: dict) -> dict:
        return await self._run_place_command(args, "events_by_place")

    @handler("probable_locations")
    async def probable_locations(self, args: dict) -> dict:
        return await self._run_place_command(args, "probable_locations")

    @handler("nearest_presence")
    async def nearest_presence(self, args: dict) -> dict:
        return await self._run_place_command(args, "nearest_presence")

    @handler("home_ranges")
    async def home_ranges(self, args: dict) -> dict:
        return await self._run_place_command(args, "home_ranges")

    @handler("rank_sources")
    async def rank_sources(self, args: dict) -> dict:
        return await self._run_place_command(args, "rank_sources")

    @handler("place_summary")
    async def place_summary(self, args: dict) -> dict:
        return await self._run_place_command(args, "place_summary")

    @handler("coverage_report")
    async def coverage_report(self, args: dict) -> dict:
        return await self._run_place_command(args, "coverage_report")

    @handler("migrations")
    async def migrations(self, args: dict) -> dict:
        return await self._run_place_command(args, "migrations")

    @handler("neighbourhoods")
    async def neighbourhoods(self, args: dict) -> dict:
        return await self._run_place_command(args, "neighbourhoods")

    @handler("graph_clusters")
    async def graph_clusters(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        clusters = await asyncio.to_thread(
            workflow.graph_clusters,
            kinds=_get_list(args, "kinds"),
            min_size=_get_integer(args, "min_size", 3),
            place=_get_text(args, "place"),
            decade=_get_integer(args, "decade", 0) if "decade" in args else None,
            limit=_get_integer(args, "limit", 50),
        )
        return {"clusters": clusters}

    @handler("graph_anomalies")
    async def graph_anomalies(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        anomalies = await asyncio.to_thread(
            workflow.graph_anomalies, kinds=_get_list(args, "kinds"),
            limit=_get_integer(args, "limit", 100),
        )
        return {"anomalies": anomalies}

    @handler("person_support")
    async def person_support(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.person_support, name=_get_text(args, "name"), xref=_get_text(args, "xref"),
        )

    @_threaded
    def _run_cluster_skill(self, request: dict) -> dict:
        method = getattr(request["workflow"], request["method"])
        return method(**request["options"])

    async def _cluster_skill(self, method, args, **options):
        workflow = await self._workflow(args)
        return await self._run_cluster_skill(
            {"workflow": workflow, "method": method, "options": options},
        )

    @handler("cluster_records")
    async def cluster_records(self, args: dict) -> dict:
        threshold = args.get("threshold")
        if threshold is not None and (type(threshold) not in {int, float}
                                      or not 0 <= threshold <= 1):
            raise ValueError("threshold must be a number between zero and one.")
        return await self._cluster_skill(
            "cluster_records", args, mode=_get_text(args, "mode"),
            scope=_get_text(args, "scope", "all"), xref=_get_text(args, "xref"),
            surname=_get_text(args, "surname"), place=_get_text(args, "place"),
            start=_get_integer(args, "start", 0) or None, end=_get_integer(args, "end", 0) or None,
            threshold=threshold, radius_km=_get_integer(args, "radius_km", 25),
        )

    @handler("observation_matches")
    async def observation_matches(self, args: dict) -> dict:
        return await self._cluster_skill(
            "observation_matches", args, xref=_get_text(args, "xref"),
            limit=_get_integer(args, "limit", 25),
        )

    @handler("cluster_tasks")
    async def cluster_tasks(self, args: dict) -> dict:
        return await self._cluster_skill(
            "cluster_tasks", args, sync=_get_boolean(args, "sync", True),
        )

    @handler("family_groups")
    async def family_groups(self, args: dict) -> dict:
        return await self._cluster_skill(
            "family_groups", args, xref=_get_text(args, "xref"), surname=_get_text(args, "surname"),
            affinal_hops=_get_integer(args, "affinal_hops", 2),
            radius_km=_get_integer(args, "radius_km", 25),
            start=_get_integer(args, "start", 0) or None, end=_get_integer(args, "end", 0) or None,
        )

    @handler("ancestral_groups")
    async def ancestral_groups(self, args: dict) -> dict:
        return await self._cluster_skill(
            "ancestral_groups", args, xref=_get_text(args, "xref"),
            max_generations=_get_integer(args, "max_generations", 12),
        )

    @handler("tasks_sync")
    async def tasks_sync(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.sync_tasks,
            name=_get_text(args, "name"),
            xref=_get_text(args, "xref"),
            generations=_get_integer(args, "generations", 12),
            limit=_get_integer(args, "limit", 200),
            kin_place_gap_limit=_get_integer(args, "kin_place_gap_limit", 150),
            include_verifier=_get_boolean(args, "include_verifier", True),
            grades=_get_list(args, "grades"),
        )

    @handler("task_list")
    async def task_list(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        tasks = await asyncio.to_thread(
            workflow.task_list,
            status=_get_text(args, "status", "open"),
            person=_get_text(args, "person"),
            kind=_get_text(args, "kind"),
            origin=_get_text(args, "origin"),
            limit=_get_integer(args, "limit", 50),
        )
        return {"tasks": tasks}

    @handler("task_update")
    async def task_update(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.task_update,
            task_id=_get_id(args, "task_id"),
            status=_get_text(args, "status"),
            note=_get_text(args, "note"),
            evidence_ids=_get_list(args, "evidence_ids", int) or (),
        )

    @handler("evidence_add")
    async def evidence_add(self, args: dict) -> dict:
        fields: dict = {key: _get_text(args, key) for key in _EVIDENCE_TEXT if key in args}
        if "metadata" in args:
            metadata = args["metadata"]
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be an object.")
            fields["metadata"] = metadata
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.evidence_add,
            kind=_get_text(args, "kind"),
            title=_get_text(args, "title"),
            persons=_get_list(args, "persons") or (),
            **fields,
        )

    @handler("evidence_search")
    async def evidence_search(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        evidence = await asyncio.to_thread(
            workflow.evidence_search,
            query=_get_text(args, "query"),
            person=_get_text(args, "person"),
            system=_get_text(args, "system"),
            kind=_get_text(args, "kind"),
            limit=_get_integer(args, "limit", 50),
        )
        return {"evidence": evidence}

    @handler("external_lookup")
    async def external_lookup(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.external_lookup,
            system=_get_text(args, "system"),
            name=_get_text(args, "name"),
            xref=_get_text(args, "xref"),
            query=_get_text(args, "query"),
            limit=_get_integer(args, "limit", 10),
            attach=_get_boolean(args, "attach", False),
        )

    @handler("assertion_add")
    async def assertion_add(self, args: dict) -> dict:
        confidence = args.get("confidence")
        if type(confidence) not in (int, float):
            raise ValueError("confidence must be a number.")
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.assertion_add,
            subject=_get_text(args, "subject"),
            predicate=_get_text(args, "predicate"),
            obj=_get_text(args, "obj"),
            confidence=confidence,
            evidence_ids=_get_list(args, "evidence_ids", int) or (),
            note=_get_text(args, "note"),
        )

    @handler("assertion_update")
    async def assertion_update(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.assertion_update,
            assertion_id=_get_id(args, "assertion_id"),
            status=_get_text(args, "status"),
            note=_get_text(args, "note"),
        )

    @handler("correction_add")
    async def correction_add(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.correction_add,
            person_xref=_get_text(args, "person_xref"),
            field=_get_text(args, "field"),
            current=_get_text(args, "current"),
            proposed=_get_text(args, "proposed"),
            rationale=_get_text(args, "rationale"),
            evidence_ids=_get_list(args, "evidence_ids", int) or (),
        )

    @handler("corrections_list")
    async def corrections_list(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        corrections = await asyncio.to_thread(
            workflow.corrections_list, status=_get_text(args, "status", "open"),
        )
        return {"corrections": corrections}

    @handler("correction_update")
    async def correction_update(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(
            workflow.correction_update,
            correction_id=_get_id(args, "correction_id"),
            status=_get_text(args, "status"),
            note=_get_text(args, "note"),
        )

    @handler("research_brief")
    async def research_brief(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        markdown = await asyncio.to_thread(
            workflow.research_brief, name=_get_text(args, "name"), xref=_get_text(args, "xref"),
        )
        return {"markdown": markdown}

    @handler("snapshot_register")
    async def snapshot_register(self, args: dict) -> dict:
        workflow = await self._workflow(args)
        return await asyncio.to_thread(workflow.register_snapshot)


    @_threaded
    def _source_action(self, action):
        queue, name, args = action
        if name in ("plan", "enqueue"):
            person = _get_text(args, "person")
            task_id = _get_integer(args, "task_id", 0)
            sources = _get_list(args, "sources")
            if name == "plan":
                return {"searches": queue.plan_searches(person, task_id=task_id, sources=sources)}
            return {"search_ids": queue.enqueue(
                person, task_id=task_id, sources=sources, kinds=_get_list(args, "kinds"),
                limit=_get_integer(args, "limit", 25))}
        if name == "status":
            return {"sources": queue.status()}
        if name == "hits":
            return {"searches": queue.hits(
                person=_get_text(args, "person"), task_id=_get_integer(args, "task_id", 0),
                search_id=_get_integer(args, "search_id", 0),
                limit=_get_integer(args, "limit", 50))}
        return {"evidence_id": queue.promote(_get_id(args, "hit_id"), _get_text(args, "note"))}

    async def _source(self, name, args):
        queue = SourceQueue(await self._workflow(args))
        return await self._source_action((queue, name, args))

    @handler("source_plan")
    async def source_plan(self, args: dict) -> dict:
        return await self._source("plan", args)

    @handler("source_enqueue")
    async def source_enqueue(self, args: dict) -> dict:
        return await self._source("enqueue", args)

    @handler("source_queue_status")
    async def source_queue_status(self, args: dict) -> dict:
        return await self._source("status", args)

    @handler("source_hits")
    async def source_hits(self, args: dict) -> dict:
        return await self._source("hits", args)

    @handler("source_hit_promote")
    async def source_hit_promote(self, args: dict) -> dict:
        return await self._source("promote", args)


    @handler("library_plan")
    @_threaded(workflow=True)
    def library_plan(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.library_plan(
            _get_text(args, "ancestors_of"), _get_integer(args, "min_people", 5),
            _get_integer(args, "max_volumes_per_place", 8),
            places=_get_record_list(args, "places") if "places" in args else None,
            xref=_get_text(args, "xref") if "xref" in args else None,
            discover_now=_get_boolean(args, "discover_now", False),
        )

    @handler("library_enqueue")
    @_threaded(workflow=True)
    def library_enqueue(self, args: dict, workflow: ResearchWorkflow) -> dict:
        threshold = args.get("all_candidates_above")
        if "all_candidates_above" in args and type(threshold) not in (int, float):
            raise ValueError("all_candidates_above must be a number from 0 to 1.")
        return workflow.library_enqueue(_get_list(args, "volume_ids", int), threshold)

    @handler("library_rematch")
    @_threaded(workflow=True)
    def library_rematch(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.library_rematch(_get_list(args, "volume_ids", int))

    @handler("library_status")
    @_threaded(workflow=True)
    def library_status(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.library_status()

    @handler("library_dedupe")
    @_threaded(workflow=True)
    def library_dedupe(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.library_dedupe(dry_run=_get_boolean(args, "dry_run", False))

    @handler("library_search")
    @_threaded(workflow=True)
    def library_search(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return {"results": workflow.library_search(
            _get_text(args, "query"), _get_text(args, "state") or None,
            _get_text(args, "county") or None, _get_text(args, "kind") or None,
            _get_integer(args, "limit", 50),
        )}

    @handler("library_mentions")
    @_threaded(workflow=True)
    def library_mentions(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return {"results": workflow.library_mentions(
            _get_text(args, "xref"), _get_integer(args, "limit", 50),
        )}

    @handler("library_promote")
    @_threaded(workflow=True)
    def library_promote(self, args: dict, workflow: ResearchWorkflow) -> dict:
        return workflow.library_promote(
            _get_id(args, "match_id") if "match_id" in args else None,
            _get_id(args, "mention_id") if "mention_id" in args else None,
            _get_text(args, "xref") if "xref" in args else None, _get_text(args, "note"),
        )


def main() -> None:
    asyncio.run(GenealogyAgent.from_cli().start())


if __name__ == "__main__":
    main()
