import asyncio
import json
import re
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator
from khonliang_bus.testing import AgentTestHarness

from genealogy_agent.bus_agent import GenealogyAgent
from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.fit_judge import FitJudge
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person
from genealogy_agent.workflow import ResearchWorkflow


class FakeStore:
    def __init__(self):
        self.items = {}
        self.batches = []

    async def publish(self, items):
        assert 1 <= len(items) <= 100
        assert len({item['item_id'] for item in items}) == len(items)
        self.batches.append(len(items))
        for proposal in items:
            expected = proposal.get('expected_version')
            if expected is None:
                continue
            prior = self.items[proposal['item_id']]
            if expected != prior['version']:
                return {'error': {'code': 'stale'}, 'current': prior['proposal'] | {
                    'version': prior['version'], 'status': prior['status'],
                }}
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
            assert proposal['status'] in ('pending', 'rejected') and proposal['created_at'] >= 0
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
            if (proposal['status'] == 'rejected'
                    or (prior and prior['proposal']['status'] == 'rejected')):
                assert expected is not None
            if prior is None or prior['proposal'] != proposal or expected is not None:
                self.items[item_id] = {'proposal': proposal, 'status': proposal['status'],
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
    with monkeypatch.context() as patch:
        patch.setattr(workflow, 'judge_person_fit', lambda **_: [{
            'key': 'fit-candidate', 'record': {'name': 'Synthetic candidate', 'date': '1840'},
            'score': .75, 'fit': 'possibly', 'source': 'records', 'model': 'test',
            'route': 'local', 'target_privacy': 'public',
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


@pytest.mark.parametrize('confidence,date,persons', [
    (0, '1841', '[]'),
    (.79, '', '[]'),
    (.79, '', '[{"name":"Synthetic Author","role":"author"}]'),
])
def test_source_hits_without_usable_signal_are_not_published(overlay, confidence, date, persons):
    workflow, _ = overlay
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=?, date=?, persons=?",
                   (confidence, date, persons))
    fake = FakeStore()
    assert publish(workflow, fake, ['source_hit']) == []
    assert not fake.batches


@pytest.mark.parametrize('defer', [False, True])
def test_source_hit_withdraws_once_and_reopens(overlay, defer):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    item_id, version = entry['item_id'], entry['version']
    if defer:
        verdict = fake.decide(item_id, 'defer')
        assert workflow.review_apply(verdict) == {'applied': True}
        version += 1
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=0")
    assert publish(workflow, fake, ['source_hit']) == [
        {'item_id': item_id, 'status': 'rejected', 'version': version + 1},
    ]
    assert 'withdrawn by owner: below publish threshold' in fake.items[item_id]['proposal']['summary']
    assert read_state(workflow, 'source_hit') == 'candidate'
    assert publish(workflow, fake, ['source_hit']) == []
    assert fake.batches == [1, 1]
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=.79")
    assert publish(workflow, fake, ['source_hit']) == [
        {'item_id': item_id, 'status': 'pending', 'version': version + 2},
    ]
    assert 'withdrawn by owner' not in fake.items[item_id]['proposal']['summary']
    assert read_state(workflow, 'source_hit') == 'candidate'


def test_source_hit_withdraws_after_store_defers_before_delivery(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    item_id = entry['item_id']
    fake.decide(item_id, 'defer')
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=0")
    withdrawn, correction = publish(workflow, fake, ['source_hit', 'correction'])
    assert withdrawn == {'item_id': item_id, 'status': 'rejected', 'version': 3}
    assert correction['status'] == 'pending' and correction['version'] == 1
    assert read_state(workflow, 'source_hit') == 'candidate'
    assert fake.batches == [1, 2, 2]


def test_source_hit_reconciles_needs_review_after_stale_delivery(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    item_id = entry['item_id']
    verdict = fake.decide(item_id, 'confirm')
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=0")
    assert workflow.review_apply(verdict)['error']['code'] == 'stale'
    fake.items[item_id].update(version=3, status='needs_review')

    async def advance_during_retry(items):
        if items[0]['expected_version'] == 3:
            other = items[0] | {'status': 'pending', 'summary': 'Another owner update.'}
            await fake.publish([other])
        return await fake.publish(items)

    result = asyncio.run(workflow.review_publish_pending(advance_during_retry, ['source_hit']))
    assert result['error']['code'] == 'stale' and result['current']['version'] == 4
    # The failed retry recorded the Store's current version without marking this hit withdrawn.
    withdrawn, = publish(workflow, fake, ['source_hit'])
    assert withdrawn == {'item_id': item_id, 'status': 'rejected', 'version': 5}
    assert fake.batches == [1, 1, 1, 1, 1]
    assert read_state(workflow, 'source_hit') == 'candidate'


@pytest.mark.parametrize('changed,params', [
    ('persons=?', ('[{"name":"Updated Synthetic Witness","role":"witness"}]',)),
    ('year=?', (1842,)),
    ('city=?', ('Synthetic Harbor',)),
])
def test_source_hit_verdict_is_stale_when_normalized_evidence_changes(overlay, changed, params):
    workflow, _ = overlay
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET date='', year=1841, city='Synthetic City', persons=?",
                   ('[{"name":"Synthetic Witness","role":"witness"}]',))
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    verdict = fake.decide(entry['item_id'], 'reject')
    with workflow.store._transaction(write=True) as db:
        db.execute(f"UPDATE source_hits SET {changed}", params)
    assert workflow.review_apply(verdict)['error']['code'] == 'stale'
    assert read_state(workflow, 'source_hit') == 'candidate'


def test_source_hit_minimum_from_config_is_preserved_when_rebinding_tree(overlay):
    workflow, gedcom = overlay
    with workflow.store._transaction(write=True) as db:
        db.execute("UPDATE source_hits SET match_confidence=.1")
    assert publish(workflow, FakeStore(), ['source_hit']) == []
    configured = ResearchWorkflow.from_config({
        'app': {'evidence_db': gedcom.with_name('overlay.db'),
                'review': {'source_hit_min_confidence': .1}},
    }, workflow.tree, workflow.tree_name, fit_judge=workflow.fit_judge)
    rebound = configured.for_tree(workflow.tree, workflow.tree_name)
    entry, = publish(rebound, FakeStore(), ['source_hit'])
    assert entry['status'] == 'pending'


def test_source_hit_title_and_summary_show_known_evidence(overlay):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    item_id = entry['item_id']
    assert fake.items[item_id]['proposal']['title'] == 'Synthetic newspaper clipping'
    with workflow.store._transaction(write=True) as db:
        db.execute("""UPDATE source_hits SET title=external_id, date='', place='', persons=?""",
                   ('[{"name":"Synthetic Witness","role":"witness"}]',))
    updated, = publish(workflow, fake, ['source_hit'])
    assert updated['item_id'] == item_id
    assert updated['version'] == entry['version'] + 1
    proposal = fake.items[item_id]['proposal']
    assert proposal['title'] == 'loc_newspapers: synthetic-record'
    assert 'Source: loc_newspapers.' in proposal['summary']
    assert 'Synthetic Witness' in proposal['summary']
    assert 'Excerpt: A census mention' in proposal['summary']
    assert 'unknown date in an unknown place' not in proposal['summary']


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
               if state['proposal']['kind'] not in ('record_cluster', 'assertion', 'fit_judgment'))
    fit_item, = (state['proposal'] for state in fake.items.values()
                 if state['proposal']['kind'] == 'fit_judgment')
    assert fit_item['sensitivity'] == 'private'


def test_source_hit_with_unresolved_person_is_private(overlay):
    workflow, _ = overlay
    with workflow.store._transaction(write=True) as db:
        db.execute('UPDATE source_hits SET persons=?', (json.dumps([
            {'name': 'Historical Placeholder', 'xref': '@I1@'},
            {'name': 'Unresolved Placeholder', 'role': 'witness'},
        ]),))
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    assert fake.items[entry['item_id']]['proposal']['sensitivity'] == 'private'


@pytest.mark.parametrize('participants,expected', [([], 'private'), (['@I1@'], 'public')])
def test_cluster_privacy_requires_participant_refs(overlay, participants, expected):
    workflow, _ = overlay
    workflow.store.replace_record_clusters(workflow.tree_name, 'snap', 'identity', 'all', [{
        'members': [
            {'id': '@I1@', 'kind': 'tree_person', 'ref': '@I1@'},
            {'id': 'evidence:1', 'kind': 'evidence', 'ref': 'evidence:1',
             'title': 'Synthetic participant record', 'linked_xrefs': ['@I1@'],
             'xrefs': participants},
        ],
        'confidence': .81, 'components': {},
    }])
    fake = FakeStore()
    entry, = publish(workflow, fake, ['record_cluster'])
    assert fake.items[entry['item_id']]['proposal']['sensitivity'] == expected


@pytest.mark.parametrize('child_birth,legacy,expected', [
    ('1990', False, 'private'), ('1840', False, 'public'), ('1840', True, 'private'),
])
def test_fit_reasoning_inherits_target_family_privacy(overlay, child_birth, legacy, expected):
    workflow, _ = overlay
    tree = workflow.tree
    target = tree.persons['@I1@']
    child = tree.persons['@I2@']
    child.birth_date = child_birth
    tree.persons['@I3@'] = Person('@I3@', 'Historical', 'Placeholder', birth_date='1800')
    family = Family('@F1@', husband=target.xref, children=[child.xref])
    tree.families[family.xref] = family
    target.family_spouse.append(family.xref)
    child.family_child.append(family.xref)

    def judge(prompt, _temperature):
        child_name = json.loads(prompt)['TARGET']['children'][0]['name']
        return json.dumps({'fit': 'possibly', 'confidence': .8, 'agreements': [child_name],
                           'record_role': 'unknown', 'conflicts': [], 'decisive_facts': [],
                           'questions': []})

    workflow.fit_judge = FitJudge(client=judge)
    workflow.fit_review(1, sources=('tree',), max_candidates=1)
    if legacy:
        with workflow.store._transaction(write=True) as db:
            db.execute("UPDATE review_fit_proposals SET candidate=json_remove(candidate, "
                       "'$.target_privacy') WHERE json_extract(candidate, '$.source')='tree'")
    fake = FakeStore()
    publish(workflow, fake, ['fit_judgment'])
    proposal, = (item['proposal'] for item in fake.items.values()
                 if item['proposal']['fields']['judgment']['source'] == 'tree')
    assert proposal['fields']['judgment']['agreements'] == [child.full_name]
    assert proposal['sensitivity'] == expected


@pytest.mark.parametrize('timestamp', [1800000000.125, True, float('nan'), float('inf'), -1, -.125])
def test_store_decision_time(overlay, timestamp):
    workflow, _ = overlay
    fake = FakeStore()
    entry, = publish(workflow, fake, ['source_hit'])
    verdict = fake.decide(entry['item_id'], 'confirm') | {'decided_at': timestamp}
    result = workflow.review_apply(verdict)
    with workflow.store._transaction() as db:
        row = db.execute('SELECT decided_at FROM review_verdicts').fetchone()
    if timestamp == 1800000000.125:
        assert result == {'applied': True}
        assert read_state(workflow, 'source_hit') == 'promoted'
        assert row['decided_at'] == timestamp
    else:
        assert result['error']['code'] == 'permanent'
        assert read_state(workflow, 'source_hit') == 'candidate'
        assert row is None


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
