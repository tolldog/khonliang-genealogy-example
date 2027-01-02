"""Publish owner proposals and apply Store verdicts without touching the GEDCOM."""

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from hashlib import sha256
from itertools import combinations
from math import isfinite

from .evidence_store import _now
from .privacy import classify
from .source_queue import SourceQueue

OWNER = "genealogy-primary"
log = logging.getLogger(__name__)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}\Z")
_ACTIONS = ["confirm", "reject", "defer"]
_EDIT_SCHEMA = {
    "type": "object",
    "properties": {"proposed": {"type": "string", "minLength": 1}},
    "required": ["proposed"],
    "additionalProperties": False,
}
_TRANSITIONS = {
    "source_hit": ("promoted", "rejected"),
    "mention_match": ("promoted", "rejected"),
    "record_cluster": ("confirmed", "rejected"),
    "assertion": ("confirmed", "refuted"),
    "correction": ("approved", "rejected"),
    "fit_judgment": ("confirmed", "rejected"),
}
_OPEN = {"assertion": ("proposed", "supported", "needs_review"), "correction": ("open",)}
_QUERIES = {
    "source_hit": ("""SELECT h.*, s.person_xref FROM source_hits h JOIN source_searches s
                   ON s.id=h.search_id WHERE s.tree=?""", "h.id", "h.review_status='candidate'"),
    "mention_match": ("""SELECT mm.*, m.volume_id, m.page_no, m.given, m.surname, m.snippet,
                      v.title, v.year, v.url, v.status AS volume_status,
                      v.indexed_at, v.discovered_at, p.id AS page_id,
                      vm.matched_at FROM mention_matches mm JOIN mentions m ON m.id=mm.mention_id
                      JOIN volumes v ON v.id=m.volume_id
                      LEFT JOIN pages p ON p.volume_id=m.volume_id AND p.page_no=m.page_no
                      LEFT JOIN volume_matches vm ON vm.volume_id=v.id AND vm.tree=mm.tree
                      WHERE mm.tree=?""", "mm.mention_id=? AND mm.xref=?",
                      "mm.status='candidate' AND v.status<>'duplicate'"),
    "record_cluster": ("SELECT * FROM record_clusters WHERE tree=? AND mode='identity'", "id",
                       "json_array_length(members)>1"),
    "assertion": ("SELECT * FROM assertions WHERE tree_name=?", "id",
                  "status IN ('proposed','supported','needs_review')"),
    "correction": ("SELECT * FROM corrections WHERE tree_name=?", "id", "status='open'"),
    "fit_judgment": ("""SELECT f.*, t.person_xref, t.title FROM review_fit_proposals f
                     JOIN tasks t ON t.id=f.task_id WHERE t.tree_name=?""",
                     "f.task_id=? AND f.candidate_key=?", "f.status='candidate'"),
}


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _key(value):
    return sha256(_dump(value).encode()).hexdigest()


def tree_token(tree):
    return tree if re.fullmatch(r"[A-Za-z0-9._-]{1,40}", tree) else f":{_key(tree)[:32]}"


def _address(item_id):
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
        raise ValueError("Invalid review item ID.")
    parts = item_id.split(":")
    if len(parts) < 4 or parts[0] != OWNER or parts[-2] not in _QUERIES:
        raise ValueError("Unknown review item owner or kind.")
    return ":".join(parts[1:-2]), parts[-2]


def verdict_tree(item_id, trees):
    token, _ = _address(item_id)
    return next((tree for tree in trees if tree_token(tree) == token), None)


def _epoch(value):
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0, int(parsed.timestamp()))


def _sources(*values):
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and (
        value.startswith(("http://", "https://", "artifact_", "blob_"))
    )))


def _evidence(db, ids):
    sources = []
    for evidence_id in ids:
        row = db.execute("SELECT url, metadata FROM evidence WHERE id=?", (evidence_id,)).fetchone()
        if row:
            metadata = json.loads(row["metadata"])
            sources.extend(_sources(row["url"], metadata.get("blob_id"), metadata.get("artifact_id")))
    return sources


