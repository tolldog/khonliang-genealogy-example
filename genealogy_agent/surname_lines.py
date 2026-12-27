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


def _spellings(tree, xrefs, aliases):
    return sorted(
        {value for xref in xrefs for value in (tree.persons[xref].surname, *aliases.get(xref, ()))
         if value}, key=lambda value: (value.casefold(), value),
    )


def _codes(spellings):
    return [dict(spelling=value, soundex=sorted(soundex_codes(value)),
                 dm_soundex=sorted(dm_soundex(value))) for value in spellings]


def _father_lines(fathers, wife_xref, depth):
    stack = [(father,) for father in sorted(fathers[wife_xref] - {wife_xref}, reverse=True)]
    while stack:
        path = stack.pop()
        remaining = fathers[path[-1]] - {wife_xref, *path}
        if remaining and len(path) < depth:
            stack.extend((*path, father) for father in sorted(remaining, reverse=True))
        else:
            yield path


def _affinal_surnames(tree, marriages, fathers, aliases, xref, depth):
    for marriage in marriages.get(xref, ()):
        wife = tree.persons[marriage.wife]
        paternal_lines = [
            dict(generation_xrefs=list(reversed(path)),
                 surname_variants=_codes(_spellings(tree, path, aliases)))
            for path in _father_lines(fathers, wife.xref, depth)
        ] if depth else []
        spellings = set(_spellings(tree, (wife.xref,), aliases))
        spellings.update(
            row['spelling'] for line in paternal_lines for row in line['surname_variants']
        )
        yield dict(
            wife_xref=wife.xref, wife_name=wife.full_name, maiden_surname=wife.surname,
            father_lines=paternal_lines, surname_variants=_codes(sorted(spellings)),
            family_xref=marriage.xref, marriage_year=parse_year(marriage.marriage_date),
            marriage_place=marriage.marriage_place,
        )


def _affinal_search(generations, variants):
    groups = []
    combined = {}
    for generation in generations:
        for wife in generation['affinal_surnames']:
            surnames = [row['spelling'] for row in wife['surname_variants']]
            year = wife['marriage_year']
            place = wife['marriage_place']
            groups.append(dict(
                family_xref=wife['family_xref'], husband_xref=generation['xref'],
                wife_xref=wife['wife_xref'], marriage_year=year, marriage_place=place,
                line_surnames=variants, affinal_surnames=surnames,
            ))
            place = place or next(iter(generation['places']), '')
            decades = generation['decades']
            if year is not None:
                period = (year, year)
            else:
                period = (decades[0], decades[-1] + 9) if decades else ()
            for line_surname in variants:
                for affinal in surnames:
                    combined[(line_surname, affinal, place, period)] = dict(
                        line_surname=line_surname, affinal_surname=affinal, place=place,
                        period=list(period), record_types=['wills', 'deeds', 'witness records'],
                    )
    return groups, list(combined.values())


def _report(tree, path, scope, end, aliases, confirmed, affinal):
    generations = [_generation(tree.persons[xref], i) for i, xref in enumerate(path)]
    variants = _spellings(tree, path, aliases)
    for row in generations:
        row['affinal_surnames'] = list(affinal(row['xref']))
    generations.reverse()
    affinal_groups, combined = _affinal_search(generations, variants)
    given_names = Counter(given_key(row['given_name']) for row in generations if row['given_name'])
    decades = sorted({decade for row in generations for decade in row['decades']})
    places = list(dict.fromkeys(place for row in generations for place in row['places']))
    proven = None
    for distance, (son, father) in enumerate(zip(path, path[1:]), 1):
        if (father, son) not in confirmed:
            break
        proven = distance
    return dict(
        generations=generations, surname_variants=_codes(variants), affinal_groups=affinal_groups,
        oldest_recorded_generation=len(path) - 1, oldest_proven_generation=proven,
        oldest_xref=path[-1], root_generation=scope[path[-1]], end=end, dead_end=end == 'no_father',
        search_keys=dict(surnames=variants, places=places,
                         decade_window=[decades[0], decades[-1]] if decades else [],
                         combined_affinal_keys=combined,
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
    marriages = defaultdict(list)
    for family in tree.families.values():
        if family.husband in men and family.wife in tree.persons and family.husband != family.wife:
            marriages[family.husband].append(family)

    def affinal(xref):
        return _affinal_surnames(tree, marriages, fathers, aliases, xref, generations)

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
            lines.append(_report(tree, path, scope, end, aliases, confirmed, affinal))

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
