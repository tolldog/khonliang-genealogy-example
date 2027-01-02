"""SQLite source queue and persisted one-token-per-source pacing."""

import json
import time
import unicodedata
from contextlib import nullcontext
from pathlib import Path


MIGRATION = """
CREATE TABLE IF NOT EXISTS source_searches (
    id INTEGER PRIMARY KEY, tree TEXT NOT NULL, person_xref TEXT NOT NULL,
    task_id INTEGER REFERENCES tasks(id), source TEXT NOT NULL, query TEXT NOT NULL,
    query_key TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
    priority REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL, created_at REAL NOT NULL, started_at REAL, finished_at REAL,
    result_count INTEGER NOT NULL DEFAULT 0, error TEXT, deep_link TEXT, fit_review TEXT,
    UNIQUE(tree, person_xref, source, query_key)
);
CREATE INDEX IF NOT EXISTS source_search_ready
    ON source_searches(source, status, priority DESC, id);
CREATE TABLE IF NOT EXISTS source_search_tasks (
    search_id INTEGER NOT NULL REFERENCES source_searches(id),
    task_id INTEGER NOT NULL REFERENCES tasks(id), PRIMARY KEY(search_id, task_id)
);
CREATE TABLE IF NOT EXISTS source_hits (
    id INTEGER PRIMARY KEY, search_id INTEGER NOT NULL REFERENCES source_searches(id),
    source TEXT NOT NULL, external_id TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
    kind TEXT NOT NULL, date TEXT NOT NULL, place TEXT NOT NULL, snippet TEXT NOT NULL,
    raw TEXT, fetched_at REAL NOT NULL, dedup_key TEXT NOT NULL,
    fit_pending INTEGER NOT NULL DEFAULT 1, event_type TEXT, year INTEGER,
    persons TEXT NOT NULL DEFAULT '[]', place_id INTEGER, country TEXT, state TEXT, county TEXT,
    city TEXT, precision TEXT, lat REAL, lon REAL, radius_km REAL, match_confidence REAL,
    place_note TEXT, UNIQUE(search_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS source_hits_location ON source_hits(country, state, county);
CREATE INDEX IF NOT EXISTS source_hits_year ON source_hits(year);
CREATE TABLE IF NOT EXISTS source_pacing (
    source TEXT PRIMARY KEY, last_call REAL NOT NULL, day INTEGER NOT NULL,
    used INTEGER NOT NULL, backoff_until REAL NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO schema_version(version) VALUES (4);
"""


def _normalized(value):
    if isinstance(value, str):
        return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())
    if isinstance(value, list):
        return sorted(set(map(_normalized, value)))
    if isinstance(value, dict):
        return {k: _normalized(v) for k, v in value.items()}
    return value


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _decode(row, *fields):
    return dict(row) | {key: json.loads(row[key]) if row[key] is not None else None
                        for key in fields}


