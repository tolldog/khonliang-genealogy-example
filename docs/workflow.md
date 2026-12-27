# Research workflow

Ancestry is the master tree. The research workflow reads a GEDCOM export and stores research
activity in a separate SQLite overlay. A verifier grade, an API hit, and an assertion are not
proof and do not change the GEDCOM or the Ancestry tree.

## Research loop

1. **Snapshot.** Export your tree from Ancestry, load the GEDCOM, then call `snapshot_register`.
   Identical file contents and the same logical tree name produce the same snapshot, even if
   the export is renamed.
2. **Verify.** Run `verify_tree` for the whole export or for an ancestor branch. Use `grades`
   and `limit` to focus the review on weaker edges. The histogram and saved run still cover
   every scored edge in the selected branch. Supported relationship assertions raise confidence;
   refutations and open corrections can lower it. Older links require stronger corroboration, and
   links before 1600 cannot exceed weak without original or scholarly support. Use `record=false`
   for a preview.
3. **Prioritize.** Run `tasks_sync`, then `task_list` for the open worklist. Use
   `person_support` for the context behind a task, or `research_brief` to resume a session.
   Verification tasks cover every grade, least confident first. Use `grades` to focus a pass;
   frontier links break ties between equally confident leads. Resync after reviewing assertions:
   newly supported or confirmed moderate and strong verification tasks can close automatically.
   Weaker tasks require manual closure. Resync preserves task IDs, notes, and evidence links.
   Finished tasks do not fill the next sync's limit. Each verification kind has its own limit, so
   confident links can be queued even when there are many weaker ones. Resync marks open verification
   and graph tasks it no longer queues as `wontfix`, with a timestamped note, unless they have
   research notes or linked evidence. In-progress and blocked work is left alone by this cleanup.
4. **Look up leads.** Use `external_lookup` for local citation links or public API searches.
   Supply a person to use that person's name and available dates and places. Use `attach=true`
   with a person to save WikiTree or Chronicling America leads. Review the sources before
   treating the hits as matches.
5. **Save evidence.** Use `evidence_add` for records, citations, excerpts, and notes you are
   allowed to keep; use `evidence_search` to retrieve them. Use `task_update` to record the
   result of a research step and link evidence IDs to the task.
6. **Review assertions.** Use `assertion_add` to record a claim with a confidence value and
   related evidence. Use `assertion_update` as the evidence is reviewed. An external ID is
   an assertion, not a replacement for a person's GEDCOM xref.
7. **Apply corrections manually.** Use `correction_add` to queue a proposed change with its
   rationale and evidence, and `corrections_list` to review the queue. Apply approved changes in
   Ancestry, then mark them `applied_in_ancestry` using `correction_update`. Mark unwanted changes
   `rejected` instead.
8. **Re-export.** After editing the Ancestry master, export a new GEDCOM, load it, and register
   it using the same logical tree name. Verify again and use `confidence_report` to compare the
   last two runs for that tree and root at their common depth.

## Methods and tools

The stdio MCP server and bus agent expose the same tools. The Python class is
`genealogy_agent.workflow.ResearchWorkflow`. Use a name or GEDCOM cross-reference such as
`@I12@` for person searches; use the xref when a name is ambiguous. Unknown people produce an
error with candidate names when available.

For direct Python use, construct `ResearchWorkflow` with a loaded tree and an `EvidenceStore`,
or use `ResearchWorkflow.from_config` to open the configured store. Task, assertion, and correction
updates use their returned overlay IDs; those IDs are unique across the shared database.

