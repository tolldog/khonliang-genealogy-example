"""Plan historical archive searches and drain them independently by source."""

import asyncio
import json
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timezone
from functools import cache, cached_property
from pathlib import Path

import requests

from .external.connectors import Connector, connectors
from .external.http import PoliteClient, RateLimited, RetryableRequestError
from .external.nara import ATTRIBUTION
from .library_fetch import (
    ArchiveHTTP, DailyBudgetReached, FetchError, RightsRejected, check_rights,
    fetch_internet_archive,
)
from .library_plan import IA_SEARCH, dedupe_library, discover_job, queue_pending_matches
from .library_store import LibraryStore
from .names import given_equivalents
from .place_queries import rank_sources
from .places import coverage_overlap
from .presence import Presence
from .privacy import classify
from .source_storage import _allowed_at


log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5


def _queue_connectors():
    sources = connectors()
    # No person-search coverage: this connector is fed only by explicit volume jobs.
    sources['library_ia'] = Connector('library_ia', (), (), (1, 1928), 5000, 1,
                                      fetch=fetch_internet_archive)
    sources['library_discover'] = Connector('library_discover', (), (), (1, 1928), 5000, 1,
                                            fetch=discover_job)
    sources['library_match'] = Connector('library_match', (), (), (1, 1928), 0, 0)
    return sources


class _ArchiveDiscoveryHTTP(PoliteClient):
    def __init__(self, reserve):
        super().__init__(IA_SEARCH, 0, retry_after_floor_s=60, retry_after_cap_s=None)
        self.reserve = reserve

    def get_json(self, params):
        self.reserve()
        return super().get_json(params)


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
        self.sources = _queue_connectors() if sources is None else sources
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

    def promote(self, hit_id, note='', *, connection=None):
        transaction = self.store._transaction(write=True) if connection is None else (
            nullcontext(connection)
        )
        with transaction as db:
            hit = self.store.source_hit(self.tree, hit_id, connection=db)
            if hit['review_status'] == 'rejected':
                raise ValueError('A rejected source hit cannot be promoted.')
            citation = {'source_hit_id': hit['id'], 'search_id': hit['search_id'], 'note': note}
            citation.update({key: hit[key] for key in ('place_note', 'precision') if hit[key]})
            system = 'loc' if hit['source'] == 'loc_newspapers' else hit['source']
            if hit['source'] == 'nara':
                citation['attribution'] = ATTRIBUTION
            evidence_id = self.store.add_evidence(
                hit['kind'], hit['title'], url=hit['url'], system=system,
                external_id=hit['external_id'], date=hit['date'], place=hit['place'],
                snippet=hit['snippet'], persons=[hit['person_xref']], tree_name=self.tree,
                metadata=citation, connection=db)
            db.execute("UPDATE source_hits SET review_status='promoted' WHERE id=?", (hit_id,))
            return evidence_id


