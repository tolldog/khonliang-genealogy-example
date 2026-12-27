"""GeoJSON and person details for the space-time visualizer."""

from collections import defaultdict, deque
from colorsys import hls_to_rgb
from datetime import date, datetime, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import chain

from . import place_queries, place_spatial, privacy
from .record_clusters import RecordClustering, _Communities
from .surname_lines import _relationships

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
_YEAR_GAPS = {"interpolated", "migration_window"}


def _private(tree, today):
    return {
        xref
        for xref, person in tree.persons.items()
        if privacy.classify(person, tree, today=today) == "private"
    }


def _private_kin(tree, private):
    if not private:
        return set()
    # Kin inference follows FAM membership and also accepts FAMC-only children.
    linked = defaultdict(set)
    for person in tree.persons.values():
        for family in person.family_child:
            linked[family].add(person.xref)
    kin = set()
    for ref, family in tree.families.items():
        members = {family.husband, family.wife, *family.children}
        members.update(linked.get(ref, ()))
        if not private.isdisjoint(members):
            kin.update(members)
    return kin


def _public_presence(rows, private, *, has_private_kin):
    if not rows or not private:
        return rows
    # Year-only provenance identifies neither of the two anchor records. For
    # people with private kin, keep such gaps only if the index used direct rows.
    hide_year_gaps = has_private_kin and not any(row["basis"] == "direct" for row in rows)
    return [
        row
        for row in rows
        if not (hide_year_gaps and row["basis"] in _YEAR_GAPS)
        and private.isdisjoint(row["source_ref"].split(","))
    ]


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


def _store_revision(workflow):
    # Assertion and jurisdiction triggers advance place_revisions. The presence
    # build version also records changes to the gazetteer and index settings.
    with workflow.store._transaction() as db:
        row = db.execute(
            """
            WITH clusters AS (
                SELECT count(*) AS total, max(id) AS newest, max(created_at) AS updated
                FROM record_clusters WHERE (tree, snapshot_hash) = (?1, ?2)
            )
            SELECT
                (SELECT sum(revision) FROM place_revisions WHERE tree IN (?1, '', '*')),
                (SELECT input_version FROM presence_builds WHERE (tree, snapshot_hash) = (?1, ?2)),
                total, newest, updated
            FROM clusters
        """,
            workflow._presence.scope,
        ).fetchone()
        return tuple(row)


@lru_cache(maxsize=4)
def _community_groups(workflow, revision):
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
        groups.append((families, members, period, kind, None))
    return groups


@lru_cache(maxsize=4)
def _ancestral_groups(workflow, root, revision):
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
            )
        )
    return groups


@lru_cache(maxsize=4)
def _whole_tree_lines(workflow, revision):
    """Merge the engine's paternal paths at their shared line head."""
    tree = workflow.tree
    overlay = workflow.store.verification_overlay(workflow.tree_name)
    males, _, fathers, _ = _relationships(tree, overlay)
    daughters = defaultdict(set)
    for xref in tree.persons.keys() - males:
        for father in fathers[xref]:
            daughters[father].add(xref)
    lines = defaultdict(set)
    for line in workflow.surname_lines(generations=len(tree.persons))["lines"]:
        members = lines[line["oldest_xref"]]
        for generation in line["generations"]:
            xref = generation["xref"]
            members.add(xref)
            members.update(daughters.get(xref, ()))
    return [
        ((head,), frozenset(members), None, "surname_line", None)
        for head, members in sorted(lines.items())
    ]


