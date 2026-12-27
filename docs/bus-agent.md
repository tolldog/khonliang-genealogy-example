# Genealogy Bus Agent

`genealogy-primary` serves local GEDCOM trees on the khonliang bus. It reads family records and
proposes research leads without editing the GEDCOM, contacting genealogy sites, or calling an LLM.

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
```

The first tree is the default. Register the agent with the laptop bus using the **absolute** path
to your config:

```sh
~/dev/.khonliang/venv/bin/python -m genealogy_agent.bus_agent install \
  --id genealogy-primary --bus http://127.0.0.1:8789 --config /absolute/path/to/config.yaml
```

Install registers the launch command; start the agent with the `khonliang` MCP tool
`bus_start_agent` (`agent_id: genealogy-primary`). Skills appear as tools such as
`genealogy-primary_tree_summary`. Use `bus_refresh_skills` after a manual start or restart if
skills haven't appeared. To refresh just this agent and nudge a stale MCP client, call
`bus_force_resync` with `agent_id: genealogy-primary`. The adapter takes a JSON object encoded in
the tool's `args` parameter, for example `{"name":"John Smith","format":"markdown"}` for
`genealogy-primary_research_avenues`.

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
| `forest_list` | None | Names and counts for the configured trees |
| `reload` | None | Re-read GEDCOM files and return updated counts without modifying them |

Without a root, `research_avenues` scans the whole selected tree. `kinds` accepts a list of strings
or a comma-separated string. Available kinds: `conflict`, `immigrant`, `dead_end`, `census_gap`,
`unsourced_vital`, and `missing_vital`. For registered schemas, call the agent's built-in `help`.

## Production on tolltop-ai

The production bus is `http://localhost:8788` on tolltop-ai. Use `deploy.yaml.example` as the basis
for a host-local `deploy.yaml`, setting the checkout, service venv, deployment user, and ref;
set `source_mode: git` for deployments from the remote repository. Keep the GEDCOM on the same host
as the agent, next to its private config (for example in a `data/` subdirectory). Make both readable
by the agent service account. Never commit your GEDCOM. Any MCP client with access to the agent can
query the tree, so keep that access private too. Run `reload` after replacing a GEDCOM; restart the
agent after changing the YAML config.