class SourceWorker:
    def __init__(self, store, *, sources=None, clock=time.time, poll_s=15, stale_s=300,
                 workflow_for=None):
        if poll_s <= 0 or stale_s <= 0:
            raise ValueError('Source queue poll and recovery intervals must be positive.')
        self.workflow_for = workflow_for
        self.store = store
        self.sources = _queue_connectors() if sources is None else sources
        self.clock = clock
        self.poll_s = poll_s
        self.stale_s = stale_s

    async def run(self):
        # Keep network calls out of the bus handler pool. Each source has one active job.
        worker_count = sum(connector.fetch is not None or connector.name == 'library_match'
                           for connector in self.sources.values())
        pool = ThreadPoolExecutor(max_workers=max(1, worker_count),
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

    def _retry(self, connector, search, error, *, retry_after=None, durable=False):
        now = self.clock()
        delay = min(86400, 60 * 2 ** min(11, search['attempts'] - 1))
        until = now + max(delay, connector.min_interval_s, retry_after or 0)
        throttle = retry_after is not None
        if not durable and search['attempts'] >= MAX_ATTEMPTS:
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
        if connector.name == 'library_ia':
            self._process_library(connector, search)
            return True
        if connector.name == 'library_discover':
            self._process_library_discover(connector, search)
            return True
        if connector.name == 'library_match':
            self._process_library_matches(connector, search)
            return True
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

    def _library_request_reservation(self, connector):
        first = True

        def reserve():
            nonlocal first
            while True:
                with self.store._transaction(write=True) as db:
                    now = self.clock()
                    if first:
                        # The job claim already consumed the first token. Record the actual
                        # start so a second request is spaced from it, not from the claim.
                        first = False
                        db.execute('UPDATE source_pacing SET last_call=? WHERE source=?',
                                   (now, connector.name))
                        return
                    pace = db.execute('SELECT * FROM source_pacing WHERE source=?',
                                      (connector.name,)).fetchone()
                    day = int(now // 86400)
                    if pace['day'] == day and pace['used'] >= connector.daily_budget:
                        raise DailyBudgetReached((day + 1) * 86400)
                    allowed = _allowed_at(pace, connector, now)
                    if allowed <= now:
                        used = pace['used'] + 1 if pace['day'] == day else 1
                        db.execute(
                            'UPDATE source_pacing SET last_call=?, day=?, used=? WHERE source=?',
                            (now, day, used, connector.name))
                        return
                time.sleep(allowed - now)

        return reserve

    def _process_library_discover(self, connector, search):
        query = search['query']
        try:
            path = query.get('library_db') or Path(self.store._db_path).with_name('library.db')
            library = LibraryStore(path)
            http = _ArchiveDiscoveryHTTP(self._library_request_reservation(connector))
            connector.fetch(library, query, http=http)
            queue_pending_matches(self.store, library, now=self.clock())
        except DailyBudgetReached as exc:
            self.store.retry_source_search(
                search, exc.until, 'Library discovery daily budget reached.')
        except RateLimited as exc:
            self._retry(connector, search, 'Internet Archive rate limited discovery.',
                        retry_after=exc.retry_after)
        except RetryableRequestError:
            self._retry(connector, search, 'Temporary Internet Archive discovery failure.')
        except Exception as exc:
            self.store.finish_source_search(
                search, 'failed', self.clock(),
                error=f'Library discovery failed ({type(exc).__name__}).')
        else:
            self.store.finish_source_search(search, 'done', self.clock())

    def _finish_catalog_duplicate(self, connector, search, library, volume_id):
        try:
            requesters = self.store.library_match_requests(library.path, volume_id)
            keeper_id = library.finalize_duplicate(volume_id, requesters)
            if keeper_id is not None:
                queue_pending_matches(self.store, library, now=self.clock())
                self.store.finish_source_search(
                    search,
                    "skipped",
                    self.clock(),
                    error=f"Duplicate scan of library volume {keeper_id}.",
                )
                return True
        except sqlite3.Error:
            self._retry(
                connector,
                search,
                "Could not schedule mention matching for the keeper.",
                durable=True,
            )
            return True
        keeper = library.volume(volume_id, resolve_duplicate=True)
        if keeper["id"] != volume_id and keeper["status"] in ("queued", "fetching", "fetched"):
            # Leave this job runnable if the scan it depends on fails to finish indexing.
            error = f"Waiting for duplicate keeper {keeper['id']} to be indexed."
            self.store.retry_source_search(search, self.clock() + 60, error)
        else:
            return False
        return True

    def _process_library(self, connector, search):
        query = search["query"]
        volume_id = query.get("volume_id")
        library = None
        try:
            path = query.get("library_db") or Path(self.store._db_path).with_name("library.db")
            library = LibraryStore(path)
            volume = library.volume(volume_id)
            if volume is None:
                raise FetchError("Unknown library volume.")
            if volume["source"] != "internet_archive":
                raise RightsRejected("Only Internet Archive items can be downloaded.")
            if volume["status"] == "duplicate":
                if self._finish_catalog_duplicate(connector, search, library, volume_id):
                    return
                library.set_status(
                    volume_id, "queued", expected_status="duplicate", duplicate_of=None, reason=None
                )
            if volume["status"] not in ("fetched", "indexed"):
                identifier = volume["external_id"]
                with requests.Session() as session:
                    http = ArchiveHTTP(session, self._library_request_reservation(connector))
                    formats, metadata = check_rights(identifier, volume["year"], http)
                    if library.prepare_download(volume_id, metadata) is not None:
                        if not self._finish_catalog_duplicate(
                            connector, search, library, volume_id
                        ):
                            self.store.retry_source_search(
                                search, self.clock() + 60, "Catalog keeper became unavailable."
                            )
                        return
                    pages = connector.fetch(identifier, http, formats=formats)
                library.add_pages(volume_id, pages)
                fetched_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
                library.set_status(volume_id, "fetched", fetched_at=fetched_at, error=None)
        except RightsRejected as exc:
            reason = str(exc)
            library.set_status(volume_id, "rejected", reason=reason, error=None)
            self.store.finish_source_search(search, "skipped", self.clock(), error=reason)
        except DailyBudgetReached as exc:
            library.set_status(volume_id, "queued", expected_status="fetching")
            self.store.retry_source_search(
                search, exc.until, "Library download daily budget reached."
            )
        except (RateLimited, RetryableRequestError) as exc:
            error = str(exc)
            self._retry(connector, search, error, retry_after=getattr(exc, "retry_after", None))
            if search["attempts"] >= MAX_ATTEMPTS:
                library.set_status(volume_id, "failed", error=f"{error} Attempts exhausted.")
            else:
                library.set_status(volume_id, "queued", expected_status="fetching")
        except Exception as exc:
            error = (
                str(exc)
                if isinstance(exc, FetchError)
                else f"Library fetch failed ({type(exc).__name__})."
            )
            self.store.finish_source_search(search, "failed", self.clock(), error=error)
            if library is not None:
                library.set_status(volume_id, "failed", error=error)
        else:
            self._process_library_matches(
                connector,
                search,
                library=library,
                extract=volume["status"] != "indexed",
                dedupe=True,
            )

    def _process_library_matches(
        self, connector, search, *, library=None, extract=False, dedupe=False
    ):
        query = search["query"]
        volume_id = query["volume_id"]
        tree = search["tree"]
        try:
            from .library_mentions import extract_and_match, match_volume

            if library is None:
                path = query.get("library_db") or Path(self.store._db_path).with_name("library.db")
                library = LibraryStore(path)
            volume = library.volume(volume_id, resolve_duplicate=True)
            extract = extract and volume is not None and volume["id"] == volume_id
            if not extract and (volume is None or volume["status"] != "indexed"):
                if volume is not None and volume["status"] in ("queued", "fetching", "fetched"):
                    self.store.retry_source_search(
                        search, self.clock() + 60, "Waiting for the library volume to be indexed."
                    )
                else:
                    self.store.finish_source_search(
                        search, "skipped", self.clock(), error="Library volume is not indexed."
                    )
                return
            volume_id = volume["id"]
            if extract or query.get("rematch") or volume_id not in library.matched_volume_ids(tree):
                if self.workflow_for is None:
                    raise LookupError("Library mention matching requires a workflow resolver.")
                workflow = self.workflow_for(tree)
                if extract:
                    extract_and_match(volume_id, workflow=workflow, store=library)
                else:
                    match_volume(workflow, library, volume_id, tree)
                matched_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
                if not library.mark_volume_matched(
                    volume_id,
                    tree,
                    matched_at,
                    index=extract,
                    coverage_revision=volume["coverage_revision"],
                ):
                    self.store.retry_source_search(
                        search, self.clock(), "Library volume or coverage changed during matching."
                    )
                    return
            if dedupe:
                dedupe_library(self.store, library, volume_id=volume_id, now=self.clock())
            else:
                queue_pending_matches(self.store, library, now=self.clock())
        except Exception as exc:
            log.exception("Library mention indexing failed for volume %s", volume_id)
            self._retry(
                connector,
                search,
                f"Library mention indexing failed ({type(exc).__name__}).",
                durable=True,
            )
        else:
            self.store.finish_source_search(search, "done", self.clock())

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
