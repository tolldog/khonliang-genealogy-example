# Local library

Build a searchable local collection of historical publications for places where people in your tree lived. The library stores OCR page text, finds possible name mentions, and ranks them against people in the selected tree. Treat a match as a lead: check the page and the person before adding it to evidence.

## Plan, download, and search

1. Call `library_plan` to count people with direct or inferred presence in each county and state and queue Internet Archive discovery for US places. The response includes `places`, `queued_discoveries` (job IDs), and `existing_candidates` (already discovered books). Enable the bus service's background source queue with `source_queue.enabled: true`. View discovery progress with `source_queue_status`, or call `library_plan` again with the same scope to see books found so far. By default a place needs five people and discovery keeps up to eight books per place. Use `ancestors_of` to limit the people counted. For low-density locations, use `xref` to include places for a person and their surname lines regardless of the minimum, or give explicit `places`, for example `[{"country":"US","state":"Ohio","county":"Harrison"}]`. Omit `county` for state publications. Set `discover_now: true` to search immediately for an explicit list of at most five places.
2. Review the books, then run `library_enqueue` with selected `volume_ids`. Alternatively, set `all_candidates_above` to queue candidates at or above a relevance score (default `0.6` when no IDs are supplied). Downloads also run in the background. Use `library_status` to see the local collection's progress.
3. Use `library_search` with a page-text query such as `"Ada Example" AND township`. Optional `state`, `county`, and `kind` filters narrow the results. Search results cite the volume and page; OCR errors can cause missed hits.
4. Call `library_mentions` with a person's `xref` to review ranked passages. Use `library_promote` with `match_id` or both `mention_id` and `xref`, and optionally a `note`, to write document evidence with a link to the original page. This changes the local evidence overlay, not the master tree.

## Duplicate scans

Discovery recognizes histories named for several counties, such as *Blackford and Grant Counties*. Discovering a book for a second county adds that county to its coverage, so searches and name matching include both counties. When scans of the same book have the same known volume number, the library can skip a repeat download. Otherwise it compares OCR after indexing. Different numbered volumes are kept separate.

For books already in the library, start with `library_dedupe(dry_run=true)`. The preview lists the matching volume IDs, estimated text overlap, and which scan would be kept. Run `library_dedupe` without `dry_run` to apply the changes. A duplicate keeps its catalog entry but no longer appears in page search or mention results. Its county coverage carries over to the retained scan. The library queues matching on that scan for trees that still need it, and `library_enqueue` and `library_rematch` accept either scan's ID. A scan with a promoted or rejected mention is not discarded; if both scans have decisions, both are kept. `library_status` includes the duplicate count and covered places.

## Storage and use rules

The library is stored in `library.db` beside `evidence.db` by default; override its location with `app.library_db`. Keep these databases out of version control. The library holds volume metadata, page text, and matches; promoted citations and snippets go into the separate evidence database.

Automatic fetching is limited to freely downloadable public-domain Internet Archive texts. Discovery and automatic downloads use a conservative publication cutoff of 1928; a catalog date alone does not prove that a particular edition is public domain. Respect item rights and site terms. Do not bypass borrowing, login, or download restrictions. HathiTrust and Google Books are search-and-cite only; do not bulk download from them.
