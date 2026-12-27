import pytest

from genealogy_agent.names import (
    dm_soundex, fold, given_equivalents, name_candidates, name_match, soundex, soundex_codes,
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


@pytest.mark.parametrize(('a', 'b'), [('Toll', 'Tole'), ('Tolle', 'Tole'), ('Toll', 'Tolle')])
def test_census_surname_typos(a, b):
    assert name_match('Anna', a, 'Anna', b).kind == 'typo'


@pytest.mark.parametrize(('a', 'b'), [('Rose', 'Ross'), ('Webb', 'Weber'), ('Park', 'Parker')])
def test_strict_nonmatches_are_only_weak_candidates(a, b):
    assert name_match('Emil', a, 'Emil', b).score <= .35
    [(item, match)] = name_candidates('Emil', a, pool=[('Emil', b, 'M', 1)])
    assert item == 1 and match.kind == 'weak' and match.score <= .3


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
