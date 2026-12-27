import asyncio
import json
import random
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
from genealogy_agent.library_dedupe import catalog_identity
from genealogy_agent.library_fetch import fetch_internet_archive
from genealogy_agent.library_mentions import extract_and_match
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
    assert {place["county"] for place in second.volume(volume_id)["places"]} == {"knox", "union"}


def test_migrates_existing_library_with_ocr_and_catalog_titles(tmp_path):
    path = tmp_path / "library.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE volumes (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                title TEXT, year INTEGER, url TEXT, kind TEXT, country TEXT, state TEXT, county TEXT,
                status TEXT NOT NULL DEFAULT 'candidate', relevance REAL, reason TEXT,
                pages INTEGER, bytes INTEGER, discovered_at TEXT, fetched_at TEXT, error TEXT,
                UNIQUE(source, external_id)
            );
            CREATE TABLE pages (
                id INTEGER PRIMARY KEY, volume_id INTEGER REFERENCES volumes(id) ON DELETE CASCADE,
                page_no INTEGER, label TEXT, text TEXT, UNIQUE(volume_id, page_no)
            );
            INSERT INTO volumes (id, source, external_id, title, year, status, country, state, county)
                VALUES (4, 'internet_archive', 'legacy', 'Synthetic County History, Vol. IV',
                    1891, 'indexed', 'US', 'ohio', 'knox');
            INSERT INTO pages (volume_id, page_no, label, text)
                VALUES (4, 0, 'i', 'Ada opened the quarry.');
        """)

    store = LibraryStore(path)
    store._initialize()  # An already-migrated database can be reopened by another process.
    volume = store.volume(4)
    assert volume["status"] == "indexed"
    assert (volume["work_key"], volume["volume_no"]) == ("synthetic county history|1891", "4")
    assert all(
        volume[column] is None
        for column in ("fingerprint", "shingles", "imagecount", "duplicate_of")
    )
    assert volume["places"] == [{"country": "US", "state": "ohio", "county": "knox"}]
    assert [row["volume_id"] for row in store.search("quarry", state="Ohio", county="Knox")] == [4]


@pytest.mark.parametrize(
    ("title", "metadata", "number"),
    [
        ("Synthetic County History, Volume 2", None, "2"),
        ("Synthetic County History (vol. II)", ["02"], "2"),
        ("Synthetic County History, v. 2", "IV", "4"),
        ("Synthetic County History: pt. 1", None, "part:1"),
        ("Synthetic County History, vol. II, pt. I", "2", "2:part:1"),
        ("Synthetic County History", "one volume", "single"),
        ("Synthetic County History, in one volume", None, "single"),
        ("Synthetic County History", None, None),
    ],
)
def test_catalog_identity_normalizes_numbered_parts(title, metadata, number):
    assert catalog_identity(title, 1891, metadata) == ("synthetic county history|1891", number)


def _passage(seed):
    rng = random.Random(seed)
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    return "Quarry " + " ".join("".join(rng.choices(alphabet, k=8)) for _ in range(220))


def _indexed(store, identifier, texts, **fields):
    id = _volume(store, identifier, status="indexed", **fields)
    store.add_pages(id, [(i, str(i + 1), text) for i, text in enumerate(texts)])
    return id


def _decide(store, id, status):
    store.add_mentions(id, [{"page_no": 0, "surname": "Example", "given": "Ada"}])
    (mention,) = store.mentions(volume_id=id)
    store.add_matches(
        [
            {
                "mention_id": mention["id"],
                "tree": "synthetic",
                "xref": "@A@",
                "score": 0.8,
                "status": status,
            }
        ]
    )
    store.mark_volume_matched(id, "synthetic", "2026-01-01")


def test_dedupe_merges_ocr_variants_and_removes_loser_from_search_and_matching(tmp_path):
    workflow = _workflow(EvidenceStore(str(tmp_path / "evidence.db")), "synthetic")
    store = workflow.library_store()
    original = _passage(0)
    noisy = original.upper().replace("QUARRY", "QUÁRRY").replace(" Z", " 7-")
    first = _indexed(store, "first", [original], indexed_at="2026-01-01")
    second = _indexed(store, "second", [noisy], indexed_at="2026-01-02")
    _decide(store, second, "candidate")

    preview = workflow.library_dedupe(dry_run=True)
    (pair,) = preview["pairs"]
    assert pair["duplicate_id"] == second
    assert pair["keeper_id"] == first
    assert 0.62 <= pair["jaccard"] < 1
    assert store.volume(first)["fingerprint"] is None
    assert {row["volume_id"] for row in store.search("quarry")} == {first, second}

    assert workflow.library_dedupe() == {**preview, "dry_run": False}
    loser = store.volume(second)
    assert loser["status"] == "duplicate" and loser["duplicate_of"] == first
    assert "Jaccard" in loser["reason"] and "containment" in loser["reason"]
    assert loser["shingles"] > 0
    assert [row["volume_id"] for row in store.search("quarry")] == [first]
    assert store.mentions(volume_id=second) == store.matches("synthetic") == []
    assert store.matched_volume_ids("synthetic") == set()
    assert workflow.library_status()["statuses"]["duplicate"] == 1
    assert workflow.library_enqueue([second])["volume_ids"] == [first]
    assert workflow.library_dedupe() == {"dry_run": False, "fingerprinted": [], "pairs": []}


def test_dedupe_keeps_distinct_volumes_with_identical_catalog_titles(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    shared_preface = _passage(0)
    first = _indexed(store, "one", [shared_preface, _passage(1)], volume_no="1")
    second = _indexed(store, "two", [shared_preface, _passage(2)], volume_no="2")
    assert store.dedupe()["pairs"] == []
    assert [book["id"] for book in store.volumes(status="indexed")] == [first, second]


def test_catalog_does_not_interpret_a_multi_volume_range_as_one_volume():
    assert catalog_identity("Synthetic County History, Volumes I and II", 1891)[1] is None
    assert catalog_identity("Synthetic County History", 1891, "2-3")[1] is None


def test_dedupe_respects_conflicting_volume_numbers_even_with_near_identical_ocr(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    text = [_passage(0), _passage(1)]
    first = _indexed(store, "one", text, volume_no="1")
    second = _indexed(store, "two", text, volume_no="2", title="Slightly different catalog title")
    assert store.dedupe()["pairs"] == []
    assert [row["id"] for row in store.volumes(status="indexed")] == [first, second]


def test_dedupe_merges_reprint_with_extra_pages_by_containment(tmp_path):
    store = LibraryStore(tmp_path / "library.db")
    original = [_passage(0), _passage(1)]
    first = _indexed(store, "original", original, indexed_at="2026-01-01")
    second = _indexed(
        store,
        "reprint",
        [*original, _passage(2), _passage(3), _passage(4)],
        indexed_at="2026-01-02",
        year=1910,
    )
    (pair,) = store.dedupe()["pairs"]
    assert pair["jaccard"] < 0.62 and pair["containment"] >= 0.80
    assert (pair["keeper_id"], pair["duplicate_id"]) == (first, second)


@pytest.mark.parametrize("earlier_status", ["candidate", "rejected"])
def test_dedupe_preserves_mention_match_decisions(tmp_path, earlier_status):
    store = LibraryStore(tmp_path / "library.db")
    original = [_passage(0)]
    older = _indexed(store, "older", original, indexed_at="2026-01-01")
    newer = _indexed(store, "newergoog", original, indexed_at="2026-01-02")
    _decide(store, older, earlier_status)
    _decide(store, newer, "promoted")
    (pair,) = store.dedupe()["pairs"]
    if earlier_status == "rejected":
        assert pair["action"] == "keep_both"
        assert [row["id"] for row in store.volumes(status="indexed")] == [older, newer]
        assert "both have decisions" in store.volume(older)["reason"]
        assert {row["status"] for row in store.matches("synthetic")} == {"promoted", "rejected"}
    else:
        assert (pair["keeper_id"], pair["duplicate_id"]) == (newer, older)
        assert [row["status"] for row in store.matches("synthetic")] == ["promoted"]


@pytest.mark.parametrize("google_fields", [{"identifier": "firstgoog"}, {"contributor": "Google"}])
def test_dedupe_prefers_native_scan_for_index_time_tie(tmp_path, google_fields):
    store = LibraryStore(tmp_path / "library.db")
    original = _passage(0)
    timestamp = "2026-01-01"
    google = _indexed(
        store,
        google_fields.get("identifier", "first"),
        [original, original],
        indexed_at=timestamp,
        contributor=google_fields.get("contributor"),
    )
    native = _indexed(store, "native", [original], indexed_at=timestamp)
    (pair,) = store.dedupe()["pairs"]
    assert (pair["keeper_id"], pair["duplicate_id"]) == (native, google)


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


@pytest.mark.parametrize(
    ("keeper_no", "metadata_no", "skip"),
    [
        ("2", "vol. II", True),
        ("2", "1", False),
        ("2", None, False),
        (None, "2", False),
        (None, None, False),
        ("single", "one volume", True),
    ],
)
def test_queue_catalog_skips_only_when_both_have_matching_known_volume_numbers(
    queued_volume, monkeypatch, keeper_no, metadata_no, skip
):
    worker, library, volume_id, _ = queued_volume
    keeper = _volume(library, "existing", status="indexed", volume_no=keeper_no)
    calls = []

    def get(session, url, **kwargs):
        calls.append(url)
        if "/metadata/" in url:
            return _metadata({"volume": metadata_no, "imagecount": "123"})
        return _response(200, DJVU) if url.endswith("_djvu.xml") else _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    loser = library.volume(volume_id)
    assert loser["imagecount"] == 123
    assert loser["status"] == ("duplicate" if skip else "indexed")
    assert loser["duplicate_of"] == (keeper if skip else None)
    assert len(calls) == (1 if skip else 3)


def test_catalog_duplicate_matches_keeper_for_requesting_tree(queued_volume, monkeypatch):
    worker, library, volume_id, _ = queued_volume
    other = _workflow(worker.store, "other", "@A@")
    requesting = _workflow(worker.store, "synthetic", "@B@")
    worker.workflow_for = {other.tree_name: other, requesting.tree_name: requesting}.__getitem__
    keeper = _indexed(library, "existing", ["John Uhrick opened the quarry."], volume_no="2")
    extract_and_match(keeper, workflow=other, store=library)
    library.mark_volume_matched(keeper, other.tree_name, "2026-01-01")

    calls = []

    def get(session, url, **kwargs):
        calls.append(url)
        return _metadata({"volume": "II"})

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    assert len(calls) == 1 and "/metadata/" in calls[0]
    assert library.volume(volume_id)["duplicate_of"] == keeper
    assert requesting.library_mentions("@B@") == []

    assert asyncio.run(worker.process_one(worker.sources["library_match"]))
    assert {row["volume_id"] for row in requesting.library_mentions("@B@")} == {keeper}
    assert {row["volume_id"] for row in other.library_mentions("@A@")} == {keeper}
    assert library.matched_volume_ids("synthetic") == {keeper}


@pytest.mark.parametrize("duplicate_previously_matched", [True, False])
def test_backfill_requeues_trees_on_keeper_and_preserves_both_counties(
    tmp_path, duplicate_previously_matched
):
    evidence = EvidenceStore(str(tmp_path / "evidence.db"))

    def person(xref, name, county):
        return Person(
            xref,
            name,
            "Example",
            birth_date="1830",
            birth_place=f"Mockville, {county} County, Indiana, USA",
        )

    tree_a, tree_b = GedcomTree(), GedcomTree()
    tree_a.persons = {
        "@G@": person("@G@", "Ada", "Grant"),
        "@A@": person("@A@", "Eleanor", "Blackford"),
    }
    tree_b.persons = {"@B@": person("@B@", "Eleanor", "Blackford")}
    a = ResearchWorkflow(tree_a, evidence, "tree-a")
    b = ResearchWorkflow(tree_b, evidence, "tree-b")
    library = a.library_store()
    text = "Ada Example lived nearby. Eleanor Example opened the quarry. " + _passage(0)
    keeper = _indexed(
        library, "grant-scan", [text], state="indiana", county="grant", indexed_at="2026-01-01"
    )
    duplicate = _indexed(
        library,
        "blackford-scan",
        [text],
        state="indiana",
        county="blackford",
        indexed_at="2026-01-02",
    )
    extract_and_match(keeper, workflow=a, store=library)
    library.mark_volume_matched(keeper, a.tree_name, "2026-01-01")
    worker = SourceWorker(evidence, workflow_for={a.tree_name: a, b.tree_name: b}.__getitem__)
    matches = worker.sources["library_match"]
    if duplicate_previously_matched:
        extract_and_match(duplicate, workflow=b, store=library)
        library.mark_volume_matched(duplicate, b.tree_name, "2026-01-02")
        assert {row["volume_id"] for row in b.library_mentions("@B@")} == {duplicate}
    else:
        evidence.enqueue_source_searches(
            [
                {
                    "tree": b.tree_name,
                    "person_xref": "",
                    "source": "library_match",
                    "query": {"volume_id": duplicate, "library_db": str(library.path)},
                }
            ],
            now=1000,
        )
        old_job = evidence.claim_source_search(matches, 1000, network=False)
        evidence.finish_source_search(old_job, "skipped", 1000)
    assert not a.library_mentions("@A@")

    (pair,) = a.library_dedupe()["pairs"]
    assert (pair["duplicate_id"], pair["keeper_id"]) == (duplicate, keeper)
    assert {place["county"] for place in library.volume(keeper)["places"]} == {"blackford", "grant"}
    assert {(place["county"], place["volumes"]) for place in a.library_status()["coverage"]} == {
        ("blackford", 1),
        ("grant", 1),
    }
    for county in ("Blackford", "Grant"):
        assert [
            row["volume_id"] for row in a.library_search("quarry", state="IN", county=county)
        ] == [keeper]

    assert asyncio.run(worker.process_one(matches))
    assert asyncio.run(worker.process_one(matches))
    for workflow, xref in ((a, "@G@"), (a, "@A@"), (b, "@B@")):
        assert {row["volume_id"] for row in workflow.library_mentions(xref)} == {keeper}

    rematch = b.library_rematch([duplicate, keeper])
    assert rematch["volume_ids"] == [keeper]
    assert len(rematch["job_ids"]) == 1
    assert asyncio.run(worker.process_one(worker.sources["library_match"]))


def test_queue_catalog_recovers_if_a_keeper_still_fetching_fails(queued_volume, monkeypatch):
    worker, library, volume_id, now = queued_volume
    keeper = _volume(library, "existing", status="fetching", volume_no="2", county="union")
    calls = []

    def get(session, url, **kwargs):
        calls.append(url)
        if "/metadata/" in url:
            return _metadata({"volume": "2"})
        return _response(200, DJVU) if url.endswith("_djvu.xml") else _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    connector = worker.sources["library_ia"]
    assert asyncio.run(worker.process_one(connector))
    assert library.volume(volume_id)["duplicate_of"] == keeper
    assert len(calls) == 1
    library.set_status(keeper, "failed")
    now[0] += 60
    assert asyncio.run(worker.process_one(connector))
    recovered = library.volume(volume_id)
    assert (recovered["status"], recovered["duplicate_of"]) == ("indexed", None)
    assert {place["county"] for place in recovered["places"]} == {"knox"}
    assert len(calls) == 4


def test_queue_content_dedupes_newly_indexed_scan_without_volume_number(queued_volume, monkeypatch):
    worker, library, volume_id, _ = queued_volume
    passage = _passage(0)
    keeper = _indexed(library, "existing", [passage], indexed_at="1901-01-01")

    def get(session, url, **kwargs):
        if "/metadata/" in url:
            return _metadata()
        return _response(200, passage.encode()) if url.endswith("_djvu.txt") else _response(404)

    monkeypatch.setattr(requests.Session, "get", get)
    assert asyncio.run(worker.process_one(worker.sources["library_ia"]))
    assert [row["volume_id"] for row in library.search("quarry")] == [keeper]
    assert library.volume(volume_id)["duplicate_of"] == keeper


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
