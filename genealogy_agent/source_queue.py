"""Plan historical archive searches and drain them independently by source."""

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from functools import cache, cached_property

from .external.connectors import connectors
from .external.http import RateLimited, RetryableRequestError
from .external.nara import ATTRIBUTION
from .names import given_equivalents
from .place_queries import rank_sources
from .places import coverage_overlap
from .presence import Presence
from .privacy import classify


log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5


def _name_variants(person, surname_aliases):
    """Prefer recorded aliases over inferred given-name alternatives."""
    given = person.given_name.split()
    aliases = [f'{first or person.given_name} {surname or person.surname}'.strip()
               for first, surname in person.aliases]
    aliases.extend(f'{person.given_name} {surname}'.strip() for surname in surname_aliases()
                   if surname)
    equivalents = sorted(given_equivalents(given[0])) if given else []
    given_variants = [f'{first.capitalize()} {person.surname}'.strip() for first in equivalents]
    seen = {person.full_name.casefold()}
    variants = []
    for candidate in aliases + given_variants:
        if candidate and candidate.casefold() not in seen:
            seen.add(candidate.casefold())
            variants.append(candidate)
            if len(variants) == 3:
                break
    return variants


class SourceQueue:
    def __init__(self, workflow, *, sources=None, clock=time.time):
        self.workflow = workflow
        self.store = workflow.store
        self.tree = workflow.tree_name
        self.sources = connectors() if sources is None else sources
        self.clock = clock

    @cached_property
    def _recorded_surnames(self):
        return getattr(self.store.verification_overlay(self.tree), 'name_variants', {})

    def _task(self, task_id):
        with self.store._transaction() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=? AND tree_name=?',
                             (task_id, self.tree)).fetchone()
        if row is None:
            raise LookupError(f'Unknown research task: {task_id}')
        return row

    def plan_searches(self, person_xref='', *, task_id=0, sources=None):
        task = self._task(task_id) if task_id else None
        if task is not None:
            if person_xref and person_xref != task['person_xref']:
                raise ValueError('Person does not match the research task.')
            person_xref = task['person_xref']
        person = self.workflow.tree.persons.get(person_xref)
        if person is None:
            raise LookupError(f'Unknown person: {person_xref}')
        selected = self.sources if sources is None else dict.fromkeys(sources)
        if unknown := selected.keys() - self.sources.keys():
            raise ValueError(f"Unknown sources: {', '.join(sorted(unknown))}")
        birth, death = person.birth_year, person.death_year
        if not (person.given_name or person.surname):
            return []
        today = date(self.workflow.planner.current_year, 12, 31)
        if not (birth or death) or classify(person, self.workflow.tree, today=today) != 'public':
            return []  # Never send private subjects, or search with no usable date window.
        variants = _name_variants(person, lambda: self._recorded_surnames.get(person.xref, ()))
        events = self._search_presences(person.xref, today)
        coverages = {name: self.sources[name].coverage for name in selected}
        fits = {name for name, _, _ in rank_sources(events, coverages)} if events else set(selected)
        jobs = []
        for source in selected:
            connector = self.sources[source]
            if source not in fits:
                continue
            for kind in connector.record_types:
                if kind == 'military' and birth and death and death - birth < 16:
                    continue
                grouped = {}
                entries = tuple(c for c in coverages[source] if kind in c.record_types)
                wide = kind in {'newspaper', 'book', 'book_text', 'catalog', 'military', 'census'}
                for presence in events or (None,):
                    if kind == 'grave' and (
                        presence is None or presence.event_type not in {'death', 'burial'}
                    ):
                        continue
                    year = (presence.start_year if presence else None) or birth or death
                    if wide:
                        start = birth or year - 75
                        end = death + 5 if death else year + 95
                    else:
                        start = year - 5
                        end = ((presence.end_year or year) if presence else year) + 5
                    if presence is None:
                        for entry in entries:
                            if entry.country == '*' and entry.density:
                                lo = max(start, entry.start_year or start)
                                hi = min(end, entry.end_year or end)
                                if lo <= hi:
                                    grouped['', '', lo, hi] = None
                        continue
                    window = replace(presence, start_year=start, end_year=end)
                    for entry in entries:
                        if not entry.density or not coverage_overlap(entry, presence):
                            continue
                        if overlap := coverage_overlap(entry, window):
                            lo, hi, _ = overlap
                            place = presence.place
                            label = place.raw if presence.basis == 'direct' else ', '.join(
                                p for p in (place.locality, place.admin2, place.admin1,
                                            place.country) if p
                            )
                            grouped[label, place.country, lo, hi] = None
                for place, country, start, end in grouped:
                    query = dict(names=[person.full_name], variants=variants, place=place,
                                 country=country, year_from=start, year_to=end, record_type=kind)
                    priority = task['priority'] if task is not None else 0
                    base = dict(tree=self.tree, person_xref=person.xref, task_id=task_id or None,
                                source=source, priority=priority,
                                retry_terminal=connector.available())
                    jobs.append(base | {'query': query})
                    if connector.fetch is not None:
                        jobs.extend(base | {'query': query | {'variant': variant}}
                                    for variant in variants)
        return jobs

    def _search_presences(self, xref, today):
        tree = self.workflow.tree

        @cache
        def public(ref):
            relative = tree.persons.get(ref)
            return relative is not None and classify(relative, tree, today=today) == 'public'

        result = []
        for row in self.workflow.probable_locations(xref):
            if not row['country']:
                continue
            if row['basis'] != 'direct':
                # Interpolation and migration windows do not identify all contributors.
                if row['basis'] not in {'relative', 'child_birth', 'spouse', 'parent', 'sibling'}:
                    continue
                if not all(public(ref) for ref in row['source_ref'].split(',')):
                    continue
            result.append(Presence.from_row(row))
        return result

    def enqueue(self, person_xref='', *, task_id=0, sources=None, kinds=None, limit=25):
        if not (person_xref or task_id):
            return self.plan_for_tasks(kinds=kinds, limit=limit, sources=sources)
        jobs = self.plan_searches(person_xref, task_id=task_id, sources=sources)
        return self.store.enqueue_source_searches(jobs, now=self.clock())

    def plan_for_tasks(self, *, kinds=None, limit=25, sources=None):
        if limit < 0:
            raise ValueError('limit must be nonnegative.')
        with self.store._transaction() as db:
            tasks = db.execute('''SELECT id, person_xref FROM tasks
                WHERE tree_name=? AND status='open'
                AND (? IS NULL OR kind IN (SELECT value FROM json_each(?)))
                ORDER BY COALESCE(json_extract(details, '$.confidence_score'),
                    json_extract(details, '$.score'),
                    json_extract(details, '$.metadata.confidence_score'), 0),
                    priority DESC, id LIMIT ?''',
                               (self.tree, None if kinds is None else 1,
                                json.dumps(kinds), limit)).fetchall()
        jobs = [job for task in tasks if task['person_xref'] in self.workflow.tree.persons
                for job in self.plan_searches(task_id=task['id'], sources=sources)]
        return self.store.enqueue_source_searches(jobs, now=self.clock())

    def status(self):
        return self.store.source_queue_status(self.sources, self.clock(), self.tree)

    def hits(self, *, person='', task_id=0, search_id=0, limit=50):
        return self.store.source_results(self.tree, person=person, task_id=task_id,
                                         search_id=search_id, limit=limit)

    def promote(self, hit_id, note=''):
        hit = self.store.source_hit(self.tree, hit_id)
        citation = dict(source_hit_id=hit['id'], search_id=hit['search_id'], note=note)
        citation.update({key: hit[key] for key in ('place_note', 'precision') if hit[key]})
        system = 'loc' if hit['source'] == 'loc_newspapers' else hit['source']
        if hit['source'] == 'nara':
            citation['attribution'] = ATTRIBUTION
        return self.store.add_evidence(
            hit['kind'], hit['title'], url=hit['url'], system=system,
            external_id=hit['external_id'], date=hit['date'], place=hit['place'],
            snippet=hit['snippet'], persons=[hit['person_xref']], tree_name=self.tree,
            metadata=citation)


