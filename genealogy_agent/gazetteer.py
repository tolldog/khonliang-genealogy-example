"""Read-only GeoNames point and administrative centroid lookup."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .places import PlaceKey, admin1_name, admin2_name, place_name

DB_NAME = "geonames.sqlite"
SCHEMA = """
CREATE TABLE geonames (
    geonames_id INTEGER PRIMARY KEY, name TEXT, ascii TEXT, alternate_names TEXT,
    country TEXT, admin1 TEXT, admin2 TEXT, feature_class TEXT, feature_code TEXT,
    lat REAL, lon REAL, population INTEGER
);
CREATE VIRTUAL TABLE names USING fts5(name, ascii, alternate_names, content='geonames',
    content_rowid='geonames_id', tokenize='unicode61 remove_diacritics 2');
CREATE TABLE admin_codes (
    country TEXT, admin1 TEXT, admin2 TEXT, name TEXT, ascii TEXT, geonames_id INTEGER,
    PRIMARY KEY(country, admin1, admin2)
) WITHOUT ROWID;
CREATE TABLE centroids (
    country TEXT, admin1 TEXT, admin2 TEXT, lat REAL, lon REAL, radius_km REAL,
    PRIMARY KEY(country, admin1, admin2)
) WITHOUT ROWID;
"""


@dataclass(frozen=True, slots=True)
class ResolvedPlace:
    geonames_id: int | None = None
    lat: float | None = None
    lon: float | None = None
    admin1_id: str = ""
    admin2_id: str = ""
    match_confidence: float = 0.0
    candidates: tuple["ResolvedPlace", ...] = ()
    radius_km: float = 0.0
    coord_basis: str = "none"
    country: str = ""
    admin1: str = ""
    admin2: str = ""


class Gazetteer:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.db = None
        self.admins = {}
        self.admin_ids = {}

    def __enter__(self):
        if self.path.is_file():
            self.db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            for row in self.db.execute("SELECT * FROM admin_codes"):
                country, a1, a2, name, ascii_name, _ = tuple(row)
                norm = admin2_name if a2 else lambda value: admin1_name(country, value)
                self.admin_ids[country, a1, a2] = (norm(name), row["geonames_id"])
                for value in (name, ascii_name, a2 or a1):
                    key = (country, a1 if a2 else "", norm(value))
                    self.admins.setdefault(key, set()).add(a2 or a1)
        return self

    def __exit__(self, *_):
        if self.db is not None:
            self.db.close()

    def _admin(self, country, a1s, admin2):
        return {a1: self.admins.get((country, a1, admin2), set()) for a1 in a1s}

    def _names(self, place):
        return self.admins.get((place.country, "", place.admin1), set())

    def resolve(self, place: PlaceKey) -> ResolvedPlace:
        """Resolve only within compatible administrations; expose ambiguous candidates."""
        if self.db is None or not place.level:
            return ResolvedPlace()
        a1s = self._names(place)
        a2s = self._admin(place.country, a1s, place.admin2) if place.admin2 else {}
        if not place.locality:
            return self._centroid(place, a1s, a2s)

        # FTS narrows the scan; the exact comparison prevents partial-name false positives.
        locality = place.locality
        filters, args = ["names MATCH ?", "g.feature_class = 'P'"], [f'"{locality}"']
        if place.country:
            filters.append("g.country = ?")
            args.append(place.country)
        if a1s:
            filters.append(f"g.admin1 IN ({','.join('?' for _ in a1s)})")
            args.extend(sorted(a1s))
        hits = []
        for row in self.db.execute(f"""
            SELECT g.* FROM names JOIN geonames g ON g.geonames_id = names.rowid
            WHERE {' AND '.join(filters)}
        """, args):
            primary = place_name(row['name']) == locality or place_name(row['ascii']) == locality
            if not primary and not any(place_name(alias) == locality
                                       for alias in row['alternate_names'].split(',')):
                continue
            country, a1, a2 = row['country'], row['admin1'], row['admin2']
            admin1 = self.admin_ids.get((country, a1, ""), ("", None))[0]
            admin2 = self.admin_ids.get((country, a1, a2), ("", None))[0] if a2 else ""
            if (place.admin1 and not a1s and place.admin1 != admin1
                    or a2s.get(a1) and a2 not in a2s[a1]):
                continue
            rank = (bool(place.admin2 and (a2 in a2s.get(a1, ()) or admin2 == place.admin2)),
                    primary, row['feature_code'] not in ('PPLX', 'PPLQ', 'PPLH'))
            hits.append((rank, row['population'], ResolvedPlace(
                row['geonames_id'], row['lat'], row['lon'], a1, a2, 0.0,
                radius_km=1.0, coord_basis='city point', country=country,
                admin1=admin1, admin2=admin2,
            )))
        if not hits:
            return self._centroid(place, a1s, a2s)
        hits.sort(key=lambda item: (item[0], item[1], -item[2].geonames_id), reverse=True)
        best, _, result = hits[0]
        confidence = 0.98 if best[1] else 0.88
        if not place.admin1:
            confidence -= 0.10
        if place.admin2 and not best[0]:
            confidence -= 0.18
        alternatives = tuple(ResolvedPlace(
            r.geonames_id, r.lat, r.lon, r.admin1_id, r.admin2_id, round(confidence * 0.6, 3),
            radius_km=r.radius_km, coord_basis=r.coord_basis, country=r.country,
            admin1=r.admin1, admin2=r.admin2,
        ) for rank, _, r in hits[:8] if rank[:2] == best[:2])
        if len(alternatives) > 1:
            return ResolvedPlace(match_confidence=alternatives[0].match_confidence,
                                 candidates=alternatives)
        return ResolvedPlace(
            result.geonames_id, result.lat, result.lon, result.admin1_id, result.admin2_id,
            round(confidence, 3), radius_km=result.radius_km, coord_basis=result.coord_basis,
            country=result.country, admin1=result.admin1, admin2=result.admin2,
        )

    def _centroid(self, place, a1s, a2s):
        if len(a1s) != 1:
            return ResolvedPlace()
        a1 = next(iter(a1s))
        counties = a2s.get(a1, ())
        a2 = next(iter(counties)) if len(counties) == 1 else ""
        if place.admin2 and not a2:
            return ResolvedPlace()
        codes = place.country, a1, a2
        row = self.db.execute("SELECT lat, lon, radius_km FROM centroids "
                              "WHERE (country, admin1, admin2) = (?, ?, ?)", codes).fetchone()
        if row is None:
            return ResolvedPlace()
        admin, geonames_id = self.admin_ids[codes]
        return ResolvedPlace(
            geonames_id, row['lat'], row['lon'], a1, a2,
            0.9 if not place.locality else 0.45, radius_km=row['radius_km'],
            coord_basis='county centroid' if a2 else 'state centroid', country=place.country,
            admin1=place.admin1 or admin, admin2=admin if a2 else '',
        )


def resolve(place: PlaceKey, path: str | Path) -> ResolvedPlace:
    with Gazetteer(path) as gazetteer:
        return gazetteer.resolve(place)
