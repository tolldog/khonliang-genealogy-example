"""Identify father-to-son research lines using recorded and supported relationships."""

from collections import Counter, defaultdict, deque

from .gedcom_parser import GedcomTree, Person, parse_year
from .names import dm_soundex, given_key, soundex_codes
from .overlay import SUPPORTED, VerificationOverlay


def _relationships(tree, overlay):
    parents = defaultdict(set)
    fathers = defaultdict(set)
    males = {person.xref for person in tree.persons.values() if person.sex == 'M'}
    recorded_children = defaultdict(set)
    for person in tree.persons.values():
        for family in person.family_child:
            recorded_children[family].add(person.xref)
    for xref, family in tree.families.items():
        husband = family.husband if family.husband in tree.persons else None
        if husband:
            males.add(husband)
        known = {family.husband, family.wife} & tree.persons.keys()
        children = set(family.children) | recorded_children.get(xref, set())
        for child in children & tree.persons.keys():
            parents[child].update(known - {child})
            if husband and husband != child:
                fathers[child].add(husband)
    confirmed = set()
    if overlay:
        for (kind, parent, child), assertions in overlay.relationships.items():
            if (kind != 'parent_child' or parent == child or parent not in tree.persons
                    or child not in tree.persons):
                continue
            status = next((row.status for row in assertions
                           if row.status in SUPPORTED or row.status == 'refuted'), None)
            if status == 'refuted':
                parents[child].discard(parent)
                fathers[child].discard(parent)
            elif status in SUPPORTED:
                parents[child].add(parent)
                if parent in males:
                    fathers[child].add(parent)
                    if status == 'confirmed':
                        confirmed.add((parent, child))
    return males, parents, fathers, confirmed


def _generation(person, distance):
    events = [(person.birth_place, person.birth_year), (person.death_place, person.death_year)]
    events.extend((event.place, event.year if event.year is not None else parse_year(event.date))
                  for event in person.residences)
    return dict(
        xref=person.xref, generation=distance, given_name=person.given_name,
        surname=person.surname, places=list(dict.fromkeys(place for place, _ in events if place)),
        decades=sorted({year // 10 * 10 for _, year in events if year is not None}),
    )


def _report(tree, path, scope, end, aliases, confirmed):
    generations = [_generation(tree.persons[xref], i) for i, xref in enumerate(path)]
    variants = sorted(
        {value for row in generations
         for value in (row['surname'], *aliases.get(row['xref'], ())) if value},
        key=lambda value: (value.casefold(), value),
    )
    given_names = Counter(given_key(row['given_name']) for row in generations if row['given_name'])
    decades = sorted({decade for row in generations for decade in row['decades']})
    places = list(dict.fromkeys(place for row in reversed(generations) for place in row['places']))
    proven = None
    for distance, (son, father) in enumerate(zip(path, path[1:]), 1):
        if (father, son) not in confirmed:
            break
        proven = distance
    return dict(
        generations=list(reversed(generations)),
        surname_variants=[dict(spelling=value, soundex=sorted(soundex_codes(value)),
                               dm_soundex=sorted(dm_soundex(value))) for value in variants],
        oldest_recorded_generation=len(path) - 1, oldest_proven_generation=proven,
        oldest_xref=path[-1], root_generation=scope[path[-1]], end=end, dead_end=end == 'no_father',
        search_keys=dict(surnames=variants, places=places,
                         decade_window=[decades[0], decades[-1]] if decades else [],
                         recurring_given_names=sorted(name for name, n in given_names.items()
                                                      if name and n > 1)),
    )


def surname_lines(
    tree: GedcomTree, *, root: str | Person | None = None, generations: int = 12,
    overlay: VerificationOverlay | None = None,
) -> list[dict]:
    """Return paternal paths, oldest to youngest, inside the selected ancestry scope.

    Generation zero is the youngest man on a line. Without a root, include all
    male lines and cap each path at the requested number of father links.
    """
    if generations < 0:
        raise ValueError('Generations must be non-negative.')
    root_xref = root.xref if isinstance(root, Person) else root
    if root_xref is not None and root_xref not in tree.persons:
        raise ValueError(f'Root person {root_xref!r} not found in the tree.')
    males, parents, fathers, confirmed = _relationships(tree, overlay)
    if root_xref is None:
        scope = dict.fromkeys(tree.persons, 0)
    else:
        scope = {root_xref: 0}
        queue = deque([root_xref])
        while queue:
            child = queue.popleft()
            if scope[child] < generations:
                for parent in parents[child] - scope.keys():
                    scope[parent] = scope[child] + 1
                    queue.append(parent)
    men = males & scope.keys()
    upstream = {father for child in men for father in fathers[child] if father in men}
    aliases = overlay.name_variants if overlay else {}
    visited = set()
    lines = []

    def walk(start):
        stack = [(start,)]
        while stack:
            path = stack.pop()
            oldest = path[-1]
            visited.add(oldest)
            next_fathers = fathers[oldest] & men
            unseen = next_fathers - set(path)
            if unseen and len(path) - 1 < generations:
                stack.extend((*path, father) for father in sorted(unseen, reverse=True))
                continue
            if not fathers[oldest]:
                end = 'no_father'
            elif next_fathers and not unseen:
                end = 'cycle'
            else:
                end = 'generation_limit'
            lines.append(_report(tree, path, scope, end, aliases, confirmed))

    starts = men - upstream
    covered = set(starts)
    queue = deque(starts)
    for start in sorted(starts):
        walk(start)
    while queue:
        for father in (fathers[queue.popleft()] & men) - covered:
            covered.add(father)
            queue.append(father)
    for start in sorted(men - covered):
        if start not in visited:
            walk(start)
    return lines
