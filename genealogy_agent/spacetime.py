"""GeoJSON and person details for the space-time visualizer."""

from collections import defaultdict
from colorsys import hls_to_rgb
from datetime import date, datetime, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import chain

from . import place_queries, place_spatial, privacy
from .record_clusters import RecordClustering, _Communities

_NEIGHBOURHOOD_RADIUS = 25
_EVENT_TYPES = frozenset(
    {
        "birth",
        "baptism",
        "marriage",
        "death",
        "burial",
        "residence",
        "census",
        "emigration",
        "immigration",
        "military",
        "probate",
    }
)
# The index distinguishes inferred migration windows from local interpolation and
# fallback observations from named kinship inferences. The map uses broader classes.
_BASIS_ALIASES = {"migration_window": "interpolated", "relative": "overlay"}
_KIN_BASES = {"child_birth", "spouse", "parent", "sibling", "relative"}


def _private(tree, today):
    return {
        xref
        for xref, person in tree.persons.items()
        if privacy.classify(person, tree, today=today) == "private"
    }


def _presence_visible(row, private):
    return row["xref"] not in private and not (
        private
        and row["basis"] in _KIN_BASES
        and not private.isdisjoint(row["source_ref"].split(","))
    )


def _overlaps(low, high, start, end):
    return (
        (low is not None or high is not None)
        and (start is None or high is None or high >= start)
        and (end is None or low is None or low <= end)
    )


def _digest(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()


def _color(group_id):
    hue = int(_digest(group_id)[:8], 16) / 2**32
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in hls_to_rgb(hue, 0.46, 0.65))


def _surnames(tree, members):
    return sorted({tree.persons[xref].surname for xref in members if tree.persons[xref].surname})


@lru_cache(maxsize=4)
def _community_groups(workflow):
    """Project the family-group graph without research fragments or name matching."""
    clustering = RecordClustering(workflow)
    graph = _Communities(
        workflow.tree,
        clustering.profiles,
        clustering.records,
        (),
        radius=_NEIGHBOURHOOD_RADIUS,
        start=None,
        end=None,
    )
    seen = set()
    groups = []
    for seed in sorted(graph.units):
        paths = frozenset(graph.walk(seed, 2))
        if paths in seen:
            continue
        seen.add(paths)
        families = sorted(paths)
        units = [graph.units[ref] for ref in families]
        members = frozenset(xref for unit in units for xref in unit.persons)
        years = [year for unit in units for year in unit.period or ()]
        period = (min(years), max(years)) if years else None
        kind = (
            "community"
            if any(
                other in paths and edge["kind"] == "neighborhood"
                for ref in families
                for other, (_, edge) in graph.edges.get(ref, {}).items()
            )
            else "affinal"
        )
        groups.append((families, members, period, kind, None, None))
    return groups


@lru_cache(maxsize=4)
def _ancestral_groups(workflow, root):
    groups = []
    for row in workflow.ancestral_groups(root)["groups"]:
        payload, junction = row["group"], row["junction"]
        units = payload["members"]
        names = set(payload["surnames"])
        members = {
            xref
            for unit in units
            for xref in (*unit["partners"], *unit["children"])
            if workflow.tree.persons[xref].surname in names
        }
        members.add(junction["ancestor_xref"])
        groups.append(
            (
                [unit["family"] for unit in units],
                frozenset(members),
                payload["period"],
                "surname_line",
                junction,
                row["surname"],
            )
        )
    return groups


def _group_rows(workflow, root, private, *, member=None):
    tree = workflow.tree
    rows = _community_groups(workflow) if root is None else _ancestral_groups(workflow, root)
    vital_years = {}
    for families, members, period, kind, junction, surname in rows:
        if member is not None and member not in members:
            continue
        generation = side = ahnentafel = None
        if junction is None:
            group_id = "grp:" + _digest(*families)[:16]
        else:
            ancestor = junction["ancestor_xref"]
            # The junction is itself a person, so don't expose a private one via its line.
            if ancestor in private:
                yield None, members
                continue
            generation, side, ahnentafel = (
                junction[field] for field in ("generation", "side", "ahnentafel")
            )
            group_id = "grp:" + _digest(root, str(ahnentafel), ancestor, *families)[:16]
        visible = sorted(members - private)
        if not visible:
            yield None, members
            continue
        names = _surnames(tree, visible)
        if len(visible) == len(members):
            low, high = period or (None, None)
        else:
            # The original period may include a private member's observations.
            years = []
            for xref in visible:
                if xref not in vital_years:
                    person = tree.persons[xref]
                    vital_years[xref] = tuple(
                        year for year in (person.birth_year, person.death_year) if year is not None
                    )
                years.extend(vital_years[xref])
            low, high = min(years, default=None), max(years, default=None)
        yield (
            {
                "id": group_id,
                "label": surname or ", ".join(names) or "Unnamed family",
                "kind": kind,
                "surnames": names,
                "generation": generation,
                "side": side,
                "ahnentafel": ahnentafel,
                "members": visible,
                "start": low,
                "end": high,
                "color": _color(group_id),
            },
            members,
        )


