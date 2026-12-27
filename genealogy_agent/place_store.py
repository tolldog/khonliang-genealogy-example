"""SQLite storage for normalized places and snapshot presence indexes."""

import json
import sqlite3
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from .gazetteer import DB_NAME, Gazetteer
from .places import StoredPlace, place_with_hints, precision

_SCHEMA = """
CREATE TABLE IF NOT EXISTS places (
    place_id INTEGER PRIMARY KEY, raw TEXT NOT NULL, parse_key TEXT NOT NULL,
    gazetteer_version TEXT NOT NULL, normalized TEXT NOT NULL, country TEXT NOT NULL,
    admin1 TEXT NOT NULL, admin2 TEXT NOT NULL, locality TEXT NOT NULL, extra TEXT NOT NULL,
    precision TEXT NOT NULL, geonames_id INTEGER, lat REAL, lon REAL,
    radius_km REAL NOT NULL, coord_basis TEXT NOT NULL, match_confidence REAL NOT NULL,
    candidates TEXT NOT NULL, resolved_at TEXT NOT NULL,
    UNIQUE(raw, parse_key, gazetteer_version)
);
CREATE TABLE IF NOT EXISTS historical_jurisdictions (
    country TEXT NOT NULL, admin1 TEXT NOT NULL, admin2 TEXT NOT NULL,
    start_year INTEGER NOT NULL, end_year INTEGER NOT NULL, modern_admin2 TEXT NOT NULL,
    source TEXT NOT NULL, PRIMARY KEY(country, admin1, admin2, start_year),
    CHECK(start_year <= end_year)
);
CREATE TABLE IF NOT EXISTS person_presence (
    presence_id INTEGER PRIMARY KEY, tree TEXT NOT NULL, snapshot_hash TEXT NOT NULL,
    xref TEXT NOT NULL, place_id INTEGER NOT NULL REFERENCES places(place_id),
    country TEXT NOT NULL, admin1 TEXT NOT NULL, admin2 TEXT NOT NULL, locality TEXT NOT NULL,
    precision TEXT NOT NULL, lat REAL, lon REAL, radius_km REAL NOT NULL, coord_basis TEXT NOT NULL,
    start_year INTEGER, end_year INTEGER, basis TEXT NOT NULL,
    confidence REAL NOT NULL, source_ref TEXT NOT NULL,
    event_type TEXT NOT NULL, date_precision TEXT NOT NULL, exact_date TEXT NOT NULL,
    site TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS presence_event ON person_presence
    (tree, snapshot_hash, event_type, country, admin1, admin2, start_year);
CREATE INDEX IF NOT EXISTS presence_place ON person_presence
    (tree, snapshot_hash, country, admin1, admin2, start_year, end_year);
CREATE INDEX IF NOT EXISTS presence_person ON person_presence(tree, xref, snapshot_hash);
CREATE INDEX IF NOT EXISTS presence_city ON person_presence(tree, snapshot_hash, locality);
CREATE INDEX IF NOT EXISTS presence_time ON person_presence(tree, snapshot_hash, start_year, xref);
CREATE INDEX IF NOT EXISTS presence_order ON person_presence
    (tree, snapshot_hash, confidence DESC, xref);
CREATE TABLE IF NOT EXISTS presence_builds (
    tree TEXT NOT NULL, snapshot_hash TEXT NOT NULL, input_version TEXT NOT NULL,
    coverage TEXT NOT NULL, PRIMARY KEY(tree, snapshot_hash)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS presence_grades (
    tree TEXT NOT NULL, snapshot_hash TEXT NOT NULL, xref TEXT NOT NULL,
    grade TEXT NOT NULL, rank INTEGER NOT NULL, PRIMARY KEY(tree, snapshot_hash, xref)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS presence_grade_order ON presence_grades(tree, snapshot_hash, rank, xref);
CREATE TABLE IF NOT EXISTS place_revisions (
    tree TEXT PRIMARY KEY, revision INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS overlay_places (
    kind TEXT NOT NULL, record_id INTEGER NOT NULL, place_id INTEGER NOT NULL REFERENCES places,
    PRIMARY KEY(kind, record_id)
) WITHOUT ROWID;
"""


