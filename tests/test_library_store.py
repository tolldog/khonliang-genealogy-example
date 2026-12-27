import asyncio
import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
import requests

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gedcom_parser import GedcomTree, Person
from genealogy_agent.library_fetch import fetch_internet_archive
from genealogy_agent.library_store import LibraryStore
from genealogy_agent.source_queue import SourceWorker
from genealogy_agent.workflow import ResearchWorkflow


IDENTIFIER = "synthetic-county-history"
URL = f"https://archive.org/details/{IDENTIFIER}"
DJVU = b"""<?xml version="1.0" encoding="UTF-8"?>
<DjVuXML><BODY>
<OBJECT data="synthetic_0000.djvu"><HIDDENTEXT><PAGECOLUMN><REGION><PARAGRAPH>
<LINE><WORD coords="1,2,3,4">Ada</WORD><WORD>Example</WORD></LINE>
<LINE><WORD>founded</WORD><WORD>the</WORD><WORD>quarry.</WORD></LINE>
</PARAGRAPH></REGION></PAGECOLUMN></HIDDENTEXT></OBJECT>
<OBJECT data="synthetic_0001.djvu"><HIDDENTEXT><PAGECOLUMN><REGION><PARAGRAPH>
<LINE><WORD>Another</WORD><WORD>page.</WORD></LINE>
</PARAGRAPH></REGION></PAGECOLUMN></HIDDENTEXT></OBJECT>
</BODY></DjVuXML>"""
PAGE_NUMBERS = b"""{"identifier":"synthetic-county-history","pages":[
    {"leafNum":0,"pageNumber":"iv","pageType":"Normal"},
    {"leafNum":1,"pageNumber":12,"pageType":"Normal"}
]}"""


