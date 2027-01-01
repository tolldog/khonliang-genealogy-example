"""Local full-text and person-mention index for archival volumes."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from threading import Lock

from .library_dedupe import (
    catalog_identity,
    catalog_imagecount,
    duplicate_scores,
    fingerprint,
    keeper_rank,
)
from .names import fold
from .places import place_name
from .review_storage import REVIEW_SCHEMA

_SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
    title TEXT, year INTEGER, url TEXT, kind TEXT,
    status TEXT NOT NULL DEFAULT 'candidate', relevance REAL, reason TEXT,
    pages INTEGER, bytes INTEGER, discovered_at TEXT, fetched_at TEXT, error TEXT,
    UNIQUE(source, external_id)
);
CREATE TABLE IF NOT EXISTS volume_places (
    volume_id INTEGER NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
    country TEXT NOT NULL, state TEXT NOT NULL, county TEXT NOT NULL,
    PRIMARY KEY(volume_id, country, state, county)
);
CREATE INDEX IF NOT EXISTS volume_places_region ON volume_places(state, county, volume_id);
CREATE TABLE IF NOT EXISTS volume_match_pending (
    volume_id INTEGER NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
    tree TEXT NOT NULL, token TEXT NOT NULL, PRIMARY KEY(volume_id, tree)
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY, volume_id INTEGER REFERENCES volumes(id) ON DELETE CASCADE,
    page_no INTEGER, label TEXT, text TEXT, UNIQUE(volume_id, page_no)
);
CREATE TABLE IF NOT EXISTS mentions (
    id INTEGER PRIMARY KEY, volume_id INTEGER REFERENCES volumes(id) ON DELETE CASCADE,
    page_no INTEGER,
    surname TEXT, given TEXT, surname_folded TEXT, soundex TEXT, dm TEXT,
    start INTEGER, end INTEGER, snippet TEXT
);
CREATE INDEX IF NOT EXISTS mentions_soundex ON mentions(soundex);
CREATE INDEX IF NOT EXISTS mentions_dm ON mentions(dm);
CREATE INDEX IF NOT EXISTS mentions_surname ON mentions(surname_folded);
CREATE INDEX IF NOT EXISTS mentions_page ON mentions(volume_id, page_no);
CREATE TABLE IF NOT EXISTS mention_matches (
    mention_id INTEGER REFERENCES mentions(id) ON DELETE CASCADE, tree TEXT, xref TEXT,
    score REAL, reasons TEXT, status TEXT DEFAULT 'candidate', PRIMARY KEY(mention_id, tree, xref)
);
CREATE INDEX IF NOT EXISTS mention_matches_tree ON mention_matches(tree, xref);
CREATE TABLE IF NOT EXISTS volume_matches (
    volume_id INTEGER NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
    tree TEXT NOT NULL, matched_at TEXT NOT NULL, PRIMARY KEY(volume_id, tree)
);
CREATE INDEX IF NOT EXISTS volume_matches_tree ON volume_matches(tree);
"""

