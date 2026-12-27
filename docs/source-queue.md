# Background archive searches

The source queue finds leads in public historical archives without making a research session wait on network calls. It is off by default. The Tolltop bus config enables `source_queue.enabled`; `source_queue.stale_minutes` defaults to 5. MCP can plan or enqueue work, but only the enabled bus process drains it. Both must point to the same evidence database.

1. Use `source_plan` with a GEDCOM `person` or a research `task_id` to preview queries. Optionally pass `sources` to restrict the plan. The planner does not search for potentially living people (no known death and no birth at least 120 years ago).
2. Use `source_enqueue` with the same arguments. With neither subject, it queues the least-confident open tasks first (`kinds` and `limit` are optional). Duplicate person/source/query work is shared across tasks. Only historical names, variants, and relevant locations or time bounds are sent to archive APIs. Keep the evidence database private.
3. Use `source_queue_status` to see per-source counts, today's requests (UTC), and the earliest eligible run (as a Unix timestamp). Sources run independently. Temporary failures retry with an increasing delay, starting at a minute. An HTTP 429 pauses the whole source and honors `Retry-After`, including across restarts. Searches fail after five unsuccessful attempts; enqueue the same plan again to retry. Missing credentials cause a skip without spending budget. After fixing setup and restarting the worker, enqueue again to retry skipped automated searches. Manual-only sources produce clickable links without requesting anything from the site.
4. Use `source_hits` by `person`, `task_id`, or `search_id`. A task's notes also list each completed source's count and up to three links. A publication place is not evidence of a person's residence. Use `source_hit_promote` with a hit ID and optional note to cite a selected lead in the evidence overlay; this is not a confirmation of identity.

## Sources and setup

Limits below are the queue's caps, not guarantees of service quotas. Each queued automated search makes at most one request and keeps at most 15 leads; the Archive's catalog and full-text queries are separate jobs sharing the same budget. Keep other scripts using the same provider within that provider's limits as well.

| Source ID | Coverage | Enable or obtain access | Minimum spacing / daily cap | Storage and terms |
|---|---|---|---|---|
| `open_archives` | Dutch civil and church records; selected partner archives elsewhere | No key. [Open Archives API](https://www.openarchieven.nl/api/docs/) | 1 s / 20,000 | Metadata citations only. API responses are cached by the provider for one day; no local response cache. |
| `loc_newspapers` | Chronicling America, United States, 1770–1963 | No key. [LoC JSON API](https://www.loc.gov/apis/json-and-yaml/) | 6 s / 14,000 | Metadata citations only, no OCR persisted. [LoC limits](https://www.loc.gov/apis/json-and-yaml/working-within-limits/); 429 waits at least one hour. |
| `internet_archive` | Books, county histories and genealogies; catalog and full text | No key. [Archive automated access policy](https://archive.org/developers/bots.html) | 1 s / 5,000 | Metadata citations only, descriptive user agent; no scans or book text retained. |
| `ddb` | Deutsches Zeitungsportal, German newspapers, 1671–1950 | Create a DDB account; generate `DDB_API_KEY` in [Meine DDB](https://www.deutsche-digitale-bibliothek.de/user/apikey). See [DDB interfaces](https://pro.deutsche-digitale-bibliothek.de/daten-nutzen/schnittstellen). | 1 s / 5,000 | Metadata citations only; no OCR stored. Queue cap is conservative, not a published quota. |
| `nara` | U.S. federal census, military and pension catalog leads | Request a read-only `NARA_API_KEY` from [Catalog_API@nara.gov](mailto:Catalog_API@nara.gov). [NARA API help](https://www.archives.gov/research/catalog/help/api) | 1 s / 250 | Title and catalog URL only, no API response caching or raw record storage. NARA's default key limit is 10,000/month. |
| `delpher` | Dutch newspapers, 1618–1995 | Apply for legal access via [KB's dataset page](https://www.kb.nl/en/research-find/datasets/delpher-newspapers). Set `DELPHER_ENABLED=true` only after approval; if KB supplies a different SRU endpoint, set `DELPHER_SRU_URL`. | 1 s / 5,000 | Metadata citations only. Observe KB's access terms, including restrictions on newer titles. |
| `trove` | Australian newspapers, 1803–1955 | Create a Trove account and apply for `TROVE_API_KEY` via [Trove API](https://trove.nla.gov.au/about/create-something/using-api). | 1 s / 10,000 | Metadata citations only. Check approved usage terms; commercial reuse requires separate permission. |
| `europeana` | German, Dutch, and Swiss heritage collections | Create a Europeana account and [request an API key](https://pro.europeana.eu/page/get-api) for `EUROPEANA_API_KEY`. | 1 s / 5,000 | Europeana metadata is CC0; individual item rights vary. No media downloaded. |
| `google_books` | Books and published genealogies | Public API works without a key. For project quota, enable Books API in Google Cloud and supply `GOOGLE_BOOKS_API_KEY`. [Google Books API](https://developers.google.com/books/docs/v1/using) | 1 s / 1,000 | Metadata citations only; no book text or excerpts retained. Check project quota when configured. |
| `familysearch`, `ancestry`, `fold3`, `genealogybank`, `archion`, `findagrave` | Manual research | Browser access only; an account or subscription may be required. | No network requests | A search or entry link only. |

This product uses the National Archives Catalog API but is not endorsed or certified by the National Archives and Records Administration.

## Fit review hook

`SourceWorker.on_hits(search, hits)` receives persisted, terms-filtered hits after successful storage and task notes. When the workflow exposes `judge_person_fit`, the hook runs it locally and saves the ranked review with the search. Otherwise the leads and notes remain available and hits are flagged for review. A fit review is advisory; it does not promote a hit or change a family relationship.
