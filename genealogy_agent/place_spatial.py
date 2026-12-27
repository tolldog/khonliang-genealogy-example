"""Spatial range and migration hypotheses from geocoded presence."""

import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from itertools import islice, pairwise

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


_RANGE_OUTLIERS = {'emigration', 'immigration', 'military', 'probate', 'burial'}
_UNANCHORED = {'extrapolated', 'migration_window', 'interpolated'}


def home_ranges(rows, radius):
    usable = [r for r in rows if r['start_year'] is not None and r['end_year'] is not None
              and r['lat'] is not None
              and r['coord_basis'] in ('city point', 'county centroid')
              and r['basis'] not in _UNANCHORED]
    residential = [p for p in usable if p['event_type'] not in _RANGE_OUTLIERS]
    anchors = residential or usable
    direct = [p for p in anchors if p['basis'] == 'direct']
    usable = sorted(direct or anchors,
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


def _ranges(index, ancestors, *, neighbours=False):
    by_person = defaultdict(list)
    for row in _all(index, ancestors):
        if row['lat'] is not None:
            by_person[row['xref']].append(row)
    for xref, rows in sorted(by_person.items()):
        ranges = home_ranges(rows, index.settings.home_radius_km)
        if neighbours:
            p = index.tree.persons[xref]
            years = index.settings.extrapolation_years
            if years:
                for r in ranges:
                    if r['start_year'] == r['end_year']:
                        year = r['start_year']
                        r['start_year'] = min(year, max(year - years, p.birth_year or year - years))
                        r['end_year'] = max(year, min(year + years, p.death_year or year + years))
            anchored = len(ranges)
            for row in rows:
                if row['basis'] != 'interpolated' or not row['admin1']:
                    continue
                matches = [r for r in islice(ranges, anchored)
                           if (r['country'], r['admin1']) == (row['country'], row['admin1'])]
                if len(matches) == 1:
                    [anchor] = matches
                    # A region-wide interpolation can extend dates, not supply a city point.
                    if (row['start_year'] <= anchor['end_year'] + 1
                            and row['end_year'] >= anchor['start_year'] - 1):
                        ranges.append(anchor | {'start_year': row['start_year'],
                                                'end_year': row['end_year'],
                                                'basis': 'interpolated'})
            ranges.extend(
                _range((row,)) for row in rows
                if row['basis'] == 'extrapolated'
                and row['start_year'] is not None
                and row['coord_basis'] in ('city point', 'county centroid')
                and any(_distance(row, r) <= row['radius_km'] + r['radius_km']
                        for r in islice(ranges, anchored))
            )
        yield xref, ranges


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
        self.parents = {value: value for value in values}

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


def _seeded_groups(points, start, end, radius, minimum):
    neighbours = [[i] for i in range(len(points))]
    with closing(sqlite3.connect(':memory:')) as db:
        for i, nearby in _region_points(db, points, radius):
            a = points[i][1]
            for j in nearby:
                b = points[j][1]
                if max(a['start_year'], b['start_year'], start) <= min(
                    a['end_year'], b['end_year'], end
                ) and _distance(a, b) <= radius + a['radius_km'] + b['radius_km']:
                    neighbours[i].append(j)
                    neighbours[j].append(i)

    def priority(i):
        xref, point = points[i]
        return (-len({points[j][0] for j in neighbours[i]}), -point['confidence'],
                point['radius_km'], point['start_year'], xref, i)

    # Prefer the best-supported local seed; never expand through a neighbour's neighbours.
    remaining = set(range(len(points)))
    for seed in sorted(remaining, key=priority):
        if seed not in remaining:
            continue
        group = [i for i in neighbours[seed] if i in remaining]
        members = {points[i][0] for i in group}
        if len(members) >= minimum:
            remaining.difference_update(group)
            yield seed, group, sorted(members)


def neighbourhoods(index, start, end, radius=25, minimum=3):
    if start > end or not math.isfinite(radius) or radius < 0 or minimum < 2:
        raise ValueError('Use ordered years, nonnegative radius, and at least two people.')
    max_uncertainty = max(2 * radius, 30)
    points = [(xref, r) for xref, ranges in _ranges(index, None, neighbours=True) for r in ranges
              if r['start_year'] <= end and r['end_year'] >= start
              and r['radius_km'] <= max_uncertainty]

    results = []
    for seed, group, members in _seeded_groups(points, start, end, radius, minimum):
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
        anchor = points[seed][1]
        matched = (points[i][1] for i in group if points[i][0] != points[seed][0])
        bounds = [(p['start_year'], p['end_year']) for p in matched]
        results.append({
            'members': members, 'families': sorted(sorted(group) for group in kin.groups()),
            'surnames': surnames, 'lat': lat, 'lon': lon,
            'start_year': max(start, anchor['start_year'], min(lo for lo, _ in bounds)),
            'end_year': min(end, anchor['end_year'], max(hi for _, hi in bounds)), 'places': places,
            'search_keys': [f'{surname} {place}' for surname in surnames for place in places],
        })
    return sorted(results, key=lambda row: (-len(row['members']), row['members']))
