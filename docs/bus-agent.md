# Genealogy Bus Agent

`genealogy-primary` serves local GEDCOM trees on the khonliang bus. Ancestry remains the master
tree. The agent never edits Ancestry or the GEDCOM export; it saves verification scores,
evidence, claims, tasks, and proposed corrections to a separate SQLite database. Only
`external_lookup` with a search system makes external requests. The agent does not call an LLM.

## Laptop setup

Install the package into the bus environment from the repository root:

```sh
~/dev/.khonliang/venv/bin/python -m pip install -e .
```

Save a private YAML config and point it to your GEDCOM. Relative GEDCOM paths are resolved from the
config file's directory. For a single tree use `app.gedcom`; for multiple trees use `app.gedcoms`:

```yaml
app:
  gedcoms:
    main: data/family.ged
    branch: data/branch.ged
  evidence_db: /absolute/path/to/data/evidence.db
```

Protect the evidence database like the GEDCOM: the agent needs write access to its directory,
and the database can contain private research notes. If omitted, `app.evidence_db` defaults to
`data/evidence.db` relative to the agent's working directory.

The first tree is the default. Register the agent with the laptop bus using the **absolute** path
to your config:

```sh
~/dev/.khonliang/venv/bin/python -m genealogy_agent.bus_agent install \
  --id genealogy-primary --bus http://127.0.0.1:8789 --config /absolute/path/to/config.yaml
```

Install registers the launch command; start the agent with the `khonliang` MCP tool
`bus_start_agent` (`agent_id: genealogy-primary`). Call `bus_skills` to confirm the adapter's
registered tool names, such as `genealogy-primary_research_brief`. Use `bus_refresh_skills`
after a manual start or restart if skills haven't appeared. To refresh just this agent and
nudge a stale MCP client, call `bus_force_resync` with `agent_id: genealogy-primary`.

## Skills

Each skill has an optional `tree` name. Omit it for the default tree, except `forest_list` and
`reload`, which act on all configured trees when no tree is specified. When both `name` and `xref`
are supplied, the exact GEDCOM `xref` (such as `@I1@`) takes precedence. Arguments below are optional
unless otherwise stated.

| Skill | Arguments besides `tree` | Result |
| --- | --- | --- |
| `tree_summary` | None | Summary plus people, family, and source counts |
| `tree_search` | `query` (required), `limit=25` | Matching people by name, place, date, or occupation |
| `tree_person` | `name` or `xref` (required) | Person plus parents, spouses, children, and siblings |
| `tree_ancestors` | `name` or `xref` (required), `generations=4` | Ancestors with generation distances |
| `tree_descendants` | `name` or `xref` (required), `generations=3` | Descendants up to the requested depth |
| `tree_migration` | `name` or `xref` (required), `generations=10` | Birth and death places in chronological order |
| `tree_gaps` | `name` | Counts and summary of data gaps; the name scopes dead-end lines |
| `research_avenues` | `name` or `xref`, `generations=12`, `kinds`, `limit=25`, `format=json` | Prioritized leads, suggested record sets, and search queries; `format=markdown` also includes a Markdown report |
| `surname_lines` | `name` or `xref`, `generations=12` | [Paternal lines](name-matching.md) with observed surnames, places, decades, and search keys |
| `lines_for` | `xref`, `max_generations=12` | Paternal lines in a person's ancestry, ordered by junction generation and ahnentafel number |
| `forest_list` | None | Names and counts for the configured trees |
| `reload` | None | Re-read GEDCOM files, register their snapshots, and return updated counts |
| `verify_tree` | `name` or `xref`, `generations=12`, `grades`, `limit=50`, `record=true` | Grade histogram, weakest matching relationships, and Markdown report; optionally saves the full run |
| `confidence_report` | `name` or `xref`, `generations=30` | Grades by generation, anchors, frontier links, and changes between two saved runs; includes Markdown |
| `graph_clusters` | `kinds`, `min_size=3`, `place`, `decade`, `limit=50` | Research clusters with FAN search keys |
| `graph_anomalies` | `kinds`, `limit=100` | Possible duplicate profiles, kin location gaps, and record splits |
| `person_support` | `name` or `xref` (required) | Person, relationship scores, citations, evidence, assertions, and open tasks |
| `tasks_sync` | `name` or `xref`, `generations=12`, `limit=200`, `include_verifier=true`, `grades`, `kin_place_gap_limit=150` | Queue graph anomaly, relationship, and record checks. `limit` applies per verification kind and to research avenues as a group. |
| `task_list` | `status=open`, `person`, `kind`, `origin`, `limit=50` | Matching tasks |
| `task_update` | `task_id`, `status` (both required); `note`, `evidence_ids` | Updated task |
| `evidence_add` | `kind`, `title` (both required); `persons`, `url`, `system`, `external_id`, `date`, `place`, `text`, `snippet`, `metadata` | Saved evidence and its person links |
| `evidence_search` | `query`, `person`, `system`, `kind`, `limit=50` | Matching evidence |
| `external_lookup` | `system` (required); `name` or `xref`, `query`, `limit=10`, `attach=false` | Deep links or search hits, with IDs of any evidence saved |
| `assertion_add` | `subject`, `predicate`, `obj`, `confidence` (required); `evidence_ids`, `note` | Proposed claim; `name_variant` takes a recorded surname and requires evidence IDs |
| `assertion_update` | `assertion_id`, `status` (both required); `note` | Reviewed claim |
| `correction_add` | `person_xref`, `field`, `current`, `proposed`, `rationale` (required); `evidence_ids` | Proposed change to make manually in Ancestry |
| `corrections_list` | `status=open` | Correction worklist |
| `correction_update` | `correction_id`, `status` (both required); `note` | Updated worklist entry, without editing Ancestry |
| `research_brief` | `name` or `xref` (required) | Markdown session starter with scores, open tasks, evidence, and suggested lookups |
| `snapshot_register` | None | Register the current export in the overlay; same tree name and file contents return the same snapshot |

