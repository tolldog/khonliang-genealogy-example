"""Local full-text and person-mention index for archival volumes."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock

from .names import fold
from .places import place_name


_SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
    title TEXT, year INTEGER, url TEXT, kind TEXT, country TEXT, state TEXT, county TEXT,
    status TEXT NOT NULL DEFAULT 'candidate', relevance REAL, reason TEXT,
    pages INTEGER, bytes INTEGER, discovered_at TEXT, fetched_at TEXT, error TEXT,
    UNIQUE(source, external_id)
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

_VOLUME_FIELDS = set(
    "source external_id title year url kind country state county status relevance "
    "reason pages bytes discovered_at fetched_at error".split()
)
_MENTION_COLUMNS = "page_no surname given surname_folded soundex dm start end snippet".split()
_INITIALIZED = {}
_SCHEMA_LOCK = Lock()


def _volume_fields(fields, *, identity=False):
    allowed = _VOLUME_FIELDS if identity else _VOLUME_FIELDS - {"source", "external_id"}
    if unknown := fields.keys() - allowed:
        raise ValueError(f"Unknown volume fields: {', '.join(sorted(unknown))}")
    for field in ("state", "county"):
        if fields.get(field) is not None:
            fields[field] = place_name(fields[field])
    if fields.get("country") is not None:
        fields["country"] = fields["country"].strip().upper()
    return fields


def _filters(**fields):
    pairs = [(key, value) for key, value in fields.items() if value is not None]
    return "".join(f" AND {key}=?" for key, _ in pairs), tuple(value for _, value in pairs)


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
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def upsert_volume(self, *, expected_status=None, **fields):
        _volume_fields(fields, identity=True)
        updates = ", ".join(
            f"{key}=excluded.{key}" for key in fields if key not in {"source", "external_id"}
        )
        conflict = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
        params = ()
        if updates and expected_status is not None:
            conflict += " WHERE volumes.status=?"
            params = (expected_status,)
        with self._transaction() as db:
            db.execute(
                f"""INSERT INTO volumes ({", ".join(fields)})
                VALUES ({", ".join("?" for _ in fields)})
                ON CONFLICT(source, external_id) {conflict}""",
                (*fields.values(), *params),
            )
            return db.execute(
                "SELECT id FROM volumes WHERE source=? AND external_id=?",
                (fields["source"], fields["external_id"]),
            ).fetchone()["id"]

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

    def volume(self, id):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM volumes WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    def volumes(self, status=None, state=None, county=None):
        where, params = _filters(status=status, **_volume_fields(dict(state=state, county=county)))
        with self._transaction() as db:
            return [
                dict(row)
                for row in db.execute(f"SELECT * FROM volumes WHERE 1{where} ORDER BY id", params)
            ]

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
                FROM pages WHERE volume_id=?) WHERE id=?""",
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
        where, params = _filters(**_volume_fields(dict(state=state, county=county, kind=kind)))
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

    def mark_volume_matched(self, volume_id, tree, matched_at, *, index=False):
        with self._transaction() as db:
            db.execute(
                """INSERT INTO volume_matches(volume_id, tree, matched_at) VALUES (?, ?, ?)
                   ON CONFLICT(volume_id, tree) DO UPDATE SET matched_at=excluded.matched_at""",
                (volume_id, tree, matched_at),
            )
            if index:
                db.execute(
                    "UPDATE volumes SET status='indexed', error=NULL WHERE id=?", (volume_id,)
                )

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

    def set_match_status(self, mention_id, tree, xref, status):
        with self._transaction() as db:
            db.execute(
                "UPDATE mention_matches SET status=? WHERE mention_id=? AND tree=? AND xref=?",
                (status, mention_id, tree, xref),
            )

    def stats(self):
        with self._transaction() as db:
            counts = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("volumes", "pages", "mentions", "mention_matches")
            }
            counts["statuses"] = dict(
                db.execute("SELECT status, count(*) FROM volumes GROUP BY status")
            )
            return counts
