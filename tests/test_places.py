import sqlite3
from contextlib import closing
from dataclasses import replace
from time import perf_counter

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.fit_judge import _place_fit, prepare_geography
from genealogy_agent.gazetteer import SCHEMA, resolve
from genealogy_agent.gedcom_parser import Event, Family, GedcomTree, Person, Residence
from genealogy_agent.places import Coverage, coverage_fit, parse_place, place_proximity
from genealogy_agent.presence import Presence
from genealogy_agent.verification import TreeVerifier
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
            (5, 'Mocktown', 'Mocktown', '', 'US', 'MD', '001', 'P', 'PPLQ', 39.2, -77, 0),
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
    tree.families['@F@'] = Family('@F@', '@P@', '@Q@', ['@A@', '@B@', '@C@'],
                                 marriage_date='1800')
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
    wrong_county = resolve(parse_place('Modelburg, Nonexistent County, MD'), gazetteer)
    assert wrong_county.geonames_id is None and wrong_county.coord_basis == 'none'
    county = work.normalize_place('Test Co., MD')
    assert (county.precision, county.coord_basis, county.radius_km) == (
        'county', 'county centroid', 18,
    )
    assert (county.lat, county.lon) == (39, -77)
    hinted = work.normalize_place('Modelburg', hint_country='US', hint_state='MD')
    assert hinted.lat == 39.1 and hinted.admin2 == 'test'
    assert work.normalize_place('Test Co., MD') is county
    offline = EvidenceStore(str(tmp_path / 'offline.db')).normalize_place('Test Co., MD')
    assert offline.lat is None and offline.normalized == county.normalized
    assert work.normalize_place('Former Co., MD', year=1800).admin2 == 'former'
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


def test_one_sided_event_dates_match_only_the_correct_side(tmp_path, gazetteer):
    tree = GedcomTree()
    p = Person('@I1@', events=[
        Event('CENS', date='BEF 1850', place=MD),
        Event('CENS', date='AFT 1850', place=NEAR),
    ])
    tree.persons[p.xref] = p
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db', gazetteer=gazetteer))
    [before] = work.events_by_place(event_type='census', start=1849, end=1849)
    [after] = work.events_by_place(event_type='census', start=1851, end=1851)
    assert (before['start_year'], before['end_year']) == (None, 1849)
    assert (after['start_year'], after['end_year']) == (1851, None)
    assert not work.events_by_place(event_type='census', start=1850, end=1850)
    assert not work.home_ranges(p.xref)
    assert all(row['basis'] == 'direct' for row in work.probable_locations(p.xref))


def test_geography_does_not_corroborate_state_only_matches(tmp_path):
    tree = GedcomTree()
    tree.persons['@I1@'] = Person('@I1@', birth_date='1850', birth_place='Springfield, Illinois')
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db'))
    _, compare = prepare_geography(work, '@I1@')
    record = {'birth_date': '1850', 'birth_place': 'Cairo, Illinois'}
    fit = compare({}, record)
    assert fit.proximity == .5 and not fit.corroborates
    home = work.normalize_place('Springfield, Illinois')
    city = replace(home, lat=40, lon=-89)
    assert place_proximity(city, replace(city, coord_basis='state centroid')) == .5
    target = {'birth_place': 'Springfield, Illinois'}
    assert _place_fit(target, record).proximity > _place_fit(
        target, {'birth_place': 'Columbus, Ohio'},
    ).proximity
    irish = {'birth_place': 'Mitchelstown, Cork, Ireland'}
    assert _place_fit(irish, irish).corroborates


def test_different_administrations_do_not_support_links():
    tree = GedcomTree()
    parent = Person('p', birth_date='1800', residences=[Residence('1830', 'Pennsylvania', 1830)])
    child = Person('c', birth_date='1830', birth_place='Ohio')
    tree.persons = {'p': parent, 'c': child}
    edge = TreeVerifier(tree).score_edge('parent_child', 'p', 'c')
    assert next(s.value for s in edge.signals if s.name == 'place') == -.35


def test_spouse_inference_is_limited_to_marriage(tmp_path):
    tree = GedcomTree()
    wife = Person('w', birth_date='1825', residences=[
        Residence(str(year), MD, year) for year in (1840, 1855, 1870)
    ])
    tree.persons = {'w': wife, 'h': Person('h', birth_date='1820')}
    tree.families['f'] = Family('f', 'h', 'w', marriage_date='1850', divorce_date='1860')
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db'))
    timeline = work.probable_locations('h')
    assert [p['start_year'] for p in timeline if p['basis'] == 'spouse'] == [1855]