def _group_rows(workflow, root, private, revision, group_mode="lines", *, member=None, scope=None):
    tree = workflow.tree
    if root is not None:
        rows = _ancestral_groups(workflow, root, revision)
    elif group_mode == "community":
        rows = _community_groups(workflow, revision)
    else:
        rows = _whole_tree_lines(workflow, revision)
    aliases = (
        workflow.store.verification_overlay(workflow.tree_name).name_variants
        if root is not None or group_mode == "lines"
        else {}
    )
    vital_years = {}
    for families, members, period, kind, junction in rows:
        if member is not None and member not in members:
            continue
        generation = side = ahnentafel = None
        if junction is None:
            group_id = "grp:" + _digest(*families)[:16]
        else:
            ancestor = junction["ancestor_xref"]
            generation, side, ahnentafel = (
                junction[field] for field in ("generation", "side", "ahnentafel")
            )
            group_id = "grp:" + _digest(root, str(ahnentafel), ancestor, *families)[:16]
        visible = sorted((members if scope is None else members & scope) - private)
        if not visible:
            continue
        names = _surnames(tree, visible)
        if kind == "surname_line":
            names = sorted(set(names).union(*(aliases.get(xref, ()) for xref in visible)))
        if period is not None and len(visible) == len(members):
            low, high = period
        else:
            # Derive bounds from visible members when no public group period is available.
            years = []
            for xref in visible:
                if xref not in vital_years:
                    person = tree.persons[xref]
                    vital_years[xref] = tuple(
                        year
                        for year in (
                            person.birth_year,
                            person.death_year,
                            *(event.year for event in person.residences),
                        )
                        if year is not None
                    )
                years.extend(vital_years[xref])
            low, high = min(years, default=None), max(years, default=None)
        yield {
            "id": group_id,
            "label": ", ".join(names) or "Unnamed family",
            "kind": kind,
            "surnames": names,
            "generation": generation,
            "side": side,
            "ahnentafel": ahnentafel,
            "members": visible,
            "start": low,
            "end": high,
            "color": _color(group_id),
        }


def _feature(kind, coordinates, properties):
    return {
        "type": "Feature",
        "geometry": {"type": kind, "coordinates": coordinates},
        "properties": properties,
    }


def _range_key(row):
    return tuple(row[key] for key in ("lat", "lon", "start_year", "end_year", "place", "radius_km"))


def _coords(row):
    lon, lat = row["lon"], row["lat"]
    return [round(lon, 4), round(lat, 4)] if lon is not None and lat is not None else None


def _collection(features):
    return {"type": "FeatureCollection", "features": features}


@lru_cache(maxsize=8)
def _kin_distances(workflow, snapshot, root):
    tree = workflow.tree
    children = defaultdict(set)
    spouses = defaultdict(set)
    family_children = defaultdict(set)
    for xref, person in tree.persons.items():
        for family in person.family_child:
            family_children[family].add(xref)
    for ref, family in tree.families.items():
        members = family_children[ref]
        members.update(xref for xref in family.children if xref in tree.persons)
        father, mother = family.husband, family.wife
        if father in tree.persons:
            children[father].update(members)
            if mother in tree.persons:
                spouses[father].add(mother)
                spouses[mother].add(father)
        if mother in tree.persons:
            children[mother].update(members)

    # Follow each direction from the root, never turning from up to down (or vice versa).
    direct = {root}
    up, down = {root}, {root}
    parents_of_direct = set()
    line = deque([(root, True), (root, False)])
    while line:
        xref, ascending = line.popleft()
        if ascending:
            neighbours = [person.xref for person in tree.get_parents(xref)]
            parents_of_direct.update(neighbours)
            visited = up
        else:
            neighbours = children.get(xref, ())
            visited = down
            if xref not in up:
                parents_of_direct.update(person.xref for person in tree.get_parents(xref))
        for relative in neighbours:
            if relative not in visited:
                visited.add(relative)
                direct.add(relative)
                line.append((relative, ascending))

    distance = dict.fromkeys(direct, 0)
    queue = deque()
    for parent in parents_of_direct:
        for sibling in children.get(parent, ()):
            if sibling not in distance:
                distance[sibling] = 1
                queue.append(sibling)
    while queue:
        xref = queue.popleft()
        next_distance = distance[xref] + 1
        for child in children.get(xref, ()):
            if child not in distance:
                distance[child] = next_distance
                queue.append(child)

    # Affinal links are a final projection, not new traversal edges.
    affinal = {}
    for xref, depth in distance.items():
        for spouse in spouses.get(xref, ()):
            affinal[spouse] = min(depth, affinal.get(spouse, depth))
    in_laws = set()
    for xref, depth in affinal.items():
        blood = distance.get(xref)
        if blood is None or depth < blood:
            distance[xref] = depth
            in_laws.add(xref)
    return distance, in_laws


