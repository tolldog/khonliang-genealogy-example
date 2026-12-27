import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from threading import Barrier, current_thread

import pytest
import requests

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external.connectors import connectors
from genealogy_agent.fit_judge import LIST_FIELDS, FitJudge
from genealogy_agent.gedcom_parser import Event, Family, GedcomTree, Person
from genealogy_agent.places import parse_place
from genealogy_agent.source_queue import MAX_ATTEMPTS, SourceQueue, SourceWorker
from genealogy_agent.workflow import ResearchWorkflow


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.payload = payload
        self.status_code = status
        self.headers = headers or {}
        self.content = payload.encode() if isinstance(payload, str) else b''

    def json(self):
        return self.payload


@pytest.fixture
def payloads():
    return json.loads((Path(__file__).parent / 'fixtures' / 'source_queue.json').read_text())


@pytest.fixture
def queue(tmp_path):
    tree = GedcomTree()
    for xref, place, year in [('@NL@', 'Arnhem, Gelderland, Netherlands', 1880),
                              ('@DE@', 'Berlin, Germany', 1890),
                              ('@US@', 'Richmond, Virginia, United States', 1850),
                              ('@GB@', 'York, England', 1780),
                              ('@OLD@', 'Virginia, United States', 1550),
                              ('@LIVE@', 'United States', 1990)]:
        tree.persons[xref] = Person(xref, 'Ada', 'Example', birth_date=str(year),
                                    birth_place=place)
    workflow = ResearchWorkflow(tree, EvidenceStore(str(tmp_path / 'queue.db')), 'tree',
                                current_year=2026)
    return SourceQueue(workflow, clock=lambda: 1000)


def _work(queue, source, *, store=None, clock=None):
    worker = SourceWorker(store or queue.store, clock=clock or queue.clock)
    return asyncio.run(worker.process_one(worker.sources[source]))


def _job(source, variant=None, *, person='@US@'):
    query = dict(names=['Ada Example'], variants=['A Example'], record_type='newspaper',
                 place='Richmond, Virginia', year_from=1900, year_to=1910)
    if variant is not None:
        query['variant'] = variant
    return dict(tree='tree', person_xref=person, source=source, query=query)


@pytest.mark.parametrize('source,fixture,kind,identifier,year,country', [
    ('open_archives', 'open_archives', 'civil', 'synth1', 1905, 'NL'),
    ('loc_newspapers', 'loc_newspapers', 'newspaper',
     'https://www.loc.gov/item/synth1/', 1905, 'US'),
    ('internet_archive', 'internet_archive', 'book', 'test-genealogy', 1905, None),
    ('internet_archive', 'internet_archive_full_text', 'book_text', 'test-genealogy', 1905, None),
    ('ddb', 'ddb', 'newspaper', 'SYNTH1-ALTO123_DDB_FULLTEXT', 1905, 'DE'),
    ('nara', 'nara', 'military', '', None, None),
    ('delpher', 'delpher', 'newspaper', 'urn:ddd:123:mpeg21:a001', 1905, 'NL'),
    ('trove', 'trove', 'newspaper', '99', 1905, 'AU'),
    ('europeana', 'europeana', 'catalog', '/42/test', 1905, None),
    ('google_books', 'google_books', 'book', 'testvolume', 1905, None),
])
def test_provider_normalization(monkeypatch, payloads, source, fixture, kind, identifier, year,
                                country):
    for key in ('NARA_API_KEY', 'DDB_API_KEY', 'TROVE_API_KEY', 'EUROPEANA_API_KEY',
                'DELPHER_ENABLED'):
        monkeypatch.setenv(key, '1')
    calls = []

    def request(self, url, **kwargs):
        calls.append((url, kwargs))
        return Response(payloads[fixture])

    monkeypatch.setattr(requests.Session, 'get', request)
    monkeypatch.setattr(requests.Session, 'post', request)
    connector = connectors()[source]
    query = _job(source)['query'] | {'record_type': kind}
    [hit] = connector.search(query)

    def normalize_place(raw, *, hint_country, hint_state, year):
        city = raw.split(',')[0] if raw else None
        return dict(country=hint_country, locality=city, admin1=hint_state,
                    precision='city' if city else 'country')

    normalized = connector.normalize(hit, normalize_place=normalize_place)
    assert normalized.external_id == identifier
    assert normalized.year == year
    assert normalized.country == country
    assert len(calls) == 1
    if source == 'open_archives':
        assert normalized.precise_date == '1905-02-03'
        assert normalized.persons == ({'name': 'Ada Example', 'role': 'Bride'},
                                      {'name': 'Sam Example', 'role': 'Father of bride'})
        assert normalized.state == 'Noord-Brabant'
    if source == 'loc_newspapers':
        assert calls[0][1]['timeout'] == 90  # loc.gov full-text search is slow
        assert normalized.precision == 'city'
        assert normalized.city == 'Richmond'
        assert normalized.place_note == 'Publication place; event place unknown.'
    if fixture == 'internet_archive_full_text':
        assert calls[0][1]['json']['scroll'] is False
    if source == 'delpher':
        assert calls[0][1]['params']['x-collection'] == 'DDD_artikel'
    if source == 'trove':
        assert 'date:[1900 TO 1910]' in calls[0][1]['params']['q']
        assert 'l-decade' not in calls[0][1]['params']


