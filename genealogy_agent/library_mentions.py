"""Extract page-local name mentions and rank geographically scoped tree matches."""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import replace
from functools import cache
from heapq import nsmallest

from .gazetteer import Gazetteer
from .names import dm_soundex, fold, given_equivalents, name_match, soundex, soundex_codes
from .places import place_name

# Explicit case ranges are avoided so that accented capitalized names work too.
_LETTER = r"[^\W\d_]"
_UPPER = rf"(?![a-zà-öø-ÿ]){_LETTER}"
_WORD = rf"{_UPPER}{_LETTER}+(?:['’\-]{_UPPER}?{_LETTER}+)*"
_INITIAL = rf"{_UPPER}\."
_GIVEN = rf"(?:{_INITIAL}|{_WORD})"
_SPACE = r"[^\S\r\n]+"
_GIVENS = rf"{_GIVEN}(?:{_SPACE}{_GIVEN}){{0,2}}"
_HONORIFIC = r"(?i:(?:mr\.?\s+and\s+mrs|mrs|mr|miss|ms|dr|rev|capt|col|gen|maj|sgt|lt)\.?)"
_NAMES = re.compile(
    rf"(?<![\w'’\-])(?:"
    rf"(?i:n[ée]e){_SPACE}(?P<nee>{_WORD})|"
    rf"(?:{_HONORIFIC}{_SPACE})?(?P<given>{_GIVENS}){_SPACE}"
    rf"(?:\((?P<maiden>{_WORD})\){_SPACE})?(?P<surname>{_WORD})|"
    rf"(?P<last>{_WORD}),{_SPACE}(?P<first>{_GIVENS})"
    rf")(?![\w\-])"
)
_HYPHEN = re.compile(rf"(?<={_LETTER})[-\u00ad][^\S\r\n]*\r?\n[^\S\r\n]*(?={_LETTER})")
_YEAR = re.compile(r"(?<!\w)(?:1[6-8][0-9]{2}|19[0-2][0-9]|1930)(?!\w)")
_PLACE_SUFFIX = re.compile(
    r"[^\S\r\n]+(?:county|township|church|company|parish|cemetery|river|creek|regiment|street)\b",
    re.I,
)
_STOP = frozenset(
    """
    january february march april may june july august september october november december
    jan feb mar apr jun jul aug sep sept oct nov dec
    monday tuesday wednesday thursday friday saturday sunday
    county counties township townships church company parish cemetery river creek street
    regiment battalion infantry cavalry artillery volunteers captain private pvt co corp
    enlisted discharged history biography chapter part section volume edition page portrait records
    city village settlement state school courthouse united states america american
    england ireland germany
    ohio indiana pennsylvania illinois michigan kentucky iowa wisconsin kansas nebraska
    mr mrs miss ms dr rev capt col gen maj sgt lt and of the a an then also born died
    married son daughter wife husband in on at from to by with here there these those
""".split()
)
_PLACES = frozenset(
    {
        "new york",
        "new jersey",
        "new england",
        "new hampshire",
        "new mexico",
        "north carolina",
        "south carolina",
        "west virginia",
        "rhode island",
        "north dakota",
        "south dakota",
        "united states",
        "great britain",
    }
)


def _join_hyphens(text):
    pieces, joins, removed = [], [], [0]
    end = size = 0
    for match in _HYPHEN.finditer(text):
        pieces.append(text[end : match.start()])
        size += match.start() - end
        joins.append(size)
        end = match.end()
        removed.append(removed[-1] + end - match.start())
    if not joins:
        return text, joins, removed
    pieces.append(text[end:])
    return "".join(pieces), joins, removed


def _is_stop(word):
    return fold(word).rstrip(".") in _STOP


