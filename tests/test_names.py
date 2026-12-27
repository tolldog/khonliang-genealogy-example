import pytest

from genealogy_agent.names import (
    dm_soundex, fold, given_equivalents, name_candidates, name_match, soundex, soundex_codes,
    surname_keys, surname_match,
)


def test_archival_soundex_rules():
    assert [soundex(name) for name in ('Tymczak', 'Pfister', 'Ashcraft', 'Lee', 'Toll')] == [
        'T522', 'P236', 'A261', 'L000', 'T400',
    ]
    assert soundex_codes('VanDeusen') == {'V532', 'D250'}
    assert soundex_codes('McDonald') == {'M235'}
    assert soundex_codes("O'Connor") == {'O256', 'C560'}
    assert dm_soundex('Schneider') == {'463900'}
    assert dm_soundex('Moskowitz') == {'645740'}
    assert dm_soundex('Jackson') == {'145460', '154600', '445460', '454600'}
    assert fold('MÜLLER Straße') == 'muller strasse'
    assert name_match('Jan', 'Krüger', 'John', 'Krueger').score > .8


@pytest.mark.parametrize('surname', ['LEE', 'DEAN', 'LEWIS', 'LANE', 'DIXON'])
def test_uppercase_surnames_do_not_gain_false_prefix_codes(surname):
    assert soundex_codes(surname) == {soundex(surname)}
    assert soundex_codes('VAN DEUSEN') == {'V532', 'D250'}


def test_transliteration_preserves_the_index_initial():
    assert soundex('Łukasz') == 'L220'
    assert soundex('Østergaard') == 'O236'
    assert fold('Æ Œ Đ Þ') == 'ae oe d th'
    assert surname_match('Sørensen', 'Sorensen').kind == 'exact'


@pytest.mark.parametrize(('a', 'b'), [
    ('Polly', 'Mary'), ('Peggy', 'Margaret'), ('Betsy', 'Eliza'), ('Sally', 'Sarah'),
    ('Catharina', 'Katherine'), ('Johannes', 'John'), ('Hans', 'Joannes'),
    ('Aeltje', 'Alida'), ('Anna Maria', 'Maria'), ('Johann Georg', 'Georg'),
    ('Wm', 'William'), ('Saml', 'Samuel'), ('Jno', 'John'),
    ('Chas', 'Charles'), ('Thos', 'Thomas'),
])
def test_given_name_variants(a, b):
    assert name_match(a, 'Toll', b, 'Toll').kind == 'nickname'
    assert fold(b) in given_equivalents(a)


@pytest.mark.parametrize('name', ['Johann Georg', 'John George', 'Hans Georg'])
def test_canonical_rufname_is_independent_of_language(name):
    assert name_match(name, 'Toll', 'George', 'Toll').kind == 'nickname'
    assert 'john george' in given_equivalents(name)


@pytest.mark.parametrize(('short', 'full'), [
    ('John', 'John Henry'), ('Mary', 'Mary Ann'), ('Anna', 'Anna Maria'),
    ('Wm', 'William Peter'), ('John Paul', 'John Paul Peter'),
])
def test_middle_name_omission_matches_leading_equivalent_words(short, full):
    assert name_match(short, 'Toll', full, 'Toll').kind == 'middle_name'
    assert name_match(full, 'Toll', short, 'Toll').score == pytest.approx(.85)
    assert name_match('J.', 'Toll', 'J. Henry', 'Toll').kind == 'initial'
    assert name_match('Mary Ann', 'Toll', 'Mary Jane', 'Toll').score == 0


@pytest.mark.parametrize(('a', 'b'), [
    ('Wood', 'Woods'), ('Jone', 'Jones'), ('Mill', 'Mills'), ('William', 'Williams'),
])
def test_trailing_letters_match_even_when_they_change_phonetic_codes(a, b):
    assert surname_match(a, b).kind == 'typo'
    assert surname_keys(a) & surname_keys(b)


@pytest.mark.parametrize(('a', 'b'), [('Toll', 'Tole'), ('Tolle', 'Tole'), ('Toll', 'Tolle')])
def test_census_surname_typos(a, b):
    assert name_match('Anna', a, 'Anna', b).kind == 'typo'


@pytest.mark.parametrize(('a', 'b'), [('Rose', 'Ross'), ('Webb', 'Weber'), ('Park', 'Parker')])
def test_strict_nonmatches_are_only_weak_candidates(a, b):
    assert name_match('Emil', a, 'Emil', b).score <= .35
    [(item, match)] = name_candidates('Emil', a, pool=[('Emil', b, 'M', 1)])
    assert item == 1 and match.kind == 'weak' and match.score <= .3
    assert surname_match(a, b).score <= .35
    assert name_match('Emil', a, 'E.', b).score <= .3
    initial_candidates = name_candidates('Emil', a, pool=[('E.', b, 'M', 1)])
    assert all(result.score <= .3 for _, result in initial_candidates)


def test_candidate_ranking_and_sex_blocking():
    assert name_match('Johanna', 'Toll', 'Johann', 'Toll', a_sex='F', b_sex='M').score == 0
    pool = [
        ('George', 'Toll', 'M', 'surname only'), ('J.', 'Toll', 'M', 'initial'),
        ('John', 'Toll', 'F', 'wrong sex'), ('John', 'Toll', 'M', 'exact'),
        ('Martha', 'Jones', 'F', 'unrelated'), ('Hans', 'Tolle', 'M', 'variant'),
    ]
    matches = name_candidates('John', 'Toll', sex='M', pool=iter(pool), limit=4)
    assert [(item, match.kind) for item, match in matches] == [
        ('exact', 'exact'), ('variant', 'nickname'),
        ('initial', 'initial'), ('surname only', 'weak'),
    ]
