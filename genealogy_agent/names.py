"""Name normalization, archival phonetic indexes, and conservative match signals."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache, lru_cache
from heapq import nlargest
from importlib.resources import files
import re
import unicodedata

from .names_data import GIVEN_GROUPS, SURNAME_GROUPS


def _groups(rows):
    return {word: words[0] for row in rows if (words := row.split()) for word in words}


_GIVEN = _groups(GIVEN_GROUPS)
_SURNAMES = _groups(SURNAME_GROUPS)
_SOUND = {letter: str(i) for i, group in enumerate(
    ('bfpv', 'cgjkqsxz', 'dt', 'l', 'mn', 'r'), 1
) for letter in group}
_PREFIX = re.compile(r"^(?i:van|con|de|di|la|le)(?:[\s-]+|(?=[A-Z]))|^[oO]['’]")
_TRANSLITERATION = str.maketrans({'ø': 'o', 'ł': 'l', 'đ': 'd', 'æ': 'ae', 'œ': 'oe', 'þ': 'th'})
_PLACEHOLDERS = {'n', 'nn', 'n n', 'unknown', 'unnamed', 'unidentified', 'vrouw'}
_CONFUSIONS = tuple(pair.split('/') for pair in 'u/n a/o e/c l/t rn/m ii/u ff/ss cl/d'.split())


@lru_cache(maxsize=16384)
def fold(text: str) -> str:
    """Casefold and strip combining marks, including ß → ss and umlauts → vowels."""
    text = text.casefold().translate(_TRANSLITERATION)
    return ''.join(c for c in unicodedata.normalize('NFKD', text)
                   if not unicodedata.category(c).startswith('M'))


@lru_cache(maxsize=16384)
def name_part(text: str) -> str:
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in fold(text)).split())


def usable_name_part(text: str) -> str:
    part = name_part(text)
    if not part or part in _PLACEHOLDERS or part.split()[0] in _PLACEHOLDERS:
        return ''
    return part


def _letters(text):
    return ''.join(c for c in fold(text) if 'a' <= c <= 'z')


@lru_cache(maxsize=16384)
def soundex(surname: str) -> str:
    """Return the NARA primary (prefix retained) census Soundex code.

    Look up both forms of removable prefixes via ``soundex_codes``. Mc and Mac
    are part of the name. H/W do not separate repeated consonant codes.

    >>> [soundex(x) for x in ('Tymczak', 'Pfister', 'Ashcraft', 'Lee', 'Toll')]
    ['T522', 'P236', 'A261', 'L000', 'T400']
    """
    text = _letters(surname)
    if not text:
        return ''
    first = text[0]
    out = [first.upper()]
    last = _SOUND.get(first)
    for letter in text[1:]:
        if letter in 'hw':
            continue
        digit = _SOUND.get(letter)
        if digit and digit != last:
            out.append(digit)
            if len(out) == 4:
                break
        last = digit
    return ''.join(out).ljust(4, '0')


@lru_cache(maxsize=16384)
def soundex_codes(surname: str) -> frozenset[str]:
    # Preserve original case for joined prefixes (e.g. VanDeusen, DeWitt).
    text = surname.strip()
    codes = {soundex(text)}
    if prefix := _PREFIX.match(text.lower() if text.isupper() else text):
        codes.add(soundex(text[prefix.end():]))
    return frozenset(codes - {''})


@cache
def _dm_rules():
    rules = defaultdict(list)
    folds = {}
    data = files(__package__).joinpath('dmrules.txt').read_text(encoding='utf-8')
    for line in data.splitlines():
        line = line.partition('//')[0].strip()
        if line.startswith('"'):
            pattern, *codes = re.findall(r'"([^"]*)"', line)
            rules[pattern[0]].append((pattern, tuple(tuple(c.split('|')) for c in codes)))
        elif '=' in line:
            source, target = line.split('=')
            folds[ord(source)] = target
    for bucket in rules.values():
        bucket.sort(key=lambda rule: -len(rule[0]))
    return rules, folds


@lru_cache(maxsize=16384)
def dm_soundex(name: str) -> frozenset[str]:
    """Return six-digit Daitch–Mokotoff codes, including every rule branch."""
    rules, folds = _dm_rules()
    text = ''.join(c for c in name.lower().translate(folds) if c in rules)
    if not text:
        return frozenset()
    branches = {('', None)}
    pos = 0
    previous = ''
    while pos < len(text):
        for pattern, codes in rules[text[pos]]:
            if text.startswith(pattern, pos):
                end = pos + len(pattern)
                before_vowel = end < len(text) and text[end] in 'aeiou'
                context = 0 if pos == 0 else 1 if before_vowel else 2
                force = previous + text[pos] in {'mn', 'nm'}
                branches = {
                    ((code + replacement)[:6] if force or last is None
                     or not last.endswith(replacement) else code, replacement)
                    for code, last in branches for replacement in codes[context]
                }
                previous = text[pos]
                pos = end
                break
        else:
            pos += 1
    return frozenset(code.ljust(6, '0') for code, _ in branches)


@lru_cache(maxsize=16384)
def _given_words(given: str) -> tuple[str, ...]:
    return tuple(_GIVEN.get(word, word) for word in name_part(given).split())


@lru_cache(maxsize=16384)
def given_key(given: str) -> str:
    """Canonical spelling for grouping recurring given names (not a person identifier)."""
    words = _given_words(given)
    if len(words) > 1 and words[0] in {'john', 'ann'}:
        return words[1]
    return ' '.join(words)


@lru_cache(maxsize=4096)
def given_equivalents(given: str) -> frozenset[str]:
    """Return normalized spellings from the same given-name equivalence class."""
    key = given_key(given)
    if not key:
        return frozenset()
    return frozenset({
        name_part(given), ' '.join(_given_words(given)), key,
        *(name for name in _GIVEN if _GIVEN[name] == key),
    })


@lru_cache(maxsize=16384)
def _surname(text: str) -> str:
    return ''.join(c for c in fold(text) if c.isalpha())


@lru_cache(maxsize=16384)
def _umlaut(text: str) -> str:
    return _surname(text.casefold().translate(str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue'})))


def _single_edit(a, b):
    if len(a) > len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(b) != len(a) + 1:
        return False
    i = next((i for i, c in enumerate(a) if c != b[i]), len(a))
    return a[i:] == b[i + 1:]


def _typo(a, b):
    # One transcription operation, not an unrestricted edit distance.
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    for start in range(max(0, i - 1), i + 1):
        for x, y in _CONFUSIONS:
            for left, right in ((x, y), (y, x)):
                if a[start:] == left + b[start + len(right):] and b.startswith(right, start):
                    return 'census transcription confusion'
    short, long = sorted((a, b), key=len)
    if (len(a) == len(b) and i == len(a) - 1 and
            ((a[-1] == a[-2] in 'lmn' and b[-1] == 'e')
             or (b[-1] == b[-2] in 'lmn' and a[-1] == 'e'))):
        return 'trailing e and doubled letter'
    if len(long) == len(short) + 1 and long[:i] + long[i + 1:] == short:
        if long[i:i + 1] in (long[i - 1:i], long[i + 1:i + 2]):
            return 'doubled consonant or vowel'
        if i < len(short) and len(short) >= 4:
            return 'dropped letter'
    if len(short) >= 5 and _single_edit(a, b):
        return 'one-letter surname change'
    return ''


def sex_conflict(a, b) -> bool:
    return {_sex_key(a), _sex_key(b)} == {'M', 'F'}


def _sex_key(sex) -> str:
    return str(sex or '').strip().upper()[:1]


@dataclass(frozen=True)
class NameMatch:
    score: float
    kind: str
    reasons: tuple[str, ...]


@lru_cache(maxsize=16384)
def _surname_match(a: str, b: str) -> NameMatch:
    left, right = _surname(a), _surname(b)
    if not left or not right:
        return NameMatch(0, 'mismatch', ('surname missing',))
    if left == right:
        return NameMatch(1, 'exact', ('normalized surnames agree',))
    if (_SURNAMES.get(left, left) == _SURNAMES.get(right, right)
            or _umlaut(a) == right or _umlaut(b) == left):
        return NameMatch(.95, 'variant', ('known surname spelling variant',))
    if _trailing_stem(left) == right or _trailing_stem(right) == left:
        return NameMatch(.87, 'typo', ('trailing -e or -s',))
    phonetic = bool(soundex_codes(a) & soundex_codes(b) or dm_soundex(a) & dm_soundex(b))
    if min(len(left), len(right)) >= 4 and phonetic and (typo := _typo(left, right)):
        score = .73 if typo == 'one-letter surname change' else .87
        return NameMatch(score, 'typo', ('phonetic codes agree', typo))
    if phonetic and (left == right + 'er' or right == left + 'er'):
        return NameMatch(.35, 'phonetic', ('phonetic codes agree; trailing -er differs',))
    return NameMatch(0, 'mismatch', ('surnames differ',))


def surname_match(a: str, b: str, *, a_variants=(), b_variants=(), surname_groups=()) -> NameMatch:
    """Compare recorded surnames, optionally including evidence-backed aliases and groups."""
    if not (a_variants or b_variants or surname_groups):
        return _surname_match(a, b)
    groups = tuple(frozenset(map(_surname, group)) for group in surname_groups)
    best = _surname_match(a, b)
    if best.kind == 'exact':
        return best
    for left in (a, *a_variants):
        for right in (b, *b_variants):
            result = _surname_match(left, right)
            grouped = any({_surname(left), _surname(right)} <= g for g in groups)
            if result.kind == 'exact' or grouped:
                if not _surname(left) or not _surname(right):
                    continue
                return NameMatch(.95, 'variant', ('supported surname spelling variant',))
            if result.score > best.score:
                best = result
    return best


def name_match(
    a_given: str, a_surname: str, b_given: str, b_surname: str, *,
    a_sex=None, b_sex=None, a_variants=(), b_variants=(), surname_groups=(),
) -> NameMatch:
    """Compare two names without treating phonetic similarity as identity evidence."""
    if sex_conflict(a_sex, b_sex):
        return NameMatch(0, 'mismatch', ('recorded sexes conflict',))
    surname = surname_match(a_surname, b_surname, a_variants=a_variants,
                            b_variants=b_variants, surname_groups=surname_groups)
    if not surname.score:
        return surname
    a, b = name_part(a_given), name_part(b_given)
    if not a or not b:
        return NameMatch(.6 * surname.score, surname.kind if surname.kind != 'exact' else 'variant',
                         (*surname.reasons, 'given name missing'))
    if a == b:
        return surname
    aw, bw = _given_words(a), _given_words(b)
    length = min(len(aw), len(bw))
    if len(aw) != len(bw) and len(aw[0]) > 1 and aw[:length] == bw[:length]:
        return NameMatch(.85 * surname.score, 'middle_name',
                         (*surname.reasons, 'leading given names agree; middle name omitted'))
    if aw == bw or given_key(a) == given_key(b):
        return NameMatch(.94 * surname.score, 'nickname', (*surname.reasons, 'given-name variant'))
    first_a, first_b = a.split()[0], b.split()[0]
    if min(len(first_a), len(first_b)) == 1 and first_a[0] == first_b[0]:
        return NameMatch(.58 * surname.score, 'initial', (*surname.reasons, 'initial agrees'))
    sa, sb = _sex_key(a_sex), _sex_key(b_sex)
    if sa == sb and sa in {'M', 'F'} and min(len(a), len(b)) >= 3 and _single_edit(a, b):
        return NameMatch(.79 * surname.score, 'typo', (*surname.reasons, 'one-letter given edit'))
    return NameMatch(0, 'mismatch', (*surname.reasons, 'given names differ'))


def _trailing_stem(compact: str) -> str:
    return compact[:-1] if len(compact) >= 4 and compact.endswith(('e', 's')) else ''


@lru_cache(maxsize=16384)
def surname_keys(surname: str) -> frozenset[str]:
    """Candidate-index keys; always verify candidates with the actual matcher."""
    compact = _surname(surname)
    if not compact:
        return frozenset()
    keys = {'n:' + compact, 'n:' + _umlaut(surname), 'n:' + _SURNAMES.get(compact, compact),
            *('s:' + code for code in soundex_codes(surname)),
            *('d:' + code for code in dm_soundex(surname))}
    if stem := _trailing_stem(compact):
        keys.add('n:' + stem)
    return frozenset(keys)


def name_variants_index(names):
    """Index compatible name tuples and their individual supported aliases."""
    buckets = defaultdict(set)
    matches = {name: {name} for name in names}
    for name in sorted(names):
        given, surname, sex, variants = name
        keys = {key for value in (surname, *variants) for key in surname_keys(value)}
        candidates = {other for key in keys for other in buckets[key]}
        for other in candidates:
            og, os, sx, other_variants = other
            if name_match(given, surname, og, os, a_sex=sex, b_sex=sx,
                          a_variants=variants, b_variants=other_variants).score >= .76:
                matches[name].add(other)
                matches[other].add(name)
        for key in keys:
            buckets[key].add(name)
    return matches


def name_candidates(given: str, surname: str, *, sex=None, pool, min_score=.25, limit=200):
    """Rank ``(given, surname, sex, item)`` records for review, not automatic linkage."""
    if not 0 <= min_score <= 1 or limit < 0:
        raise ValueError("Invalid name candidate score or limit")
    if not limit:
        return []
    compact = _surname(surname)
    given_group = given_key(given)
    keys = surname_keys(surname)

    def candidates():
        for other_given, other_surname, other_sex, item in pool:
            other = _surname(other_surname)
            equivalent = bool(given_group and given_group == given_key(other_given))
            shared_key = not keys.isdisjoint(surname_keys(other_surname))
            same_initial = bool(compact and other and compact[0] == other[0])
            if not (shared_key or equivalent or same_initial) or sex_conflict(sex, other_sex):
                continue
            result = name_match(given, surname, other_given, other_surname,
                                a_sex=sex, b_sex=other_sex)
            if result.score <= .35:
                if equivalent and same_initial and _single_edit(compact, other):
                    result = NameMatch(.29, 'weak', ('given names agree; possible surname typo',))
                elif shared_key:
                    result = NameMatch(.28, 'weak', ('surname spelling or code agrees',))
                elif equivalent:
                    result = NameMatch(.25, 'weak', ('equivalent given names only',))
            if result.score > 0 and result.score >= min_score:
                yield item, result

    return nlargest(limit, candidates(), key=lambda entry: entry[1].score)