_FTS = """CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    text, content='pages', content_rowid='id', tokenize='porter unicode61 remove_diacritics 2'
)"""
_FTS_TRIGGERS = {
    "pages_fts_insert": """CREATE TRIGGER IF NOT EXISTS pages_fts_insert AFTER INSERT ON pages BEGIN
        INSERT INTO pages_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    "pages_fts_delete": """CREATE TRIGGER IF NOT EXISTS pages_fts_delete AFTER DELETE ON pages BEGIN
        INSERT INTO pages_fts(pages_fts, rowid, text) VALUES ('delete', old.id, old.text);
    END""",
}

_VOLUME_MIGRATIONS = {
    "volume_no": "TEXT",
    "imagecount": "INTEGER",
    "work_key": "TEXT",
    "duplicate_of": "INTEGER REFERENCES volumes(id)",
    "fingerprint": "BLOB",
    "shingles": "INTEGER",
    "contributor": "TEXT",
    "indexed_at": "TEXT",
    "coverage_revision": "INTEGER NOT NULL DEFAULT 0",
}
_VOLUME_FIELDS = (
    set(
        "source external_id title year url kind status relevance "
        "reason pages bytes discovered_at fetched_at error".split()
    )
    | _VOLUME_MIGRATIONS.keys()
)
_COVERAGE = """(SELECT json_group_array(json_object(
    'country', nullif(country, ''), 'state', nullif(state, ''), 'county', nullif(county, '')
)) FROM volume_places WHERE volume_id=v.id) AS places"""
_MENTION_COLUMNS = "page_no surname given surname_folded soundex dm start end snippet".split()
_INITIALIZED = {}
_SCHEMA_LOCK = Lock()


def _volume_fields(fields, *, identity=False):
    allowed = _VOLUME_FIELDS if identity else _VOLUME_FIELDS - {"source", "external_id"}
    if unknown := fields.keys() - allowed:
        raise ValueError(f"Unknown volume fields: {', '.join(sorted(unknown))}")
    return fields


def _filters(**fields):
    pairs = [(key, value) for key, value in fields.items() if value is not None]
    return "".join(f" AND {key}=?" for key, _ in pairs), tuple(value for _, value in pairs)


def _place_filter(state, county):
    where, params = _filters(
        state=place_name(state) if state is not None else None,
        county=place_name(county) if county is not None else None,
    )
    if not where:
        return "", ()
    return f" AND EXISTS (SELECT 1 FROM volume_places WHERE volume_id=v.id{where})", params


def _with_coverage(row):
    volume = dict(row)
    volume["places"] = json.loads(row["places"])
    return volume


def _page_snippet(text, query):
    match = re.search(re.escape(query), text, flags=re.IGNORECASE)
    if match is None:
        return text[:160]
    start, end = match.span()
    left, right = max(0, start - 70), min(len(text), end + 70)
    return (
        ("…" if left else "")
        + text[left:start]
        + "<b>"
        + text[start:end]
        + "</b>"
        + (text[end:right])
        + ("…" if right < len(text) else "")
    )


class LibraryStore:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        fts = _INITIALIZED.get(self.path)
        if fts is None:
            with _SCHEMA_LOCK:
                fts = _INITIALIZED.get(self.path)
                if fts is None:
                    fts = _INITIALIZED[self.path] = self._initialize()
        self._fts = fts

    def _initialize(self):
        with self._transaction() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            for statement in REVIEW_SCHEMA:
                db.execute(statement)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(volumes)")}
            for name, definition in _VOLUME_MIGRATIONS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE volumes ADD COLUMN {name} {definition}")
            db.execute("CREATE INDEX IF NOT EXISTS volumes_work_key ON volumes(work_key)")
            if "county" in columns:
                for id, covered_id, country, state, county in db.execute(
                    """SELECT v.id, coalesce(k.id, v.id), v.country, v.state, v.county
                    FROM volumes v LEFT JOIN volumes k
                    ON k.id=v.duplicate_of AND k.status='indexed' ORDER BY v.id"""
                ):
                    if country or state or county:
                        self._add_place(
                            db,
                            covered_id,
                            country or "",
                            state or "",
                            county or "",
                            invalidate=id != covered_id,
                        )
                for column in ("county", "state", "country"):
                    db.execute(f"ALTER TABLE volumes DROP COLUMN {column}")
            if "work_key" not in columns:
                db.executemany(
                    "UPDATE volumes SET work_key=?, volume_no=? WHERE id=?",
                    (
                        (*catalog_identity(title, year), id)
                        for id, title, year in db.execute("SELECT id, title, year FROM volumes")
                    ),
                )
            if "indexed_at" not in columns:
                db.execute(
                    """UPDATE volumes SET indexed_at=coalesce(
                        (SELECT min(matched_at) FROM volume_matches WHERE volume_id=volumes.id),
                        fetched_at) WHERE status='indexed'"""
                )
            existing = db.execute("""SELECT count(*) FROM sqlite_master
                WHERE name IN ('pages_fts', 'pages_fts_insert', 'pages_fts_delete')""").fetchone()[
                0
            ]
            try:
                db.execute(_FTS)
                db.execute("SELECT rowid FROM pages_fts LIMIT 0")
            except sqlite3.OperationalError as exc:
                if "no such module: fts5" not in str(exc).lower():
                    raise
                if existing:
                    for name in _FTS_TRIGGERS:
                        db.execute(f"DROP TRIGGER IF EXISTS {name}")
                return False
            for statement in _FTS_TRIGGERS.values():
                db.execute(statement)
            if existing != 1 + len(_FTS_TRIGGERS):
                db.execute("INSERT INTO pages_fts(pages_fts) VALUES ('rebuild')")
            return True

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def upsert_volume(
        self,
        *,
        expected_status=None,
        prefer_higher_relevance=False,
        country=None,
        state=None,
        county=None,
        **fields,
    ):
        if "title" in fields and "year" in fields and "work_key" not in fields:
            work_key, volume_no = catalog_identity(fields["title"], fields["year"])
            fields["work_key"] = work_key
            fields.setdefault("volume_no", volume_no)
        _volume_fields(fields, identity=True)
        updates = ", ".join(
            f"{key}=excluded.{key}" for key in fields if key not in {"source", "external_id"}
        )
        conflict = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
        params = ()
        if updates and expected_status is not None:
            conflict += " WHERE volumes.status=?"
            params = (expected_status,)
            if prefer_higher_relevance:
                conflict += " AND coalesce(excluded.relevance, 0)>=coalesce(volumes.relevance, 0)"
        with self._transaction() as db:
            db.execute(
                f"""INSERT INTO volumes ({", ".join(fields)})
                VALUES ({", ".join("?" for _ in fields)})
                ON CONFLICT(source, external_id) {conflict}""",
                (*fields.values(), *params),
            )
            row = db.execute(
                """SELECT v.id, coalesce(k.id, v.id) AS covered_id FROM volumes v
                LEFT JOIN volumes k ON k.id=v.duplicate_of AND k.status='indexed'
                WHERE v.source=? AND v.external_id=?""",
                (fields["source"], fields["external_id"]),
            ).fetchone()
            if country or state or county:
                self._add_place(
                    db,
                    row["covered_id"],
                    (country or "").strip().upper(),
                    place_name(state or ""),
                    place_name(county or ""),
                )
            return row["id"]

    @staticmethod
    def _add_place(db, id, country, state, county, *, invalidate=True):
        added = db.execute(
            """INSERT OR IGNORE INTO volume_places
            SELECT ?, ?, ?, ? WHERE ?<>'' OR NOT EXISTS (
                SELECT 1 FROM volume_places WHERE volume_id=? AND country=? AND state=? AND county<>''
            )""",
            (id, country, state, county, county, id, country, state),
        )
        if not added.rowcount:
            return
        if county:
            db.execute(
                "DELETE FROM volume_places WHERE volume_id=? AND country=? AND state=? AND county=''",
                (id, country, state),
            )
        if not invalidate:
            return
        db.execute("UPDATE volumes SET coverage_revision=coverage_revision+1 WHERE id=?", (id,))
        db.execute(
            """INSERT OR IGNORE INTO volume_match_pending
            SELECT volume_id, tree, lower(hex(randomblob(16))) FROM volume_matches WHERE volume_id=?""",
            (id,),
        )
        db.execute("DELETE FROM volume_matches WHERE volume_id=?", (id,))

    def set_status(self, id, status, *, expected_status=None, **fields):
        fields = _volume_fields({"status": status, **fields})
        condition, params = _filters(status=expected_status)
        with self._transaction() as db:
            result = db.execute(
                f"UPDATE volumes SET {', '.join(f'{key}=?' for key in fields)} "
                f"WHERE id=?{condition}",
                (*fields.values(), id, *params),
            )
            return bool(result.rowcount)

    def volume(self, id, *, resolve_duplicate=False):
        target = (
            "coalesce((SELECT duplicate_of FROM volumes WHERE id=?), ?)"
            if resolve_duplicate
            else "?"
        )
        params = (id, id) if resolve_duplicate else (id,)
        with self._transaction() as db:
            row = db.execute(
                f"SELECT v.*, {_COVERAGE} FROM volumes v WHERE id={target}", params
            ).fetchone()
            return _with_coverage(row) if row else None

    def volumes(self, status=None, state=None, county=None):
        where, params = _filters(status=status)
        places, place_params = _place_filter(state, county)
        with self._transaction() as db:
            return [
                _with_coverage(row)
                for row in db.execute(
                    f"SELECT v.*, {_COVERAGE} FROM volumes v WHERE 1{where}{places} ORDER BY id",
                    (*params, *place_params),
                )
            ]

    def prepare_download(self, volume_id, metadata):
        """Record catalog identity and reserve a download, or return its existing keeper."""
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            volume = db.execute("SELECT * FROM volumes WHERE id=?", (volume_id,)).fetchone()
            raw_title = metadata.get("title")
            title = (
                raw_title if isinstance(raw_title, str) and raw_title.strip() else volume["title"]
            )
            work_key, number = catalog_identity(title, volume["year"], metadata.get("volume"))
            if not metadata.get("volume"):
                number = volume["volume_no"] or number
            contributor = metadata.get("contributor")
            if isinstance(contributor, list):
                contributor = " ".join(str(value) for value in contributor)
            if not isinstance(contributor, str) or not contributor.strip():
                contributor = volume["contributor"]
            images = catalog_imagecount(metadata.get("imagecount")) or volume["imagecount"]
            keeper = None
            if work_key and number:
                keeper = db.execute(
                    """SELECT v.id FROM volumes v WHERE work_key=? AND volume_no=?
                        AND v.id<>? AND status IN ('indexed', 'fetching', 'fetched')
                        AND EXISTS (
                            SELECT 1 FROM volume_places candidate JOIN volume_places other
                            ON candidate.country=other.country AND candidate.state=other.state
                            WHERE candidate.volume_id=? AND other.volume_id=v.id
                        )
                        ORDER BY (status='indexed') DESC, coalesce(indexed_at, fetched_at), v.id
                        LIMIT 1""",
                    (work_key, number, volume_id, volume_id),
                ).fetchone()
            db.execute(
                """UPDATE volumes SET work_key=?, volume_no=?, imagecount=?, contributor=?
                    WHERE id=?""",
                (work_key, number, images, contributor, volume_id),
            )
            if keeper:
                keeper_id = keeper["id"]
                # Do not move coverage until the keeper is indexed and its jobs can be redirected.
                self._set_duplicate(
                    db, volume_id, keeper_id, "Matching catalog title/year and volume."
                )
                return keeper_id
            db.execute(
                """UPDATE volumes SET status='fetching', duplicate_of=NULL,
                   reason=CASE WHEN status='duplicate' THEN NULL ELSE reason END WHERE id=?""",
                (volume_id,),
            )
            return None

    @staticmethod
    def _set_duplicate(db, loser, keeper, reason):
        db.execute(
            """UPDATE volumes SET status='duplicate', duplicate_of=?, reason=?, error=NULL
                WHERE id=?""",
            (keeper, reason, loser),
        )
        db.execute("UPDATE volumes SET duplicate_of=? WHERE duplicate_of=?", (keeper, loser))

    @classmethod
    def _mark_duplicate(cls, db, loser, keeper, reason, requesting_trees):
        cls._set_duplicate(db, loser, keeper, reason)
        for country, state, county in db.execute(
            "SELECT country, state, county FROM volume_places WHERE volume_id=?", (loser,)
        ):
            cls._add_place(db, keeper, country, state, county)
        db.execute("DELETE FROM volume_places WHERE volume_id=?", (loser,))
        db.execute(
            """INSERT OR IGNORE INTO volume_match_pending
            SELECT ?, trees.tree, lower(hex(randomblob(16))) FROM (
                SELECT tree FROM volume_matches WHERE volume_id=?
                UNION SELECT tree FROM volume_match_pending WHERE volume_id=?
                UNION SELECT mm.tree FROM mention_matches mm
                      JOIN mentions m ON m.id=mm.mention_id WHERE m.volume_id=?
            ) AS trees WHERE NOT EXISTS (
                SELECT 1 FROM volume_matches vm WHERE vm.volume_id=? AND vm.tree=trees.tree
            )""",
            (keeper, loser, loser, loser, keeper),
        )
        db.executemany(
            """INSERT OR IGNORE INTO volume_match_pending
            SELECT ?, ?, lower(hex(randomblob(16))) WHERE NOT EXISTS (
                SELECT 1 FROM volume_matches WHERE volume_id=? AND tree=?
            )""",
            ((keeper, tree, keeper, tree) for tree in requesting_trees),
        )
        db.execute("DELETE FROM volume_match_pending WHERE volume_id=?", (loser,))
        db.execute("DELETE FROM pages WHERE volume_id=?", (loser,))
        db.execute("DELETE FROM mentions WHERE volume_id=?", (loser,))
        db.execute("DELETE FROM volume_matches WHERE volume_id=?", (loser,))

    def finalize_duplicate(self, id, requesting_trees):
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT v.duplicate_of AS keeper, v.reason FROM volumes v
                JOIN volumes k ON k.id=v.duplicate_of WHERE v.id=? AND k.status='indexed'""",
                (id,),
            ).fetchone()
            if row:
                self._mark_duplicate(db, id, row["keeper"], row["reason"], requesting_trees)
                return row["keeper"]
            return None

    def pending_matches(self):
        with self._transaction() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT p.volume_id, p.tree, p.token, v.relevance
                    FROM volume_match_pending p JOIN volumes v ON v.id=p.volume_id
                    WHERE v.status='indexed' ORDER BY p.volume_id, p.tree"""
                )
            ]

    def clear_pending_matches(self, jobs):
        with self._transaction() as db:
            db.executemany(
                "DELETE FROM volume_match_pending WHERE volume_id=? AND tree=? AND token=?",
                ((job["volume_id"], job["tree"], job["token"]) for job in jobs),
            )

    @staticmethod
    def _indexed_for_dedupe(db, volume_id):
        scope = ""
        params = ()
        if volume_id is not None:
            scope = """AND EXISTS (
                SELECT 1 FROM volume_places focus JOIN volume_places other
                ON focus.country=other.country AND focus.state=other.state
                JOIN volumes selected ON selected.id=focus.volume_id AND selected.status='indexed'
                WHERE focus.volume_id=? AND other.volume_id=v.id AND focus.state<>''
            )"""
            params = (volume_id,)
        return db.execute(
            f"""SELECT id, volume_no, work_key, external_id, contributor, indexed_at,
                fetched_at, pages, fingerprint, shingles,
                (SELECT json_group_array(json_array(country, state)) FROM (
                    SELECT DISTINCT country, state FROM volume_places WHERE volume_id=v.id AND state<>''
                )) AS regions,
                EXISTS(
                    SELECT 1 FROM mentions m JOIN mention_matches mm ON mm.mention_id=m.id
                    WHERE m.volume_id=v.id AND mm.status IN ('promoted', 'rejected')
                ) AS decided
                FROM volumes v WHERE status='indexed' {scope} ORDER BY id""",
            params,
        )

    def dedupe(self, *, dry_run=False, volume_id=None, requests_for=None):
        """Fingerprint indexed OCR and remove only scans that directly match a keeper."""
        computed = {}
        with self._transaction() as db:
            db.execute("BEGIN")
            rows = [dict(row) for row in self._indexed_for_dedupe(db, volume_id)]
            for row in rows:
                if row["fingerprint"] is None:
                    id = row["id"]
                    computed[id] = fingerprint(
                        text
                        for (text,) in db.execute(
                            "SELECT text FROM pages WHERE volume_id=? ORDER BY page_no", (id,)
                        )
                    )
            if not dry_run:
                # Don't hold the write lock while reading and hashing full OCR volumes.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                rows = [dict(row) for row in self._indexed_for_dedupe(db, volume_id)]

            fingerprinted = []
            ready = []
            for row in rows:
                if row["fingerprint"] is None:
                    if row["id"] not in computed:
                        continue  # Indexed after the snapshot; its own worker will check it.
                    row["fingerprint"], row["shingles"] = computed[row["id"]]
                    fingerprinted.append(row["id"])
                    if not dry_run:
                        db.execute(
                            "UPDATE volumes SET fingerprint=?, shingles=? WHERE id=?",
                            (*computed[row["id"]], row["id"]),
                        )
                row["regions"] = {tuple(region) for region in json.loads(row["regions"])}
                ready.append(row)

            pairs = []
            if ready:
                ready.sort(key=keeper_rank)
                removed = set()
                for i, keeper in enumerate(ready):
                    keep_id = keeper["id"]
                    if keep_id in removed:
                        continue
                    for j in range(i + 1, len(ready)):
                        other = ready[j]
                        other_id = other["id"]
                        if other_id in removed or (
                            volume_id is not None and volume_id not in (keep_id, other_id)
                        ):
                            continue
                        if keeper["regions"].isdisjoint(other["regions"]):
                            continue
                        match = duplicate_scores(keeper, other)
                        if match is None:
                            continue
                        jaccard, containment = match
                        both_decided = keeper["decided"] and other["decided"]
                        pairs.append(
                            {
                                "volume_ids": sorted((keep_id, other_id)),
                                "jaccard": jaccard,
                                "containment": containment,
                                "action": "keep_both" if both_decided else "mark_duplicate",
                                "keeper_id": None if both_decided else keep_id,
                                "duplicate_id": None if both_decided else other_id,
                            }
                        )
                        reason = f"OCR resemblance: Jaccard {jaccard:.3f}, containment {containment:.3f}."
                        if both_decided:
                            if not dry_run:
                                for id, peer in ((keep_id, other_id), (other_id, keep_id)):
                                    db.execute(
                                        "UPDATE volumes SET reason=? WHERE id=?",
                                        (
                                            f"Possible duplicate of {peer}; both have decisions. {reason}",
                                            id,
                                        ),
                                    )
                        else:
                            removed.add(other_id)
                            if not dry_run:
                                requesting_trees = requests_for(other_id) if requests_for else ()
                                self._mark_duplicate(
                                    db, other_id, keep_id, reason, requesting_trees
                                )
            return {
                "dry_run": dry_run,
                "fingerprinted": fingerprinted,
                "pairs": sorted(pairs, key=lambda pair: pair["volume_ids"]),
            }

    def add_pages(self, volume_id, pages):
        with self._transaction() as db:
            db.execute("DELETE FROM pages WHERE volume_id=?", (volume_id,))
            db.executemany(
                "INSERT INTO pages(volume_id, page_no, label, text) VALUES (?, ?, ?, ?)",
                ((volume_id, page_no, label, text) for page_no, label, text in pages),
            )
            db.execute(
                """UPDATE volumes SET (pages, bytes) = (
                SELECT count(*), coalesce(sum(length(CAST(text AS BLOB))), 0)
                FROM pages WHERE volume_id=?), fingerprint=NULL, shingles=NULL WHERE id=?""",
                (volume_id, volume_id),
            )

    def pages(self, volume_id):
        with self._transaction() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT volume_id, page_no, label, text FROM pages "
                    "WHERE volume_id=? ORDER BY page_no",
                    (volume_id,),
                )
            ]

    def search(self, query, *, state=None, county=None, kind=None, limit=50):
        query = query.strip()
        if not query:
            return []
        places, place_params = _place_filter(state, county)
        where, kind_params = _filters(kind=kind)
        where += places
        params = (*kind_params, *place_params)
        with self._transaction() as db:
            select = "SELECT p.volume_id, v.title, p.page_no, p.label, v.url"
            join = "JOIN volumes v ON v.id=p.volume_id"
            if self._fts:
                sql = f"""{select}, snippet(pages_fts, 0, '<b>', '</b>', '…', 24) AS snippet
                    FROM pages_fts JOIN pages p ON p.id=pages_fts.rowid {join}
                    WHERE pages_fts MATCH ?{where}
                    ORDER BY bm25(pages_fts), v.id, p.page_no LIMIT ?"""
                try:
                    return [dict(row) for row in db.execute(sql, (query, *params, limit))]
                except sqlite3.OperationalError as exc:
                    message = str(exc)
                    if not (
                        message.startswith(("fts5: syntax error", "no such column:"))
                        or message == "unterminated string"
                    ):
                        raise
                    # Treat ordinary names with punctuation as phrases if they are not valid FTS.
                    phrase = '"' + query.replace('"', '""') + '"'
                    return [dict(row) for row in db.execute(sql, (phrase, *params, limit))]
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = db.execute(
                f"""{select}, p.text FROM pages p {join}
                WHERE p.text LIKE ? ESCAPE '\\'{where} ORDER BY v.id, p.page_no LIMIT ?""",
                (f"%{escaped}%", *params, limit),
            )
            results = []
            for row in rows:
                result = dict(row)
                result["snippet"] = _page_snippet(result.pop("text"), query)
                results.append(result)
            return results

    def add_mentions(self, volume_id, rows):
        with self._transaction() as db:
            db.execute("DELETE FROM volume_matches WHERE volume_id=?", (volume_id,))
            db.execute("DELETE FROM mentions WHERE volume_id=?", (volume_id,))
            db.executemany(
                f"""INSERT INTO mentions(volume_id, {", ".join(_MENTION_COLUMNS)})
                VALUES (?, {", ".join("?" for _ in _MENTION_COLUMNS)})""",
                ((volume_id, *(row.get(key) for key in _MENTION_COLUMNS)) for row in rows),
            )

    def mentions(self, surname=None, soundex=None, dm=None, volume_id=None, limit=1000):
        where, params = _filters(
            surname_folded=fold(surname) if surname is not None else None,
            soundex=soundex,
            dm=dm,
            volume_id=volume_id,
        )
        with self._transaction() as db:
            return [
                dict(row)
                for row in db.execute(
                    f"SELECT * FROM mentions WHERE 1{where} ORDER BY id LIMIT ?",
                    (*params, -1 if limit is None else limit),
                )
            ]

    def add_matches(self, rows):
        with self._transaction() as db:
            self._save_matches(db, rows)

    @staticmethod
    def _save_matches(db, rows):
        db.executemany(
            """INSERT INTO mention_matches(mention_id, tree, xref, score, reasons, status)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(mention_id, tree, xref) DO UPDATE SET
            score=excluded.score, reasons=excluded.reasons""",
            (
                (
                    row["mention_id"],
                    row["tree"],
                    row["xref"],
                    row["score"],
                    json.dumps(row.get("reasons", [])),
                    row.get("status", "candidate"),
                )
                for row in rows
            ),
        )

    def replace_matches(self, volume_id, tree, rows):
        with self._transaction() as db:
            db.execute(
                """DELETE FROM mention_matches WHERE tree=? AND status='candidate'
                   AND mention_id IN (SELECT id FROM mentions WHERE volume_id=?)""",
                (tree, volume_id),
            )
            self._save_matches(db, rows)

    def matched_volume_ids(self, tree):
        with self._transaction() as db:
            return {
                row[0]
                for row in db.execute("SELECT volume_id FROM volume_matches WHERE tree=?", (tree,))
            }

    def mark_volume_matched(
        self, volume_id, tree, matched_at, *, index=False, coverage_revision=None
    ):
        with self._transaction() as db:
            update = db.execute(
                """INSERT INTO volume_matches(volume_id, tree, matched_at)
                   SELECT id, ?, ? FROM volumes WHERE id=? AND status<>'duplicate'
                   AND (? IS NULL OR coverage_revision=?)
                   ON CONFLICT(volume_id, tree) DO UPDATE SET matched_at=excluded.matched_at""",
                (tree, matched_at, volume_id, coverage_revision, coverage_revision),
            )
            if not update.rowcount:
                return False
            if index:
                db.execute(
                    """UPDATE volumes SET status='indexed', error=NULL,
                       indexed_at=coalesce(indexed_at, ?) WHERE id=? AND status='fetched'""",
                    (matched_at, volume_id),
                )
            return True

    def matches(self, tree, xref=None, status=None):
        where, params = _filters(xref=xref, status=status)
        with self._transaction() as db:
            rows = db.execute(
                f"""SELECT mm.rowid AS match_id, mm.*, m.volume_id, m.page_no,
                m.surname, m.given, m.surname_folded, m.soundex, m.dm, m.start, m.end, m.snippet,
                p.label FROM mention_matches mm JOIN mentions m ON m.id=mm.mention_id
                LEFT JOIN pages p ON p.volume_id=m.volume_id AND p.page_no=m.page_no
                WHERE mm.tree=?{where} ORDER BY mm.score DESC, mm.rowid""",
                (tree, *params),
            )
            return [dict(row) | {"reasons": json.loads(row["reasons"])} for row in rows]

    def set_match_status(self, mention_id, tree, xref, status, *, expected_status=None,
                         connection=None):
        with (self._transaction(write=True) if connection is None else nullcontext(connection)) as db:
            return bool(db.execute(
                """UPDATE mention_matches SET status=? WHERE mention_id=? AND tree=? AND xref=?
                   AND (? IS NULL OR status=?)""",
                (status, mention_id, tree, xref, expected_status, expected_status),
            ).rowcount)

    def stats(self):
        with self._transaction() as db:
            counts = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("volumes", "pages", "mentions", "mention_matches")
            }
            counts["statuses"] = dict(
                db.execute("SELECT status, count(*) FROM volumes GROUP BY status")
            )
            counts["statuses"].setdefault("duplicate", 0)
            counts["coverage"] = [
                dict(row)
                for row in db.execute(
                    """SELECT nullif(country, '') AS country, nullif(state, '') AS state,
                    nullif(county, '') AS county, count(*) AS volumes
                    FROM volume_places p JOIN volumes v ON v.id=p.volume_id
                    WHERE v.status<>'duplicate' GROUP BY p.country, p.state, p.county
                    ORDER BY p.country, p.state, p.county"""
                )
            ]
            return counts