def _pick(row, *keys):
    return {key: row[key] for key in keys}


def _source_people(row):
    return [person for person in json.loads(row["persons"]) if isinstance(person, dict)]


def _matched_person(person):
    # Catalog authors and creators aren't evidence that the target occurs in the record.
    return person.get("xref") or (
        person.get("role") not in ("author", "creator") and person.get("name")
    )


def _usable_source_hit(row, minimum):
    return (row["match_confidence"] or 0) >= minimum and (
        row["date"].strip() or row["year"] or row["place"].strip() or row["place_id"]
        or row["city"] or row["county"] or row["state"]
        or any(_matched_person(person) for person in _source_people(row))
    )


def _source_hit(db, row):
    fields = _pick(row, "person_xref", "source", "external_id", "title", "kind", "date", "place",
                   "snippet", "url", "search_id", "match_confidence", "place_note", "precision",
                   "year", "place_id", "country", "state", "county", "city")
    fields["status"] = row["review_status"]
    raw = json.loads(row["raw"] or "null")
    raw = raw if isinstance(raw, dict) else {}
    sources = _sources(row["url"], raw.get("blob_id"), raw.get("artifact_id"))
    people = _source_people(row)
    fields["persons"] = people
    refs = [row["person_xref"], *(person.get("xref") for person in people)]
    source_name = raw.get("source_name")
    source = source_name.strip() if isinstance(source_name, str) else ""
    source = source or row["source"]
    identifier = row["external_id"] or row["url"]
    title = next((value.strip() for value in (row["title"], raw.get("title"))
                  if isinstance(value, str) and value.strip()
                  and value.strip() != identifier), f"{source}: {identifier}")
    date = row["date"].strip() or row["year"]
    place = row["place"].strip() or ", ".join(filter(None, (
        row["city"], row["county"], row["state"], row["country"],
    )))
    names = ", ".join(dict.fromkeys(
        person.get("name") or person["xref"] for person in people if _matched_person(person)
    ))
    snippet = raw.get("snippet")
    snippet = " ".join((row["snippet"] or (snippet if isinstance(snippet, str) else "")).split())
    if len(snippet) > 240:
        snippet = snippet[:239].rstrip() + "…"
    details = [f"Source: {source}."]
    if date:
        details.append(f"Date: {date}.")
    if place:
        details.append(f"Place: {place}.")
    if names:
        details.append(f"People in record: {names}.")
    if snippet:
        details.append(f"Excerpt: {snippet}")
    return fields, refs, sources, (
        row["match_confidence"], row["fetched_at"], title,
        f'Is this {row["kind"]} about the target? ' + " ".join(details),
    )


def _mention_match(db, row):
    fields = _pick(row, "mention_id", "xref", "status", "score", "volume_id", "page_id", "page_no",
                   "given", "surname", "snippet", "title", "year", "url", "volume_status")
    fields["reasons"] = json.loads(row["reasons"] or "[]")
    return fields, [row["xref"]], _sources(row["url"]), (
        row["score"], row["matched_at"] or row["indexed_at"] or row["discovered_at"], row["title"],
        (f'Is {row["given"] or ""} {row["surname"] or ""} on page {row["page_no"]} '
         f'of this volume ({row["year"] or "undated"}) the target? {row["snippet"] or ""}'),
    )


def _record_cluster(db, row):
    members = json.loads(row["members"])
    fields = _pick(row, "snapshot_hash", "scope_key", "confidence")
    fields.update(members=members, status="candidate")
    refs = list(dict.fromkeys(xref for member in members for xref in (
        [member["ref"]] if member["kind"] == "tree_person" else
        [*member.get("linked_xrefs", []), *(member.get("xrefs") or [None])]
    )))
    sources = _sources(*(member.get("url") for member in members), *_evidence(db, [
        int(member["ref"].removeprefix("evidence:")) for member in members
        if member["kind"] == "evidence" and str(member["ref"]).removeprefix("evidence:").isdigit()
    ]))
    labels = [member.get("title") or member["ref"] for member in members]
    return fields, refs, sources, (
        row["confidence"], row["created_at"], "Same-person record cluster",
        "Do these observations belong to one person? " + "; ".join(labels),
    )


