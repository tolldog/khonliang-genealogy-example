"""Persistent research overlay for Ancestry GEDCOM exports."""

import json
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone

from .gedcom_parser import parse_year
from .overlay import VerificationOverlay
from .place_store import PlaceCache, PlaceIngestion, gazetteer_path
from .place_store import initialize as initialize_places
from .review_storage import FIT_SCHEMA, REVIEW_SCHEMA
from .source_storage import MIGRATION, SourceStorage

_EVIDENCE_KINDS = frozenset({
    "record", "newspaper", "grave", "tree_profile", "catalog", "document", "note",
})
_PREDICATES = frozenset({
    "child_of", "spouse_of", "birth_date", "birth_place", "death_date", "death_place",
    "residence", "same_as", "external_id", "name_variant",
})
_ASSERTION_STATUSES = frozenset({"proposed", "supported", "refuted", "confirmed", "needs_review"})
_TASK_STATUSES = frozenset({"open", "in_progress", "blocked", "done", "wontfix"})
_CORRECTION_STATUSES = frozenset({"open", "approved", "applied_in_ancestry", "rejected"})
_EDGE_KINDS = frozenset({"parent_child", "spouse"})
PLACE_PREDICATES = frozenset({"birth_place", "death_place", "residence"})
# Row by id, restricted to a tree unless the tree name is empty.
_SCOPED = "SELECT * FROM {} WHERE id = ? AND (? = '' OR tree_name = ?)"

