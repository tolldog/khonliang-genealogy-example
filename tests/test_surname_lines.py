from types import SimpleNamespace

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external.wikitree import compare_with_person
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person
from genealogy_agent.research_avenues import ResearchPlanner
from genealogy_agent.surname_lines import lines_for, surname_lines
from genealogy_agent.workflow import ResearchWorkflow


def _tree():
    tree = GedcomTree()
    tree.persons = {person.xref: person for person in (
        Person('@A@', 'Johann Georg', 'Tolle', sex='M', birth_date='1712', birth_place='Town A'),
        Person('@B@', 'George', 'Toll', sex='M', birth_date='1744', birth_place='Town B'),
        Person('@C@', 'Ada', 'Toll', sex='F', birth_date='1769', birth_place='Town B'),
    )}
    tree.families['@F1@'] = Family('@F1@', husband='@A@', children=['@B@'])
    tree.families['@F2@'] = Family('@F2@', husband='@B@', children=['@C@'])
    return tree


def test_paternal_line_across_spelling_change():
    tree = _tree()
    line, = surname_lines(tree, root='@C@', generations=2)
    assert line['dead_end'] and line['oldest_xref'] == '@A@'
    assert line['oldest_recorded_generation'] == 1 and line['oldest_proven_generation'] is None
    assert [row['given_name'] for row in line['generations']] == ['Johann Georg', 'George']
    assert line['surname_variants'] == [
        {'spelling': spelling, 'soundex': ['T400'], 'dm_soundex': ['380000']}
        for spelling in ('Toll', 'Tolle')
    ]
    assert line['search_keys'] == {
        'surnames': ['Toll', 'Tolle'], 'places': ['Town A', 'Town B'],
        'decade_window': [1710, 1740], 'recurring_given_names': ['george'],
        'combined_affinal_keys': [],
    }
    truncated, = surname_lines(tree, root='@C@', generations=1)
    assert not truncated['dead_end'] and truncated['end'] == 'generation_limit'


def test_whole_tree_finds_dead_end_beyond_the_segment_cap():
    tree = GedcomTree()
    for i in range(15):
        xref = f'@S{i}@'
        tree.persons[xref] = Person(xref, f'Man {i}', 'Ash', sex='M')
        if i:
            family = f'@F{i}@'
            tree.families[family] = Family(family, xref, children=[f'@S{i - 1}@'])

    rows = surname_lines(tree)
    assert [(row['oldest_xref'], row['end']) for row in rows] == [
        ('@S12@', 'generation_limit'), ('@S14@', 'no_father'),
    ]
    avenue, = ResearchPlanner(tree).avenues(kinds=['surname_line'])
    assert avenue.person_xref == '@S14@'
    scoped, = surname_lines(tree, root='@S0@')
    assert scoped['oldest_xref'] == '@S12@' and not scoped['dead_end']


def test_refuted_father_link_is_not_restored_by_a_newer_confirmation(tmp_path):
    store = EvidenceStore(tmp_path / 'evidence.db')
    wf = ResearchWorkflow(_tree(), store, 'synthetic')
    store.add_assertion('@B@', 'child_of', '@A@', confidence=.9, status='refuted',
                        tree_name='synthetic')
    store.add_assertion('@B@', 'child_of', '@A@', confidence=.9, status='confirmed',
                        tree_name='synthetic')
    row, = wf.surname_lines(xref='@B@')['lines']
    assert row['dead_end'] and row['oldest_xref'] == '@B@'
    assert row['oldest_proven_generation'] is None


def test_two_marriages_widen_surname_searches(tmp_path):
    tree = _tree()
    for person in (
        Person('@W1@', 'Nora', 'Brier', sex='F'),
        Person('@W2@', 'Iris', 'Ash', sex='F'),
        Person('@D@', 'Elijah', 'Briar', sex='M'),
        Person('@E@', 'Isaac', 'Bryer', sex='M'),
    ):
        tree.persons[person.xref] = person
    tree.families.update({
        '@F3@': Family('@F3@', '@B@', '@W1@', marriage_date='1766', marriage_place='Town B'),
        '@F4@': Family('@F4@', '@B@', '@W2@', marriage_date='1782', marriage_place='Town C'),
        '@F5@': Family('@F5@', '@D@', children=['@W1@']),
        '@F6@': Family('@F6@', '@E@', children=['@D@']),
    })
    line, = surname_lines(tree, root='@B@')
    older, younger = line['generations']
    assert not older['affinal_surnames']
    first, second = younger['affinal_surnames']
    assert first['maiden_surname'] == 'Brier'
    paternal, = first['father_lines']
    assert paternal['generation_xrefs'] == ['@E@', '@D@']
    assert {row['spelling'] for row in paternal['surname_variants']} == {'Briar', 'Bryer'}
    assert second['maiden_surname'] == 'Ash' and not second['father_lines']
    first_group, second_group = line['affinal_groups']
    assert first_group['affinal_surnames'] == ['Briar', 'Brier', 'Bryer']
    assert first_group['line_surnames'] == ['Toll', 'Tolle']
    assert (second_group['marriage_year'], second_group['marriage_place']) == (1782, 'Town C')
    keys = line['search_keys']['combined_affinal_keys']
    assert {
        'line_surname': 'Tolle', 'affinal_surname': 'Ash', 'place': 'Town C',
        'period': [1782, 1782], 'record_types': ['wills', 'deeds', 'witness records'],
    } in keys
    wf = ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'evidence.db')), 'synthetic')
    avenue, = wf.research_avenues(xref='@B@', kinds=['surname_line'])['avenues']
    assert '"Toll" "Briar" Town B 1766 (wills OR deeds OR witnesses)' in avenue['search_queries']