def extract_mentions(page_text, *, _places=_PLACES):
    """Return mention rows with offsets into the original (not OCR-joined) page."""
    text, joins, removed = _join_hyphens(page_text)
    rows = []
    for found in _NAMES.finditer(text):
        start, end = found.span()
        given, surname = found["given"], found["surname"]
        if surname and _PLACE_SUFFIX.match(text, end):
            continue
        if found["nee"]:
            given, surname = "", found["nee"]
        elif found["last"]:
            given, surname = found["first"], found["last"]
        if _is_stop(surname):
            continue
        if given:
            words = given.split()
            # The same line may begin with a capitalized prose word or heading label.
            if not found["last"]:
                while len(words) > 1 and _is_stop(words[0]):
                    _, tail = given.split(maxsplit=1)
                    start = found.end("given") - len(tail)
                    given = tail
                    words.pop(0)
            if any(_is_stop(word) for word in words):
                continue
            given = " ".join(words)
            if place_name(f"{given} {surname}") in _places:
                continue
        start += removed[bisect_right(joins, start)]
        end += removed[bisect_left(joins, end)]
        slack = max(0, 240 - (end - start))
        left = max(0, min(start - slack // 2, len(page_text) - 240))
        snippet = page_text[left : max(end, left + 240)].strip()
        surnames = (surname, found["maiden"]) if found["maiden"] else (surname,)
        for spelling in surnames:
            if _is_stop(spelling):
                continue
            row = dict(
                given=given or "",
                surname=spelling,
                surname_folded=fold(spelling),
                soundex=soundex(spelling),
                start=start,
                end=end,
                snippet=snippet,
            )
            rows.extend(dict(row, dm=code) for code in sorted(dm_soundex(spelling)) or ("",))
    return rows


def _phonetics(surname):
    return soundex_codes(surname) | dm_soundex(surname)


def _name_forms(person):
    return tuple(
        (given, surname)
        for given, surname in (
            (person.given_name, person.surname),
            *person.aliases,
        )
        if surname
    )


def _compare(given, surname, forms):
    return max(
        (
            name_match(given, surname, other_given, other_surname)
            for other_given, other_surname in forms
        ),
        key=lambda item: item.score,
    )


def _kin(tree, xref):
    forms = {}
    for getter in (tree.get_spouses, tree.get_parents, tree.get_children, tree.get_siblings):
        for person in getter(xref):
            if person.xref != xref and person.xref not in forms:
                names = _name_forms(person)
                if names:
                    forms[person.xref] = (person.full_name, names)
    return tuple(forms.values())


def _has_phrase(page, phrase):
    return bool(phrase) and f" {phrase} " in page


def _era(years, born, died):
    if not years or (born is None and died is None):
        return 0
    if all(
        (born is not None and year < born - 5) or (died is not None and year > died + 50)
        for year in years
    ):
        return -1
    if any((born is None or year >= born) and (died is None or year <= died) for year in years):
        return 1
    return 0


def _cap_ambiguous(ranked):
    """Cap close candidates unless one alone has stronger independent evidence."""
    ranked.sort(key=lambda candidate: -candidate[0]["score"])
    first = 0
    while first < len(ranked) - 1:
        last = first + 1
        high = ranked[first][0]["score"]
        while last < len(ranked) and high - ranked[last][0]["score"] <= 0.1 + 1e-9:
            last += 1
        if last - first > 1:
            group = ranked[first:last]
            distinct = set()
            for support in zip(*(evidence for _, evidence in group)):
                best = max(support)
                if best > 0 and support.count(best) == 1:
                    distinct.add(support.index(best))
            winner = next(iter(distinct)) if len(distinct) == 1 else None
            for i, (row, _) in enumerate(group):
                row["reasons"].append(f"ambiguous among {len(group)} tree people")
                if i != winner:
                    row["score"] = min(row["score"], 0.5 if winner is not None else 0.6)
        first = last


def match_volume(workflow, store, volume_id, tree):
    """Write at most three candidates for each name occurrence in this volume."""
    volume = store.volume(volume_id)
    if not volume or volume["year"] is None:
        store.replace_matches(volume_id, tree, ())
        return 0
    people = workflow.tree.persons
    scopes, forms, blocks = defaultdict(list), {}, defaultdict(set)
    for place in volume["places"]:
        if not place["state"]:
            continue
        presence = workflow.people_by_place(
            country=place["country"],
            admin1=place["state"],
            admin2=place["county"],
            start=volume["year"] - 120,
            end=volume["year"],
            include_inferred=True,
            limit=None,
        )
        for location in presence:
            xref = location["xref"]
            if xref not in forms:
                forms[xref] = _name_forms(people[xref])
                for _, surname in forms[xref]:
                    for code in _phonetics(surname):
                        blocks[code].add(xref)
            if forms[xref]:
                scopes[xref].append(location)
    if not blocks:
        store.replace_matches(volume_id, tree, ())
        return 0

    pages = defaultdict(dict)
    for mention in store.mentions(volume_id=volume_id, limit=None):
        key = (mention["start"], mention["end"], mention["given"], mention["surname"])
        page = pages[mention["page_no"]]
        # D-M alternatives index the same passage; rank it once by its lowest row ID.
        if key not in page or mention["id"] < page[key]["id"]:
            page[key] = mention

    @cache
    def candidates(given, surname):
        matches = []
        equivalents = given_equivalents(given)
        for xref in {xref for code in _phonetics(surname) for xref in blocks.get(code, ())}:
            rating = _compare(given, surname, forms[xref])
            # The engine handles leading names, initials and surname variants; the
            # equivalence class also supports combining them across aliased forms.
            if not rating.score and equivalents:
                compatible = tuple(
                    (given, other_surname)
                    for other_given, other_surname in forms[xref]
                    if equivalents & given_equivalents(other_given)
                )
                if compatible:
                    rating = _compare(given, surname, compatible)
                    rating = replace(
                        rating,
                        score=0.94 * rating.score,
                        reasons=(*rating.reasons, "given-name variant"),
                    )
            if rating.score:
                matches.append((xref, rating))
        return matches

    @cache
    def relatives(xref):
        return _kin(workflow.tree, xref)

    @cache
    def kin_hits(xref, given, surname):
        if not given:
            return ()
        return tuple(
            name
            for name, names in relatives(xref)
            if (rating := _compare(given, surname, names)).score >= 0.70
            and rating.kind != "initial"
        )

    @cache
    def terms(xref):
        places = sorted(
            {
                (level, place_name(scope.get(field) or ""))
                for scope in scopes[xref]
                for level, field in ((3, "locality"), (2, "admin2"), (1, "admin1"))
            },
            key=lambda place: (-place[0], place[1]),
        )
        person = people[xref]
        basis = ", ".join(sorted({scope["basis"] for scope in scopes[xref]}))
        return places, place_name(person.occupation), person.birth_year, person.death_year, basis

    matches = []
    for page in store.pages(volume_id):
        mentions = pages.get(page["page_no"])
        if not mentions:
            continue
        raw = page["text"]
        text = f" {place_name(_join_hyphens(raw)[0])} "
        hits_by_person = {}
        for key, mention in mentions.items():
            start, end, given, surname = key
            people_for_mention = candidates(given, surname)
            if not people_for_mention:
                continue
            years = tuple(
                int(m[0])
                for m in _YEAR.finditer(raw, max(0, start - 600), min(len(raw), end + 600))
            )
            ranked = []
            for xref, rating in people_for_mention:
                score = 0.20 + 0.49 * rating.score
                places, occupation, born, died, basis = terms(xref)
                reasons = [*rating.reasons, f"{basis} presence in volume scope"]
                if xref not in hits_by_person:
                    hits_by_person[xref] = (
                        [(a, b, name) for a, b, g, s in mentions for name in kin_hits(xref, g, s)]
                        if relatives(xref)
                        else ()
                    )
                relatives_found = {
                    name for a, b, name in hits_by_person[xref] if b <= start or end <= a
                }
                if relatives_found:
                    score += 0.20 + 0.02 * min(2, len(relatives_found) - 1)
                    reasons.append("relative names on page: " + ", ".join(sorted(relatives_found)))
                level, place = next(((n, p) for n, p in places if _has_phrase(text, p)), (0, ""))
                if place:
                    score += 0.075
                    reasons.append(f"presence place on page: {place}")
                if _has_phrase(text, occupation):
                    score += 0.035
                    reasons.append(f"occupation on page: {occupation}")
                era = _era(years, born, died)
                if era < 0:
                    score *= 0.5
                    reasons.append("passage dated outside lifespan")
                elif era > 0:
                    score += 0.05
                    reasons.append("passage dated within lifespan")
                if score >= 0.35:
                    row = dict(
                        mention_id=mention["id"],
                        tree=tree,
                        xref=xref,
                        score=min(1.0, score),
                        reasons=reasons,
                    )
                    ranked.append((row, (bool(relatives_found), level, era)))
            if len(ranked) > 1:
                _cap_ambiguous(ranked)
            matches.extend(
                nsmallest(
                    3, (row for row, _ in ranked), key=lambda row: (-row["score"], row["xref"])
                )
            )
    store.replace_matches(volume_id, tree, matches)
    return len(matches)


def _gazetteer_places(workflow, volume):
    path = getattr(workflow.store, "gazetteer", None)
    if not path:
        return _PLACES
    countries = {place["country"] for place in volume["places"]}
    with Gazetteer(path) as gazetteer:
        return _PLACES | {
            name for (country, _, name) in gazetteer.admins if " " in name and country in countries
        }


def extract_and_match(volume_id, *, workflow, store, tree=None):
    """Fetch-job hook: replace a volume's mention index and rank its tree matches."""
    volume = store.volume(volume_id)
    places = _gazetteer_places(workflow, volume)
    store.add_mentions(
        volume_id,
        (
            dict(row, page_no=page["page_no"])
            for page in store.pages(volume_id)
            for row in extract_mentions(page["text"], _places=places)
        ),
    )
    return match_volume(
        workflow, store, volume_id, tree if tree is not None else workflow.tree_name
    )


def library_mentions_for(xref, *, store, tree, limit=None):
    """Return a person's unrejected passages, strongest evidence first."""
    rows = [row for row in store.matches(tree, xref=xref) if row["status"] != "rejected"]
    rows.sort(key=lambda row: (-row["score"], row["volume_id"], row["page_no"], row["start"]))
    if limit is not None:
        rows = rows[:limit]
    volumes = {}
    for row in rows:
        volume_id = row["volume_id"]
        if volume_id not in volumes:
            volumes[volume_id] = store.volume(volume_id)
            volumes[volume_id].pop("fingerprint")
    return [
        dict(
            row,
            volume=volumes[row["volume_id"]],
            page=row["page_no"],
            title=volumes[row["volume_id"]]["title"],
            url=volumes[row["volume_id"]]["url"],
        )
        for row in rows
    ]