def _allowed_at(pace, connector, now):
    if not pace:
        return now
    day = int(now // 86400)
    budget = ((day + 1) * 86400 if pace['day'] == day
              and pace['used'] >= connector.daily_budget else now)
    return max(now, budget, pace['last_call'] + connector.min_interval_s, pace['backoff_until'])


class SourceStorage:
    def enqueue_source_searches(self, searches, *, now=None):
        now = time.time() if now is None else now
        ids = []
        with self._transaction(write=True) as db:
            for search in searches:
                query = search['query']
                key = _dump(_normalized({k: v for k, v in query.items() if k != 'variants'}))
                args = (search['tree'], search['person_xref'], search['source'], key)
                task = search.get('task_id')
                priority = search.get('priority', 0)
                db.execute('''INSERT INTO source_searches
                    (tree, person_xref, source, query_key, query, task_id, priority,
                     not_before, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tree, person_xref, source, query_key) DO UPDATE SET
                    priority = MAX(priority, excluded.priority),
                    task_id = COALESCE(task_id, excluded.task_id)''',
                           (*args, _dump(query), task, priority, now, now))
                if search.get('retry_terminal'):
                    db.execute('''UPDATE source_searches SET status='queued', not_before=?,
                                  attempts=0, finished_at=NULL, error=NULL
                                  WHERE tree=? AND person_xref=? AND source=? AND query_key=?
                                  AND status IN ('skipped','failed')''',
                               (now, *args))
                row = db.execute('''SELECT id, status, result_count, deep_link, error
                    FROM source_searches WHERE tree=? AND person_xref=? AND source=?
                    AND query_key=?''', args).fetchone()
                search_id = row['id']
                ids.append(search_id)
                if task is not None:
                    linked = db.execute('''INSERT OR IGNORE INTO source_search_tasks
                        VALUES (?, ?)''', (search_id, task)).rowcount
                    if linked and row['status'] in ('done', 'skipped', 'failed'):
                        self._source_note(db, task, search['source'], row, now)
        return ids

    def library_match_requests(self, library_path, volume_id):
        default = Path(self._db_path).with_name("library.db").resolve()
        with self._transaction() as db:
            return {
                row["tree"]
                for row in db.execute(
                    """SELECT DISTINCT tree, json_extract(query, '$.library_db') AS path
                        FROM source_searches WHERE source IN ('library_ia', 'library_match')
                        AND json_extract(query, '$.volume_id')=?""",
                    (volume_id,),
                )
                if (Path(row["path"]).expanduser().resolve() if row["path"] else default)
                == library_path
            }

    def recover_source_searches(self, cutoff):
        with self._transaction(write=True) as db:
            return db.execute('''UPDATE source_searches SET status='queued', started_at=NULL
                WHERE status='running' AND started_at <= ?''', (cutoff,)).rowcount

    def claim_source_search(self, connector, now, *, network):
        source = connector.name
        ready_sql = '''SELECT * FROM source_searches
            WHERE source=? AND status='queued' AND not_before<=?
            AND NOT EXISTS (SELECT 1 FROM source_searches
                            WHERE source=? AND status='running')
            ORDER BY priority DESC, id LIMIT 1'''
        args = (source, now, source)
        with self._transaction() as db:
            if db.execute(ready_sql, args).fetchone() is None:
                return None
            if network:
                pace = db.execute('SELECT * FROM source_pacing WHERE source=?',
                                  (source,)).fetchone()
                if _allowed_at(pace, connector, now) > now:
                    return None
        with self._transaction(write=True) as db:
            row = db.execute(ready_sql, args).fetchone()
            if row is None:
                return None
            if network:
                pace = db.execute('SELECT * FROM source_pacing WHERE source=?',
                                  (source,)).fetchone()
                if _allowed_at(pace, connector, now) > now:
                    return None
                day = int(now // 86400)
                used = pace['used'] + 1 if pace and pace['day'] == day else 1
                db.execute('''INSERT INTO source_pacing(source,last_call,day,used)
                    VALUES (?, ?, ?, ?) ON CONFLICT(source) DO UPDATE SET
                    last_call=excluded.last_call, day=excluded.day, used=excluded.used''',
                           (source, now, day, used))
            db.execute('''UPDATE source_searches SET status='running', started_at=?,
                attempts=attempts+1 WHERE id=?''', (now, row['id']))
            return _decode(row, 'query') | {'started_at': now, 'attempts': row['attempts'] + 1}

    @staticmethod
    def _source_cooldown(db, source, until):
        db.execute('''UPDATE source_pacing SET backoff_until=MAX(backoff_until,?)
            WHERE source=?''', (until, source))

    def retry_source_search(self, search, until, error, *, throttle=False):
        with self._transaction(write=True) as db:
            if throttle:
                self._source_cooldown(db, search['source'], until)
            db.execute('''UPDATE source_searches SET status='queued', not_before=?,
                started_at=NULL, error=? WHERE id=? AND status='running' AND started_at=?''',
                       (until, error, search['id'], search['started_at']))

    @staticmethod
    def _source_note(db, task, source, row, now):
        top = db.execute('''SELECT title,url FROM source_hits WHERE search_id=?
            ORDER BY id LIMIT 3''', (row['id'],))
        summary = f"{source}: {row['status']}, {row['result_count']} hits."
        if row['error']:
            summary += f" {row['error']}"
        if row['deep_link']:
            summary += f" Manual search: {row['deep_link']}"
        for hit in top:
            summary += f"\n- {hit['title']}: {hit['url']}"
        db.execute('''UPDATE tasks SET notes=json_insert(notes, '$[#]',
            json_object('note', ?, 'status', status, 'evidence_ids', json('[]'),
                        'created_at', strftime('%Y-%m-%dT%H:%M:%SZ', ?, 'unixepoch'))),
            updated_at=strftime('%Y-%m-%dT%H:%M:%SZ', ?, 'unixepoch') WHERE id=?''',
                   (summary, now, now, task))

    def finish_source_search(self, search, status, now, *, hits=(), storage='metadata',
                             error=None, deep_link=None, cooldown_until=None):
        with self._transaction(write=True) as db:
            if cooldown_until is not None:
                self._source_cooldown(db, search['source'], cooldown_until)
            search_id = search['id']
            updated = db.execute('''UPDATE source_searches
                SET status=?, finished_at=?, error=?, deep_link=?
                WHERE id=? AND status='running' AND started_at=?''',
                                 (status, now, error, deep_link, search_id, search['started_at']))
            if not updated.rowcount:
                return False
            for hit, normalized in hits:
                restricted = storage == 'none'
                db.execute('''INSERT OR IGNORE INTO source_hits
                    (search_id,source,external_id,url,title,kind,date,place,snippet,raw,
                     fetched_at,dedup_key,event_type,year,persons,place_id,country,state,county,
                     city,precision,lat,lon,radius_km,match_confidence,place_note)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                             ?, ?, ?, ?)''',
                           (search_id, search['source'], normalized.external_id,
                            normalized.url, hit.title, 'catalog' if restricted else hit.kind,
                            '' if restricted else normalized.precise_date or hit.date,
                            '' if restricted else hit.place,
                            hit.snippet if storage == 'full' else '',
                            _dump(hit.metadata) if storage == 'full' else None,
                            now, normalized.external_id or normalized.url,
                            normalized.event_type,
                            normalized.year, _dump(normalized.persons), normalized.place_id,
                            normalized.country, normalized.state, normalized.county,
                            normalized.city, normalized.precision, normalized.lat, normalized.lon,
                            normalized.radius_km, normalized.match_confidence,
                            normalized.place_note))
            count = db.execute('SELECT COUNT(*) FROM source_hits WHERE search_id=?',
                               (search_id,)).fetchone()[0]
            db.execute('UPDATE source_searches SET result_count=? WHERE id=?', (count, search_id))
            for link in db.execute('SELECT task_id FROM source_search_tasks WHERE search_id=?',
                                   (search_id,)):
                self._source_note(db, link[0], search['source'], dict(
                    id=search_id, status=status, result_count=count, error=error,
                    deep_link=deep_link), now)
            return True

    def save_source_fit(self, search_id, review):
        with self._transaction(write=True) as db:
            db.execute('UPDATE source_searches SET fit_review=? WHERE id=?',
                       (_dump(review), search_id))

    def source_queue_status(self, connectors, now, tree):
        result = {}
        with self._transaction() as db:
            for c in connectors.values():
                counts = dict(db.execute('''SELECT status, COUNT(*) FROM source_searches
                    WHERE tree=? AND source=? GROUP BY status''', (tree, c.name)))
                pace = db.execute('SELECT * FROM source_pacing WHERE source=?',
                                  (c.name,)).fetchone()
                next_run = db.execute('''SELECT MIN(not_before) FROM source_searches
                    WHERE tree=? AND source=? AND status='queued' ''', (tree, c.name)).fetchone()[0]
                result[c.name] = {**dict.fromkeys(
                    ('queued', 'running', 'done', 'failed', 'skipped'), 0), **counts,
                    'budget_used_today': (pace['used'] if pace
                                          and pace['day'] == int(now // 86400) else 0),
                    'daily_budget': c.daily_budget,
                    'next_run': (None if next_run is None else max(
                        next_run, _allowed_at(pace, c, now) if c.available() else now))}
        return result

    def source_results(self, tree, *, person='', task_id=0, search_id=0, limit=50):
        if not (person or task_id or search_id):
            raise ValueError('Provide person, task_id or search_id.')
        with self._transaction() as db:
            rows = db.execute('''SELECT s.* FROM source_searches s WHERE tree=:tree
                AND (:person='' OR person_xref=:person) AND (:id=0 OR s.id=:id)
                AND (:task=0 OR EXISTS (SELECT 1 FROM source_search_tasks t
                    WHERE t.search_id=s.id AND t.task_id=:task)) ORDER BY s.id DESC LIMIT :limit''',
                              dict(tree=tree, person=person, id=search_id, task=task_id,
                                   limit=limit))
            return [_decode(row, 'query', 'fit_review') | {'hits': [_decode(h, 'raw', 'persons')
                                                       for h in db.execute(
                'SELECT * FROM source_hits WHERE search_id=? ORDER BY id', (row['id'],))]}
                    for row in rows]

    def source_hit(self, tree, hit_id, *, connection=None):
        with (self._transaction() if connection is None else nullcontext(connection)) as db:
            row = db.execute('''SELECT h.*, s.person_xref FROM source_hits h
                JOIN source_searches s ON s.id=h.search_id WHERE s.tree=? AND h.id=?''',
                             (tree, hit_id)).fetchone()
            if row is None:
                raise LookupError(f'Unknown source hit: {hit_id}')
            return _decode(row, 'raw', 'persons')
