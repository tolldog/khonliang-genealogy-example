import asyncio
import json
import re
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator
from khonliang_bus.testing import AgentTestHarness

from genealogy_agent.bus_agent import GenealogyAgent
from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gedcom_parser import GedcomTree
from genealogy_agent.workflow import ResearchWorkflow


class FakeStore:
    def __init__(self):
        self.items = {}
        self.batches = []

    async def publish(self, items):
        assert 1 <= len(items) <= 100
        assert len({item['item_id'] for item in items}) == len(items)
        self.batches.append(len(items))
        results = []
        for proposal in json.loads(json.dumps(items, allow_nan=False)):
            assert proposal.keys() <= {
                'item_id', 'owner_agent', 'kind', 'title', 'confidence', 'status', 'summary',
                'fields', 'sources', 'actions', 'created_at', 'field_schema', 'sensitivity',
                'expected_version',
            }
            item_id = proposal['item_id']
            for key in ('item_id', 'owner_agent', 'kind', 'status'):
                assert re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,159}', proposal[key])
            assert proposal['owner_agent'] == 'genealogy-primary'
            assert proposal['title'].strip() and isinstance(proposal['summary'], str)
            assert 0 <= proposal['confidence'] <= 1
            assert proposal['status'] == 'pending' and proposal['created_at'] >= 0
            assert isinstance(proposal['fields'], dict)
            assert proposal['sensitivity'] in ('public', 'private')
            assert all(re.match(r'(https?://|blob_|artifact_)', source)
                       for source in proposal['sources'])
            actions = proposal['actions']
            assert len(actions) == len(set(actions))
            assert set(actions) <= {'confirm', 'reject', 'edit', 'defer'}
            if 'edit' in actions:
                schema = proposal['field_schema']
                Draft202012Validator.check_schema(schema)
                assert not any(f'"{keyword}"' in json.dumps(schema) for keyword in (
                    '$ref', '$dynamicRef', 'pattern', 'patternProperties',
                ))
                Draft202012Validator(schema).validate({
                    key: proposal['fields'][key] for key in schema['properties']
                })
            expected = proposal.pop('expected_version', None)
            prior = self.items.get(item_id)
            if expected is not None:
                assert prior['version'] == expected
            if prior is None or prior['proposal'] != proposal or expected is not None:
                self.items[item_id] = {'proposal': proposal, 'status': 'pending',
                                           'version': prior['version'] + 1 if prior else 1}
            current = self.items[item_id]
            results.append({'item_id': item_id, 'status': current['status'],
                                'version': current['version']})
        return {'items': results}

    def decide(self, item_id, action, edited=None):
        state = self.items[item_id]
        assert state['status'] in ('pending', 'deferred')
        proposal = state['proposal']
        previous = {'status': state['status'], 'version': state['version'],
                        'fields': deepcopy(proposal['fields']), 'confidence': proposal['confidence']}
        state.update(status={'confirm': 'confirmed', 'reject': 'rejected', 'edit': 'edited',
                             'defer': 'deferred'}[action], version=state['version'] + 1)
        return {'verdict_id': f'decision-{state["version"]}', 'item_id': item_id,
                    'owner_agent': 'genealogy-primary', 'action': action, 'edited_fields': edited or {},
                    'note': 'Checked synthetic evidence.', 'reviewer': 'Synthetic Reviewer',
                    'decided_at': 1800000000, 'expected_status': previous['status'],
                    'expected_version': previous['version'], 'previous': previous}


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.ged'
    path.write_text('0 HEAD\n0 @I1@ INDI\n1 NAME Historical /Placeholder/\n'
                    '1 BIRT\n2 DATE 1800\n0 @I2@ INDI\n1 NAME Modern /Placeholder/\n'
                    '1 BIRT\n2 DATE 1990\n0 TRLR\n')
    tree = GedcomTree.from_file(str(path))
    store = EvidenceStore(tmp_path / 'overlay.db')
    workflow = ResearchWorkflow(tree, store, 'Test Archive 🗃')
    tree_name = workflow.tree_name
    search_id, = store.enqueue_source_searches([
        {'tree': tree_name, 'person_xref': '@I1@', 'source': 'loc_newspapers', 'query': {}},
    ])
    with store._transaction(write=True) as db:
        db.execute('''INSERT INTO source_hits (search_id,source,external_id,url,title,kind,date,
                      place,snippet,fetched_at,dedup_key,match_confidence,raw)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
            search_id, 'loc_newspapers', 'synthetic-record', 'https://example.test/newspaper',
            'Synthetic newspaper clipping', 'newspaper', '1841', '', 'A census mention',
            1799990000, 'synthetic-hit', .79, '{"blob_id":"blob_synthetic"}',
        ))
    library = workflow.library_store()
    volume_id = library.upsert_volume(source='test', external_id='test-volume',
                                      title='Synthetic register', year=1840, status='indexed',
                                      url='https://example.test/volume')
    library.add_pages(volume_id, [(1, '1', 'Historical Placeholder')])
    library.add_mentions(volume_id, [{'page_no': 1, 'given': 'Historical', 'surname': 'Placeholder'}])
    mention = library.mentions(volume_id=volume_id)[0]
    library.add_matches([{'mention_id': mention['id'], 'tree': tree_name, 'xref': '@I1@', 'score': .7}])
    store.replace_record_clusters(tree_name, 'snap', 'identity', 'all', [{
        'members': [{'id': xref, 'kind': 'tree_person', 'ref': xref} for xref in tree.persons],
        'confidence': .81, 'components': {},
    }])
    store.add_assertion('@I1@', 'birth_date', '1801', confidence=.6, tree_name=tree_name)
    store.add_correction('@I1@', 'birth_date', '1800', '1801', 'Synthetic register',
                         tree_name=tree_name)
    store.upsert_tasks([{'key': 'fit', 'person_xref': '@I1@', 'kind': 'identity', 'title': 'Find match',
                             'priority': 1, 'details': {}, 'origin': 'test'}], tree_name=tree_name)
    monkeypatch.setattr(workflow, 'judge_person_fit', lambda **_: [{
        'key': 'fit-candidate', 'record': {'name': 'Synthetic candidate', 'date': '1840'}, 'score': .75,
        'fit': 'possibly', 'source': 'records', 'model': 'test', 'route': 'local',
    }])
    workflow.fit_review(1)
    return workflow, path


def publish(workflow, fake, kinds=None, limit=100):
    return asyncio.run(workflow.review_publish_pending(fake.publish, kinds, limit))['items']


def read_state(workflow, kind):
    if kind == 'mention_match':
        return workflow.library_store().matches(workflow.tree_name)[0]['status']
    if kind == 'source_hit':
        return workflow.store.source_hit(workflow.tree_name, 1)['review_status']
    if kind == 'assertion':
        return workflow.store.assertions_for(predicate='birth_date')[0]['status']
    if kind == 'correction':
        return workflow.corrections_list('')[0]['status']
    with workflow.store._transaction() as db:
        sql = ('SELECT owner_status FROM review_publications' if kind == 'record_cluster'
               else 'SELECT status FROM review_fit_proposals')
        return db.execute(sql).fetchone()[0]


@pytest.mark.parametrize('kind,before,confirmed,rejected', [
    ('source_hit', 'candidate', 'promoted', 'rejected'),
    ('mention_match', 'candidate', 'promoted', 'rejected'),
    ('record_cluster', 'candidate', 'confirmed', 'rejected'),
    ('assertion', 'proposed', 'confirmed', 'refuted'),
    ('correction', 'open', 'approved', 'rejected'),
    ('fit_judgment', 'candidate', 'confirmed', 'rejected'),
])
@pytest.mark.parametrize('action', ['confirm', 'reject', 'defer'])
def test_apply_and_redeliver(overlay, kind, before, confirmed, rejected, action):
    workflow, path = overlay
    original_tree = path.read_bytes()
    fake = FakeStore()
    entry, = publish(workflow, fake, [kind])
    item_id = entry['item_id']
    verdict = fake.decide(item_id, action)
    assert workflow.review_apply(verdict) == {'applied': True}
    assert read_state(workflow, kind) == {'confirm': confirmed, 'reject': rejected, 'defer': before}[action]
    store = workflow.library_store() if kind == 'mention_match' else workflow.store
    with store._transaction() as db:
        applied, = db.execute('SELECT * FROM review_verdicts').fetchall()
        assert applied['item_id'] == item_id and applied['action'] == action
        assert json.loads(applied['previous']) == verdict['previous']
        if kind == 'record_cluster':
            _, _, excluded = workflow.store.record_cluster_inputs(workflow.tree_name)
            assert excluded == ({('@I1@', '@I2@')} if action == 'reject' else set())
        if kind == 'source_hit':
            assert db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0] == (action == 'confirm')
    assert workflow.review_apply(verdict) == {'applied': True}
    with store._transaction() as db:
        assert [dict(row) for row in db.execute('SELECT * FROM review_verdicts')] == [dict(applied)]
        if kind == 'record_cluster':
            assert db.execute("SELECT COUNT(*) FROM assertions WHERE predicate='same_as'").fetchone()[
                0
            ] == (action != 'defer')
    assert read_state(workflow, kind) == {'confirm': confirmed, 'reject': rejected, 'defer': before}[action]
    assert path.read_bytes() == original_tree
    assert workflow.tree.persons['@I1@'].birth_date == '1800'
    assert publish(workflow, fake, [kind]) == (
        [{'item_id': item_id, 'status': 'deferred', 'version': 2}] if action == 'defer' else []
    )


def test_edit_validate_reverse_and_reopen(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['correction'])
    item_id = entry['item_id']
    verdict = fake.decide(item_id, 'edit', {'proposed': '1802'})
    for invalid in ({}, {'proposed': 1802}, {'proposed': ''}, {'current': '1802'}):
        assert workflow.review_apply(verdict | {'edited_fields': invalid})['error']['code'] == (
            'permanent'
        )
    assert workflow.review_apply(verdict) == {'applied': True}
    assert workflow.corrections_list()[0]['proposed'] == '1802'
    assert workflow.review_apply(verdict) == {'applied': True}
    for _ in range(2):
        assert workflow.review_reverse(item_id, verdict['verdict_id'], 'Synthetic Reviewer') == {
            'applied': True,
        }
    assert workflow.corrections_list()[0]['proposed'] == '1801'
    assert publish(workflow, fake, ['correction']) == [
        {'item_id': item_id, 'status': 'pending', 'version': 3},
    ]
    with workflow.store._transaction() as db:
        assert [tuple(row) for row in db.execute(
            'SELECT action,reverses FROM review_verdicts ORDER BY rowid',
        )] == [('edit', None), ('reverse', verdict['verdict_id'])]


def test_stale_proposal_is_republished_with_new_version(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['assertion'])
    assert publish(workflow, fake, ['assertion']) == [entry]
    verdict = fake.decide(entry['item_id'], 'confirm')
    workflow.store.set_assertion_status(1, 'supported', 'More evidence arrived.')
    assert workflow.review_apply(verdict)['error']['code'] == 'stale'
    fake.items[entry['item_id']].update(status='needs_review', version=3)
    revised, = publish(workflow, fake, ['assertion'])
    assert revised == entry | {'version': 4}
    assert workflow.review_apply(fake.decide(entry['item_id'], 'confirm')) == {'applied': True}


def test_owner_ledger_failure_rolls_back_domain_write(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    verdict = fake.decide(entry['item_id'], 'confirm')
    with workflow.store._transaction(write=True) as db:
        db.execute("""CREATE TRIGGER reject_ledger BEFORE INSERT ON review_verdicts BEGIN
                      SELECT raise(ABORT, 'synthetic error'); END""")
    assert workflow.review_apply(verdict)['error']['code'] == 'unavailable'
    assert workflow.store.source_hit(workflow.tree_name, 1)['review_status'] == 'candidate'
    with workflow.store._transaction(write=True) as db:
        assert db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0] == 0
        db.execute('DROP TRIGGER reject_ledger')
    assert workflow.review_apply(verdict) == {'applied': True}
    assert workflow.store.source_hit(workflow.tree_name, 1)['review_status'] == 'promoted'


def test_sensitive_items_and_atomic_batch_limits(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    for _ in range(100):
        workflow.store.add_assertion('@I2@', 'birth_date', '1991', confidence=.7,
                                     tree_name=workflow.tree_name)
    assert len(publish(workflow, fake, limit=200)) == 106
    assert fake.batches == [100, 6]
    assert all(state['proposal']['sensitivity'] == 'private' for state in fake.items.values()
               if state['proposal']['fields'].get('subject') == '@I2@'
               or state['proposal']['kind'] == 'record_cluster')
    assert all(state['proposal']['sensitivity'] == 'public' for state in fake.items.values()
               if state['proposal']['kind'] not in ('record_cluster', 'assertion'))


@pytest.mark.asyncio
async def test_bus_routes_store_verdict_to_the_published_tree(overlay, tmp_path, monkeypatch):
    workflow, path = overlay
    monkeypatch.delenv('GEDCOM_FILE', raising=False)
    monkeypatch.delenv('GEDCOM_FILES', raising=False)
    config = tmp_path / 'review-bus.yaml'
    config.write_text(json.dumps({'app': {
        'gedcoms': {'Other': str(path), workflow.tree_name: str(path)},
        'evidence_db': str(workflow.store._db_path),
    }}, ensure_ascii=False))
    harness = AgentTestHarness(GenealogyAgent, agent_id='genealogy-primary', config_path=str(config))
    fake = FakeStore()

    async def request(*, agent_type, operation, args):
        assert (agent_type, operation) == ('store', 'review_publish')
        return {'result': await fake.publish(args['items'])}

    monkeypatch.setattr(harness.agent, 'request', request)
    result = await harness.call('review_publish_pending', {
        'tree': workflow.tree_name, 'kinds': ['correction'],
    })
    item_id = result['items'][0]['item_id']
    verdict = fake.decide(item_id, 'confirm')
    assert await harness.call('review_apply', {'verdict': verdict}) == {'applied': True}
    assert workflow.corrections_list('approved')[0]['proposed'] == '1801'


def test_record_cluster_reversal_after_refuted_cluster_is_removed(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['record_cluster'])
    item_id = entry['item_id']
    verdict = fake.decide(item_id, 'reject')
    assert workflow.review_apply(verdict) == {'applied': True}
    workflow.store.replace_record_clusters(workflow.tree_name, 'snap', 'identity', 'all', [])
    assert workflow.review_reverse(item_id, verdict['verdict_id'], 'Synthetic Reviewer') == {
        'applied': True,
    }
    assert workflow.store.record_cluster_inputs(workflow.tree_name)[2] == set()


def test_review_migration_repairs_missing_tables_regardless_of_schema_version(tmp_path):
    path = tmp_path / 'overlay.db'
    store = EvidenceStore(path)
    with store._transaction(write=True) as db:
        db.execute('DROP TABLE review_verdicts')
        db.execute('DROP TABLE review_publications')
        db.execute('DROP TABLE review_fit_proposals')
        db.execute('ALTER TABLE source_hits DROP COLUMN review_status')
        db.execute('INSERT INTO schema_version VALUES (99)')
    store = EvidenceStore(path)
    with store._transaction() as db:
        assert {'review_verdicts', 'review_publications', 'review_fit_proposals'} <= {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert 'review_status' in {row['name'] for row in db.execute('PRAGMA table_info(source_hits)')}