def _assertion(db, row):
    ids = [link[0] for link in db.execute("SELECT evidence_id FROM assertion_evidence "
                                         "WHERE assertion_id=? ORDER BY evidence_id", (row["id"],))]
    fields = _pick(row, "subject", "predicate", "obj", "status", "confidence", "source", "note")
    fields["evidence_ids"] = ids
    refs = [row["subject"]]
    if row["predicate"] in {"same_as", "child_of", "spouse_of"}:
        refs.append(row["obj"])
    return fields, refs, _sources(*_evidence(db, ids)), (
        row["confidence"], row["created_at"], f'Assertion: {row["predicate"]}',
        f'{row["subject"]} {row["predicate"]} {row["obj"]}. {row["note"]}',
    )


def _correction(db, row):
    fields = _pick(row, "person_xref", "field", "current", "proposed", "rationale", "status", "note")
    fields["evidence_ids"] = json.loads(row["evidence_ids"])
    return fields, [row["person_xref"]], _sources(*_evidence(db, fields["evidence_ids"])), (
        0.5, row["created_at"], f'Ancestry correction: {row["field"]}',
        f'Change {row["current"]!r} to {row["proposed"]!r} by hand? {row["rationale"]}',
    )


def _fit_judgment(db, row):
    candidate = json.loads(row["candidate"])
    record = candidate["record"]
    refs = [row["person_xref"]]
    target_privacy = candidate.pop("target_privacy", None)
    if candidate["source"] == "tree":
        refs.append((record.get("tree"), record.get("xref")))
    if (candidate["source"] != "tree" or record.get("privacy") != "public"
            or target_privacy != "public"):
        refs.append(None)
    if candidate["source"] == "evidence":
        refs.extend((link["tree_name"], link["person_xref"])
                    for link in record.get("person_links", []))
    metadata = record.get("metadata") or {}
    sources = _sources(record.get("url"), record.get("blob_id"), record.get("artifact_id"),
                       metadata.get("blob_id"), metadata.get("artifact_id"))
    record_view = {key: record[key] for key in (
        "name", "xref", "tree", "kind", "date", "place", "birth_date", "birth_place",
        "death_date", "death_place", "url",
    ) if key in record}
    fields = _pick(row, "task_id", "person_xref", "status") | {
        "judgment": candidate | {"record": record_view},
    }
    return fields, refs, sources, (
        candidate["score"], row["created_at"], f'Judged match: {record.get("name") or "record"}',
        (f'Is this the same person? Automated fit: {candidate["fit"]}. '
         f'{row["title"]}. {record.get("birth_date") or record.get("date") or ""}'),
    )


_BUILDERS = dict(zip(_QUERIES, (
    _source_hit, _mention_match, _record_cluster, _assertion, _correction, _fit_judgment,
)))


def _locator(kind, row):
    if kind == "mention_match":
        return [row["mention_id"], row["xref"]]
    if kind == "fit_judgment":
        return [row["task_id"], row["candidate_key"]]
    return [row["id"]]


def _item_id(workflow, kind, identity):
    return f"{OWNER}:{tree_token(workflow.tree_name)}:{kind}:{identity}"