def test_grandchild_inherits_four_distinct_paternal_lines():
    tree = GedcomTree()
    tree.persons = {person.xref: person for person in (
        Person('@C@', 'Eden', 'Ash'),
        Person('@F@', 'Bram', 'Ash', sex='M'),
        Person('@M@', 'Dora', 'Cedar', sex='F'),
        Person('@FF@', 'Levi', 'Ash', sex='M', birth_date='1811', birth_place='Town A'),
        Person('@FM@', 'Mina', 'Birch', sex='F'),
        Person('@MF@', 'Hugh', 'Cedar', sex='M', birth_date='1814', birth_place='Town C'),
        Person('@MM@', 'Ida', 'Elm', sex='F'),
    )}
    tree.families = {family.xref: family for family in (
        Family('@G1@', '@F@', '@M@', ['@C@']),
        Family('@G2@', '@FF@', '@FM@', ['@F@']),
        Family('@G3@', '@MF@', '@MM@', ['@M@']),
    )}
    rows = lines_for(tree, '@C@', max_generations=2)
    assert [
        (line['search_keys']['surnames'], line['oldest_xref'], line['junction']) for line in rows
    ] == [
        (['Ash'], '@FF@', dict(ancestor_xref='@F@', child_xref='@C@', ahnentafel=2, generation=1,
                               side='paternal', father_xref='@F@', mother_xref='@M@')),
        (['Cedar'], '@MF@', dict(ancestor_xref='@M@', child_xref='@C@', ahnentafel=3, generation=1,
                                 side='maternal', father_xref='@F@', mother_xref='@M@')),
        (['Birch'], '@FM@', dict(ancestor_xref='@FM@', child_xref='@F@', ahnentafel=5, generation=2,
                                 side='paternal', father_xref='@FF@', mother_xref='@FM@')),
        (['Elm'], '@MM@', dict(ancestor_xref='@MM@', child_xref='@M@', ahnentafel=7, generation=2,
                               side='maternal', father_xref='@MF@', mother_xref='@MM@')),
    ]
    assert rows[0]['search_keys']['places'] == ['Town A']
    assert rows[1]['search_keys']['decade_window'] == [1810, 1810]
    assert rows[1]['oldest_proven_generation'] is None
    assert [line['end'] for line in lines_for(tree, '@C@', max_generations=1)] == [
        'generation_limit', 'generation_limit',
    ]


def test_supported_assertion_enriches_matching_and_research(tmp_path):
    profile = {'Name': 'Talbot-77', 'FirstName': 'Georg', 'LastNameAtBirth': 'Talbot'}
    client = SimpleNamespace(search_person=lambda *_: [profile])
    wf = ResearchWorkflow(_tree(), EvidenceStore(str(tmp_path / 'evidence.db')), 'synthetic',
                          clients={'wikitree': client})
    evidence = wf.store.add_evidence('record', 'Example baptism register')
    assertion = wf.assertion_add('@B@', 'name_variant', 'Talbot', .9, [evidence])

    def match():
        hit, = wf.external_lookup('wikitree', xref='@B@')['hits']
        return hit['metadata']['comparison']['name_match']

    def variants():
        line, = wf.surname_lines(xref='@B@')['lines']
        return line['search_keys']['surnames']

    assert not match() and 'Talbot' not in variants()
    wf.assertion_update(assertion['id'], 'supported')
    assert match() and 'Talbot' in variants()
    avenue, = wf.research_avenues(xref='@C@', kinds=['surname_line'])['avenues']
    assert avenue['person_xref'] == '@A@'
    assert any('"Talbot"' in query for query in avenue['search_queries'])
    wf.assertion_update(assertion['id'], 'refuted')
    assert not match() and 'Talbot' not in variants()


def test_wikitree_comparison_accepts_transcribed_variants():
    person = Person('@A@', 'Polly', 'Tolle', sex='F', birth_date='1813')
    profile = {'FirstName': 'Mary', 'LastNameAtBirth': 'Toll', 'BirthDate': '1813-00-00'}
    result = compare_with_person(profile, person)
    assert result['name_match'] and result['birth_year_match']
    assert result['death_year_match'] is None