def test_open_archives_no_matches_is_an_empty_result(monkeypatch):
    monkeypatch.setattr(requests.Session, 'get', lambda self, url, **kwargs: Response(
        {'query': {'name': 'Nobody Example'}, 'response': {'number_found': 0}}))
    query = _job('open_archives')['query'] | {'record_type': 'civil'}
    assert connectors()['open_archives'].search(query) == []


def test_dedup_normalizes_query_and_links_both_tasks(queue):
    first = queue.store.upsert_task('a', 'parent', '@US@', 'Find A', priority=1,
                                    tree_name='tree')
    second = queue.store.upsert_task('b', 'parent', '@US@', 'Find B', priority=1,
                                     tree_name='tree')
    job = _job('familysearch') | {'task_id': first}
    altered = job | {'task_id': second, 'query': job['query'] | {
        'names': ['  ADA  EXAMPLE '], 'place': ' richmond, VIRGINIA ',
        'variants': ['Another Alias']}}
    first_id, second_id = queue.store.enqueue_source_searches([job, altered], now=1000)
    assert first_id == second_id
    assert _work(queue, 'familysearch')
    assert 'familysearch.org' in queue.hits(task_id=second)[0]['deep_link']
    tasks = queue.store.list_tasks()
    assert all('Manual search:' in task['notes'][0]['note'] for task in tasks)


def test_budget_and_interval_survive_restart(queue, tmp_path, monkeypatch, payloads):
    source = replace(connectors()['loc_newspapers'], daily_budget=2)
    calls = []
    now = 1000

    def get(self, url, **kwargs):
        calls.append(now)
        return Response(payloads['loc_newspapers'])

    monkeypatch.setattr(requests.Session, 'get', get)
    queue.store.enqueue_source_searches([_job(source.name, str(i)) for i in range(3)], now=now)
    worker = SourceWorker(queue.store, clock=lambda: now)
    assert asyncio.run(worker.process_one(source))
    reopened = EvidenceStore(str(tmp_path / 'queue.db'))
    worker = SourceWorker(reopened, clock=lambda: now)
    assert not asyncio.run(worker.process_one(source))
    now += source.min_interval_s
    assert asyncio.run(worker.process_one(source))
    now += source.min_interval_s
    assert not asyncio.run(worker.process_one(source))
    assert reopened.source_queue_status({source.name: source}, now, 'tree')[source.name][
        'next_run'] == 86400
    now = 86400
    assert asyncio.run(worker.process_one(source))
    assert calls == [1000, 1000 + source.min_interval_s, 86400]


def test_429_backoff_is_per_source_and_durable(queue, tmp_path, monkeypatch, payloads):
    responses = iter([Response({}, 429, {'Retry-After': '83'}),
                      Response(payloads['google_books'])])
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **kw: next(responses))
    one, two = queue.store.enqueue_source_searches(
        [_job('google_books', 'One'), _job('google_books', 'Two') | {'priority': 2}], now=1000)
    assert _work(queue, 'google_books')
    assert queue.hits(search_id=two)[0]['not_before'] == 1083
    assert queue.hits(search_id=one)[0]['attempts'] == 0
    reopened = EvidenceStore(str(tmp_path / 'queue.db'))
    assert not _work(queue, 'google_books', store=reopened, clock=lambda: 1082)
    assert _work(queue, 'google_books', store=reopened, clock=lambda: 1083)
    assert queue.hits(search_id=two)[0]['status'] == 'done'