def _item(workflow, db, kind, row):
    fields, refs, sources, (confidence, created, title, summary) = _BUILDERS[kind](db, row)
    locator = _locator(kind, row)
    identity = locator[0] if len(locator) == 1 else _key(locator)
    if kind == "record_cluster":
        identity = _key([row["scope_key"], sorted(member["id"] for member in fields["members"])])
    item_id = _item_id(workflow, kind, identity)
    people = []
    public = bool(refs)
    for ref in dict.fromkeys(refs):
        tree_name, xref = ref if isinstance(ref, tuple) else (workflow.tree_name, ref)
        tree = workflow.tree if tree_name == workflow.tree_name else (
            workflow.forest.get_tree(tree_name) if workflow.forest and tree_name else None
        )
        person = tree.persons.get(xref) if tree else None
        if person is None:
            public = False
        else:
            people.append(person)
            public = public and classify(person, tree) == "public"
    privacy = "public" if public else "private"
    fields.update(privacy=privacy, sources=sources, people=[
        {"xref": p.xref, "name": p.full_name, "birth": p.birth_date, "death": p.death_date}
        for p in people
    ])
    labels = "; ".join(f'{p["name"]} ({p["birth"] or "?"}–{p["death"] or "?"})'
                       for p in fields["people"])
    item = {
        "item_id": item_id, "owner_agent": OWNER, "kind": kind, "title": (title or "").strip() or kind,
        "confidence": max(0.0, min(1.0, float(confidence or 0))), "status": "pending",
        "summary": f"{labels}: {summary}" if labels else summary, "fields": fields,
        "sources": sources, "actions": _ACTIONS, "created_at": _epoch(created), "sensitivity": privacy,
    }
    if kind == "correction":
        item.update(actions=[*_ACTIONS, "edit"], field_schema=_EDIT_SCHEMA)
    return item


def capture_fit_review(workflow, task, candidates):
    """Keep the actual candidate behind a fit judgment, not the opaque model cache key."""
    with workflow.store._transaction(write=True) as db:
        db.executemany("""INSERT INTO review_fit_proposals (task_id,candidate_key,candidate,created_at)
                       VALUES (?,?,?,?) ON CONFLICT (task_id,candidate_key) DO UPDATE
                       SET candidate=excluded.candidate WHERE status='candidate'""", (
            (task["id"], candidate["key"], _dump(candidate), task["created_at"])
            for candidate in candidates if candidate["fit"] not in {"unavailable", "unparsed"}
        ))


def _store(workflow, kind):
    return workflow.library_store() if kind == "mention_match" else workflow.store


def _publication(db, item_id):
    return db.execute("SELECT * FROM review_publications WHERE item_id=?", (item_id,)).fetchone()


def _source_transition_version(db, published):
    # A human defer can advance the Store version without changing the overlay hit.
    verdict = db.execute("""SELECT previous FROM review_verdicts
                            WHERE item_id=? AND reverses IS NULL ORDER BY rowid DESC LIMIT 1""",
                         (published["item_id"],)).fetchone()
    decided = json.loads(verdict["previous"])["version"] + 1 if verdict else 0
    return max(published["version"], published["reopen_version"] or 0, decided)


def _pending(workflow, kinds, limit):
    changed, unchanged = [], []
    for kind in kinds:
        query, _, pending = _QUERIES[kind]
        with _store(workflow, kind)._transaction() as db:
            for row in db.execute(f"{query} AND ({pending})", (workflow.tree_name,)):
                withdraw = kind == "source_hit" and not _usable_source_hit(
                    row, workflow._source_hit_min_confidence,
                )
                if withdraw:
                    published = _publication(db, _item_id(workflow, kind, row["id"]))
                    if not published or published["owner_status"] == "withdrawn":
                        continue
                item = _item(workflow, db, kind, row)
                if not withdraw:
                    published = _publication(db, item["item_id"])
                if published:
                    if kind == "record_cluster" and published["owner_status"] != "candidate":
                        continue
                    item["created_at"] = published["created_at"]
                if withdraw:
                    item["status"] = "rejected"
                    item["summary"] += " — withdrawn by owner: below publish threshold"
                fingerprint = _key(item)
                if withdraw or (kind == "source_hit" and published
                                and published["owner_status"] == "withdrawn"):
                    item["expected_version"] = _source_transition_version(db, published)
                entry = (item, _locator(kind, row), published, fingerprint)
                if ("expected_version" in item or published is None
                        or published["reopen_version"] is not None
                        or published["fingerprint"] != fingerprint):
                    changed.append(entry)
                    if len(changed) == limit:
                        return changed
                elif len(unchanged) < limit:
                    unchanged.append(entry)
    return (changed + unchanged)[:limit]


