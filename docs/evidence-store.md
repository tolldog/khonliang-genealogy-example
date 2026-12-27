# Evidence store

Ancestry is the master family tree. Re-export GEDCOM after changes and register each export as
an immutable snapshot. An export with the same SHA-256 and tree name is the same snapshot, even
if the file was renamed. The SQLite evidence store is an overlay: it keeps research findings,
claims, scores, tasks, and proposed corrections without changing Ancestry or editing a GEDCOM.

A person key is the GEDCOM cross-reference from the Ancestry export (for example, `@I12@`),
qualified by `tree_name`. Use the same logical tree name for successive exports of one tree,
and a different name for another tree even if both exports contain `@I12@`. Where read methods
filter by xref without taking a tree name, results can span trees; inspect the returned tree
name or, for scores, the associated snapshot. The empty tree name is the default namespace for
writes, and an empty optional filter means no restriction.

## What the database stores

| Table | Purpose |
| --- | --- |
| `schema_version` | Identifies the database schema version. |
| `snapshots` | Export path, tree name, person and family counts, and SHA-256. |
| `evidence` | Source material such as records, articles, catalog entries, or notes, including links, excerpts, and metadata. |
| `evidence_persons` | Links evidence to one or more tree-qualified person keys, each with a role. |
| `evidence_fts` | Optional full-text index over evidence titles, snippets, and text. |
| `assertions` | Claims about a person, including relationships, life events, external IDs, and sourced `name_variant` spellings. |
| `assertion_evidence` | Evidence supporting the review of an assertion. |
| `score_runs` | Verification run label, time, and optional export snapshot. |
| `edge_scores` | Relationship scores with their signals and research questions for each run. |
| `tasks` | Prioritized, tree-qualified work items, with evidence links and a timestamped notes history. |
| `corrections` | Current and proposed Ancestry values with the rationale, linked evidence, and review status. |

Evidence identity is global across trees. When a system supplies an external ID, identity is
`(system, external_id)`; otherwise a nonempty URL identifies it. Importing the same evidence
again preserves the original evidence row and merges person links. Searches combine optional
person, system, and kind filters with a literal phrase search when SQLite has FTS5, or a
literal substring search across the same fields with SQLite `LIKE` otherwise.

Score history returns the stored pair in its original direction, newest run first. The latest
scores view only shows the most recent run (including an empty run), optionally filtered by
grade, weakest score first. A score is a research lead, not a confirmation of the relationship.

## Research lifecycles

Statuses describe the current review state, not a one-way workflow. A researcher may reopen or
reclassify an item when new evidence arrives; only the listed statuses are valid.

- **Assertions** start `proposed` by default. Use `supported` when evidence backs the claim,
  `confirmed` when review finds the evidence sufficient, `refuted` when evidence rules it out,
  or `needs_review` when the evidence is incomplete or conflicting. Changing status can also
  record a new review note. External IDs are claims (`external_id` assertions), not replacement
  person keys.
- **Tasks** start `open`, move to `in_progress` when taken on, `blocked` when waiting for
  something, `done` when complete, or `wontfix` when deliberately dropped. Regenerating a task
  with the same key in the same tree can refresh its description and priority but keeps its
  status, linked evidence, and notes. Adding a note or evidence records an entry in the notes
  history. Open tasks are listed by descending priority by default.
- **Corrections** start `open`. Apply an accepted edit manually in Ancestry, then mark the item
  `applied_in_ancestry`; use `rejected` when review determines the edit should not be made.
  Re-import the next GEDCOM export to bring the changed master data into a new snapshot.