def test_429_without_header_exponentially_backs_off_then_caps_attempts(queue, monkeypatch):
    monkeypatch.setattr(requests.Session, 'get', lambda *args, **kwargs: Response({}, 429))
    source = 'google_books'
    [search_id] = queue.store.enqueue_source_searches([_job(source)], now=1000)
    now = 1000
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert _work(queue, source, clock=lambda: now)
        [row] = queue.hits(search_id=search_id)
        assert row['attempts'] == attempt
        if attempt < MAX_ATTEMPTS:
            next_run = now + 60 * 2 ** (attempt - 1)
            assert row['status'] == 'queued' and row['not_before'] == next_run
            assert not _work(queue, source, clock=lambda: next_run - 1)
            now = next_run
    assert row['status'] == 'failed' and 'Attempts exhausted' in row['error']
    [same_id] = queue.store.enqueue_source_searches(
        [_job(source) | {'retry_terminal': True}], now=now)
    assert same_id == search_id
    assert not _work(queue, source, clock=lambda: now)
    assert queue.hits(search_id=search_id)[0]['attempts'] == 0


@pytest.mark.parametrize('failure', [requests.Timeout, requests.ConnectionError, 503])
def test_transient_http_failure_is_queued_for_later(queue, monkeypatch, payloads, failure):
    source = 'google_books'
    [search_id] = queue.store.enqueue_source_searches([_job(source)], now=1000)

    def fail(*args, **kwargs):
        if isinstance(failure, int):
            return Response({}, failure)
        raise failure('private query')

    monkeypatch.setattr(requests.Session, 'get', fail)
    assert _work(queue, source)
    [row] = queue.hits(search_id=search_id)
    assert row['status'] == 'queued' and row['not_before'] == 1060
    assert 'private query' not in row['error']
    monkeypatch.setattr(requests.Session, 'get',
                        lambda *args, **kwargs: Response(payloads[source]))
    assert _work(queue, source, clock=lambda: 1060)
    assert queue.hits(search_id=search_id)[0]['status'] == 'done'


def test_missing_key_and_nara_storage_and_promotion(queue, monkeypatch, payloads):
    monkeypatch.delenv('NARA_API_KEY', raising=False)
    [first, second] = queue.store.enqueue_source_searches(
        [_job('nara', 'First'), _job('nara', 'Second')], now=1000)
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **kw: pytest.fail('unexpected HTTP'))
    assert _work(queue, 'nara')
    assert queue.hits(search_id=first)[0]['status'] == 'skipped'
    assert 'NARA_API_KEY' in queue.hits(search_id=first)[0]['error']
    assert queue.status()['nara']['budget_used_today'] == 0
    monkeypatch.setenv('NARA_API_KEY', 'synthetic')
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **kw: Response(payloads['nara']))
    assert _work(queue, 'nara')
    [hit] = queue.hits(search_id=second)[0]['hits']
    assert hit['raw'] is None and hit['external_id'] == '' and hit['persons'] == []
    assert 'Do not retain me' not in str(hit)
    evidence_id = queue.promote(hit['id'], 'Check pension file in person')
    evidence = queue.store.get_evidence(evidence_id)
    assert evidence['url'] == 'https://catalog.archives.gov/id/12345'
    assert evidence['metadata']['note'] == 'Check pension file in person'
    assert 'not endorsed' in evidence['metadata']['attribution']


def test_promote_loc_reuses_existing_evidence_and_preserves_place_caveat(queue, monkeypatch,
                                                                         payloads):
    source = 'loc_newspapers'
    monkeypatch.setattr(requests.Session, 'get',
                        lambda *args, **kwargs: Response(payloads[source]))
    [search_id] = queue.store.enqueue_source_searches([_job(source)], now=1000)
    assert _work(queue, source)
    [hit] = queue.hits(search_id=search_id)[0]['hits']
    evidence_id = queue.promote(hit['id'])
    evidence = queue.store.get_evidence(evidence_id)
    assert evidence['system'] == 'loc'
    assert evidence['metadata']['place_note'] == 'Publication place; event place unknown.'
    assert evidence['metadata']['precision'] == hit['precision']
    existing = queue.store.add_evidence(
        'newspaper', hit['title'], system='loc', external_id=hit['external_id'])
    assert existing == evidence_id