class SourceWorker:
    def __init__(self, store, *, sources=None, clock=time.time, poll_s=15, stale_s=300,
                 workflow_for=None):
        if poll_s <= 0 or stale_s <= 0:
            raise ValueError('Source queue poll and recovery intervals must be positive.')
        self.workflow_for = workflow_for
        self.store = store
        self.sources = connectors() if sources is None else sources
        self.clock = clock
        self.poll_s = poll_s
        self.stale_s = stale_s

    async def run(self):
        # Keep network calls out of the bus handler pool. Each source has one active job.
        network_count = sum(connector.fetch is not None for connector in self.sources.values())
        pool = ThreadPoolExecutor(max_workers=max(1, network_count),
                                  thread_name_prefix='source-queue')
        tasks = [asyncio.create_task(self._run_source(connector, pool))
                 for connector in self.sources.values()]
        tasks.append(asyncio.create_task(self._recover()))
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            pool.shutdown(wait=False, cancel_futures=True)

    async def _recover(self):
        while True:
            try:
                await asyncio.to_thread(self.store.recover_source_searches,
                                        self.clock() - self.stale_s)
            except Exception:
                log.exception('Source queue stale-search recovery failed')
            await asyncio.sleep(self.stale_s)

    async def _run_source(self, connector, pool):
        while True:
            try:
                if await self.process_one(connector, pool=pool):
                    continue
            except Exception:
                log.exception('Source %s loop error', connector.name)
            await asyncio.sleep(self.poll_s)

    async def process_one(self, connector, *, pool=None):
        return await asyncio.get_running_loop().run_in_executor(pool, self._process, connector)

    def _retry(self, connector, search, error, *, retry_after=None):
        now = self.clock()
        delay = min(86400, 60 * 2 ** min(11, search['attempts'] - 1))
        until = now + max(delay, connector.min_interval_s, retry_after or 0)
        throttle = retry_after is not None
        if search['attempts'] >= MAX_ATTEMPTS:
            self.store.finish_source_search(
                search, 'failed', now, error=f'{error} Attempts exhausted.',
                cooldown_until=until if throttle else None)
        else:
            self.store.retry_source_search(search, until, error, throttle=throttle)

    def _process(self, connector):
        network = connector.available()
        search = self.store.claim_source_search(connector, self.clock(), network=network)
        if search is None:
            return False
        query = search['query']
        if not network:
            self.store.finish_source_search(search, 'skipped', self.clock(),
                                            error=connector.unavailable_reason(),
                                            deep_link=connector.deep_link(query))
            return True
        try:
            hits = connector.search(query)
            with self.store.place_session() as normalize:
                records = [(hit, connector.normalize(hit, normalize_place=normalize))
                           for hit in hits]
        except RateLimited as exc:
            self._retry(connector, search, 'Provider rate limited the search.',
                        retry_after=exc.retry_after)
        except RetryableRequestError:
            self._retry(connector, search, 'Temporary provider request failure.')
        except Exception as exc:
            # Do not persist provider exceptions: they can include queries or credentials.
            self.store.finish_source_search(search, 'failed', self.clock(),
                                            error=f'Source search failed ({type(exc).__name__}).')
        else:
            finished = self.store.finish_source_search(search, 'done', self.clock(), hits=records,
                                                       storage=connector.storage)
            if finished and records and self.workflow_for is not None:
                self.on_hits(search, self.store.source_results(
                    search['tree'], search_id=search['id'])[0]['hits'])
        return True

    def on_hits(self, search, hits):
        """Post-commit fit hook; task notes and pending markers already persist atomically."""
        if not hits or self.workflow_for is None:
            return
        try:
            workflow = self.workflow_for(search['tree'])
        except LookupError:
            return
        candidates = []
        for hit in hits:
            names = [person for person in hit['persons']
                     if person['role'] not in {'author', 'creator'}]
            candidate = hit.copy()
            if names:
                candidate['name'] = names[0]['name']
                candidate['relatives'] = names[1:]
            candidates.append(candidate)
        try:
            review = workflow.judge_person_fit(
                xref=search['person_xref'], sources=(), external_hits=candidates,
                max_candidates=25, votes=1, record=False)
        except Exception as exc:
            log.warning('Source fit review deferred (%s)', type(exc).__name__)
        else:
            self.store.save_source_fit(search['id'], review)