_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS fit_judgments (
    target_xref TEXT NOT NULL,
    profile_hash TEXT NOT NULL,
    candidate_key TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (target_xref, profile_hash, candidate_key, model, prompt_version)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    tree_name TEXT NOT NULL,
    persons INTEGER NOT NULL,
    families INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (tree_name, sha256)
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    system TEXT NOT NULL,
    external_id TEXT NOT NULL,
    date TEXT NOT NULL,
    place TEXT NOT NULL,
    text TEXT NOT NULL,
    snippet TEXT NOT NULL,
    metadata TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS evidence_external ON evidence (system, external_id)
    WHERE external_id <> '';
CREATE INDEX IF NOT EXISTS evidence_url ON evidence (url);
CREATE TABLE IF NOT EXISTS evidence_persons (
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    person_xref TEXT NOT NULL,
    tree_name TEXT NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (evidence_id, person_xref, tree_name)
);
CREATE TABLE IF NOT EXISTS assertions (
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    obj TEXT NOT NULL,
    confidence REAL NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    note TEXT NOT NULL,
    tree_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assertion_evidence (
    assertion_id INTEGER NOT NULL REFERENCES assertions (id),
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    PRIMARY KEY (assertion_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS score_runs (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER REFERENCES snapshots (id),
    run_label TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS score_run_scope (
    run_id INTEGER PRIMARY KEY REFERENCES score_runs (id),
    root_xref TEXT NOT NULL,
    generations INTEGER NOT NULL,
    root_is_anchor INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS edge_scores (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES score_runs (id),
    kind TEXT NOT NULL,
    a_xref TEXT NOT NULL,
    b_xref TEXT NOT NULL,
    score REAL NOT NULL,
    grade TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS edge_scores_edge ON edge_scores (kind, a_xref, b_xref, run_id);
CREATE INDEX IF NOT EXISTS edge_scores_run ON edge_scores (run_id, score);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL,
    kind TEXT NOT NULL,
    person_xref TEXT NOT NULL,
    title TEXT NOT NULL,
    priority REAL NOT NULL,
    details TEXT NOT NULL,
    origin TEXT NOT NULL,
    tree_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    notes TEXT NOT NULL DEFAULT '[]',
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tree_name, key)
);
CREATE INDEX IF NOT EXISTS tasks_priority ON tasks (priority DESC, id);
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY,
    person_xref TEXT NOT NULL,
    field TEXT NOT NULL,
    current TEXT NOT NULL,
    proposed TEXT NOT NULL,
    rationale TEXT NOT NULL,
    evidence_ids TEXT NOT NULL,
    tree_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_CLUSTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS record_clusters (
    id INTEGER PRIMARY KEY,
    tree TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    mode TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    members TEXT NOT NULL,
    confidence REAL NOT NULL,
    components TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


_UPSERT_TASK = """
INSERT INTO tasks (key, kind, person_xref, title, priority, details, origin,
                   tree_name, created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (tree_name, key) DO UPDATE SET kind = excluded.kind,
    person_xref = excluded.person_xref, title = excluded.title,
    priority = excluded.priority, details = excluded.details,
    origin = excluded.origin, updated_at = excluded.updated_at
"""


_SCORE_RESULT = """
SELECT e.id, e.run_id, e.payload, r.snapshot_id, r.run_label, r.created_at
FROM edge_scores AS e JOIN score_runs AS r ON r.id = e.run_id
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate(value, allowed, label) -> None:
    if value not in allowed:
        raise ValueError(f"Unknown {label}: {value!r}")


def _decode(row, *fields) -> dict:
    result = dict(row)
    for field in fields:
        result[field] = json.loads(result[field])
    return result


def _require_evidence(db, evidence_ids) -> list:
    ids = list(dict.fromkeys(evidence_ids))
    for evidence_id in ids:
        _require_row(db, "SELECT id FROM evidence WHERE id = ?", (evidence_id,), "evidence")
    return ids


def _require_row(db, sql, params, label):
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise ValueError(f"Unknown {label} ID: {params[0]}")
    return row


class EvidenceStore(SourceStorage):
    """Store evidence, verification history, and research work in a SQLite file."""

    def __init__(self, db_path: str, *, gazetteer=None):
        self._db_path = db_path
        self.gazetteer = gazetteer_path(db_path, gazetteer)
        self._place_cache = PlaceCache()
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)
            db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (?)", (1,))
            db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (?)", (2,))
            queue_objects = db.execute("""
                SELECT COUNT(*) FROM sqlite_master WHERE name IN (
                    'source_searches', 'source_hits', 'source_search_tasks', 'source_pacing',
                    'source_search_ready', 'source_hits_location', 'source_hits_year'
                )
            """).fetchone()[0]
            if queue_objects != 7 or not db.execute(
                "SELECT 1 FROM schema_version WHERE version=4"
            ).fetchone():
                db.executescript(f"BEGIN IMMEDIATE;\n{MIGRATION}\nCOMMIT;")
            self._migrate_record_clusters(db)
            for statement in (*REVIEW_SCHEMA, FIT_SCHEMA):
                db.execute(statement)
            if not any(row["name"] == "review_status" for row in
                       db.execute("PRAGMA table_info(source_hits)")):
                db.execute("ALTER TABLE source_hits ADD COLUMN review_status TEXT NOT NULL "
                           "DEFAULT 'candidate'")
                db.execute("""UPDATE source_hits SET review_status='promoted' WHERE id IN (
                              SELECT json_extract(metadata, '$.source_hit_id') FROM evidence
                              WHERE json_valid(metadata)
                           )""")
            db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (6)")
            try:
                db.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(title, snippet, text)
                """)
                db.execute("""
                    INSERT INTO evidence_fts (rowid, title, snippet, text)
                    SELECT id, title, snippet, text FROM evidence
                    WHERE id > COALESCE((SELECT MAX(rowid) FROM evidence_fts), 0)
                """)
            except sqlite3.OperationalError as exc:
                if "no such module: fts5" not in str(exc).lower():
                    raise
                self._fts = False
            else:
                self._fts = True
            self.presence_rtree = initialize_places(db)
            db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (?)", (5,))

    @contextmanager
    def place_session(self):
        """Read cached places without a write lock; reuse one lookup session for a batch."""
        with closing(self._connect()) as db, db, PlaceIngestion(
            db, self.gazetteer, shared=self._place_cache,
        ) as places:
            yield places.normalize_place
        self._place_cache.update(places.generation, places.requests)

    def normalize_place(self, raw, *, hint_country=None, hint_state=None, year=None):
        """Resolve and cache a place using the same rules as GEDCOM ingestion."""
        with self.place_session() as normalize:
            return normalize(raw, hint_country=hint_country, hint_state=hint_state, year=year)

    @staticmethod
    def _migrate_record_clusters(db):
        db.execute(_CLUSTER_SCHEMA)
        db.execute("""
            CREATE INDEX IF NOT EXISTS record_clusters_scope
            ON record_clusters (tree, snapshot_hash, mode, scope_key)
        """)
        db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (3)")

    def record_cluster_inputs(self, tree_name):
        """Read the active tree's evidence, hits and exclusions in one transaction."""
        with self._transaction() as db:
            evidence = [dict(row) for row in db.execute("""
                SELECT e.id, e.system, e.kind, e.title, e.url, e.date, e.place, e.metadata,
                       json_group_array(ep.person_xref)
                           FILTER (WHERE ep.person_xref IS NOT NULL) AS linked_xrefs
                FROM evidence AS e JOIN evidence_persons AS ep ON ep.evidence_id = e.id
                WHERE ep.tree_name = ? GROUP BY e.id ORDER BY e.id
            """, (tree_name,))]
            hits = [dict(row) for row in db.execute("""
                SELECT h.* FROM source_hits h JOIN source_searches s ON s.id = h.search_id
                WHERE s.tree = ? ORDER BY h.id
            """, (tree_name,))]
            excluded = {(row["subject"], row["obj"]) for row in db.execute("""
                SELECT subject, obj FROM assertions
                WHERE tree_name = ? AND predicate = 'same_as' AND status = 'refuted'
            """, (tree_name,))}
        for row in evidence:
            row["xrefs"] = json.loads(row.pop("linked_xrefs"))
        return evidence, hits, excluded

    def replace_record_clusters(self, tree, snapshot_hash, mode, scope_key, clusters):
        now = _now()
        with self._transaction(write=True) as db:
            db.execute("""
                DELETE FROM record_clusters
                WHERE tree = ? AND (snapshot_hash <> ? OR (mode = ? AND scope_key = ?))
            """, (tree, snapshot_hash, mode, scope_key))
            for cluster in clusters:
                cluster["id"] = db.execute("""
                    INSERT INTO record_clusters
                    (tree, snapshot_hash, mode, scope_key, members, confidence, components,
                     created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (tree, snapshot_hash, mode, scope_key, json.dumps(cluster["members"]),
                      cluster["confidence"], json.dumps(cluster["components"] | {
                          key: value for key, value in cluster.items()
                          if key not in {"members", "confidence", "components"}
                      }), now)).lastrowid
        return clusters

    def _connect(self):
        db = sqlite3.connect(self._db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def register_snapshot(self, path, tree_name, persons, families, sha256) -> dict:
        with self._transaction(write=True) as db:
            db.execute("""
                INSERT INTO snapshots (path, tree_name, persons, families, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (tree_name, sha256) DO NOTHING
            """, (str(path), tree_name, persons, families, sha256, _now()))
            return dict(db.execute("""
                SELECT * FROM snapshots WHERE tree_name = ? AND sha256 = ?
            """, (tree_name, sha256)).fetchone())

    def list_snapshots(self, tree_name="") -> list[dict]:
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM snapshots WHERE :tree_name = '' OR tree_name = :tree_name
                ORDER BY id DESC
            """, {"tree_name": tree_name})]

    def add_evidence(self, kind, title, *, url="", system="", external_id="", date="", place="",
                     text="", snippet="", persons=(), tree_name="", metadata=None,
                     connection=None) -> int:
        _validate(kind, _EVIDENCE_KINDS, "evidence kind")
        with (self._transaction(write=True) if connection is None else nullcontext(connection)) as db:
            existing = None
            if external_id:
                existing = db.execute("""
                    SELECT id FROM evidence
                    WHERE system = ? AND external_id = ? AND external_id <> ''
                """, (system, external_id)).fetchone()
            elif url:
                existing = db.execute("""
                    SELECT id FROM evidence WHERE url = ? ORDER BY id LIMIT 1
                """, (url,)).fetchone()
            if existing is None:
                evidence_id = db.execute("""
                    INSERT INTO evidence (kind, title, url, system, external_id, date, place,
                                          text, snippet, metadata, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (kind, title, url, system, external_id, date, place, text, snippet,
                      json.dumps({} if metadata is None else metadata), _now())).lastrowid
                if place:
                    with PlaceIngestion(db, self.gazetteer) as places:
                        places.attach("evidence", evidence_id, place, year=parse_year(date))
                if self._fts:
                    db.execute("""
                        INSERT INTO evidence_fts (rowid, title, snippet, text) VALUES (?, ?, ?, ?)
                    """, (evidence_id, title, snippet, text))
            else:
                evidence_id = existing["id"]
            db.executemany("""
                INSERT INTO evidence_persons (evidence_id, person_xref, tree_name, role)
                VALUES (?, ?, ?, 'subject') ON CONFLICT DO NOTHING
            """, ((evidence_id, person, tree_name) for person in persons))
            return evidence_id

    @staticmethod
    def _evidence_result(db, row) -> dict:
        result = _decode(row, "metadata")
        links = [dict(link) for link in db.execute("""
            SELECT person_xref, tree_name, role FROM evidence_persons
            WHERE evidence_id = ? ORDER BY person_xref, tree_name
        """, (row["id"],))]
        result["persons"] = list(dict.fromkeys(link["person_xref"] for link in links))
        result["person_links"] = links
        return result

    def get_evidence(self, evidence_id) -> dict | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
            return None if row is None else self._evidence_result(db, row)

    def search_evidence(self, query="", person="", system="", kind="", limit=50) -> list[dict]:
        if kind:
            _validate(kind, _EVIDENCE_KINDS, "evidence kind")
        params = {"person": person, "system": system, "kind": kind, "limit": limit}
        sql = """
            SELECT e.* FROM evidence AS e
            WHERE (:person = '' OR EXISTS (
                SELECT 1 FROM evidence_persons AS ep
                WHERE ep.evidence_id = e.id AND ep.person_xref = :person
            )) AND (:system = '' OR e.system = :system) AND (:kind = '' OR e.kind = :kind)
        """
        if query.strip():
            if self._fts:
                sql += """
                    AND e.id IN (SELECT rowid FROM evidence_fts WHERE evidence_fts MATCH :query)
                """
                params["query"] = '"' + query.replace('"', '""') + '"'
            else:
                sql += """
                    AND (e.title LIKE :query ESCAPE '!' OR e.snippet LIKE :query ESCAPE '!'
                         OR e.text LIKE :query ESCAPE '!')
                """
                literal = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                params["query"] = f"%{literal}%"
        sql += " ORDER BY e.id DESC LIMIT :limit"
        with self._transaction() as db:
            return [self._evidence_result(db, row) for row in db.execute(sql, params)]

    def get_fit_judgment(self, key):
        with self._transaction() as db:
            row = db.execute("""
                SELECT result FROM fit_judgments WHERE
                (target_xref, profile_hash, candidate_key, model, prompt_version) = (?, ?, ?, ?, ?)
            """, key).fetchone()
            return None if row is None else json.loads(row["result"])

    def put_fit_judgment(self, key, result):
        with self._transaction(write=True) as db:
            db.execute("""
                INSERT INTO fit_judgments VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (*key, json.dumps(result)))

    def get_task(self, task_id, tree_name):
        with self._transaction() as db:
            row = _require_row(db, _SCOPED.format("tasks"), (task_id, tree_name, tree_name), "task")
            return _decode(row, "details", "notes", "evidence_ids")

    def link_evidence(self, evidence_id, person_xref, tree_name="", role="subject") -> None:
        with self._transaction(write=True) as db:
            db.execute("""
                INSERT INTO evidence_persons (evidence_id, person_xref, tree_name, role)
                VALUES (?, ?, ?, ?) ON CONFLICT (evidence_id, person_xref, tree_name)
                DO UPDATE SET role = excluded.role
            """, (evidence_id, person_xref, tree_name, role))

    def add_assertion(self, subject, predicate, obj, *, confidence, status="proposed",
                      evidence_ids=(), source="", note="", tree_name="", connection=None) -> int:
        _validate(predicate, _PREDICATES, "assertion predicate")
        _validate(status, _ASSERTION_STATUSES, "assertion status")
        if predicate == "name_variant":
            obj = obj.strip()
            evidence_ids = tuple(evidence_ids)
            if not obj or not evidence_ids:
                raise ValueError("name_variant requires a recorded surname and source evidence.")
        now = _now()
        with (self._transaction(write=True) if connection is None else nullcontext(connection)) as db:
            assertion_id = db.execute("""
                INSERT INTO assertions (subject, predicate, obj, confidence, status, source,
                                        note, tree_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (subject, predicate, obj, confidence, status, source, note, tree_name,
                  now, now)).lastrowid
            db.executemany("""
                INSERT INTO assertion_evidence (assertion_id, evidence_id) VALUES (?, ?)
                ON CONFLICT DO NOTHING
            """, ((assertion_id, evidence_id) for evidence_id in evidence_ids))
            if predicate in PLACE_PREDICATES and obj:
                with PlaceIngestion(db, self.gazetteer) as places:
                    places.attach("assertion", assertion_id, obj)
            return assertion_id

    @staticmethod
    def _assertion_result(db, row) -> dict:
        result = dict(row)
        result["evidence_ids"] = [link[0] for link in db.execute("""
            SELECT evidence_id FROM assertion_evidence WHERE assertion_id = ? ORDER BY rowid
        """, (row["id"],))]
        return result

    def set_assertion_status(self, assertion_id, status, note="", tree_name="", *,
                             connection=None) -> dict:
        _validate(status, _ASSERTION_STATUSES, "assertion status")
        with (self._transaction(write=True) if connection is None else nullcontext(connection)) as db:
            _require_row(db, _SCOPED.format("assertions"), (assertion_id, tree_name, tree_name),
                         "assertion")
            db.execute("""
                UPDATE assertions SET status = ?, note = COALESCE(NULLIF(?, ''), note),
                                      updated_at = ? WHERE id = ?
            """, (status, note, _now(), assertion_id))
            row = _require_row(db, "SELECT * FROM assertions WHERE id = ?", (assertion_id,),
                               "assertion")
            return self._assertion_result(db, row)

    def assertions_for(self, subject="", predicate="", status="", tree_name="") -> list[dict]:
        if predicate:
            _validate(predicate, _PREDICATES, "assertion predicate")
        if status:
            _validate(status, _ASSERTION_STATUSES, "assertion status")
        with self._transaction() as db:
            return [self._assertion_result(db, row) for row in db.execute("""
                SELECT * FROM assertions
                WHERE (:subject = '' OR subject = :subject)
                  AND (:predicate = '' OR predicate = :predicate)
                  AND (:status = '' OR status = :status)
                  AND (:tree_name = '' OR tree_name = :tree_name)
                ORDER BY id DESC
            """, {"subject": subject, "predicate": predicate, "status": status,
                  "tree_name": tree_name})]

    def verification_overlay(self, tree_name: str) -> VerificationOverlay:
        """Read all relationship assertions and open corrections for exactly one tree."""
        with self._transaction() as db:
            rows = db.execute("""
                SELECT a.id, a.subject, a.predicate, a.obj, a.confidence, a.status, a.note,
                       a.source, e.id AS evidence_id, e.title AS evidence_title,
                       e.kind AS evidence_kind
                FROM assertions AS a
                LEFT JOIN assertion_evidence AS ae ON ae.assertion_id = a.id
                LEFT JOIN evidence AS e ON e.id = ae.evidence_id
                WHERE a.tree_name = ? AND a.predicate IN (
                    'child_of', 'spouse_of', 'same_as', 'birth_date', 'birth_place',
                    'death_date', 'death_place', 'name_variant'
                )
                ORDER BY a.id DESC, e.id
            """, (tree_name,))
            corrections = db.execute("""
                SELECT id, person_xref FROM corrections
                WHERE tree_name = ? AND status = 'open' ORDER BY id
            """, (tree_name,))
            return VerificationOverlay.from_rows(rows, corrections)

    def record_scores(
        self, scores: list[dict], snapshot_id=None, run_label="", *, confidence_scope=None,
    ) -> int:
        with self._transaction(write=True) as db:
            run_id = db.execute("""
                INSERT INTO score_runs (snapshot_id, run_label, created_at) VALUES (?, ?, ?)
            """, (snapshot_id, run_label, _now())).lastrowid
            if confidence_scope is not None:
                db.execute("INSERT INTO score_run_scope VALUES (?, ?, ?, ?)",
                           (run_id, *confidence_scope))

            def rows():
                for score in scores:
                    _validate(score["kind"], _EDGE_KINDS, "edge kind")
                    yield (run_id, score["kind"], score["a_xref"], score["b_xref"], score["score"],
                           score["grade"], json.dumps(score))

            db.executemany("""
                INSERT INTO edge_scores (run_id, kind, a_xref, b_xref, score, grade, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, rows())
            return run_id

    @staticmethod
    def _score_result(row) -> dict:
        result = dict(row)
        payload = json.loads(result.pop("payload"))
        return payload | result

    def score_history(self, a_xref, b_xref, kind="parent_child") -> list[dict]:
        _validate(kind, _EDGE_KINDS, "edge kind")
        with self._transaction() as db:
            return [self._score_result(row) for row in db.execute(_SCORE_RESULT + """
                WHERE e.kind = ? AND e.a_xref = ? AND e.b_xref = ?
                ORDER BY e.run_id DESC, e.id
            """, (kind, a_xref, b_xref))]

    def latest_scores(self, grade="", limit=100) -> list[dict]:
        with self._transaction() as db:
            return [self._score_result(row) for row in db.execute(_SCORE_RESULT + """
                WHERE e.run_id = (SELECT MAX(id) FROM score_runs)
                  AND (:grade = '' OR e.grade = :grade)
                ORDER BY e.score, e.id LIMIT :limit
            """, {"grade": grade, "limit": limit})]

    def confidence_history(self, tree_name: str, root_xref: str, generations: int) -> list[dict]:
        """Compare the latest two runs of this scope at their shared depth."""
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                WITH latest AS (
                    SELECT r.id, c.generations, c.root_is_anchor
                    FROM score_runs AS r JOIN score_run_scope AS c ON c.run_id = r.id
                    JOIN snapshots AS s ON s.id = r.snapshot_id
                    WHERE s.tree_name = :tree_name AND c.root_xref = :root_xref
                    ORDER BY r.id DESC LIMIT 2
                ), depth AS (
                    SELECT MIN(:generations, MIN(generations)) AS compared FROM latest
                )
                SELECT l.id AS run_id, depth.compared AS generations,
                       COUNT(CASE WHEN e.grade IN ('strong', 'moderate') THEN 1 END)
                           AS strong_or_moderate,
                       l.root_is_anchor + COUNT(DISTINCT CASE WHEN e.kind = 'parent_child'
                           AND (e.grade = 'strong'
                               OR json_extract(e.payload, '$.supporting_assertion_id') IS NOT NULL)
                           AND NOT (l.root_is_anchor AND e.a_xref = :root_xref)
                           THEN e.a_xref END) AS anchors
                FROM latest AS l CROSS JOIN depth LEFT JOIN edge_scores AS e
                    ON e.run_id = l.id AND (:root_xref = ''
                        OR json_extract(e.payload, '$.generation') <= depth.compared)
                GROUP BY l.id ORDER BY l.id DESC
            """, {"tree_name": tree_name, "root_xref": root_xref, "generations": generations})]

    def upsert_task(self, key, kind, person_xref, title, *, priority, details=None, origin="",
                    tree_name="") -> int:
        now = _now()
        with self._transaction(write=True) as db:
            db.execute(_UPSERT_TASK, (key, kind, person_xref, title, priority,
                                     json.dumps({} if details is None else details),
                                     origin, tree_name, now, now))
            return db.execute("SELECT id FROM tasks WHERE tree_name = ? AND key = ?",
                              (tree_name, key)).fetchone()["id"]

    def task_sync_state(self, tree_name: str) -> dict:
        """Load only fields that reconciliation needs; do not decode each score payload."""
        with self._transaction() as db:
            return {row["key"]: dict(row) for row in db.execute("""
                SELECT key, kind, status, person_xref,
                       status = 'wontfix' AND
                           json_extract(notes, '$[#-1].source') = 'sync' AND
                           json_extract(notes, '$[#-1].created_at') = updated_at AS superseded,
                       json_extract(details, '$.supporting_assertion_id') AS supporting_id,
                       json_extract(details, '$.b_xref') AS b_xref,
                       json_extract(details, '$.persons') AS persons
                FROM tasks WHERE tree_name = ?
            """, (tree_name,))}

    def upsert_tasks(self, tasks, *, tree_name: str, confirmed=None, superseded=()) -> dict:
        """Apply one sync atomically, preserving manual history and task IDs."""
        now = _now()
        rows = {
            task["key"]: (task["key"], task["kind"], task["person_xref"], task["title"],
                          task["priority"], json.dumps(task["details"]), task["origin"],
                          tree_name, now, now)
            for task in tasks
        }
        with self._transaction(write=True) as db:
            existing = {row["key"]: row for row in db.execute("""
                SELECT id, key, kind, status, notes, evidence_ids, updated_at
                FROM tasks WHERE tree_name = ?
            """, (tree_name,))}
            changes = {}
            for key in rows.keys() & existing.keys():
                row = existing[key]
                if row["status"] == "wontfix":
                    notes = json.loads(row["notes"])
                    if (notes and notes[-1].get("source") == "sync"
                            and notes[-1]["created_at"] == row["updated_at"]):
                        changes[key] = ("open", row["notes"])
            for key, assertion_id in (confirmed or {}).items():
                row = existing[key]
                if ((row["status"] in {"open", "in_progress", "blocked"} or key in changes)
                        and row["kind"] in {"verify_moderate", "verify_strong"}):
                    notes = json.loads(row["notes"])
                    notes.append({"note": f"confirmed by assertion {assertion_id}",
                                  "status": "done", "evidence_ids": [], "created_at": now})
                    changes[key] = ("done", json.dumps(notes))
            for key in superseded:
                row = existing[key]
                if row["status"] != "open" or json.loads(row["evidence_ids"]):
                    continue
                notes = json.loads(row["notes"])
                if any(note.get("source") != "sync" for note in notes):
                    continue
                notes.append({"note": f"superseded by sync {now}", "source": "sync",
                              "status": "wontfix", "evidence_ids": [], "created_at": now})
                changes[key] = ("wontfix", json.dumps(notes))

            db.executemany("UPDATE tasks SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
                           ((status, notes, now, existing[key]["id"])
                            for key, (status, notes) in changes.items()))
            db.executemany(_UPSERT_TASK, rows.values())
            total_open, = db.execute(
                "SELECT COUNT(*) FROM tasks WHERE tree_name = ? AND status = 'open'", (tree_name,),
            ).fetchone()
            return {
                "created": len(rows.keys() - existing.keys()),
                "updated": len((rows.keys() & existing.keys()) | changes.keys()),
                "total_open": total_open,
            }

    def update_task(self, task_id, status, note="", evidence_ids=(), tree_name="") -> dict:
        if status is not None:
            _validate(status, _TASK_STATUSES, "task status")
        with self._transaction(write=True) as db:
            row = _require_row(db, _SCOPED.format("tasks"), (task_id, tree_name, tree_name),
                               "task")
            task = _decode(row, "details", "notes", "evidence_ids")
            status = task["status"] if status is None else status
            now = _now()
            linked = _require_evidence(db, evidence_ids)
            if note or linked:
                task["notes"].append({"note": note, "status": status, "evidence_ids": linked,
                                      "created_at": now})
            if linked:
                task["evidence_ids"] = list(dict.fromkeys(task["evidence_ids"] + linked))
            db.execute("""
                UPDATE tasks SET status = ?, notes = ?, evidence_ids = ?, updated_at = ?
                WHERE id = ?
            """, (status, json.dumps(task["notes"]), json.dumps(task["evidence_ids"]), now,
                  task_id))
            return task | {"status": status, "updated_at": now}

    def list_tasks(self, status="open", person="", kind="", origin="", limit=50) -> list[dict]:
        if status:
            _validate(status, _TASK_STATUSES, "task status")
        with self._transaction() as db:
            return [_decode(row, "details", "notes", "evidence_ids") for row in db.execute("""
                SELECT * FROM tasks
                WHERE (:status = '' OR status = :status)
                  AND (:person = '' OR person_xref = :person)
                  AND (:kind = '' OR kind = :kind)
                  AND (:origin = '' OR origin = :origin)
                ORDER BY priority DESC,
                    COALESCE(json_extract(details, '$.confidence_score'),
                             json_extract(details, '$.score'),
                             json_extract(details, '$.metadata.confidence_score'), 0),
                    CASE WHEN origin = 'graph' THEN json_extract(details, '$.score') END DESC,
                    json_extract(details, '$.frontier') IS TRUE DESC,
                    COALESCE(json_extract(details, '$.anchor_distance'), 1e99), id
                LIMIT :limit
            """, {"status": status, "person": person, "kind": kind, "origin": origin,
                  "limit": limit})]

    def add_correction(self, person_xref, field, current, proposed, rationale, *, evidence_ids=(),
                       tree_name="") -> int:
        now = _now()
        with self._transaction(write=True) as db:
            linked = _require_evidence(db, evidence_ids)
            return db.execute("""
                INSERT INTO corrections (person_xref, field, current, proposed, rationale,
                                         evidence_ids, tree_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (person_xref, field, current, proposed, rationale,
                  json.dumps(linked), tree_name, now, now)).lastrowid

    def list_corrections(self, status="open") -> list[dict]:
        if status:
            _validate(status, _CORRECTION_STATUSES, "correction status")
        with self._transaction() as db:
            return [_decode(row, "evidence_ids") for row in db.execute("""
                SELECT * FROM corrections WHERE :status = '' OR status = :status ORDER BY id DESC
            """, {"status": status})]

    def set_correction_status(self, correction_id, status, note="", tree_name="", *,
                              connection=None) -> dict:
        _validate(status, _CORRECTION_STATUSES, "correction status")
        with (self._transaction(write=True) if connection is None else nullcontext(connection)) as db:
            _require_row(db, _SCOPED.format("corrections"),
                         (correction_id, tree_name, tree_name), "correction")
            db.execute("""
                UPDATE corrections SET status = ?, note = COALESCE(NULLIF(?, ''), note),
                                       updated_at = ? WHERE id = ?
            """, (status, note, _now(), correction_id))
            row = _require_row(db, "SELECT * FROM corrections WHERE id = ?", (correction_id,),
                               "correction")
            return _decode(row, "evidence_ids")

    def export_external_ids(self, person_xref) -> list[dict]:
        # An empty subject is a wildcard in assertions_for, not a person ID.
        return self.assertions_for(person_xref, "external_id") if person_xref else []