| Tool | Python method | Inputs and results |
| --- | --- | --- |
| — | `from_config` | Create the workflow for a loaded GEDCOM. `app.evidence_db` defaults to `data/evidence.db`; relative paths are relative to the process working directory. |
| `snapshot_register` | `register_snapshot` | Return the snapshot ID, path, logical tree name, person and family counts, and SHA-256. |
| `verify_tree` | `verify_tree` | Optional name or xref, generation depth, grades, display limit, and recording flag. Return the total and grade histogram, weakest selected edges first, and the run ID if recorded. |
| `confidence_report` | `confidence_report` | Show grades by generation, anchored people, the first 50 parent links just beyond anchors, and changes in anchor and strong-or-moderate counts. Defaults to 30 generations for a branch; whole-tree results use generation 0. |
| `graph_clusters` | `graph_clusters` | Find [research clusters](graph-clusters.md) and FAN search keys; optionally filter by kind, minimum size, place, or decade. |
| `graph_anomalies` | `graph_anomalies` | Find possible duplicate profiles, kin location gaps, or records shared by otherwise disconnected profiles. |
| `person_support` | `person_support` | Return the person's card, citation support, touching relationship scores, citation links, linked evidence, assertions, external IDs, and open tasks. |
| `tasks_sync` | `sync_tasks` | Queue graph anomaly checks and research work for a branch or the whole tree. Filter relationship checks with `grades`; set `include_verifier=false` for research avenues only. |
| `task_list` | `task_list` | Filter by status, person, kind, and origin. Tasks are ordered by priority. The default status is `open`; use an empty status for all. |
| `task_update` | `task_update` | Update a task by ID with a status and optionally a note and evidence IDs. |
| `evidence_add` | `evidence_add` | Save a kind and title with optional source details and linked people. Return the stored record, including its ID. |
| `evidence_search` | `evidence_search` | Search by text, person, system, or kind. A person filter is scoped to their logical tree; without it, search the shared evidence library. |
| `external_lookup` | `external_lookup` | Use `links`, `wikitree`, `loc`, or `nara` with a person or search query. `links` needs a person and does not fetch its targets. Return hits, saved evidence IDs where applicable, and notes. |
| `assertion_add` | `assertion_add` | Record the subject, predicate and object with confidence, optionally citing evidence IDs and a note. New assertions start `proposed`. |
| `assertion_update` | `assertion_update` | Change an assertion's review status by ID, optionally adding a note. |
| `correction_add` | `correction_add` | Record the person xref, field, current value, proposed value, rationale, and any supporting evidence IDs. |
| `corrections_list` | `corrections_list` | List corrections, defaulting to `open`. Use an empty status to list all corrections. |
| `correction_update` | `correction_update` | Change a correction's status by ID, optionally recording a note. This never edits Ancestry. |
| `research_brief` | `research_brief` | Get a Markdown session starter with the person's vital facts, scored relationships, open tasks, evidence, deep links, and suggested lookups. Does not make network requests. |

See [Evidence store](evidence-store.md) for supported statuses and how links and history are stored.

## External access limits

- **Ancestry:** Import a manually exported GEDCOM and open record links in a browser using `_APID`
  values already in the export. No automated sign-in, browsing, scraping, or tree edits.
- **Find a Grave:** Open memorial links found in local notes or citation pages. No scraping or
  unofficial API calls.
- **FamilySearch:** Open a supplied ARK manually. The supported API requires app approval and
  historical-record access is restricted; do not scrape records or automate through unofficial APIs.
- **NARA:** Catalog v2 search is read-only and requires `NARA_API_KEY`; set `external.nara_enabled`
  to `false` to disable it. Do not bulk harvest, cache, or save returned API content. The results
  remain transient even with `attach=true`. You may save a citation pointer you have manually
  verified. Preserve the required attribution: This product uses the National Archives Catalog API
  but is not endorsed or certified by the National Archives and Records Administration.
- **WikiTree and Chronicling America:** Use their public read-only APIs. Configure the WikiTree
  app ID, the public response cache, and the Chronicling America request interval under `external`.
  Respect privacy and access limits. If rate-limited, wait as directed rather than retrying
  immediately or working around a block.

See [External research integrations](external-integrations.md) for terms, links, and rate limits.
