#!/usr/bin/env python3
"""Download and index the CC BY 4.0 GeoNames country and administration files."""

import argparse
import io
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from genealogy_agent.gazetteer import DB_NAME, SCHEMA
from genealogy_agent.places import distance_km

BASE = "https://download.geonames.org/export/dump/"
COUNTRIES = ("US", "GB", "DE", "CH", "NL", "AU", "FR", "BE")
ADMIN_FILES = ("admin1CodesASCII.txt", "admin2Codes.txt")


def download(name: str, directory: Path) -> Path:
    path = directory / name
    if not path.exists():
        partial = path.with_suffix(path.suffix + ".part")
        with urlopen(BASE + name, timeout=60) as source, partial.open("wb") as target:
            shutil.copyfileobj(source, target)
        partial.replace(path)
    return path


def geoname_rows(directory):
    for country in COUNTRIES:
        with ZipFile(directory / f"{country}.zip") as archive:
            with io.TextIOWrapper(archive.open(f"{country}.txt"), encoding="utf-8") as lines:
                for line in lines:
                    row = line.rstrip("\n").split("\t")
                    if row[6] == "P" or row[7] in ("ADM1", "ADM2", "PCLI"):
                        yield (int(row[0]), row[1], row[2], row[3], row[8], row[10], row[11],
                               row[6], row[7], float(row[4]), float(row[5]), int(row[14] or 0))


def admin_rows(directory):
    for filename in ADMIN_FILES:
        with (directory / filename).open(encoding="utf-8") as lines:
            for line in lines:
                code, name, ascii_name, geonames_id = line.rstrip("\n").split("\t")
                country, a1, *rest = code.split(".")
                if country in COUNTRIES:
                    yield country, a1, rest[0] if rest else "", name, ascii_name, int(geonames_id)


def centroid_rows(db, *, county):
    admin2 = "g.admin2" if county else "''"
    for row in db.execute(f"""
        SELECT g.country, g.admin1, {admin2} AS a2,
               avg(g.lat), avg(g.lon), min(g.lat), max(g.lat), min(g.lon), max(g.lon)
        FROM geonames AS g WHERE g.feature_class = 'P' AND g.admin1 != ''
        GROUP BY g.country, g.admin1, a2
    """):
        country, a1, a2, lat, lon, south, north, west, east = row
        if county and not a2:
            continue
        radius = max(distance_km(lat, lon, y, x) for y in (south, north) for x in (west, east))
        yield country, a1, a2, lat, lon, max(4 if county else 15, round(radius, 1))


def build(directory: Path):
    with TemporaryDirectory(dir=directory) as tmp:
        db_path = Path(tmp) / DB_NAME
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO geonames VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           geoname_rows(directory))
            db.executemany("INSERT OR IGNORE INTO admin_codes VALUES (?, ?, ?, ?, ?, ?)",
                           admin_rows(directory))
            db.execute("""
                INSERT OR IGNORE INTO admin_codes
                SELECT country, admin1, CASE feature_code WHEN 'ADM1' THEN '' ELSE admin2 END,
                       name, ascii, geonames_id
                FROM geonames WHERE feature_code IN ('ADM1', 'ADM2') AND admin1 != ''
            """)
            db.execute("INSERT INTO names(names) VALUES ('rebuild')")
            for county in (False, True):
                db.executemany("INSERT INTO centroids VALUES (?, ?, ?, ?, ?, ?)",
                               centroid_rows(db, county=county))
            db.execute("""
                INSERT OR IGNORE INTO centroids
                SELECT a.country, a.admin1, a.admin2, g.lat, g.lon,
                       CASE WHEN a.admin2 = '' THEN 100 ELSE 25 END
                FROM admin_codes a JOIN geonames g USING(geonames_id)
            """)
        db_path.replace(directory / DB_NAME)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path, help="Parent of the gazetteer directory")
    args = parser.parse_args(argv)
    directory = args.data_dir / "gazetteer"
    directory.mkdir(parents=True, exist_ok=True)
    for name in (*(f"{country}.zip" for country in COUNTRIES), *ADMIN_FILES):
        download(name, directory)
    build(directory)
    print(f"GeoNames gazetteer built at {directory / DB_NAME}")


if __name__ == "__main__":
    main()
