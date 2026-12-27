import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.verification import EdgeScore, Signal


@pytest.fixture
def store(tmp_path):
    return EvidenceStore(str(tmp_path / "overlay.sqlite3"))


def test_newer_schema_without_fit_cache_recreates_it_without_downgrading(tmp_path):
    path = str(tmp_path / "overlay.sqlite3")
    EvidenceStore(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE fit_judgments")
        db.execute("INSERT INTO schema_version (version) VALUES (99)")

    key = ("@I1@", "synthetic-profile", "synthetic-record", "test-model", "1")
    judgment = [{"fit": "possibly", "confidence": 0.5}, 1.0]
    EvidenceStore(path).put_fit_judgment(key, judgment)

    assert EvidenceStore(path).get_fit_judgment(key) == judgment
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone() == (99,)


def test_snapshots_are_idempotent_within_tree(store, tmp_path):
    path = tmp_path / "first.ged"
    first = store.register_snapshot(path, "Synthetic A", 6, 2, "first-hash")
    duplicate = store.register_snapshot(tmp_path / "renamed.ged", "Synthetic A", 6, 2, "first-hash")
    second = store.register_snapshot(path, "Synthetic A", 7, 3, "second-hash")
    other_tree = store.register_snapshot(path, "Synthetic B", 6, 2, "first-hash")

    assert duplicate == first
    assert first["path"] == str(path)
    assert first["persons"] == 6
    assert first["families"] == 2
    assert store.list_snapshots("Synthetic A") == [second, first]
    assert store.list_snapshots() == [other_tree, second, first]


def test_external_evidence_identity_merges_tree_qualified_persons(store):
    original = store.add_evidence(
        "record", "Synthetic census", url="https://example.test/census/original",
        system="ancestry", external_id="42", persons=["@I1@"], tree_name="Synthetic A",
        metadata={"citation": {"page": "4"}},
    )
    store.link_evidence(original, "@I1@", "Synthetic A", "witness")
    duplicate = store.add_evidence(
        "record", "Alternate title", url="https://example.test/census/alternate",
        system="ancestry", external_id="42", persons=["@I1@", "@I2@"], tree_name="Synthetic A",
    )
    other_tree = store.add_evidence(
        "record", "Another citation", system="ancestry", external_id="42", persons=["@I1@"],
        tree_name="Synthetic B",
    )
    other_system = store.add_evidence("record", "Unrelated record", system="loc", external_id="42")

    assert duplicate == other_tree == original != other_system
    evidence = store.get_evidence(original)
    assert evidence["title"] == "Synthetic census"
    assert evidence["metadata"] == {"citation": {"page": "4"}}
    assert evidence["persons"] == ["@I1@", "@I2@"]
    assert evidence["person_links"] == [
        {"person_xref": "@I1@", "tree_name": "Synthetic A", "role": "witness"},
        {"person_xref": "@I1@", "tree_name": "Synthetic B", "role": "subject"},
        {"person_xref": "@I2@", "tree_name": "Synthetic A", "role": "subject"},
    ]


def test_url_evidence_identity_merges_people_without_an_external_id(store):
    url = "https://example.test/notice"
    first = store.add_evidence("newspaper", "Synthetic notice", url=url, persons=["@I2@"])
    duplicate = store.add_evidence(
        "newspaper", "Duplicate notice", system="loc", url=url, persons=["@I1@", "@I2@"]
    )
    separate = store.add_evidence(
        "newspaper", "Other notice", url=url, system="loc", external_id="7"
    )

    assert duplicate == first != separate
    assert store.get_evidence(first)["persons"] == ["@I1@", "@I2@"]
    assert store.get_evidence(1000) is None


def test_search_combines_literal_text_and_evidence_filters(store):
    first = store.add_evidence(
        "newspaper", "Synthetic notice", text='Mentions the "orchard" sale.',
        system="loc", persons=["@I1@"],
    )
    second = store.add_evidence(
        "record", "Synthetic inventory", snippet="An orchard inventory",
        system="nara", persons=["@I1@"],
    )
    third = store.add_evidence(
        "newspaper", "Another orchard sale", system="loc", persons=["@I2@"]
    )

    assert [row["id"] for row in store.search_evidence("orchard")] == [third, second, first]
    phrase_matches = store.search_evidence('the "orchard" sale', person="@I1@")
    assert [row["id"] for row in phrase_matches] == [first]
    assert [row["id"] for row in store.search_evidence("orchard", person="@I1@", system="loc")] == [
        first,
    ]
    assert [row["id"] for row in store.search_evidence(kind="newspaper", limit=1)] == [third]
    assert store.search_evidence("orchard", kind="record", system="loc") == []
    with pytest.raises(ValueError, match="evidence kind"):
        store.add_evidence("unsupported", "Synthetic document")


def test_search_falls_back_to_like_without_fts5(tmp_path, monkeypatch):
    connect = sqlite3.connect

    class NoFtsConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if "USING fts5" in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, parameters)

    path = str(tmp_path / "fallback.sqlite3")
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **kw: connect(
            *args, **kw, factory=NoFtsConnection
        ))
        fallback = EvidenceStore(path)
        wanted = fallback.add_evidence("record", "Synthetic code: 10%_orchard", persons=["@I1@"])
        fallback.add_evidence("record", "Synthetic code: 10xxorbit", persons=["@I1@"])
        assert [row["id"] for row in fallback.search_evidence("%_or", person="@I1@")] == [wanted]

    reopened = EvidenceStore(path)
    assert [row["id"] for row in reopened.search_evidence("orchard")] == [wanted]