def initialize(db):
    db.executescript(_SCHEMA)
    for table, name, field in (("assertions", "assertion", "tree_name"),
                               ("historical_jurisdictions", "historical", "")):
        for op, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            tree = f"{row}.{field}" if field else "'*'"
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS presence_{name}_{op} AFTER {op} ON {table} BEGIN
                    INSERT INTO place_revisions VALUES ({tree}, 1)
                    ON CONFLICT(tree) DO UPDATE SET revision = revision + 1;
                END
            """)
    try:
        db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS presence_rtree USING rtree(
                presence_id, min_lat, max_lat, min_lon, max_lon)
        """)
    except sqlite3.OperationalError as exc:
        if "no such module: rtree" not in str(exc).lower():
            raise
        return False
    db.executescript("""
        CREATE TRIGGER IF NOT EXISTS presence_insert AFTER INSERT ON person_presence
        WHEN NEW.lat IS NOT NULL BEGIN
            INSERT INTO presence_rtree VALUES (NEW.presence_id, NEW.lat, NEW.lat, NEW.lon, NEW.lon);
        END;
        CREATE TRIGGER IF NOT EXISTS presence_delete AFTER DELETE ON person_presence BEGIN
            DELETE FROM presence_rtree WHERE presence_id = OLD.presence_id;
        END;
    """)
    return True


def gazetteer_path(db_path, configured=None) -> Path:
    return Path(configured).expanduser() if configured else (
        Path(db_path).parent / "gazetteer" / DB_NAME
    )


def gazetteer_version(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return "offline"
    return f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"


class PlaceIngestion(ExitStack):
    """Amortize cache, historical alias, and gazetteer lookup over one transaction."""

    def __init__(self, db, path, version=None):
        super().__init__()
        self.db = db
        self.path = path
        self.version = gazetteer_version(path) if version is None else version
        self.gazetteer = None
        self.cache = {}
        self.historical = None

    def normalize_place(self, raw, *, hint_country=None, hint_state=None, year=None):
        raw = raw.strip()
        key = place_with_hints(raw, hint_country, hint_state)
        if not key.parts:
            return StoredPlace(raw=raw)
        if year is not None and key.admin2:
            if self.historical is None:
                self.historical = {}
                for row in self.db.execute("""
                    SELECT * FROM historical_jurisdictions ORDER BY start_year DESC
                """):
                    path = row['country'], row['admin1'], row['admin2']
                    self.historical.setdefault(path, []).append((
                        row['start_year'], row['end_year'], row['modern_admin2']))
            path = key.country, key.admin1, key.admin2
            for start, end, modern in self.historical.get(path, ()):
                if start <= year <= end:
                    key = replace(key, admin2=modern)
                    break
        identity = raw, key.normalized
        if identity in self.cache:
            return self.cache[identity]
        row = self.db.execute("""
            SELECT * FROM places WHERE (raw,parse_key,gazetteer_version) = (?,?,?)
        """, (*identity, self.version)).fetchone()
        if row is not None:
            result = StoredPlace.from_row(row)
        else:
            if self.gazetteer is None:
                self.gazetteer = self.enter_context(Gazetteer(self.path))
            resolved = self.gazetteer.resolve(key)
            canonical = replace(key, country=key.country or resolved.country,
                                admin1=key.admin1 or resolved.admin1,
                                admin2=key.admin2 or resolved.admin2)
            fields = (canonical.country, canonical.admin1, canonical.admin2, canonical.locality)
            coords = resolved.lat, resolved.lon, resolved.radius_km, resolved.coord_basis
            place_id = self.db.execute("""
                INSERT INTO places (raw,parse_key,gazetteer_version,normalized,country,admin1,
                    admin2,locality,extra,precision,geonames_id,lat,lon,radius_km,coord_basis,
                    match_confidence,candidates,resolved_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (*identity, self.version, canonical.normalized, *fields, canonical.extra,
                  precision(key), resolved.geonames_id, *coords, resolved.match_confidence,
                  json.dumps([asdict(candidate) for candidate in resolved.candidates]),
                  datetime.now(timezone.utc).isoformat())).lastrowid
            result = StoredPlace(place_id, *fields, precision(key), *coords[:3],
                                 resolved.match_confidence, coords[3], raw, canonical.normalized)
        self.cache[identity] = result
        return result

    def attach(self, kind, record_id, raw, *, year=None):
        place = self.normalize_place(raw, year=year)
        if place.place_id is not None:
            self.db.execute("INSERT OR REPLACE INTO overlay_places VALUES (?,?,?)",
                            (kind, record_id, place.place_id))
        return place