def _save_publications(workflow, entries, result, *, reopened=False):
    by_id = {state["item_id"]: state for state in result}
    for kind in dict.fromkeys(item["kind"] for item, *_ in entries):
        with _store(workflow, kind)._transaction(write=True) as db:
            for item, locator, published, fingerprint in entries:
                if item["kind"] != kind:
                    continue
                state = by_id[item["item_id"]]
                db.execute("""INSERT INTO review_publications
                              (item_id, locator, version, created_at, fingerprint, proposal_version,
                               owner_status)
                              VALUES (?,?,?,?,?,?,?) ON CONFLICT (item_id) DO UPDATE SET
                              locator=excluded.locator, version=excluded.version,
                              owner_status=CASE WHEN ? THEN excluded.owner_status
                                                ELSE review_publications.owner_status END,
                              fingerprint=excluded.fingerprint, proposal_version=CASE
                                WHEN excluded.fingerprint<>review_publications.fingerprint OR ?
                                THEN excluded.proposal_version
                                ELSE review_publications.proposal_version END
                              WHERE excluded.version>=review_publications.version""",
                           (state["item_id"], _dump(locator), state["version"], item["created_at"],
                            fingerprint, state["version"],
                            "withdrawn" if item["status"] == "rejected" else "candidate",
                            kind == "source_hit", reopened))
                if (published and published["reopen_version"] is not None
                        and (reopened or state["status"] == "pending"
                             or item["status"] == "rejected")):
                    db.execute("""UPDATE review_publications SET reopen_version=NULL
                                  WHERE item_id=? AND reopen_version=?""",
                               (state["item_id"], published["reopen_version"]))


def _record_store_version(workflow, kind, item_id, version):
    # The failed batch did not publish a proposal. Preserve its fingerprint and proposal version.
    with _store(workflow, kind)._transaction(write=True) as db:
        db.execute("UPDATE review_publications SET version=? WHERE item_id=? AND version<?",
                   (version, item_id, version))


async def _publish_batch(workflow, publish, items):
    retried = set()
    while True:
        result = await publish(items)
        if result.get("items") is not None or result.get("error", {}).get("code") != "stale":
            return result
        current = result.get("current") or {}
        item_id, version = current.get("item_id"), current.get("version")
        if type(version) is not int or version < 1:
            return result
        for index, item in enumerate(items):
            if (item["item_id"] == item_id and item["kind"] == current.get("kind")
                    and item["owner_agent"] == current.get("owner_agent")):
                break
        else:
            return result
        await asyncio.to_thread(_record_store_version, workflow, item["kind"], item_id, version)
        if (item["kind"] != "source_hit" or item_id in retried
                or version <= item.get("expected_version", version)):
            return result
        # A Store conflict rolls back the entire batch. Update only the conflicting CAS,
        # at most once per item; unrelated versioned entries keep their original guard.
        retried.add(item_id)
        items[index] = item | {"expected_version": version}