@pytest.mark.parametrize('versions', [(1, 2), (1, 2, 5), (1, 2, 4, 5)])
def test_queue_migrates_missing_tables_regardless_of_recorded_versions(tmp_path, versions):
    path = tmp_path / 'existing.db'
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute('CREATE TABLE schema_version(version INTEGER PRIMARY KEY)')
            db.executemany('INSERT INTO schema_version VALUES (?)', ((v,) for v in versions))
    finally:
        db.close()
    store = EvidenceStore(str(path))
    [search_id] = store.enqueue_source_searches([_job('google_books')], now=1000)
    assert store.source_results('tree', search_id=search_id)[0]['status'] == 'queued'


def test_completed_search_persists_advisory_fit_review(queue, monkeypatch, payloads):
    source = 'open_archives'
    monkeypatch.setattr(requests.Session, 'get',
                        lambda *args, **kwargs: Response(payloads[source]))
    verdict = dict(fit='possibly', confidence=0.6, record_role='bride')
    verdict.update({field: [] for field in LIST_FIELDS})
    queue.workflow.fit_judge = FitJudge(client=lambda *_: json.dumps(verdict))
    worker = SourceWorker(queue.store, clock=queue.clock, workflow_for=lambda _: queue.workflow)
    [search_id] = queue.store.enqueue_source_searches([_job(source, person='@NL@')], now=1000)
    assert asyncio.run(worker.process_one(worker.sources[source]))
    [result] = queue.hits(search_id=search_id)
    [review] = result['fit_review']
    assert review['record']['id'] == result['hits'][0]['id']
    assert review['fit'] == 'possibly'
    assert not queue.store.search_evidence(person='@NL@')


def test_restart_recovers_only_stale_claim(queue):
    [old, recent] = queue.store.enqueue_source_searches(
        [_job('open_archives'), _job('google_books')], now=1000)
    queue.store.claim_source_search(queue.sources['open_archives'], 1000, network=True)
    queue.store.claim_source_search(queue.sources['google_books'], 1090, network=True)
    assert queue.store.recover_source_searches(1050) == 1
    assert queue.hits(search_id=old)[0]['status'] == 'queued'
    assert queue.hits(search_id=recent)[0]['status'] == 'running'


def test_workers_run_concurrently_at_source_specific_intervals(queue, monkeypatch, payloads):
    now = 1000
    barrier = Barrier(2, timeout=2)
    loc, books = 'loc_newspapers', 'google_books'

    def get(self, url, **kwargs):
        if now == 1000:
            barrier.wait()
        return Response(payloads[loc if 'loc.gov' in url else books])

    monkeypatch.setattr(requests.Session, 'get', get)
    queue.store.enqueue_source_searches([_job(name, str(i)) for name in (loc, books)
                                         for i in range(2)], now=now)
    worker = SourceWorker(queue.store, clock=lambda: now)

    async def tick():
        return await asyncio.gather(*(worker.process_one(worker.sources[source])
                                      for source in (loc, books)))

    assert asyncio.run(tick()) == [True, True]
    assert queue.status()[loc]['done'] == queue.status()[books]['done'] == 1
    now += 1
    assert asyncio.run(tick()) == [False, True]
    now += 5
    assert asyncio.run(tick()) == [True, False]


