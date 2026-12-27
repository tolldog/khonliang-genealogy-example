"""Location search, aggregate coverage, and source routing over snapshot indexes."""

import json
import math
from collections import defaultdict

from .places import (
    Coverage, admin1_name, admin2_name, best_coverage, country_code, coverage_overlap,
    distance_km, parse_place, place_name,
)
from .presence import Presence

_SELECT = """
    SELECT p.*, k.raw, k.normalized, k.match_confidence
    FROM person_presence p JOIN places k USING(place_id)
"""


def _bounds(lat, lon, radius):
    angular = radius / 6371
    delta = math.degrees(angular)
    south, north = max(-90, lat - delta), min(90, lat + delta)
    if south == -90 or north == 90:
        return south, north, -180, 180
    spread = math.degrees(math.asin(min(1, math.sin(angular) / math.cos(math.radians(lat)))))
    return south, north, (lon - spread + 180) % 360 - 180, (lon + spread + 180) % 360 - 180


def _longitude(columns, west, east):
    low, high = columns
    if west <= east:
        return f"({low} <= ? AND {high} >= ?)", (east, west)
    return f"({low} <= ? OR {high} >= ?)", (east, west)


def _scope(index, ancestors):
    clauses, args = ["p.tree = ?", "p.snapshot_hash = ?"], list(index.scope)
    if ancestors is not None:
        clauses.append("p.xref IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sorted(ancestors)))
    return clauses, args


def people_by_place(index, *, country=None, admin1=None, admin2=None, locality=None, near=None,
                    start=None, end=None, min_confidence=0.0, include_inferred=True,
                    ancestors=None, sort='confidence', limit=50, events=False, event_type=None):
    order = {
        'confidence': 'confidence DESC, start_year IS NULL, start_year, xref',
        'year': 'start_year IS NULL, start_year, exact_date, confidence DESC, xref',
        'grade': 'grade_rank IS NULL, grade_rank, confidence DESC, xref',
    }.get(sort)
    if order is None:
        raise ValueError("sort must be confidence, year, or grade.")
    if not 0 <= min_confidence <= 1 or start is not None and end is not None and start > end:
        raise ValueError("Use confidence 0–1 and ordered years.")
    if limit is not None and limit < 0:
        raise ValueError("limit must be nonnegative.")
    if limit == 0:
        return []
    filters, args = _scope(index, ancestors)
    code = country_code(country) if country else None
    values = {'country': code, 'admin2': admin2_name(admin2) if admin2 else None,
              'locality': place_name(locality) if locality else None}
    if admin1:
        values['admin1'] = (admin1_name(code, admin1) if code else
                            parse_place(admin1).admin1 or place_name(admin1))
    for field, value in values.items():
        if value:
            filters.append(f"p.{field} = ?")
            args.append(value)
    for op, year, field in (('>=', start, 'end_year'), ('<=', end, 'start_year')):
        if year is not None:
            filters.append(f"p.{field} {op} ?")
            args.append(year)
    if min_confidence:
        filters.append("p.confidence >= ?")
        args.append(min_confidence)
    if events or not include_inferred:
        filters.append("p.basis = 'direct'")
    if event_type:
        filters.append("p.event_type = ?")
        args.append(place_name(event_type))
    index.build_presence()
    with index.store._transaction() as db:
        if near is not None:
            if len(near) != 3:
                raise ValueError("near must contain latitude, longitude, and radius in km.")
            lat, lon, radius = near
            if not (-90 <= lat <= 90 and -180 <= lon <= 180 and math.isfinite(radius)
                    and radius >= 0):
                raise ValueError("Invalid coordinates or radius.")
            south, north, west, east = _bounds(lat, lon, radius)
            if index.store.presence_rtree:
                lng, params = _longitude(('min_lon', 'max_lon'), west, east)
                filters.append(f"p.presence_id IN (SELECT presence_id FROM presence_rtree "
                               f"WHERE min_lat <= ? AND max_lat >= ? AND {lng})")
                args.extend((north, south, *params))
            db.create_function('within_radius', 2, lambda y, x: y is not None and (
                distance_km(lat, lon, y, x) <= radius))
            filters.append("within_radius(p.lat,p.lon)")
        rows = db.execute(f"""
            WITH ranked AS (
                SELECT p.*, g.grade AS weakest_link_grade, g.rank AS grade_rank,
                       row_number() OVER (PARTITION BY p.xref
                           ORDER BY p.confidence DESC, p.basis <> 'direct',
                           p.start_year IS NULL, p.start_year, p.presence_id) AS candidate
                FROM person_presence p LEFT JOIN presence_grades g
                ON (g.tree,g.snapshot_hash,g.xref)=(p.tree,p.snapshot_hash,p.xref)
                WHERE {' AND '.join(filters)}
            ) SELECT p.*, k.raw, k.normalized, k.match_confidence
              FROM ranked p JOIN places k USING(place_id)
              WHERE {'1' if events else 'candidate=1'} ORDER BY {order}, presence_id LIMIT ?
        """, (*args, -1 if limit is None else limit))
        return [public_presence(row) | {'name': index.tree.persons[row['xref']].full_name,
                                        'weakest_link_grade': row['weakest_link_grade']}
                for row in rows]


def public_presence(row):
    return {k: row[k] for k in row.keys() if k not in (
        'presence_id', 'tree', 'snapshot_hash', 'candidate', 'grade_rank', 'weakest_link_grade',
    )}


def timeline(index, xref):
    index.build_presence()
    with index.store._transaction() as db:
        return [public_presence(row) for row in db.execute(_SELECT + """
            WHERE (p.tree,p.snapshot_hash,p.xref) = (?,?,?)
            ORDER BY p.start_year IS NULL,p.start_year,p.confidence DESC,p.presence_id
        """, (*index.scope, xref))]


def _all(index, ancestors):
    index.build_presence()
    filters, args = _scope(index, ancestors)
    with index.store._transaction() as db:
        yield from db.execute(_SELECT + f"WHERE {' AND '.join(filters)}", args)


def _union(intervals):
    lo = hi = None
    for start, end in sorted(intervals):
        if hi is None or start > hi + 1:
            if lo is not None:
                yield lo, hi
            lo, hi = start, end
        else:
            hi = max(hi, end)
    if lo is not None:
        yield lo, hi


def place_summary(index, ancestors, group, by):
    levels = ('country', 'admin1', 'admin2')
    if group not in levels or by not in ('century', 'decade'):
        raise ValueError("Use group country, admin1 or admin2, and by century or decade.")
    levels = levels[:levels.index(group) + 1]
    width = 100 if by == 'century' else 10
    grouped = defaultdict(list)
    for row in _all(index, ancestors):
        path = tuple(row[level] for level in levels)
        if not path[-1]:
            continue
        key = path, row['xref'], row['basis'] == 'direct'
        if row['start_year'] is None:
            grouped[key]
        else:
            grouped[key].append((row['start_year'], row['end_year']))
    output = {}
    for (path, _, direct), intervals in grouped.items():
        amounts = defaultdict(int)
        for start, end in _union(intervals):
            for period in range(start // width * width, end + 1, width):
                amounts[period] += min(end, period + width - 1) - max(start, period) + 1
        if not amounts:
            amounts[None] = 0
        for period, years in amounts.items():
            label = 'direct' if direct else 'inferred'
            group_result = output.setdefault((path, period), {
                **dict(zip(levels, path)), 'period': period,
                'direct': {'persons': 0, 'ancestor_years': 0},
                'inferred': {'persons': 0, 'ancestor_years': 0},
            })
            group_result[label]['persons'] += 1
            group_result[label]['ancestor_years'] += years
    return [output[key] for key in sorted(output, key=lambda k: (k[0], k[1] or 0))]


_BUILTIN_COVERAGE = {
    'loc_newspapers': (Coverage('US', start_year=1756, end_year=1963,
                                record_types=('newspaper',), density=0.55),),
    'nara': (Coverage('US', start_year=1776, record_types=('census', 'military', 'immigration'),
                      density=0.6),),
    'wikitree': (Coverage('*', record_types=('tree_profile',), density=0.2),),
}


def source_coverages():
    # Source queue is independently deployable; its per-connector declarations take precedence.
    from importlib.util import find_spec
    if find_spec('genealogy_agent.external.connectors') is None:
        return _BUILTIN_COVERAGE
    from .external.connectors import connectors
    return _BUILTIN_COVERAGE | {key: tuple(source.coverage) for key, source in connectors().items()}


def rank_sources(timeline_rows, coverages):
    presences = tuple(Presence.from_row(row) for row in timeline_rows)
    ranking = []
    for source, coverage in coverages.items():
        score, matched, presence = best_coverage(coverage, presences)
        if score:
            start, end, _ = coverage_overlap(matched, presence)
            period = f'{start}–{end}' if start is not None else 'undated'
            why = f'{presence.place.normalized} ({period}, {presence.basis})'
            if matched.record_types:
                why += ': ' + ', '.join(matched.record_types)
            ranking.append((source, round(score, 4), why))
    return sorted(ranking, key=lambda item: (-item[1], item[0]))


def coverage_report(index, ancestors, coverages):
    covered = {source: defaultdict(list) for source in coverages}
    for row in _all(index, ancestors):
        p = Presence.from_row(row)
        if p.start_year is None:
            continue
        for source, entries in coverages.items():
            for entry in entries:
                if entry.density and (overlap := coverage_overlap(entry, p)) and overlap[2] == 1:
                    covered[source][p.xref].append(overlap[:2])
    return sorted(({
        'source': source, 'persons': len(people),
        'ancestor_years': sum(hi - lo + 1 for windows in people.values()
                              for lo, hi in _union(windows)),
    } for source, people in covered.items()), key=lambda r: (-r['ancestor_years'], r['source']))