async def publish_pending(workflow, publish, kinds=None, limit=100):
    """Push pending owner proposals through the injected Store skill call."""
    kinds = tuple(dict.fromkeys(_QUERIES if kinds is None else kinds))
    if set(kinds) - _QUERIES.keys():
        raise ValueError("Unknown review kind.")
    if type(limit) is not int or limit < 0:
        raise ValueError("Review limit must be a nonnegative integer.")
    entries = await asyncio.to_thread(_pending, workflow, kinds, limit) if limit else []
    published = []
    for index in range(0, len(entries), 100):
        batch = entries[index:index + 100]
        result = await _publish_batch(workflow, publish, [item for item, *_ in batch])
        states = result.get("items")
        if states is None:
            return result
        await asyncio.to_thread(_save_publications, workflow, batch, states)
        by_id = {state["item_id"]: state for state in states}
        for entry in batch:
            item, _, saved, _ = entry
            state = by_id[item["item_id"]]
            if "expected_version" not in item and (
                state["status"] == "needs_review"
                or (saved and saved["reopen_version"] == state["version"]
                    and state["status"] != "pending")
            ):
                result = await _publish_batch(workflow, publish, [
                    item | {"expected_version": state["version"]},
                ])
                if "items" not in result:
                    return result
                await asyncio.to_thread(_save_publications, workflow, [entry], result["items"],
                                        reopened=True)
                state = result["items"][0]
            published.append(state)
    return {"items": published}


class _Stale(Exception):
    pass


def error(code, message):
    return {"applied": False, "error": {"code": code, "message": message}}


def _current(workflow, db, kind, item_id, saved):
    query, key, _ = _QUERIES[kind]
    condition = key if "?" in key else f"{key}=?"
    row = db.execute(f"{query} AND {condition}",
                     (workflow.tree_name, *json.loads(saved["locator"]))).fetchone()
    if row is None:
        raise _Stale("The underlying proposal no longer exists.")
    item = _item(workflow, db, kind, row)
    if item["item_id"] != item_id:
        raise _Stale("The underlying proposal was replaced.")
    if kind == "record_cluster":
        item["fields"]["status"] = saved["owner_status"]
    return item, row


def _apply(workflow, db, kind, item, row, action, edited, note):
    item_id = item["item_id"]
    old = item["fields"]["status"]
    if action == "defer":
        return {}
    if action == "edit":
        db.execute("UPDATE corrections SET proposed=?, updated_at=? WHERE id=?",
                   (edited["proposed"], _now(), row["id"]))
        return {}
    status = _TRANSITIONS[kind][action == "reject"]
    if kind == "source_hit":
        if action == "confirm":
            SourceQueue(workflow).promote(row["id"], note, connection=db)
        else:
            db.execute("UPDATE source_hits SET review_status=? WHERE id=?", (status, row["id"]))
    elif kind == "mention_match":
        if not workflow.library_store().set_match_status(
            row["mention_id"], workflow.tree_name, row["xref"], status, expected_status=old,
            connection=db,
        ):
            raise _Stale("The mention match was already decided.")
    elif kind == "record_cluster":
        refs = sorted({member["ref"] for member in item["fields"]["members"]})
        assertions = [
            workflow.store.add_assertion(
                a, "same_as", b, confidence=item["confidence"],
                status="refuted" if action == "reject" else "confirmed",
                source=item_id, note=note, tree_name=workflow.tree_name, connection=db,
            ) for a, b in combinations(refs, 2)
        ]
        db.execute("UPDATE review_publications SET owner_status=? WHERE item_id=?",
                   (status, item_id))
        return {"assertions": [
            [assertion_id, db.execute("SELECT updated_at FROM assertions WHERE id=?",
                                      (assertion_id,)).fetchone()[0]]
            for assertion_id in assertions
        ]}
    elif kind == "assertion":
        workflow.store.set_assertion_status(
            row["id"], status, note, workflow.tree_name, connection=db,
        )
    elif kind == "correction":
        workflow.store.set_correction_status(
            row["id"], status, note, workflow.tree_name, connection=db,
        )
    else:
        db.execute("UPDATE review_fit_proposals SET status=? WHERE task_id=? AND candidate_key=?",
                   (status, row["task_id"], row["candidate_key"]))
    return {}


