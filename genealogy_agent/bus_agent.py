"""Expose local GEDCOM queries and research planning on the khonliang bus."""

import asyncio
import os
from pathlib import Path

from khonliang_bus import BaseAgent, Skill, Welcome, WelcomeEntryPoint, handler

from genealogy_agent.config import load_config
from genealogy_agent.forest import TreeForest, load_forest_from_config
from genealogy_agent.gedcom_parser import GedcomTree, Person
from genealogy_agent.queries import migration_timeline, person_card, resolve_person
from genealogy_agent.tree_analysis import TreeAnalyzer


def _text(description: str, **schema) -> dict:
    return {"type": "string", "description": description, **schema}


def _integer(default: int, description: str) -> dict:
    return {"type": "integer", "description": description, "default": default, "minimum": 0}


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


def _counts(tree: GedcomTree) -> dict:
    return {
        "persons": len(tree.persons), "families": len(tree.families), "sources": len(tree.sources),
    }


_TREE = dict(tree=_text("Name of a configured tree; omit to use the default tree."))
_PERSON = dict(
    **_TREE,
    name=_text("Person's name; use xref when names are ambiguous."),
    xref=_text("Exact GEDCOM person ID, such as @I1@; takes precedence over name."),
)


class GenealogyAgent(BaseAgent):
    """Read GEDCOM data and suggest next research steps without changing the files."""

    agent_type = "genealogy"
    module_name = "genealogy_agent.bus_agent"
    WELCOME = Welcome(
        role="Genealogy research over local GEDCOM family trees",
        mission="Trace family history and prioritize concrete next steps from recorded evidence.",
        entry_points=(
            WelcomeEntryPoint("tree_summary", "See what the selected tree contains."),
            WelcomeEntryPoint("research_avenues", "Find evidence gaps and records to search next."),
            WelcomeEntryPoint("tree_person", "Look up a person and their immediate family."),
        ),
    )

    def __init__(self, agent_id: str, bus_url: str, config_path: str = ""):
        super().__init__(agent_id, bus_url, config_path)
        self.config = load_config(config_path or None)
        self._config_dir = Path(
            config_path or os.environ.get("CONFIG_FILE", "config.yaml")
        ).absolute().parent
        self._forest: TreeForest | None = None

    def register_skills(self) -> list[Skill]:
        specs = [
            ("tree_summary", "Summarize people, families, and sources in a tree.", _TREE),
            ("tree_search", "Find people by name, place, date, or occupation.", dict(
                **_TREE,
                query=_text("Text to match against records.", required=True, minLength=1),
                limit=_integer(25, "Maximum people to return."),
            )),
            ("tree_person", "Show a person's record and immediate family.", _PERSON),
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
                kinds={
                    "description": (
                        "Filter by kind: conflict, immigrant, dead_end, census_gap, "
                        "unsourced_vital, or missing_vital. Omit to include all kinds."
                    ),
                    "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}],
                },
                limit=_integer(25, "Maximum avenues to return."),
                format=_text("Also include a Markdown report if requested.",
                             default="json", enum=["json", "markdown"]),
            )),
            ("forest_list", "List configured trees and their record counts.", _TREE),
            ("reload", "Re-read GEDCOM files without changing them; omit tree to reload all.",
             _TREE),
        ]
        return [
            Skill(name, description, parameters, metadata={"read_only": True}, strict_args=True)
            for name, description, parameters in specs
        ]

    def _load_forest(self) -> TreeForest:
        app = self.config["app"]
        if app.get("gedcoms"):
            paths = {
                name: str(self._config_dir / path) for name, path in app["gedcoms"].items()
            }
            app = {**app, "gedcoms": paths}
        elif app.get("gedcom"):
            app = {**app, "gedcom": str(self._config_dir / app["gedcom"])}
        return load_forest_from_config({**self.config, "app": app})

    @property
    def _trees(self) -> TreeForest:
        if self._forest is None:
            self._forest = self._load_forest()
        return self._forest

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
    async def tree_summary(self, args: dict) -> dict:
        tree = self._select_tree(_get_text(args, "tree"))
        return {"summary": tree.get_summary(), **_counts(tree)}

    @handler("tree_search")
    async def tree_search(self, args: dict) -> dict:
        query = _get_text(args, "query")
        if not query:
            raise ValueError("Provide a non-empty search query.")
        limit = _get_integer(args, "limit", 25)
        tree = self._select_tree(_get_text(args, "tree"))
        people = [p.to_dict() for p in tree.search_persons(query)[:limit]]
        return {"count": len(people), "people": people}

    @handler("tree_person")
    async def tree_person(self, args: dict) -> dict:
        tree, person = self._select_person(args)
        return person_card(tree, person)

    @handler("tree_ancestors")
    async def tree_ancestors(self, args: dict) -> dict:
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
    async def tree_descendants(self, args: dict) -> dict:
        generations = _get_integer(args, "generations", 3)
        tree, person = self._select_person(args)
        descendants = tree.get_descendants(person.xref, generations)
        return {"root": person.full_name, "descendants": [p.to_dict() for p in descendants]}

    @handler("tree_migration")
    async def tree_migration(self, args: dict) -> dict:
        generations = _get_integer(args, "generations", 10)
        tree, person = self._select_person(args)
        timeline = migration_timeline(tree, person, generations)
        return {"root": person.full_name, "timeline": timeline}

    @handler("tree_gaps")
    async def tree_gaps(self, args: dict) -> dict:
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
        from genealogy_agent.research_avenues import ResearchPlanner

        name = _get_text(args, "name")
        xref = _get_text(args, "xref")
        generations = _get_integer(args, "generations", 12)
        limit = _get_integer(args, "limit", 25)
        output_format = _get_text(args, "format", "json")
        if output_format not in ("json", "markdown"):
            raise ValueError("format must be 'json' or 'markdown'.")
        kinds = None
        if "kinds" in args:
            kinds = args["kinds"]
            if isinstance(kinds, str):
                kinds = [kind.strip() for kind in kinds.split(",") if kind.strip()]
            elif not isinstance(kinds, list) or not all(isinstance(kind, str) for kind in kinds):
                raise ValueError("kinds must be a list of strings or a comma-separated string.")
        tree = self._select_tree(_get_text(args, "tree"))
        root = resolve_person(tree, name, xref) if (name or xref) else None
        planner = ResearchPlanner(tree)
        avenues = planner.avenues(
            root_xref=root.xref if root else "", generations=generations, kinds=kinds, limit=limit,
        )
        result = {
            "root": root.full_name if root else None,
            "count": len(avenues),
            "avenues": [avenue.to_dict() for avenue in avenues],
        }
        if output_format == "markdown":
            result["markdown"] = planner.report(avenues)
        return result

    @handler("forest_list")
    async def forest_list(self, args: dict) -> dict:
        trees = self._list_trees(_get_text(args, "tree"))
        return {"count": len(trees), "trees": trees}

    @handler("reload")
    async def reload(self, args: dict) -> dict:
        name = _get_text(args, "tree")
        if not name:
            self._forest = self._load_forest()
        elif self._forest is not None:
            tree = self._select_tree(name)
            self._forest.load(name, tree.source_file)
        trees = self._list_trees(name)
        totals = {
            key: sum(tree[key] for tree in trees) for key in ("persons", "families", "sources")
        }
        return {"count": len(trees), "trees": trees, **totals}


def main() -> None:
    asyncio.run(GenealogyAgent.from_cli().start())


if __name__ == "__main__":
    main()
