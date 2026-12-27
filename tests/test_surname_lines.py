from types import SimpleNamespace

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external.wikitree import compare_with_person
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person
from genealogy_agent.surname_lines import surname_lines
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
    }
    truncated, = surname_lines(tree, root='@C@', generations=1)
    assert not truncated['dead_end'] and truncated['end'] == 'generation_limit'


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