def test_undated_vital_assertions_do_not_use_census_date(tmp_path):
    tree = GedcomTree()
    tree.persons = {'p': Person('p'), 'c': Person('c', birth_place=MD)}
    tree.families['f'] = Family('f', 'p', children=['c'])
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db'))
    evidence = work.store.add_evidence('record', 'Synthetic census', date='1850', place=MD)
    for status in ('supported', 'refuted'):
        work.store.add_assertion('c', 'birth_place', MD, confidence=1, tree_name='default',
                                 status=status, evidence_ids=[evidence])
        person = work.probable_locations('c')
        parent = work.probable_locations('p')
        assert all(p['start_year'] is None for p in (*person, *parent))
        assert bool(person) is (status == 'supported')


def test_migration_ignores_travel_and_neighbours_allow_different_years(tmp_path, gazetteer):
    tree = GedcomTree()
    tree.persons = {
        'traveller': Person('traveller', events=[
            Event('CENS', date='1850', place=MD),
            Event('MILI', date='1860', place=OH), Event('IMMI', date='1861', place=OH),
            Event('PROB', date='1879', place=OH), Event('BURI', date='1880', place=OH),
            Event('CENS', date='1870', place=MD),
        ]),
        'neighbour': Person('neighbour', events=[Event('CENS', date='1853', place=NEAR)]),
        'earlier': Person('earlier', events=[Event('CENS', date='1850', place=NEAR)]),
        'buried': Person('buried', events=[Event('BURI', date='1890', place=OH)]),
    }
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db', gazetteer=gazetteer))
    assert not work.migrations()
    assert work.home_ranges('buried')[0]['admin1'] == 'ohio'
    [group] = work.neighbourhoods(1851, 1855, min_people=2)
    assert group['members'] == ['earlier', 'neighbour', 'traveller']


def test_neighbourhoods_do_not_chain_through_neighbours(tmp_path, gazetteer):
    tree = GedcomTree()
    with closing(sqlite3.connect(gazetteer)) as db, db:
        for i in range(5):
            name = f'Synthetic Town {i}'
            db.execute('INSERT INTO geonames VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (i + 200, name, name, '', 'US', 'MD', '001', 'P', 'PPL',
                        39 + i * .18, -77, 1000))
            xref = f'@I{i}@'
            tree.persons[xref] = Person(xref, birth_date='1850',
                                        birth_place=f'{name}, Test County, Maryland')
        db.execute("INSERT INTO names(names) VALUES ('rebuild')")
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db', gazetteer=gazetteer))
    groups = work.neighbourhoods(1850, 1850, radius_km=25, min_people=2)
    assert [group['members'] for group in groups] == [
        ['@I0@', '@I1@', '@I2@'], ['@I3@', '@I4@'],
    ]


def test_neighbourhoods_exclude_imprecise_ranges(tmp_path, gazetteer):
    tree = GedcomTree()
    with closing(sqlite3.connect(gazetteer)) as db, db:
        for code, name, radius in (('003', 'Middle County', 45), ('004', 'Wide County', 80)):
            db.execute('INSERT INTO admin_codes VALUES (?,?,?,?,?,?)',
                       ('US', 'MD', code, name, name, 1000 + int(code)))
            db.execute('INSERT INTO centroids VALUES (?,?,?,?,?,?)',
                       ('US', 'MD', code, 39, -77, radius))
    for xref, place in (('city', MD), ('near', NEAR), ('county', 'Test County, MD'),
                        ('middle', 'Middle County, MD'), ('wide', 'Wide County, MD'),
                        ('state', 'Maryland')):
        tree.persons[xref] = Person(xref, birth_date='1850', birth_place=place)
    work = ResearchWorkflow(tree, EvidenceStore(tmp_path / 'evidence.db', gazetteer=gazetteer))
    assert work.normalize_place('Maryland').coord_basis == 'state centroid'
    [near] = work.neighbourhoods(1850, 1850, radius_km=10)
    assert near['members'] == ['city', 'county', 'near']
    [wider] = work.neighbourhoods(1850, 1850, radius_km=25)
    assert wider['members'] == ['city', 'county', 'middle', 'near']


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
    assert perf_counter() - start < 5
    start = perf_counter()
    assert work.people_by_place(country='US', admin1='OH', near=(40, -83, 25), limit=20)
    assert perf_counter() - start < .5