def _feature(kind, coordinates, properties):
    return {
        "type": "Feature",
        "geometry": {"type": kind, "coordinates": coordinates},
        "properties": properties,
    }


def _coords(row):
    lon, lat = row["lon"], row["lat"]
    return [round(lon, 4), round(lat, 4)] if lon is not None and lat is not None else None


def _collection(features):
    return {"type": "FeatureCollection", "features": features}


def build_layers(
    workflow,
    *,
    root=None,
    start=None,
    end=None,
    include_inferred=True,
    min_confidence=0.0,
    include_private=False,
):
    """Build and cache a map projection of the selected snapshot and time window."""
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    if not 0 <= min_confidence <= 1:
        raise ValueError("min_confidence must be between 0 and 1")
    today = date.today()
    return _build_layers(
        workflow._presence.scope[1],
        workflow,
        root,
        start,
        end,
        include_inferred,
        min_confidence,
        include_private,
        today,
    )


@lru_cache(maxsize=8)
def _build_layers(
    snapshot, workflow, root, start, end, inferred, min_confidence, include_private, today
):
    tree = workflow.tree
    private = set() if include_private else _private(tree, today)
    if root is not None and root not in tree.persons:
        raise KeyError(root)

    scope = set(tree.persons) if root is None else {root}
    groups = []
    for group, members in _group_rows(workflow, root, private):
        if root is not None:
            scope.update(members)
        if group is not None and (
            start is None and end is None or _overlaps(group["start"], group["end"], start, end)
        ):
            groups.append(group)

    visible = scope - private
    by_person = defaultdict(list)
    first = last = None
    for row in place_queries._all(workflow._presence, visible if root is not None else None):
        if not _presence_visible(row, private):
            continue
        by_person[row["xref"]].append(row)
        low, high = row["start_year"], row["end_year"]
        for year in (low, high):
            if year is not None:
                first = year if first is None else min(first, year)
                last = year if last is None else max(last, year)

    if first is None:
        first = last = today.year
    from_year = start if start is not None else min(first, end) if end is not None else first
    to_year = end if end is not None else max(last, start) if start is not None else last

    memberships = defaultdict(list)
    ancestry = {}
    for group in groups:
        for xref in group["members"]:
            memberships[xref].append(group["id"])
            if group["ahnentafel"] is not None:
                candidate = (group["generation"], group["ahnentafel"], group["side"])
                if xref not in ancestry or candidate < ancestry[xref]:
                    ancestry[xref] = candidate
    if root is not None:
        ancestry[root] = (0, 1, None)

    neighbourhoods = []
    for row in workflow.neighbourhoods(from_year, to_year, radius_km=_NEIGHBOURHOOD_RADIUS):
        members = [xref for xref in row["members"] if xref in visible]
        if len(members) < 3:
            continue
        group_id = f"nb:{len(neighbourhoods) + 1}"
        for xref in members:
            memberships[xref].append(group_id)
        neighbourhoods.append(
            {
                "id": group_id,
                "center": _coords(row),
                "radius_km": _NEIGHBOURHOOD_RADIUS,
                "start": row["start_year"],
                "end": row["end_year"],
                "members": members,
                "families": sum(not visible.isdisjoint(family) for family in row["families"]),
                "surnames": _surnames(tree, members),
            }
        )

    points, ranges, moves = [], [], []
    plotted = set()
    unlocated = 0
    for xref, rows in by_person.items():
        for row in rows:
            low, high = row["start_year"], row["end_year"]
            direct = row["basis"] == "direct"
            if (
                not direct
                and not inferred
                or row["confidence"] < min_confidence
                or not _overlaps(low, high, start, end)
            ):
                continue
            coordinates = _coords(row)
            if coordinates is None:
                unlocated += 1
                continue
            event = row["event_type"]
            points.append(
                _feature(
                    "Point",
                    coordinates,
                    {
                        "xref": xref,
                        "event_type": (event if event in _EVENT_TYPES else "other")
                        if direct
                        else "inferred",
                        "basis": _BASIS_ALIASES.get(row["basis"], row["basis"]),
                        "year_from": low,
                        "year_to": high,
                        "confidence": round(row["confidence"], 2),
                        "place": row["normalized"],
                        "precision": row["precision"],
                        "radius_km": row["radius_km"],
                        "site": row["site"] or None,
                    },
                )
            )
            plotted.add(xref)
        # Batch the index read, but use the same range engine as workflow.home_ranges.
        for row in place_spatial.home_ranges(rows, workflow._presence.settings.home_radius_km):
            low, high = row["start_year"], row["end_year"]
            if _overlaps(low, high, start, end):
                ranges.append(
                    _feature(
                        "Point",
                        _coords(row),
                        {
                            "xref": xref,
                            "year_from": low,
                            "year_to": high,
                            "radius_km": row["radius_km"],
                        },
                    )
                )
                plotted.add(xref)

    for row in workflow.migrations():
        xref, before, after = row["xref"], row["before"], row["after"]
        low, high = before["end_year"], after["start_year"]
        if xref in visible and _overlaps(low, high, start, end):
            moves.append(
                _feature(
                    "LineString",
                    [_coords(before), _coords(after)],
                    {
                        "xref": xref,
                        "from_year": low,
                        "to_year": high,
                        "km": row["distance_km"],
                        "from_place": before["place"],
                        "to_place": after["place"],
                    },
                )
            )
            plotted.add(xref)

    persons = {}
    for xref in sorted(plotted | memberships.keys()):
        person = tree.persons[xref]
        generation, _, side = ancestry.get(xref, (None, None, None))
        persons[xref] = {
            "name": person.full_name,
            "surname": person.surname,
            "sex": person.sex,
            "birth_year": person.birth_year,
            "death_year": person.death_year,
            "groups": memberships[xref],
            "generation": generation,
            "side": side,
        }
    return {
        "meta": {
            "tree": workflow.tree_name,
            "root": root,
            "start": from_year,
            "end": to_year,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "people": len(plotted),
            "private_excluded": len(scope & private),
            "unlocated": unlocated,
            "colors": {group["id"]: group["color"] for group in groups},
        },
        "persons": persons,
        "people": _collection(points),
        "ranges": _collection(ranges),
        "moves": _collection(moves),
        "neighbourhoods": neighbourhoods,
        "groups": groups,
    }


