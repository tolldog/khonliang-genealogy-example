import sqlite3
from contextlib import closing
from dataclasses import replace
from time import perf_counter

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gazetteer import SCHEMA, resolve
from genealogy_agent.gedcom_parser import Event, Family, GedcomTree, Person, Residence
from genealogy_agent.places import Coverage, coverage_fit, parse_place, place_proximity
from genealogy_agent.presence import Presence
from genealogy_agent.workflow import ResearchWorkflow

MD = 'Mocktown, Test Co., MD, U.S.A.'
NEAR = 'Modelburg, Test County, Maryland'
OH = 'Exampleville, Sample County, OH, America'


@pytest.fixture
def gazetteer(tmp_path):
    path = tmp_path / 'geonames.sqlite'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.executemany('INSERT INTO admin_codes VALUES (?,?,?,?,?,?)', [
            ('US', 'MD', '', 'Maryland', 'Maryland', 101),
            ('US', 'MD', '001', 'Test County', 'Test County', 102),
            ('US', 'MD', '002', 'Other County', 'Other County', 103),
            ('US', 'OH', '', 'Ohio', 'Ohio', 104),
            ('US', 'OH', '001', 'Sample County', 'Sample County', 105),
        ])
        db.executemany('INSERT INTO centroids VALUES (?,?,?,?,?,?)', [
            ('US', 'MD', '', 39.1, -77, 90), ('US', 'MD', '001', 39, -77, 18),
            ('US', 'OH', '', 40, -83, 100), ('US', 'OH', '001', 40, -83, 23),
        ])
        db.executemany('INSERT INTO geonames VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
            (1, 'Mocktown', 'Mocktown', 'Mock Town', 'US', 'MD', '001', 'P', 'PPL', 39, -77, 2),
            (2, 'Mocktown', 'Mocktown', '', 'US', 'MD', '002', 'P', 'PPL', 38, -76, 999),
            (3, 'Modelburg', 'Modelburg', '', 'US', 'MD', '001', 'P', 'PPL', 39.1, -77, 50),
            (4, 'Exampleville', 'Exampleville', '', 'US', 'OH', '001', 'P', 'PPL', 40, -83, 300),
        ])
        db.execute("INSERT INTO names(names) VALUES ('rebuild')")
    return path


@pytest.fixture
def work(tmp_path, gazetteer):
    tree = GedcomTree()
    for person in (
        Person('@P@', birth_date='1780'),
        Person('@Q@', birth_date='1782', birth_place=MD,
               residences=[Residence('1802', MD, 1802)]),
        Person('@A@', birth_date='1800', birth_place=MD, death_date='1870', death_place=OH,
               residences=[Residence('1820', NEAR, 1820)], family_child=['@F@']),
        Person('@B@', birth_date='1802', birth_place=NEAR, family_child=['@F@']),
        Person('@C@', birth_date='1801', family_child=['@F@']),
    ):
        tree.persons[person.xref] = person
    tree.families['@F@'] = Family('@F@', '@P@', '@Q@', ['@A@', '@B@', '@C@'])
    return ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'evidence.db'), gazetteer=gazetteer),
                            'fixture', current_year=2026)


@pytest.mark.parametrize(('raw', 'result'), [
    (MD, ('US', 'maryland', 'test', 'mocktown', '')),
    (' , Mocktown , MD ', ('US', 'maryland', '', 'mocktown', '')),
    ('Mocktown, Test Co., MD', ('US', 'maryland', 'test', 'mocktown', '')),
    ('Kleinort, Württemberg', ('DE', 'baden wurttemberg', '', 'kleinort', '')),
    ('Kleinort, Baden, Deutschland', ('DE', 'baden wurttemberg', '', 'kleinort', '')),
    ('Kleinort, Pfalz', ('DE', 'rhineland palatinate', '', 'kleinort', '')),
    ('Kleinort, Preußen', ('DE', 'brandenburg', '', 'kleinort', '')),
    ('Dorf, ZH, Schweiz', ('CH', 'zurich', '', 'dorf', '')),
    ('Dorf, ZH', ('CH', 'zurich', '', 'dorf', '')),
    ('Dorf, Noord-Brabant', ('NL', 'north brabant', '', 'dorf', '')),
    ('Town, VIC', ('AU', 'victoria', '', 'town', '')),
    ('Parish, Town, Middlesex, England, U.K.', ('GB', 'england', 'middlesex', 'town', 'parish')),
])
def test_parse(raw, result):
    key = parse_place(raw)
    assert (key.country, key.admin1, key.admin2, key.locality, key.extra) == result


