# Local library contract

Goal: keep public-domain state/county publications (histories, biographical records, atlases, rosters, church/cemetery transcriptions) locally for the places where many tree people lived, and search them by page and by name mention.

Storage: a separate SQLite file `library.db` next to `evidence.db` (`<data_dir>/library.db`, path from `app.library_db`, default sibling of evidence_db). Never in git. Opened by `genealogy_agent/library_store.py::LibraryStore(path)`.

## Schema (owned by unit LibraryStore; others use the API only)
```sql
volumes(
  id INTEGER PRIMARY KEY, source TEXT NOT NULL,          -- 'internet_archive'
  external_id TEXT NOT NULL, title TEXT, year INTEGER, url TEXT,
  kind TEXT,           -- county_history|biographical|atlas|roster|church|cemetery|directory|genealogy|state_history|other
  status TEXT NOT NULL DEFAULT 'candidate',              -- candidate|queued|fetching|fetched|indexed|duplicate|rejected|failed
  relevance REAL, reason TEXT, pages INTEGER, bytes INTEGER,
  discovered_at TEXT, fetched_at TEXT, indexed_at TEXT, error TEXT,
  volume_no TEXT, imagecount INTEGER, work_key TEXT, duplicate_of INTEGER REFERENCES volumes(id),
  fingerprint BLOB, shingles INTEGER, contributor TEXT,
  UNIQUE(source, external_id))
volume_places(volume_id INTEGER, country TEXT, state TEXT, county TEXT,
  PRIMARY KEY(volume_id, country, state, county))  -- county is empty for state-level coverage
pages(volume_id INTEGER, page_no INTEGER, label TEXT, text TEXT, PRIMARY KEY(volume_id, page_no))
pages_fts  -- FTS5(text, content='pages', content_rowid=rowid) with porter+unicode61 remove_diacritics
mentions(id INTEGER PRIMARY KEY, volume_id INTEGER, page_no INTEGER,
  surname TEXT, given TEXT, surname_folded TEXT, soundex TEXT, dm TEXT,   -- dm: one row per DM code
  start INTEGER, end INTEGER, snippet TEXT)
  -- indexes: (soundex), (dm), (surname_folded), (volume_id, page_no)
mention_matches(mention_id INTEGER, tree TEXT, xref TEXT, score REAL, reasons TEXT, status TEXT DEFAULT 'candidate',
  PRIMARY KEY(mention_id, tree, xref))   -- status candidate|promoted|rejected
```

## Python API
`LibraryStore` (unit LibraryStore):
- `upsert_volume(**fields) -> id` adds the discovered place to coverage. `volume(id)` and `volumes(status=None, state=None, county=None)` return a `places` list on each volume.
- `add_pages(volume_id, pages: Iterable[(page_no, label, text)])` (replaces; updates FTS)
- `add_mentions(volume_id, rows)` (replaces for volume)
- `search(query, *, state=None, county=None, kind=None, limit=50) -> list[{volume_id, title, page_no, label, snippet, url}]` (FTS5, bm25, snippet with highlight)
- `mentions(surname=None, soundex=None, dm=None, volume_id=None, limit=...)`
- `add_matches(rows)`, `matches(tree, xref=None, status=None)`, `set_match_status(...)`
- `stats()`

`genealogy_agent/library_fetch.py` (unit LibraryStore):
- `fetch_internet_archive(identifier, http) -> list[(page_no, label, text)]` using `https://archive.org/download/<id>/<id>_djvu.xml` (page-split) or `_djvu.txt` split on form feeds (\f) as fallback; page labels from `_page_numbers.json` when present.
- The persistent download queue (`source='library_ia'`) checks rights and volume metadata in the same request. It skips a scan if the same title and year in the same state have the same known volume or part, or both scans are explicitly single-volume. Unknown volume numbers and image counts are never proof of duplication.
- After mention indexing, the worker compares the OCR with indexed scans in the same state. The same check is available for existing books as `library_dedupe(dry_run=False)`, which returns `fingerprinted` volume IDs, score pairs, and actions. A preview makes no changes to the indexed collection. Applying the check removes the duplicate's pages and unreviewed mentions/matches, but keeps its catalog entry and `duplicate_of` link. Promoted and rejected decisions are protected across all trees. If neither scan has decisions, the scan indexed first wins, then the native Internet Archive scan, then the scan with more pages, then the lower volume ID.

`genealogy_agent/library_plan.py` (unit Planner):
- `priority_places(workflow, *, ancestors_of=None, min_people=5, level='county') -> list[{country, state, county, people, ancestor_years, start, end}]` from the place index (direct + inferred presence), sorted by people desc.
- `discover(place, *, http) -> list[volume candidates]` via Internet Archive advancedsearch (mediatype:texts, public-domain era `date:[* TO 1928]`, title/subject/description matching the county+state; plus state-level kinds: rosters, adjutant general reports, gazetteers) with a relevance score (title patterns: 'history of X county', 'biographical', 'atlas', 'roster', 'portrait and biographical record', 'centennial', 'pioneer') and kind classification.
- `plan_library(workflow, *, ancestors_of=None, min_people=5, max_volumes_per_place=8) -> {places, candidates}` and `enqueue_library(volume_ids)`.

`genealogy_agent/library_mentions.py` (unit Mentions):
- `extract_mentions(page_text) -> rows` — person-name mentions: capitalized name sequences incl. initials, 'Mr./Mrs.', 'née', inverted 'Smith, John', OCR hyphenation joins; surname folded + names.soundex + names.dm_soundex.
- `match_volume(workflow, store, volume_id, tree)` — match mentions to tree people via phonetic blocks on surname, given-name equivalence, and scope: the person must have direct or inferred presence in one of the volume's covered places during the volume's coverage years (publication year − 120 through publication year). Co-mentions of relatives on the same page raise the score. Adding a county refreshes affected trees' matches; numeric scan aliases always use the keeper's coverage.
- `extract_and_match(volume_id)` hook used by the fetch job.
- `library_mentions_for(xref) -> ranked passages` (snippet, page, volume, score, reasons).

## Workflow / MCP / bus skills (unit Planner owns wiring for all)
`library_plan(ancestors_of?, min_people=5, max_volumes_per_place=8)`, `library_enqueue(volume_ids|all_candidates_above=0.6)`, `library_status()`, `library_dedupe(dry_run=False)`, `library_search(query, state?, county?, kind?, limit)`, `library_mentions(xref, limit)`, `library_promote(match_id|mention_id+xref, note)` → creates evidence (kind document, title `<volume title> (<year>), p. <label>`, url to IA page `https://archive.org/details/<id>/page/n<page_no>`, text = page snippet) and marks match promoted. Bus handlers sync work via `@_threaded`.

## Rules
- Only public-domain, freely downloadable Internet Archive texts are fetched automatically. HathiTrust/Google Books: search-and-cite only (no bulk download).
- No new Python dependencies (stdlib + requests already present).
- Tests synthetic; mocked HTTP fixtures in real IA response shapes.