def _ledger(db, verdict, kind, *, result, reverses=None):
    db.execute("""INSERT INTO review_verdicts
                  (verdict_id,item_id,kind,action,edited_fields,note,reviewer,decided_at,applied_at,
                   result,previous,reverses) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (
        verdict["verdict_id"], verdict["item_id"], kind, verdict["action"],
        _dump(verdict["edited_fields"]), verdict["note"], verdict["reviewer"],
        verdict["decided_at"], int(time.time()), _dump(result), _dump(verdict["previous"]), reverses,
    ))


def _checked_verdict(verdict):
    if not isinstance(verdict, dict) or verdict.get("owner_agent") != OWNER:
        raise ValueError("Verdict must address genealogy-primary.")
    token, kind = _address(verdict.get("item_id"))
    if not all(isinstance(verdict.get(key), str) for key in ("verdict_id", "note", "reviewer")):
        raise ValueError("Invalid verdict ID, note or reviewer.")
    decided_at = verdict.get("decided_at")
    if (not verdict["verdict_id"] or type(decided_at) not in (int, float)
            or (type(decided_at) is float and not isfinite(decided_at)) or decided_at < 0):
        raise ValueError("Invalid verdict ID or decision time.")
    action, edited = verdict.get("action"), verdict.get("edited_fields")
    if action not in _ACTIONS and not (kind == "correction" and action == "edit"):
        raise ValueError("This action is not offered for the review kind.")
    if not isinstance(edited, dict) or (action != "edit" and edited):
        raise ValueError("Unexpected edited fields.")
    if action == "edit" and (edited.keys() != _EDIT_SCHEMA["properties"].keys()
                             or not isinstance(edited["proposed"], str)
                             or len(edited["proposed"]) < _EDIT_SCHEMA["properties"]["proposed"][
                                 "minLength"
                             ]):
        raise ValueError("A correction edit requires a nonempty proposed value.")
    previous = verdict.get("previous")
    version = verdict.get("expected_version")
    status = verdict.get("expected_status")
    if (type(version) is not int or version < 1 or not isinstance(previous, dict)
            or previous.get("version") != version or previous.get("status") != status
            or status not in ("pending", "deferred") or not isinstance(previous.get("fields"), dict)
            or type(previous.get("confidence")) not in (int, float)):
        raise ValueError("Invalid previous Store snapshot.")
    return token, kind


def apply_verdict(workflow, verdict):
    try:
        token, kind = _checked_verdict(verdict)
        if token != tree_token(workflow.tree_name):
            raise ValueError("Verdict addresses a different tree.")
        item_id = verdict["item_id"]
        with _store(workflow, kind)._transaction(write=True) as db:
            if db.execute("SELECT 1 FROM review_verdicts WHERE verdict_id=?",
                          (verdict["verdict_id"],)).fetchone():
                return {"applied": True}
            saved = _publication(db, item_id)
            if saved is None:
                return error("unavailable", "Waiting for the publication to be recorded.")
            if kind == "source_hit" and saved["owner_status"] == "withdrawn":
                raise _Stale("The owner withdrew this proposal.")
            item, row = _current(workflow, db, kind, item_id, saved)
            previous = verdict["previous"]
            if (item["fields"] != previous["fields"] or item["confidence"] != previous["confidence"]
                    or item["fields"]["status"] not in _OPEN.get(kind, ("candidate",))
                    or verdict["expected_version"] < saved["proposal_version"]):
                raise _Stale("The proposal has changed; publish the current version.")
            result = _apply(workflow, db, kind, item, row, verdict["action"],
                            verdict["edited_fields"], verdict["note"])
            after, _ = _current(workflow, db, kind, item_id, _publication(db, item_id))
            _ledger(db, verdict, kind, result=result | {"fields": after["fields"]})
        return {"applied": True}
    except _Stale as exc:
        return error("stale", str(exc))
    except (KeyError, ValueError) as exc:
        return error("permanent", str(exc))
    except (sqlite3.Error, OSError):
        log.exception("Review verdict storage unavailable")
        return error("unavailable", "Review storage is unavailable.")


def _restore(workflow, db, kind, row, item_id, old, result, action):
    if action == "defer":
        return
    status = old["status"]
    if kind == "source_hit":
        db.execute("UPDATE source_hits SET review_status=? WHERE id=?", (status, row["id"]))
    elif kind == "mention_match":
        workflow.library_store().set_match_status(
            row["mention_id"], workflow.tree_name, row["xref"], status,
            expected_status=row["status"], connection=db,
        )
    elif kind == "record_cluster":
        for assertion_id, updated_at in result["assertions"]:
            if not db.execute(
                """DELETE FROM assertions WHERE id=? AND source=? AND updated_at=?
                   AND NOT EXISTS (SELECT 1 FROM assertion_evidence WHERE assertion_id=?)""",
                (assertion_id, item_id, updated_at, assertion_id),
            ).rowcount:
                raise _Stale("A cluster assertion changed after the verdict.")
        db.execute("UPDATE review_publications SET owner_status=? WHERE item_id=?",
                   (status, item_id))
    elif kind == "assertion":
        db.execute("UPDATE assertions SET status=?, note=?, updated_at=? WHERE id=?",
                   (status, old["note"], _now(), row["id"]))
    elif kind == "correction":
        db.execute("UPDATE corrections SET status=?, note=?, proposed=?, updated_at=? WHERE id=?",
                   (status, old["note"], old["proposed"], _now(), row["id"]))
    else:
        db.execute("UPDATE review_fit_proposals SET status=? WHERE task_id=? AND candidate_key=?",
                   (status, row["task_id"], row["candidate_key"]))


def reverse_verdict(workflow, item_id, verdict_id, reviewer, note=""):
    """Restore the prior proposal only if no subsequent decision or owner edit intervened."""
    try:
        token, kind = _address(item_id)
        if token != tree_token(workflow.tree_name) or not verdict_id or not reviewer:
            raise ValueError("Supply the matching item, original verdict ID and reviewer.")
        with _store(workflow, kind)._transaction(write=True) as db:
            row = db.execute("SELECT rowid, * FROM review_verdicts WHERE verdict_id=? AND item_id=?",
                             (verdict_id, item_id)).fetchone()
            if row is None or row["reverses"]:
                raise ValueError("Unknown original verdict.")
            if db.execute("SELECT 1 FROM review_verdicts WHERE reverses=?",
                          (verdict_id,)).fetchone():
                return {"applied": True}
            later = db.execute("SELECT 1 FROM review_verdicts WHERE item_id=? AND rowid>?",
                               (item_id, row["rowid"])).fetchone()
            if later:
                raise _Stale("A subsequent verdict superseded this decision.")
            saved = _publication(db, item_id)
            prior, result = json.loads(row["previous"]), json.loads(row["result"])
            try:
                item, current = _current(workflow, db, kind, item_id, saved)
                fields = item["fields"]
            except _Stale:
                if kind != "record_cluster":
                    raise
                # Re-scoring need not retain an identity cluster that was explicitly refuted.
                current, fields = None, result["fields"]
            if fields != result["fields"]:
                raise _Stale("The proposal changed after the verdict.")
            _restore(workflow, db, kind, current, item_id, prior["fields"], result, row["action"])
            db.execute("UPDATE review_publications SET reopen_version=? WHERE item_id=?",
                       (prior["version"] + 1, item_id))
            _ledger(db, {
                "verdict_id": f"reverse:{_key(verdict_id)}", "item_id": item_id, "action": "reverse",
                "edited_fields": {}, "note": note, "reviewer": reviewer,
                "decided_at": int(time.time()), "previous": {"fields": fields},
            }, kind, result={"fields": prior["fields"]}, reverses=verdict_id)
        return {"applied": True}
    except _Stale as exc:
        return error("stale", str(exc))
    except ValueError as exc:
        return error("permanent", str(exc))
    except (sqlite3.Error, OSError):
        log.exception("Review reversal storage unavailable")
        return error("unavailable", "Review storage is unavailable.")