def test_resolve_precision_and_cache(gazetteer, work, tmp_path):
    exact = resolve(parse_place(MD), gazetteer)
    ambiguous = resolve(parse_place('Mocktown, MD'), gazetteer)
    assert exact.geonames_id == 1
    assert {r.geonames_id for r in ambiguous.candidates} == {1, 2}
    assert ambiguous.lat is None and ambiguous.match_confidence < exact.match_confidence
    county = work.normalize_place('Test Co., MD')
    assert (county.precision, county.coord_basis, county.radius_km) == (
        'county', 'county centroid', 18,
    )
    assert (county.lat, county.lon) == (39, -77)
    hinted = work.normalize_place('Modelburg', hint_country='US', hint_state='MD')
    assert hinted.lat == 39.1 and hinted.admin2 == 'test'
    assert work.normalize_place('Test Co., MD').place_id == county.place_id
    offline = EvidenceStore(str(tmp_path / 'offline.db')).normalize_place('Test Co., MD')
    assert offline.lat is None and offline.normalized == county.normalized
    with work.store._transaction(write=True) as db:
        db.execute('INSERT INTO historical_jurisdictions VALUES (?,?,?,?,?,?,?)',
                   ('US', 'maryland', 'former', 1750, 1820, 'test', 'Synthetic county history'))
    assert work.normalize_place('Former Co., MD', year=1800).admin2 == 'test'
    assert work.normalize_place('Former Co., MD', year=1900).coord_basis == 'none'


def test_inference_and_rebuild(work):
    first = work.build_presence()
    parent = work.probable_locations('@P@')
    assert {(p['start_year'], p['end_year']) for p in parent if p['basis'] == 'child_birth'} >= {
        (1799, 1800), (1801, 1802),
    }
    assert any(p['basis'] == 'spouse' and p['confidence'] == 0.7 for p in parent)
    child = work.probable_locations('@C@')
    assert {p['basis'] for p in child} >= {'parent', 'extrapolated'}
    own = work.probable_locations('@A@')
    assert {p['basis'] for p in own} >= {'direct', 'interpolated', 'migration_window'}
    assert first['direct'] == 3 and first['inferred_only'] == 2
    assert work.build_presence() == first and work.probable_locations('@A@') == own
    work.store.add_assertion('@P@', 'residence', MD, confidence=1, status='supported',
                             tree_name='fixture')
    assert work.build_presence()['direct'] == 4
    work.store.add_assertion('@P@', 'residence', 'Mocktown, Test County, MD', confidence=1,
                             status='refuted', tree_name='fixture')
    work.store.add_assertion('@A@', 'birth_place', MD, confidence=1, status='refuted',
                             tree_name='fixture')
    assert all(p['basis'] != 'direct' for p in work.probable_locations('@P@'))
    assert all(p['event_type'] != 'birth' for p in work.probable_locations('@A@'))


def test_sibling_and_undated_relative(tmp_path):
    tree = GedcomTree()
    for key, year in [('a', '1820'), ('b', '1828'), ('c', ''), ('d', '')]:
        tree.persons[key] = Person(key, birth_date=year, birth_place=MD if year else '')
    tree.families['one'] = Family('one', children=['a', 'b', 'c'])
    tree.families['two'] = Family('two', husband='a', wife='d')
    work = ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'evidence.db')))
    for xref, basis in [('c', 'sibling'), ('d', 'relative')]:
        assert any(p['basis'] == basis for p in work.probable_locations(xref))