def build_layers(
    workflow,
    *,
    root=None,
    start=None,
    end=None,
    include_inferred=True,
    min_confidence=0.0,
    include_private=False,
    group_mode="lines",
    max_distance=6,
):
    """Build and cache a map projection of the selected snapshot and time window."""
    if group_mode not in {"lines", "community"}:
        raise ValueError("group_mode must be lines or community")
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    if not 0 <= min_confidence <= 1:
        raise ValueError("min_confidence must be between 0 and 1")
    if root is not None and root not in workflow.tree.persons:
        raise KeyError(root)
    workflow.build_presence()
    return _build_layers(
        workflow._presence.scope[1],
        workflow,
        _store_revision(workflow),
        root,
        start,
        end,
        include_inferred,
        min_confidence,
        include_private,
        group_mode,
        min(10, max(0, max_distance)) if root is not None else None,
        date.today(),
    )


@lru_cache(maxsize=8)
def _build_layers(
    snapshot,
    workflow,
    revision,
    root,
    start,
    end,
    inferred,
    min_confidence,
    include_private,
    group_mode,
    max_distance,
    today,
):
    tree = workflow.tree
    private = set() if include_private else _private(tree, today)

    distance, in_laws = ({}, set()) if root is None else _kin_distances(workflow, snapshot, root)
    scope = (
        set(tree.persons)
        if root is None
        else {xref for xref, depth in distance.items() if depth <= max_distance}
    )
    by_members = {}
    for group in _group_rows(
        workflow, root, private, revision, group_mode, scope=scope if root is not None else None
    ):
        key = (tuple(group["members"]), group["kind"])
        current = by_members.get(key)
        if current is None or (group["ahnentafel"] or 0) < (current["ahnentafel"] or 0):
            by_members[key] = group
    groups = [
        group
        for group in by_members.values()
        if start is None and end is None or _overlaps(group["start"], group["end"], start, end)
    ]

    visible = scope - private
    by_person = defaultdict(list)
    for row in place_queries._all(workflow._presence, visible if root is not None else None):
        if row["xref"] in visible:
            by_person[row["xref"]].append(row)

    first = last = None
    redacted = set()
    private_kin = _private_kin(tree, private)
    for xref, rows in by_person.items():
        public_rows = _public_presence(rows, private, has_private_kin=xref in private_kin)
        if len(public_rows) != len(rows):
            by_person[xref] = public_rows
            redacted.add(xref)
        for row in public_rows:
            for year in (row["start_year"], row["end_year"]):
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
    hidden_anchors = private | redacted
    for row in workflow.neighbourhoods(from_year, to_year, radius_km=_NEIGHBOURHOOD_RADIUS):
        if not hidden_anchors.isdisjoint(row["members"]):
            continue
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
    safe_migration_anchors = {}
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
        person_ranges = place_spatial.home_ranges(rows, workflow._presence.settings.home_radius_km)
        if xref in redacted:
            safe_migration_anchors[xref] = {_range_key(row) for row in person_ranges}
        for row in person_ranges:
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
        if xref not in visible or not _overlaps(low, high, start, end):
            continue
        if xref in redacted and not safe_migration_anchors[xref].issuperset(
            (_range_key(before), _range_key(after))
        ):
            continue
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
            "distance": distance.get(xref),
            "in_law": xref in in_laws,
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
            "max_distance_present": (
                max((distance[xref] for xref in persons), default=0) if root is not None else None
            ),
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
    presence = _public_presence(
        workflow.probable_locations(xref),
        private,
        has_private_kin=xref in _private_kin(tree, private),
    )
    ranges = place_spatial.home_ranges(presence, workflow._presence.settings.home_radius_km)
    if not include_private:
        presence = [
            {key: value for key, value in row.items() if key != "source_ref"} for row in presence
        ]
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
            for group in _group_rows(
                workflow, None, private, _store_revision(workflow), member=xref
            )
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
