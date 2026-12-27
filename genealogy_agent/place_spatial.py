"""Spatial range and migration hypotheses from geocoded presence."""

import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from itertools import pairwise

from .place_queries import _all, _bounds, _longitude
from .places import distance_km


def _centroid(points):
    x = y = z = 0.0
    for point in points:
        a, b = math.radians(point['lat']), math.radians(point['lon'])
        x += math.cos(a) * math.cos(b)
        y += math.cos(a) * math.sin(b)
        z += math.sin(a)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


def _distance(a, b):
    return distance_km(a['lat'], a['lon'], b['lat'], b['lon'])


def _range(points):
    lat, lon = _centroid(points)
    anchor = max(points, key=lambda p: p['confidence'])
    return {
        'lat': lat, 'lon': lon,
        'radius_km': max(
            distance_km(lat, lon, p['lat'], p['lon']) + p['radius_km'] for p in points
        ),
        'start_year': points[0]['start_year'], 'end_year': max(p['end_year'] for p in points),
        'place': anchor['normalized'], 'country': anchor['country'], 'admin1': anchor['admin1'],
        'admin2': anchor['admin2'], 'locality': anchor['locality'],
        'confidence': anchor['confidence'], 'basis': anchor['basis'],
    }


def home_ranges(rows, radius):
    usable = [r for r in rows if r['start_year'] is not None and r['lat'] is not None
              and r['coord_basis'] in ('city point', 'county centroid')
              and r['basis'] not in ('extrapolated', 'migration_window', 'interpolated')]
    direct = [p for p in usable if p['basis'] == 'direct']
    usable = sorted(direct or usable,
                    key=lambda p: (p['start_year'], -p['confidence'], p['normalized']))
    if not usable:
        return []
    groups = [[usable[0]]]
    # Bounding against the first anchor avoids a chain of short legs joining a long move.
    for p in usable[1:]:
        first = groups[-1][0]
        if _distance(p, first) <= radius + p['radius_km'] + first['radius_km']:
            groups[-1].append(p)
        else:
            groups.append([p])
    return [_range(group) for group in groups]


def _ranges(index, ancestors):
    by_person = defaultdict(list)
    for row in _all(index, ancestors):
        if row['lat'] is not None:
            by_person[row['xref']].append(row)
    for xref, rows in sorted(by_person.items()):
        yield xref, home_ranges(rows, index.settings.home_radius_km)


def migrations(index, ancestors):
    results = []
    for xref, ranges in _ranges(index, ancestors):
        for before, after in pairwise(ranges):
            distance = _distance(before, after)
            gap = distance - before['radius_km'] - after['radius_km']
            if gap > index.settings.move_km and before['end_year'] < after['start_year']:
                results.append({'xref': xref, 'before': before, 'after': after,
                                'distance_km': round(distance, 1)})
    return sorted(results, key=lambda r: (r['after']['start_year'], r['xref']))


class _Components:
    def __init__(self, values):
        self.parents = dict(zip(values, values)) if isinstance(values, range) else {
            value: value for value in values}

    def root(self, value):
        while value != self.parents[value]:
            self.parents[value] = self.parents[self.parents[value]]
            value = self.parents[value]
        return value

    def join(self, a, b):
        self.parents[self.root(a)] = self.root(b)

    def groups(self):
        groups = defaultdict(list)
        for value in self.parents:
            groups[self.root(value)].append(value)
        return groups.values()


def _region_points(db, points, radius):
    try:
        db.execute('CREATE VIRTUAL TABLE ranges USING rtree(id,x0,x1,y0,y1)')
    except sqlite3.OperationalError as exc:
        if 'no such module: rtree' not in str(exc).lower():
            raise
        for i in range(len(points)):
            yield i, range(i)
        return
    db.executemany('INSERT INTO ranges VALUES (?,?,?,?,?)', (
        (i, point['lat'], point['lat'], point['lon'], point['lon'])
        for i, (_, point) in enumerate(points)
    ))
    max_radius = max((p['radius_km'] for _, p in points), default=0)
    for i, (_, point) in enumerate(points):
        south, north, west, east = _bounds(point['lat'], point['lon'],
                                           point['radius_km'] + max_radius + radius)
        lng, params = _longitude(('y0', 'y1'), west, east)
        yield i, (row[0] for row in db.execute(
            f'SELECT id FROM ranges WHERE id < ? AND x0 <= ? AND x1 >= ? AND {lng}',
            (i, north, south, *params),
        ))


def neighbourhoods(index, start, end, radius=25, minimum=3):
    if start > end or not math.isfinite(radius) or radius < 0 or minimum < 2:
        raise ValueError('Use ordered years, nonnegative radius, and at least two people.')
    points = [(xref, r) for xref, ranges in _ranges(index, None) for r in ranges
              if r['start_year'] <= end and r['end_year'] >= start]
    components = _Components(range(len(points)))
    with closing(sqlite3.connect(':memory:')) as db:
        for i, neighbours in _region_points(db, points, radius):
            xref, a = points[i]
            for j in neighbours:
                other, b = points[j]
                if xref != other and max(a['start_year'], b['start_year'], start) <= min(
                    a['end_year'], b['end_year'], end
                ) and _distance(a, b) <= radius + a['radius_km'] + b['radius_km']:
                    components.join(i, j)

    results = []
    for group in components.groups():
        members = sorted({points[i][0] for i in group})
        if len(members) < minimum:
            continue
        kin = _Components(members)
        for xref in members:
            for relative in (*index.tree.get_parents(xref), *index.tree.get_spouses(xref),
                             *index.tree.get_children(xref), *index.tree.get_siblings(xref)):
                if relative.xref in kin.parents:
                    kin.join(xref, relative.xref)
        ranges = [points[i][1] for i in group]
        lat, lon = _centroid(ranges)
        surnames = sorted({p.surname for xref in members
                           if (p := index.tree.persons[xref]).surname})
        places = sorted({p['place'] for p in ranges})
        results.append({
            'members': members, 'families': sorted(sorted(group) for group in kin.groups()),
            'surnames': surnames, 'lat': lat, 'lon': lon,
            'start_year': max(start, min(p['start_year'] for p in ranges)),
            'end_year': min(end, max(p['end_year'] for p in ranges)), 'places': places,
            'search_keys': [f'{surname} {place}' for surname in surnames for place in places],
        })
    return sorted(results, key=lambda row: (-len(row['members']), row['members']))