def test_worker_survives_claim_failure_and_uses_its_own_pool(queue, monkeypatch, caplog, payloads):
    loc, books = 'loc_newspapers', 'google_books'
    sources = {name: queue.sources[name] for name in (loc, books)}
    [loc_id, books_id] = queue.store.enqueue_source_searches(
        [_job(loc), _job(books)], now=1000)
    claim = queue.store.claim_source_search
    fail_once = True

    def flaky_claim(connector, now, *, network):
        nonlocal fail_once
        if connector.name == loc and fail_once:
            fail_once = False
            raise sqlite3.OperationalError('test: database is locked')
        return claim(connector, now, network=network)

    thread_names = []

    def get(self, url, **kwargs):
        thread_names.append(current_thread().name)
        return Response(payloads[loc if 'loc.gov' in url else books])

    monkeypatch.setattr(queue.store, 'claim_source_search', flaky_claim)
    monkeypatch.setattr(requests.Session, 'get', get)

    async def wait_for_results():
        while any(queue.hits(search_id=id_)[0]['status'] != 'done'
                  for id_ in (loc_id, books_id)):
            await asyncio.sleep(0.01)

    async def drain():
        worker = SourceWorker(queue.store, sources=sources, clock=queue.clock, poll_s=0.01)
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(wait_for_results(), timeout=2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(drain())
    assert 'Source loc_newspapers loop error' in caplog.text
    assert len(thread_names) == 2 and all(name.startswith('source-queue') for name in thread_names)


@pytest.mark.parametrize('place', [
    'Berlin, Somerset, Pennsylvania, USA',
    'Hamburg, Erie, New York, United States',
    'Holland, Ottawa, Michigan, USA',
    'Zeeland, Ottawa, Michigan',
])
def test_routing_place_uses_country_or_state_before_town(place):
    assert parse_place(place).country == 'US'


def test_planner_selects_regions_and_eras_and_excludes_living(queue):
    def sources(xref):
        return {job['source'] for job in queue.plan_searches(xref)}

    assert {'open_archives', 'delpher'} <= sources('@NL@')
    assert {'ddb'} <= sources('@DE@')
    assert {'loc_newspapers', 'nara'} <= sources('@US@')
    assert 'internet_archive' in sources('@GB@') and 'nara' not in sources('@GB@')
    assert 'loc_newspapers' not in sources('@OLD@')
    assert not sources('@LIVE@')


def test_source_hit_persists_the_shared_place_identity(queue, monkeypatch, payloads):
    monkeypatch.setattr(requests.Session, 'get',
                        lambda *a, **k: Response(payloads['loc_newspapers']))
    [search_id] = queue.store.enqueue_source_searches([_job('loc_newspapers')], now=1000)
    assert _work(queue, 'loc_newspapers')
    [search] = queue.hits(search_id=search_id)
    [hit] = search['hits']
    assert hit['country'] == 'US' and hit['city'] == 'richmond'
    with queue.store._transaction() as db:
        [place] = db.execute('SELECT locality FROM places WHERE place_id=?', (hit['place_id'],))
    assert place['locality'] == 'richmond'


def test_plan_uses_recorded_alias_and_migration_event(queue):
    person = queue.workflow.tree.persons['@US@']
    person.aliases.append(('Adelaide', 'Sample'))
    person.events.append(Event('EMIG', date='1878', place='Berlin, Germany'))
    jobs = queue.plan_searches(person.xref, sources=['ddb'])
    assert any(job['query'].get('variant') == 'Adelaide Sample'
               and job['query']['place'] == 'Berlin, Germany' for job in jobs)


def test_no_place_gets_name_only_jobs_without_private_relative_sites(queue):
    tree = queue.workflow.tree
    tree.persons.update({
        '@P@': Person('@P@', 'Public', 'Example', birth_date='1900', death_date='1970'),
        '@N@': Person('@N@', 'No Place', 'Example', birth_date='1840', death_date='1880'),
        '@PRIVATE@': Person('@PRIVATE@', birth_date='1960',
                            birth_place='Private Hospital, Baltimore, Maryland'),
        '@PUBLIC@': Person('@PUBLIC@', birth_date='1930', death_date='1970',
                           birth_place='Synthetic Hospital, Richmond, Virginia'),
    })
    tree.families['@F@'] = Family('@F@', husband='@P@', children=['@PRIVATE@', '@PUBLIC@'])
    jobs = queue.plan_searches('@P@', sources=['google_books'])
    assert {job['query']['place'] for job in jobs} == {'richmond, virginia, US'}
    jobs = queue.plan_searches('@N@')
    assert jobs and {'google_books', 'internet_archive', 'familysearch'} <= {
        job['source'] for job in jobs
    }
    assert all(job['query']['place'] == '' for job in jobs)


def test_plan_for_tasks_prioritizes_low_confidence(queue):
    higher = queue.store.upsert_task('higher', 'parent', '@DE@', 'Find parent', priority=20,
                                     details={'confidence_score': 75}, tree_name='tree')
    lower = queue.store.upsert_task('lower', 'parent', '@NL@', 'Find parent', priority=1,
                                    details={'confidence_score': 5}, tree_name='tree')
    search_ids = queue.plan_for_tasks(kinds=['parent'], limit=1, sources=['open_archives'])
    assert set(search_ids) == {row['id'] for row in queue.hits(task_id=lower)}
    assert search_ids and not queue.hits(task_id=higher)