def test_queries_ranges_and_ranking(work):
    results = work.people_by_place(country='America', admin1='MD', admin2='Test Co.',
                                  near=(39, -77, 20), start=1800, end=1810,
                                  min_confidence=.9, include_inferred=False, sort='year')
    assert [p['xref'] for p in results] == ['@A@', '@B@', '@Q@']
    assert all(p['weakest_link_grade'] for p in results if p['xref'] == '@Q@')
    assert work.people_by_place(near=(0, 0, 10)) == []
    assert [r['xref'] for r in work.people_by_place(locality='Exampleville')] == ['@A@']
    assert work.people_by_place(sort='confidence')[0]['confidence'] == 1
    assert work.people_by_place(sort='grade', limit=1)[0]['weakest_link_grade']
    assert work.nearest_presence('@A@', 1870)['locality'] == 'exampleville'
    summary = work.place_summary(group='country', by='decade')
    group = next(r for r in summary if r['period'] == 1800)
    assert group['direct'] == {'persons': 3, 'ancestor_years': 3}
    assert group['inferred']['ancestor_years'] >= 3
    assert [p['admin1'] for p in work.home_ranges('@A@')] == ['maryland', 'ohio']
    assert [(p['xref'], p['after']['start_year']) for p in work.migrations()] == [('@A@', 1870)]
    assert work.neighbourhoods(1790, 1810, radius_km=25)[0]['members'] == [
        '@A@', '@B@', '@C@', '@P@', '@Q@',
    ]
    assert work.neighbourhoods(1870, 1880, radius_km=25) == []
    assert work.graph_clusters(kinds='geo_neighbourhood', decade=1800)
    ranked = {name: fit for name, fit, _ in work.rank_sources('@A@')}
    assert ranked['nara'] > ranked['internet_archive'] and 'ddb' not in ranked
    assert any(r['ancestor_years'] for r in work.coverage_report('@A@'))
    a = work.normalize_place(MD)
    presence = Presence('@A@', a, 1800, 1809, 'direct', .8, 'test')
    assert coverage_fit([Coverage('USA', 'MD', 'Test Co.', 1805, 1815, ('census',), .5)],
                        [presence]) == pytest.approx(.2)
    assert coverage_fit([Coverage('GB')], [presence]) == 0
    assert place_proximity(a, work.normalize_place(NEAR)) > .9
    assert place_proximity(a, work.normalize_place(OH)) < .02
    assert place_proximity(a, work.normalize_place('USA')) == .5
    assert place_proximity(a, work.normalize_place('Maryland')) == .5
    assert place_proximity(a, replace(a, lat=39.9)) < .5


def test_five_documented_events_are_not_collapsed(tmp_path, gazetteer):
    tree = GedcomTree()
    person = Person('@I1@', events=[
        Event('BAPM', date='14 MAY 1800', place=f"St. Paul's Lutheran Church, {MD}"),
        Event('BURI', date='JUN 1870', place=MD, note="Old Swede's Cemetery"),
        Event('CENS', date='1850', place=MD), Event('CENS', date='1850', place=MD),
        Event('CENS', date='BET 1860 AND 1861', place=MD),
    ])
    tree.persons[person.xref] = person
    work = ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'evidence.db'), gazetteer=gazetteer))
    events = work.events_by_place(admin2='Test Co.', near=(39, -77, 10))
    assert [r['event_type'] for r in events] == ['baptism', 'census', 'census', 'census', 'burial']
    assert events[0]['site'] == "St. Paul's Lutheran Church"
    assert events[0]['exact_date'] == '1800-05-14'
    assert events[-1]['site'] == "Old Swede's Cemetery" and events[-1]['date_precision'] == 'month'
    census = work.events_by_place(event_type='census', start=1861, end=1861)
    assert len(census) == 1 and census[0]['date_precision'] == 'range'


def test_higher_schema_version_still_installs_presence_tables(tmp_path):
    path = tmp_path / 'newer.db'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE schema_version (version INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO schema_version VALUES (99)')
    tree = GedcomTree()
    person = Person('@I1@', birth_place=MD)
    tree.persons[person.xref] = person
    work = ResearchWorkflow(tree, EvidenceStore(path))
    assert work.events_by_place(event_type='birth')[0]['xref'] == person.xref
    with work.store._transaction() as db:
        assert {row[0] for row in db.execute('SELECT version FROM schema_version')} >= {5, 99}


def test_build_and_query_budget(tmp_path, gazetteer):
    tree = GedcomTree()
    for i in range(2000):
        xref = f'@I{i}@'
        tree.persons[xref] = Person(xref, birth_date=str(1780 + i % 100), birth_place=MD,
                                    death_date=str(1840 + i % 100), death_place=OH)
    for i in range(0, 2000, 4):
        xref = f'@F{i}@'
        tree.families[xref] = Family(xref, f'@I{i}@', f'@I{i + 1}@',
                                    [f'@I{i + 2}@', f'@I{i + 3}@'])
    work = ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'index.db'), gazetteer=gazetteer))
    start = perf_counter()
    assert work.build_presence()['direct'] == 2000
    assert perf_counter() - start < 2
    start = perf_counter()
    assert work.people_by_place(country='US', admin1='OH', near=(40, -83, 25), limit=20)
    assert perf_counter() - start < .1