def _response(status, content=b"", **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response._content = content
    response._content_consumed = True
    return response


def _metadata(fields=None, files=None):
    if files is None:
        files = [
            {"name": f"{IDENTIFIER}_djvu.{fmt}", "source": "derivative"} for fmt in ("xml", "txt")
        ]
    return _response(
        200,
        json.dumps(
            {
                "metadata": {
                    "identifier": IDENTIFIER,
                    "mediatype": "texts",
                    "date": "1891",
                    "collection": ["americana"],
                    **(fields or {}),
                },
                "files": files,
            }
        ).encode(),
    )


def _volume(store, identifier=IDENTIFIER, **fields):
    return store.upsert_volume(
        source="internet_archive",
        external_id=identifier,
        **(
            dict(
                title="Synthetic County History",
                year=1891,
                url=URL,
                kind="county_history",
                country="US",
                state="ohio",
                county="knox",
            )
            | fields
        ),
    )


def test_opening_existing_store_preserves_volume_pages_and_index(tmp_path):
    path = tmp_path / "library.db"
    first = LibraryStore(path)
    volume_id = _volume(first)
    first.add_pages(volume_id, [(0, "iv", "The example quarry opened.")])
    first.set_status(volume_id, "indexed")

    second = LibraryStore(path)
    assert _volume(second, title="Revised title") == volume_id
    assert second.volume(volume_id)["status"] == "indexed"
    assert second.pages(volume_id)[0]["text"] == "The example quarry opened."
    assert second.search("quarry")[0]["title"] == "Revised title"
    assert _volume(second, expected_status="candidate", county="union") == volume_id
    assert second.volume(volume_id)["county"] == "knox"


def test_vacuum_after_volume_deletion_keeps_search_page_identity(tmp_path):
    path = tmp_path / "library.db"
    store = LibraryStore(path)
    if not store._fts:
        pytest.skip("SQLite lacks FTS5")
    deleted = _volume(store, "deleted")
    kept = _volume(store, "kept")
    store.add_pages(deleted, [(0, "i", "Discarded quarry.")])
    store.add_pages(kept, [(0, "ii", "The quarry at Eagle Hill.")])

    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("DELETE FROM volumes WHERE id=?", (deleted,))
        db.execute("VACUUM")

    assert store.search("quarry") == [
        {
            "volume_id": kept,
            "title": "Synthetic County History",
            "page_no": 0,
            "label": "ii",
            "snippet": "The <b>quarry</b> at Eagle Hill.",
            "url": URL,
        },
    ]


def test_reader_uses_committed_snapshot_while_writer_holds_lock(tmp_path):
    path = tmp_path / "library.db"
    store = LibraryStore(path)
    volume_id = _volume(store)
    store.add_pages(volume_id, [(0, "i", "The quarry opened.")])
    alias = tmp_path / "alias.db"
    alias.symlink_to(path)

    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE volumes SET title='Uncommitted edit' WHERE id=?", (volume_id,))
        reader = LibraryStore(alias)
        assert reader.search("quarry")[0]["title"] == "Synthetic County History"
        writer.commit()

    assert reader.search("quarry")[0]["title"] == "Uncommitted edit"


def test_replacing_pages_removes_old_terms_and_counts(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    volume_id = _volume(store)
    store.add_pages(volume_id, [(0, "i", "Quarry"), (1, "1", "Miner")])
    store.add_pages(volume_id, iter([(0, "ii", "Café")]))
    assert store.search("quarry") == []
    assert store.search("miner") == []
    assert store.search("Café")[0]["label"] == "ii"
    assert store.volume(volume_id)["bytes"] == 5
    assert store.volume(volume_id)["pages"] == 1


def test_fts_stems_words_and_filters_state_county_and_kind(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    if not store._fts:
        pytest.skip("SQLite lacks FTS5")
    eligible = _volume(store)
    for volume_id in [
        eligible,
        _volume(store, "other-state", state="indiana"),
        _volume(store, "other-county", county="union"),
        _volume(store, "other-kind", kind="atlas"),
    ]:
        store.add_pages(volume_id, [(8, "4", "Ada documented the regional quarries.")])
    assert store.search("quarry", state="Ohio", county="Knox", kind="county_history") == [
        {
            "volume_id": eligible,
            "title": "Synthetic County History",
            "page_no": 8,
            "label": "4",
            "snippet": "Ada documented the regional <b>quarries</b>.",
            "url": URL,
        }
    ]


def test_like_fallback_escapes_wildcards_and_highlights(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    store._fts = False
    volume_id = _volume(store)
    store.add_pages(volume_id, [(0, "i", "Ada owned a 50% stake."), (1, "1", "500 shares.")])
    assert [row["snippet"] for row in store.search("50%", state="ohio")] == [
        "Ada owned a <b>50%</b> stake."
    ]


@pytest.mark.parametrize(
    "derivative,expected",
    [
        (
            _response(200, DJVU),
            [(0, "iv", "Ada Example\nfounded the quarry."), (1, "12", "Another page.")],
        ),
        (
            _response(404),
            [(0, "iv", "Ada Example\nfounded the quarry."), (1, "12", "Another page.")],
        ),
    ],
)
def test_fetch_prefers_xml_with_form_feed_fallback(derivative, expected):
    calls = []

    def get(url):
        suffix = url.split(f"/{IDENTIFIER}/{IDENTIFIER}", maxsplit=1)[1]
        calls.append(suffix)
        return {
            "_djvu.xml": derivative,
            "_djvu.txt": _response(200, b"Ada Example\nfounded the quarry.\fAnother page.\f"),
            "_page_numbers.json": _response(200, PAGE_NUMBERS),
        }[suffix]

    assert fetch_internet_archive(IDENTIFIER, SimpleNamespace(get=get)) == expected
    fallback = ["_djvu.txt"] if derivative.status_code == 404 else []
    assert calls == ["_djvu.xml", *fallback, "_page_numbers.json"]


def _workflow(evidence, name, xref=None):
    tree = GedcomTree()
    if xref:
        tree.persons[xref] = Person(
            xref,
            "John",
            "Uhrick",
            birth_date="1800",
            death_date="1860",
            birth_place="Mockville, Knox County, Ohio, USA",
        )
    return ResearchWorkflow(tree, evidence, name, current_year=2026)


@pytest.fixture
def queued_volume(tmp_path, monkeypatch):
    evidence = EvidenceStore(str(tmp_path / "evidence.db"))
    library = LibraryStore(tmp_path / "library.db")
    volume_id = _volume(library, status="queued")
    now = [1000.0]
    monkeypatch.setattr(
        "genealogy_agent.source_queue.time.sleep",
        lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    workflow = _workflow(evidence, "synthetic")
    worker = SourceWorker(evidence, clock=lambda: now[0], workflow_for=lambda name: workflow)
    evidence.enqueue_source_searches(
        [
            dict(
                tree="synthetic",
                person_xref="",
                source="library_ia",
                query={"volume_id": volume_id},
            )
        ],
        now=now[0],
    )
    return worker, library, volume_id, now


def test_queue_fetches_and_indexes_with_persisted_request_pacing(queued_volume, monkeypatch):
    worker, library, volume_id, now = queued_volume
    calls = []

    def get(session, url, **kwargs):
        calls.append((now[0], url))
        if "/metadata/" in url:
            return _metadata()
        if url.endswith("_djvu.xml") and url.startswith("https://archive.org/"):
            return _response(
                302, Location=f"https://ia000000.us.archive.org/items/{IDENTIFIER}_djvu.xml"
            )
        if url.endswith("_djvu.xml"):
            return _response(200, DJVU)
        return _response(200, PAGE_NUMBERS)

    extracted = []
    workflow = object()
    worker.workflow_for = lambda tree: workflow if tree == "synthetic" else None

    def extract(id, *, workflow, store):
        extracted.append((id, workflow, store.volume(id)["status"]))

    monkeypatch.setitem(
        sys.modules,
        "genealogy_agent.library_mentions",
        SimpleNamespace(extract_and_match=extract, match_volume=None),
    )
    monkeypatch.setattr(requests.Session, "get", get)
    connector = worker.sources["library_ia"]
    assert asyncio.run(worker.process_one(connector))
    assert [at for at, _ in calls] == [1000, 1001, 1002, 1003]
    assert library.volume(volume_id)["status"] == "indexed"
    assert library.pages(volume_id)[0]["label"] == "iv"
    assert extracted == [(volume_id, workflow, "fetched")]
    assert library.matched_volume_ids("synthetic") == {volume_id}
    with worker.store._transaction() as db:
        assert (
            db.execute("SELECT used FROM source_pacing WHERE source='library_ia'").fetchone()[0]
            == 4
        )
        assert db.execute("SELECT status FROM source_searches").fetchone()[0] == "done"


def test_queue_retries_extraction_from_persisted_pages(queued_volume, monkeypatch):
    worker, library, volume_id, now = queued_volume
    calls = []

    def get(session, url, **kwargs):
        calls.append(url)
        if "/metadata/" in url:
            return _metadata()
        return _response(200, DJVU) if url.endswith("_djvu.xml") else _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    from genealogy_agent import library_mentions

    extract = library_mentions.extract_and_match

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(library_mentions, "extract_and_match", locked)
    connector = worker.sources["library_ia"]
    assert asyncio.run(worker.process_one(connector))
    assert library.volume(volume_id)["status"] == "fetched"
    assert library.pages(volume_id)[0]["text"] == "Ada Example\nfounded the quarry."
    assert library.matched_volume_ids("synthetic") == set()
    with worker.store._transaction() as db:
        assert tuple(db.execute("SELECT status, not_before FROM source_searches").fetchone()) == (
            "queued",
            now[0] + 60,
        )
    assert not asyncio.run(worker.process_one(connector))
    monkeypatch.setattr(library_mentions, "extract_and_match", extract)
    now[0] += 60

    restarted = SourceWorker(worker.store, clock=lambda: now[0], workflow_for=worker.workflow_for)
    assert asyncio.run(restarted.process_one(restarted.sources["library_ia"]))
    assert len(calls) == 3
    assert library.volume(volume_id)["status"] == "indexed"
    assert library.matched_volume_ids("synthetic") == {volume_id}
    with worker.store._transaction() as db:
        assert db.execute("SELECT status FROM source_searches").fetchone()[0] == "done"


@pytest.mark.parametrize("via_plan", [False, True])
def test_indexed_volume_matches_second_tree_and_rematches_after_reload(
    queued_volume, monkeypatch, via_plan
):
    worker, library, volume_id, now = queued_volume
    workflows = {
        "synthetic": _workflow(worker.store, "synthetic", "@A@"),
        "other": _workflow(worker.store, "other", "@B@"),
    }
    worker.workflow_for = workflows.__getitem__

    def get(session, url, **kwargs):
        if "/metadata/" in url:
            return _metadata()
        if url.endswith("_djvu.xml"):
            text = DJVU.replace(b">Ada<", b">John<").replace(b">Example<", b">Uhrick<")
            return _response(200, text)
        return _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))

    def unexpected_download(*args, **kwargs):
        pytest.fail("Matching an indexed volume must not download or extract its pages")

    from genealogy_agent import library_mentions

    monkeypatch.setattr(requests.Session, "get", unexpected_download)
    monkeypatch.setattr(library_mentions, "extract_and_match", unexpected_download)
    other = workflows["other"]
    if via_plan:
        plan = other.library_plan(places=[{"country": "US", "state": "Ohio", "county": "Knox"}])
        (job_id,) = plan["queued_matches"]
    else:
        queued = other.library_enqueue([volume_id])
        assert queued["volume_ids"] == [volume_id]
        (job_id,) = queued["job_ids"]
    with worker.store._transaction() as db:
        source = db.execute("SELECT source FROM source_searches WHERE id=?", (job_id,)).fetchone()
        assert source[0] == "library_match"

    now[0] = time.time()
    assert asyncio.run(worker.process_one(worker.sources["library_match"]))
    assert {row["xref"] for row in library.matches("synthetic")} == {"@A@"}
    assert {row["xref"] for row in library.matches("other")} == {"@B@"}
    assert (
        library.matched_volume_ids("synthetic")
        == library.matched_volume_ids("other")
        == {volume_id}
    )
    assert other.library_enqueue([volume_id]) == {"volume_ids": [], "job_ids": []}

    workflows["other"] = _workflow(worker.store, "other", "@C@")
    rematched = workflows["other"].library_rematch()
    assert rematched["volume_ids"] == [volume_id]
    assert rematched["job_ids"] != [job_id]
    now[0] = time.time()
    assert asyncio.run(worker.process_one(worker.sources["library_match"]))
    assert {row["xref"] for row in library.matches("other")} == {"@C@"}
    assert {row["xref"] for row in library.matches("synthetic")} == {"@A@"}


def test_queue_preserves_retryable_failures_until_retry(queued_volume, monkeypatch):
    worker, library, volume_id, now = queued_volume
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: _response(503))
    connector = worker.sources["library_ia"]
    assert asyncio.run(worker.process_one(connector))
    assert not asyncio.run(worker.process_one(connector))
    assert library.volume(volume_id)["status"] == "queued"
    now[0] += 60
    assert asyncio.run(worker.process_one(connector))
    with worker.store._transaction() as db:
        assert tuple(db.execute("SELECT status, attempts FROM source_searches").fetchone()) == (
            "queued",
            2,
        )


def test_queue_persists_permanent_fetch_failure(queued_volume, monkeypatch):
    worker, library, volume_id, _ = queued_volume
    monkeypatch.setattr(
        requests.Session,
        "get",
        lambda session, url, **kw: _metadata() if "/metadata/" in url else _response(404),
    )
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    volume = library.volume(volume_id)
    assert volume["status"] == "failed"
    assert "OCR derivative" in volume["error"]
    with worker.store._transaction() as db:
        assert tuple(db.execute("SELECT status, error FROM source_searches").fetchone()) == (
            "failed",
            volume["error"],
        )


def test_queue_defers_when_daily_request_budget_runs_out(queued_volume, monkeypatch):
    worker, library, volume_id, _ = queued_volume
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: _metadata())
    connector = replace(worker.sources["library_ia"], daily_budget=1)
    assert asyncio.run(worker.process_one(connector))
    assert library.volume(volume_id)["status"] == "queued"
    with worker.store._transaction() as db:
        assert tuple(db.execute("SELECT status, not_before FROM source_searches").fetchone()) == (
            "queued",
            86400,
        )


@pytest.mark.parametrize(
    "fields,files,reason",
    [
        ({"access-restricted-item": "true"}, None, "access restricted"),
        ({"collection": ["americana", "inlibrary"]}, None, "restricted collection"),
        ({"collection": "printdisabled"}, None, "restricted collection"),
        ({"collection": ["lendinglibrary"]}, None, "restricted collection"),
        (
            {},
            [
                {"name": f"{IDENTIFIER}_djvu.xml", "private": "true"},
                {"name": f"{IDENTIFIER}_djvu.txt", "private": True},
            ],
            "no public OCR",
        ),
        ({}, [{"name": f"{IDENTIFIER}_scandata.xml", "source": "original"}], "no public OCR"),
        ({"possible-copyright-status": "IN_COPYRIGHT"}, None, "not public domain"),
        ({"rights": "This item is not in the public domain."}, None, "not public domain"),
        ({"date": "1950-01-01"}, None, "Publication date"),
    ],
)
def test_queue_refuses_automatic_ocr_fetch_for_ineligible_item(
    queued_volume, monkeypatch, fields, files, reason
):
    worker, library, volume_id, _ = queued_volume

    def get(session, url, **kwargs):
        assert url == f"https://archive.org/metadata/{IDENTIFIER}"
        return _metadata(fields, files)

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    volume = library.volume(volume_id)
    assert volume["status"] == "rejected"
    assert reason in volume["reason"]
    assert library.pages(volume_id) == []


@pytest.mark.parametrize("status", ["NOT_IN_COPYRIGHT", "Public Domain"])
def test_queue_accepts_public_domain_status_and_only_fetches_public_ocr(
    queued_volume, monkeypatch, status
):
    worker, library, volume_id, _ = queued_volume

    def get(session, url, **kwargs):
        if "/metadata/" in url:
            return _metadata(
                {"date": "1950", "possible-copyright-status": status},
                [
                    {"name": f"{IDENTIFIER}_djvu.xml", "private": "true"},
                    {"name": f"{IDENTIFIER}_djvu.txt", "source": "derivative"},
                ],
            )
        assert not url.endswith("_djvu.xml")
        return _response(200, b"Public text.") if url.endswith("_djvu.txt") else _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    assert library.volume(volume_id)["status"] == "indexed"
    assert library.pages(volume_id)[0]["text"] == "Public text."