Without a root, `research_avenues`, `verify_tree`, `confidence_report`, and `tasks_sync` use the
whole selected tree.
`kinds`, `grades`, `persons`, and `evidence_ids` accept arrays or comma-separated strings.
`person`, `persons`, and `subject` accept names or GEDCOM xrefs. Use `record=false` for a
read-only verification preview; `verify_tree` saves a run by default. For all statuses and
argument schemas, call the agent's built-in `help`.

For `external_lookup`, `system=links` builds links for a person from the local export without
making a network request. `wikitree`, `loc` (Chronicling America), and `nara` (National Archives
Catalog) search external services. Use `attach=true` with a person to save WikiTree or newspaper
hits as linked evidence. NARA hits are transient, and manual deep links are never saved
automatically.

### Example calls through khonliang MCP

The adapter's `args` parameter takes a JSON-encoded object. Confirm the tool names with
`bus_skills`, then pass the arguments shown below.

| MCP tool | JSON to encode in `args` |
| --- | --- |
| `genealogy-primary_research_brief` | `{"tree":"main","xref":"@I1@"}` |
| `genealogy-primary_verify_tree` | `{"xref":"@I1@","grades":["weak","doubtful","conflicted"],"record":false}` |
| `genealogy-primary_tasks_sync` | `{"xref":"@I1@"}` |
| `genealogy-primary_task_list` | `{"status":"open","person":"@I1@"}` |
| `genealogy-primary_external_lookup` | `{"system":"links","xref":"@I1@"}` |
| `genealogy-primary_evidence_add` | `{"kind":"note","title":"Reviewed birth register","persons":["@I1@"]}` |
| `genealogy-primary_task_update` | `{"task_id":12,"status":"done","evidence_ids":[25]}` |

Use IDs returned by the agent, not the example IDs. Task, assertion, and correction IDs are
unique across the database, even when several trees share it.

## Production on tolltop-ai

The production bus is `http://localhost:8788` on tolltop-ai. Use `deploy.yaml.example` as the basis
for a host-local `deploy.yaml`, setting the checkout, service venv, deployment user, and ref;
set `source_mode: git` for deployments from the remote repository. Keep the GEDCOM on the same host
as the agent, next to its private config (for example in a `data/` subdirectory). Make both readable
by the agent service account. Never commit your GEDCOM. Any MCP client with access to the agent can
query the tree, so keep that access private too. Run `reload` after replacing a GEDCOM; restart the
agent after changing the YAML config.