def test_assertion_status_and_external_id_export(store):
    proof = store.add_evidence("record", "Synthetic evidence")
    claim = store.add_assertion(
        "@I1@", "birth_date", "1904", confidence=0.5, tree_name="Synthetic A",
        evidence_ids=[proof, proof], source="catalog",
    )
    external = store.add_assertion(
        "@I1@", "external_id", "wikitree:Synthetic-1", confidence=0.9, status="supported"
    )
    assert store.assertions_for(subject="@I1@", status="proposed")[0]["id"] == claim
    supported = store.set_assertion_status(claim, "supported", "Date appears on the record")
    assert supported["status"] == "supported"
    confirmed = store.set_assertion_status(claim, "confirmed")
    assert confirmed["evidence_ids"] == [proof]
    assert confirmed["note"] == "Date appears on the record"
    assert store.assertions_for(
        predicate="birth_date", status="confirmed", tree_name="Synthetic A",
    ) == [confirmed]
    with pytest.raises(ValueError, match="assertion status"):
        store.set_assertion_status(claim, "invalid")
    with pytest.raises(ValueError, match="assertion predicate"):
        store.add_assertion("@I1@", "invalid", "1904", confidence=0.5)
    assert [row["id"] for row in store.export_external_ids("@I1@")] == [external]
    assert store.assertions_for(subject="@I1@", status="confirmed") == [confirmed]


def test_name_variant_requires_a_spelling_and_linked_evidence(store):
    with pytest.raises(ValueError, match="requires a recorded surname and source evidence"):
        store.add_assertion("@I1@", "name_variant", "Smithe", confidence=.9)

    proof = store.add_evidence("record", "Synthetic baptism")
    with pytest.raises(ValueError, match="requires a recorded surname and source evidence"):
        store.add_assertion("@I1@", "name_variant", "   ", confidence=.9, evidence_ids=[proof])

    with pytest.raises(sqlite3.IntegrityError):
        store.add_assertion(
            "@I1@", "name_variant", "Smithe", confidence=.9, evidence_ids=[proof + 1],
        )
    assert store.assertions_for(subject="@I1@", predicate="name_variant") == []


