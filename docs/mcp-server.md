# MCP Server

## Overview

The genealogy MCP server extends khonliang's `KhonliangMCPServer` with domain-specific tools for tree queries, cross-tree matching, import/export, and training feedback. It exposes the full genealogy research capability to external LLMs like Claude Code.

## Setup

The `.mcp.json` is pre-configured for Claude Code:

```json
{
  "mcpServers": {
    "genealogy": {
      "command": "python3",
      "args": ["-m", "genealogy_agent.mcp_server", "--config", "config.yaml"],
      "cwd": "/path/to/genealogy"
    }
  }
}
```

Manual usage:

```bash
# Stdio transport (for Claude Code)
python -m genealogy_agent.mcp_server

# HTTP transport (for remote access)
python -m genealogy_agent.mcp_server --transport http --port 8080
```

## Tree Tools

| Tool | Parameters | Description |
|------|-----------|-------------|
| `tree_summary` | — | Tree statistics (person count, families, date range) |
| `tree_search` | `query: str` | Search persons by name |
| `tree_person` | `name: str` | Detailed person info with family (parents, spouses, children, siblings) |
| `tree_ancestors` | `name: str, generations: int = 4` | Ancestor chain |
| `tree_descendants` | `name: str, generations: int = 3` | Descendant chain |
| `tree_migration` | `name: str, generations: int = 10` | Migration timeline through ancestor line |
| `tree_context` | `name: str` | Raw LLM context (what the agent sees for this person) |
| `tree_gaps` | `name: str = ""` | Gap analysis and research opportunities |
| `research_avenues` | `name = "", generations = 12, kinds = "", limit = 25, format = "markdown"` | Prioritized [research leads](research-avenues.md) with record sets and search queries |
| `surname_lines` | `name = "", xref = "", generations = 12` | [Paternal lines](name-matching.md) with observed surnames, locations, decades, and search keys |
| `lines_for` | `xref`, `max_generations = 12` | Paternal lines feeding a person's ancestry, with junction generation, ahnentafel number, and side |

## Research workflow tools

Use `genealogy_guide` with `topic="workflow"` for the research loop or `topic="integrations"` for lookup guidance. These tools record scores, evidence, and proposed changes in a local overlay; Ancestry remains the master tree. Person lists, evidence IDs, and grade filters are comma-separated strings.

| Tool | Parameters | Description |
|------|-----------|-------------|
| `verify_tree` | `name = "", generations = 12, grades = "", limit = 30, format = "markdown"` | Save relationship scores and review the weakest edges first. Also supports `format = "json"`. |
| `confidence_report` | `name = "", xref = "", generations = 30, format = "markdown"` | Show grades by generation, anchors, frontier, and trends from saved runs. Also supports `format = "json"`. |
| `graph_clusters` | `kinds = "", min_size = 3, place = "", decade = None, limit = 50` | Find [research clusters](graph-clusters.md) and FAN search keys. |
| `graph_anomalies` | `kinds = "", limit = 100` | Find possible duplicate profiles, kin location gaps, and record splits. |
| `person_support` | `name = "", xref = "", format = "json"` | Inspect the citations, scored relationships, evidence, claims, tasks, and links for a person. Use `format = "markdown"` for a research brief. |
| `tasks_sync` | `name = "", generations = 12, limit = 200, grades = "", kin_place_gap_limit = 150` | Queue record, relationship, and graph checks. `limit` applies per verification kind and to research avenues as a group. |
| `task_list` | `status = "open", person = "", kind = "", origin = "", limit = 30` | Filter research tasks. |
| `task_update` | `task_id, status, note = "", evidence_ids = ""` | Record progress and link evidence to a task. |
| `evidence_add` | `kind, title, persons = "", url = "", system = "manual", external_id = "", date = "", place = "", text = "", snippet = ""` | Save evidence and link it to one or more GEDCOM person xrefs. |
| `evidence_search` | `query = "", person = "", system = "", kind = "", limit = 30` | Search or filter saved evidence. |
| `external_lookup` | `system, name = "", xref = "", query = "", limit = 10, attach = false` | Find manual `links`, WikiTree profiles (`wikitree`), Library of Congress newspapers (`loc`), or National Archives catalog entries (`nara`, when configured). |
| `assertion_add` | `subject, predicate, obj, confidence, evidence_ids = "", note = ""` | Record a claim; `name_variant` takes a recorded surname and requires source evidence IDs. |
| `assertion_update` | `assertion_id, status, note = ""` | Update a claim's review status. |
| `correction_add` | `person_xref, field, current, proposed, rationale, evidence_ids = ""` | Add a proposed correction to the Ancestry worklist. |
| `corrections_list` | `status = "open"` | Review the correction worklist. |
| `correction_update` | `correction_id, status, note = ""` | Record review or manual application in Ancestry. |
| `research_brief` | `name = "", xref = ""` | Start a session with a Markdown summary of a person, leads, and suggested next lookups. |
| `snapshot_register` | — | Register the current GEDCOM snapshot; repeated calls reuse the same entry. |

Ancestry, Find a Grave, and FamilySearch records are **links only**: open them manually rather than automating access. NARA results are transient, even with `attach = true`.

## Forest Tools

| Tool | Parameters | Description |
|------|-----------|-------------|
| `forest_list` | — | List all loaded trees with person/family counts |
| `forest_search` | `query: str, tree_name: str = ""` | Search across all trees (or a specific tree) |
| `match_scan` | `tree_a: str, tree_b: str, min_score: float = 0.6` | Heuristic cross-matching between two trees |
| `match_confirm` | `xref_a: str, xref_b: str` | Confirm a match (stores same_as triple) |
| `import_gedcom` | `path: str, name: str = ""` | Import GEDCOM with sanity checking and register successful imports as research snapshots |
| `export_gedcom` | `tree_name: str, path: str = ""` | Export tree to GEDCOM format |

## Training Tools

| Tool | Parameters | Description |
|------|-----------|-------------|
| `feedback_stats` | — | Interaction and feedback statistics |
| `heuristic_list` | — | Learned rules from evaluation outcomes |
| `personality_list` | — | Available @mention personalities |

## Khonliang Tools (inherited)

| Tool | Description |
|------|-------------|
| `knowledge_search` | Search the knowledge store |
| `knowledge_ingest` | Add content to knowledge |
| `triple_add` | Add a semantic triple |
| `blackboard_post` | Post to shared blackboard |
| `invoke_role` | Invoke a specific role |

## Resources

| Resource URI | Description |
|-------------|-------------|
| `tree://summary` | Family tree summary statistics |
| `knowledge://axioms` | Knowledge axioms (from khonliang) |
| `blackboard://sections` | Blackboard sections (from khonliang) |