def _identity(person):
    return {"xref": person.xref, "name": person.full_name}


def _dated_identity(person):
    return _identity(person) | {
        "birth": person.birth_date or None,
        "death": person.death_date or None,
    }


def person_detail(workflow, xref, *, include_private=False):
    tree = workflow.tree
    person = tree.persons[xref]
    private = set() if include_private else _private(tree, date.today())
    if xref in private:
        raise KeyError(xref)
    presence = [row for row in workflow.probable_locations(xref) if _presence_visible(row, private)]
    if private:
        ranges = place_spatial.home_ranges(presence, workflow._presence.settings.home_radius_km)
    else:
        ranges = workflow.home_ranges(xref)
    with workflow.store._transaction() as db:
        grade = db.execute(
            """
            SELECT grade FROM presence_grades WHERE (tree,snapshot_hash,xref)=(?,?,?)
        """,
            (*workflow._presence.scope, xref),
        ).fetchone()
    return _dated_identity(person) | {
        "presence": presence,
        "home_ranges": ranges,
        "groups": [
            group
            for group, _ in _group_rows(workflow, None, private, member=xref)
            if group is not None
        ],
        "parents": [_identity(p) for p in tree.get_parents(xref) if p.xref not in private],
        "spouses": [_identity(p) for p in tree.get_spouses(xref) if p.xref not in private],
        "children": [_identity(p) for p in tree.get_children(xref) if p.xref not in private],
        "weakest_link_grade": grade["grade"] if grade is not None else None,
    }


def search_roots(workflow, query, limit=20, *, include_private=False):
    """Find named root candidates, preferring exact matches."""
    terms = query.casefold().split()
    if not terms or limit <= 0:
        return []
    tree = workflow.tree
    today = date.today()
    matches = []
    exact = " ".join(terms)
    for person in tree.persons.values():
        names = (
            " ".join(name.casefold().split())
            for name in chain(
                (person.full_name,),
                (f"{given} {surname}" for given, surname in person.aliases),
            )
        )
        rank = min(
            (0 if exact == name else 1 for name in names if all(term in name for term in terms)),
            default=None,
        )
        if rank is not None and (
            include_private or privacy.classify(person, tree, today=today) == "public"
        ):
            matches.append((rank, person.full_name.casefold(), person.xref))
    matches.sort()
    return [_dated_identity(tree.persons[xref]) for _, _, xref in matches[:limit]]