def test_bulk_task_sync_rolls_back_all_changes_if_any_task_cannot_be_written(store):
    old_id = store.upsert_task(
        "graph:old", "kin_place_gap", "@I1@", "Old lead", priority=0.4, tree_name="sample",
    )
    first = dict(key="graph:new", kind="kin_place_gap", person_xref="@I1@", title="New lead",
                 priority=0.5, details={}, origin="graph")
    invalid = first | {"key": "graph:invalid", "title": None}
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_tasks((first, invalid), tree_name="sample", superseded={"graph:old"})
    old, = store.list_tasks(status="")
    assert (old["id"], old["status"], old["notes"]) == (old_id, "open", [])


def _edge(child, score, grade, *, kind="parent_child"):
    return EdgeScore(
        kind, "@I1@", child, "Synthetic A", "Synthetic B", "@F1@", score, grade,
        [Signal("source", 0.5, 0.7, "Synthetic extract")], ["Check the inventory"],
    ).to_dict()


def test_score_history_and_latest_run_ordering(store):
    snapshot = store.register_snapshot("synthetic.ged", "Synthetic A", 6, 2, "hash")
    earlier = store.record_scores([
        _edge("@I2@", 0.61, "moderate"), _edge("@I4@", 0.18, "doubtful"),
    ], snapshot_id=snapshot["id"], run_label="earlier")
    latest = store.record_scores([
        _edge("@I2@", 0.86, "strong"), _edge("@I3@", 0.42, "weak"),
        _edge("@I2@", 0.45, "weak", kind="spouse"),
    ], snapshot_id=snapshot["id"], run_label="latest")

    history = store.score_history("@I1@", "@I2@")
    assert [(row["run_id"], row["grade"]) for row in history] == [
        (latest, "strong"), (earlier, "moderate"),
    ]
    assert history[0]["snapshot_id"] == snapshot["id"]
    assert history[0]["run_label"] == "latest"
    assert history[0]["signals"] == _edge("@I2@", 0.86, "strong")["signals"]
    assert [(row["kind"], row["b_xref"]) for row in store.latest_scores()] == [
        ("parent_child", "@I3@"), ("spouse", "@I2@"), ("parent_child", "@I2@"),
    ]
    assert [row["b_xref"] for row in store.latest_scores("weak", limit=1)] == ["@I3@"]
    assert store.latest_scores("doubtful") == []
    assert store.score_history("@I2@", "@I1@") == []
    with pytest.raises(ValueError, match="edge kind"):
        store.record_scores([_edge("@I2@", 0.7, "moderate", kind="invalid")])
    assert len(store.latest_scores()) == 3  # The rejected run did not replace the current one.
    store.record_scores([], run_label="no edges")
    assert store.latest_scores() == []
    assert store.score_history("@I1@", "@I2@") == history


def test_task_upsert_keeps_notes_and_status_but_refreshes_priority(store):
    evidence = store.add_evidence("note", "Synthetic archive notes")
    task = store.upsert_task(
        "avenue:dead_end:@I12@", "dead_end", "@I12@", "Check archive", priority=0.4,
        details={"year": 1904}, origin="avenue", tree_name="Synthetic A",
    )
    store.update_task(task, "in_progress", "Requested the record", [evidence])
    blocked = store.update_task(task, "blocked", "Awaiting the index", [evidence])
    refreshed = store.upsert_task(
        "avenue:dead_end:@I12@", "dead_end", "@I12@", "Check archive", priority=0.9,
        details={"year": 1905}, origin="avenue", tree_name="Synthetic A",
    )
    other = store.upsert_task(
        "avenue:dead_end:@I12@", "dead_end", "@I12@", "Check archive", priority=0.6,
        tree_name="Synthetic B",
    )

    assert refreshed == task != other
    assert [row["id"] for row in store.list_tasks()] == [other]
    [row] = store.list_tasks(status="blocked")
    assert row["priority"] == 0.9
    assert row["details"] == {"year": 1905}
    assert row["evidence_ids"] == [evidence]
    assert row["notes"] == blocked["notes"]
    assert [note["note"] for note in row["notes"]] == ["Requested the record", "Awaiting the index"]
    with pytest.raises(ValueError, match="task status"):
        store.update_task(task, "invalid")


def test_list_tasks_orders_priority_and_filters_before_limit(store):
    low = store.upsert_task("low", "dead_end", "@I1@", "Low", priority=1, origin="avenue")
    high = store.upsert_task("high", "dead_end", "@I1@", "High", priority=9, origin="avenue")
    other_kind = store.upsert_task("edge", "edge", "@I1@", "Edge", priority=4, origin="verify")
    other_person = store.upsert_task(
        "other", "dead_end", "@I2@", "Other", priority=10, origin="avenue"
    )
    different_origin = store.upsert_task(
        "manual", "dead_end", "@I1@", "Manual", priority=5, origin="manual"
    )
    store.update_task(high, "done")

    assert [task["id"] for task in store.list_tasks()] == [
        other_person, different_origin, other_kind, low,
    ]
    assert [task["id"] for task in store.list_tasks(person="@I1@", kind="dead_end")] == [
        different_origin, low,
    ]
    assert [task["id"] for task in store.list_tasks(origin="verify")] == [other_kind]
    all_top = store.list_tasks(status="", person="@I1@", kind="dead_end", origin="avenue", limit=1)
    assert [task["id"] for task in all_top] == [high]


def test_correction_lifecycle(store):
    evidence = store.add_evidence("record", "Synthetic record")
    correction = store.add_correction(
        "@I1@", "birth_date", "1904", "1905", "Use the original record", evidence_ids=[evidence],
        tree_name="Synthetic A",
    )
    assert store.list_corrections()[0]["id"] == correction
    rejected = store.set_correction_status(correction, "rejected", "Double-check the date")
    assert store.list_corrections("rejected") == [rejected]
    store.set_correction_status(correction, "open", "Confirmed against the source")
    applied = store.set_correction_status(correction, "applied_in_ancestry", "Updated the master")
    assert applied["evidence_ids"] == [evidence]
    assert applied["note"] == "Updated the master"
    assert applied["proposed"] == "1905"
    assert store.list_corrections("applied_in_ancestry") == [applied]
    assert store.list_corrections() == []
    with pytest.raises(ValueError, match="correction status"):
        store.set_correction_status(correction, "done")


def test_reopening_preserves_overlay_and_search(tmp_path):
    path = str(tmp_path / "overlay.sqlite3")
    original = EvidenceStore(path)
    snapshot = original.register_snapshot("synthetic.ged", "Synthetic A", 2, 1, "hash")
    evidence = original.add_evidence("note", "Synthetic orchard", persons=["@I1@"])
    assertion = original.add_assertion(
        "@I1@", "residence", "Synthetic place", confidence=0.6, evidence_ids=[evidence],
    )
    run = original.record_scores([_edge("@I2@", 0.61, "moderate")], snapshot_id=snapshot["id"])
    task = original.upsert_task("manual:@I1@", "manual", "@I1@", "Review the note", priority=1)
    original.update_task(task, "blocked", "Check coordinates", [evidence])
    correction = original.add_correction("@I1@", "residence", "Old", "New", "Synthetic note")

    reopened = EvidenceStore(path)
    assert reopened.list_snapshots() == [snapshot]
    assert reopened.search_evidence("orchard", person="@I1@") == [original.get_evidence(evidence)]
    assert [row["id"] for row in reopened.assertions_for(subject="@I1@")] == [assertion]
    assert reopened.latest_scores()[0]["run_id"] == run
    assert reopened.list_tasks("blocked")[0]["notes"][0]["evidence_ids"] == [evidence]
    assert [row["id"] for row in reopened.list_corrections()] == [correction]


def test_concurrent_evidence_adds_merge_people(store):
    people = [f"@I{i}@" for i in range(1, 7)]

    def add(person):
        return store.add_evidence(
            "record", "Synthetic census", url="https://example.test/census", persons=[person]
        )

    with ThreadPoolExecutor(max_workers=3) as threads:
        ids = set(threads.map(add, people))
    [evidence] = store.search_evidence()
    assert ids == {evidence["id"]}
    assert evidence["persons"] == people
