from pathlib import Path

import pytest
from khonliang_bus.testing import AgentTestHarness

from genealogy_agent.bus_agent import GenealogyAgent
from genealogy_agent.evidence_store import EvidenceStore


@pytest.fixture
def harness(tmp_path, sample_gedcom_path, monkeypatch):
    monkeypatch.delenv("GEDCOM_FILE", raising=False)
    monkeypatch.delenv("GEDCOM_FILES", raising=False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"app:\n  gedcom: {sample_gedcom_path}\n  knowledge_db: {tmp_path / 'knowledge.db'}\n"
        f"  evidence_db: {tmp_path / 'evidence.db'}\n"
    )
    return AgentTestHarness(
        GenealogyAgent, agent_id="genealogy-primary", config_path=str(config_path),
    )


def test_workflow_skill_schemas(harness):
    person = {"name", "xref"}
    expected = {
        "verify_tree": person | {"generations", "grades", "limit", "record"},
        "confidence_report": person | {"generations"},
        "graph_clusters": {"kinds", "min_size", "place", "decade", "limit"},
        "graph_anomalies": {"kinds", "limit"},
        "person_support": person,
        "tasks_sync": person | {
            "generations", "limit", "include_verifier", "grades", "kin_place_gap_limit",
        },
        "task_list": {"status", "person", "kind", "origin", "limit"},
        "task_update": {"task_id", "status", "note", "evidence_ids"},
        "evidence_add": {
            "kind", "title", "persons", "url", "system", "external_id", "date", "place",
            "text", "snippet", "metadata",
        },
        "evidence_search": {"query", "person", "system", "kind", "limit"},
        "external_lookup": person | {"system", "query", "limit", "attach"},
        "assertion_add": {"subject", "predicate", "obj", "confidence", "evidence_ids", "note"},
        "assertion_update": {"assertion_id", "status", "note"},
        "correction_add": {"person_xref", "field", "current", "proposed", "rationale",
                           "evidence_ids"},
        "corrections_list": {"status"},
        "correction_update": {"correction_id", "status", "note"},
        "research_brief": person,
        "snapshot_register": set(),
        "library_dedupe": {"dry_run"},
        "review_publish_pending": {"kinds", "limit"},
    }
    read_only = {"person_support", "task_list", "evidence_search", "corrections_list",
                 "research_brief", "confidence_report", "graph_clusters", "graph_anomalies"}
    long_running = {
        "verify_tree",
        "tasks_sync",
        "external_lookup",
        "confidence_report",
        "graph_clusters",
        "graph_anomalies",
        "library_dedupe",
        "review_publish_pending",
    }
    for name, fields in expected.items():
        skill = harness.assert_skill_exists(name)
        assert set(skill.input_schema) == fields | {"tree"}
        assert skill.input_schema["tree"]["type"] == "string"
        assert not skill.input_schema["tree"].get("required")
        assert skill.metadata["read_only"] is (name in read_only)
        assert skill.default_timeout_s == (120 if name in long_running else None)
    for name, fields in {
        "review_apply": {"verdict"},
        "review_reverse": {"item_id", "verdict_id", "reviewer", "note"},
    }.items():
        skill = harness.assert_skill_exists(name)
        assert set(skill.input_schema) == fields
        assert not skill.metadata["read_only"]
    verify = harness.assert_skill_exists("verify_tree")
    assert verify.metadata["read_only_when"] == {"record": False}
    dedupe = harness.assert_skill_exists("library_dedupe")
    assert dedupe.metadata["read_only_when"] == {"dry_run": True}
    for skill_name, field, item_type in (
        ("verify_tree", "grades", "string"),
        ("tasks_sync", "grades", "string"),
        ("evidence_add", "persons", "string"),
        ("task_update", "evidence_ids", "integer"),
        ("assertion_add", "evidence_ids", "integer"),
        ("correction_add", "evidence_ids", "integer"),
    ):
        assert harness.assert_skill_exists(skill_name).input_schema[field]["anyOf"] == [
            {"type": "array", "items": {"type": item_type}}, {"type": "string"},
        ]


@pytest.mark.asyncio
async def test_verify_tree_reports_histogram_without_recording_when_requested(harness):
    result = await harness.call("verify_tree", {"xref": "@I5@", "limit": 1, "record": False})
    assert result["run_id"] is None
    assert result["root"]["name"] == "James Smith"
    assert sum(result["histogram"].values()) == result["total_edges"] > 1
    edge, = result["edges"]
    filtered = await harness.call("verify_tree", {
        "xref": "@I5@", "grades": f" {edge['grade']}, ", "limit": 1,
    })
    assert isinstance(filtered["run_id"], int)
    assert filtered["histogram"] == result["histogram"]
    assert [item["grade"] for item in filtered["edges"]] == [edge["grade"]]


@pytest.mark.asyncio
async def test_confidence_report_reports_recorded_run_without_creating_one(harness):
    run = await harness.call("verify_tree", {"xref": "@I5@", "generations": 1})
    report = await harness.call("confidence_report", {"xref": "@I5@", "generations": 1})
    assert report["histogram_by_generation"][1] == run["histogram"]
    assert report["trend"]["latest"]["run_id"] == run["run_id"]
    assert report["trend"]["previous"] is None
    assert "Relationship confidence" in report["markdown"]


@pytest.mark.asyncio
async def test_place_skills_find_documented_events_and_their_people(harness):
    people = await harness.call("people_by_place", {
        "admin1": "IL", "include_inferred": False, "limit": 20,
    })
    births = await harness.call("events_by_place", {"admin1": "IL", "event_type": "birth"})
    assert len(births["results"]) >= 2
    assert {r["xref"] for r in births["results"]} <= {r["xref"] for r in people["results"]}
    assert all(row["event_type"] == "birth" for row in births["results"])


@pytest.mark.asyncio
async def test_graph_skills_return_filtered_tree_results(harness, sample_gedcom_path):
    path = Path(sample_gedcom_path)
    path.write_text(path.read_text().replace(
        "Springfield, Illinois", "Springfield, Sangamon County, Illinois",
    ))
    clusters = await harness.call("graph_clusters", {
        "kinds": ["place_decade"], "place": "Sangamon, IL", "decade": 1850, "min_size": 2,
    })
    row, = clusters["clusters"]
    assert row["members"] == ["@I1@", "@I2@"]
    result = await harness.call("graph_anomalies", {"kinds": "kin_place_gap", "limit": 1})
    anomaly, = result["anomalies"]
    assert anomaly["kind"] == "kin_place_gap"
    assert len(anomaly["persons"]) >= 2


@pytest.mark.asyncio
async def test_sync_task_update_and_evidence_search_round_trip(harness):
    synced = await harness.call("tasks_sync", {"xref": "@I5@"})
    assert synced["created"] == synced["total_open"] > 0
    task, *_ = (await harness.call("task_list"))["tasks"]
    assert task["status"] == "open"

    evidence = await harness.call("evidence_add", {
        "kind": "note", "title": "Synthetic census note", "persons": "@I5@, Elizabeth Smith",
    })
    for person in ("@I5@", "@I6@"):
        hits = await harness.call("evidence_search", {"query": "census", "person": person})
        assert [item["id"] for item in hits["evidence"]] == [evidence["id"]]
    unrelated = await harness.call("evidence_search", {"person": "@I1@"})
    assert unrelated["evidence"] == []

    updated = await harness.call("task_update", {
        "task_id": task["id"], "status": "done", "note": "Reviewed the census note.",
        "evidence_ids": f" {evidence['id']}, ",
    })
    assert updated["evidence_ids"] == [evidence["id"]]
    await harness.call("tasks_sync", {"xref": "@I5@"})
    assert task["id"] not in {row["id"] for row in (await harness.call("task_list"))["tasks"]}
    done, = (await harness.call("task_list", {"status": "done"}))["tasks"]
    assert (done["id"], done["evidence_ids"]) == (task["id"], [evidence["id"]])


@pytest.mark.asyncio
async def test_manual_external_lookup_returns_parsed_citation(harness, sample_gedcom_path):
    path = Path(sample_gedcom_path)
    path.write_text(path.read_text().replace(
        "2 PLAC Springfield, Illinois\n1 DEAT",
        "2 PLAC Springfield, Illinois\n2 SOUR @S1@\n3 _APID 1,123::456\n1 DEAT", 1,
    ).replace("0 TRLR", "0 @S1@ SOUR\n1 TITL Birth register\n0 TRLR"))
    result = await harness.call("external_lookup", {
        "system": "links", "xref": "@I1@", "attach": True,
    })
    assert result["system"] == "links"
    hit, = result["hits"]
    assert hit["url"] == "https://www.ancestry.com/discoveryui-content/view/456:123"
    assert result["attached_ids"] == []


@pytest.mark.asyncio
async def test_reload_replaces_workflow_and_registers_snapshot(
    harness, sample_gedcom_path, tmp_path
):
    before = await harness.call("snapshot_register")
    support = await harness.call("person_support", {"xref": "@I1@"})
    assert support["person"]["name"] == "John Smith"
    path = Path(sample_gedcom_path)
    path.write_text(path.read_text().replace("John /Smith/", "Aaron /Smith/", 1)
                    .replace("2 GIVN John", "2 GIVN Aaron", 1))
    await harness.call("reload")

    after, original = EvidenceStore(tmp_path / "evidence.db").list_snapshots()
    assert original["id"] == before["id"]
    assert after["sha256"] != original["sha256"]
    assert after["tree_name"] == original["tree_name"]
    assert (await harness.call("snapshot_register"))["id"] == after["id"]
    support = await harness.call("person_support", {"xref": "@I1@"})
    assert support["person"]["name"] == "Aaron Smith"


@pytest.mark.asyncio
async def test_assertion_and_correction_reviews(harness):
    evidence = await harness.call("evidence_add", {
        "kind": "record", "title": "Synthetic birth certificate", "persons": ["@I5@"],
    })
    assertion = await harness.call("assertion_add", {
        "subject": "James Smith", "predicate": "birth_date", "obj": "4 OCT 1905",
        "confidence": 0.9, "evidence_ids": [evidence["id"]],
    })
    await harness.call("assertion_update", {"assertion_id": assertion["id"], "status": "supported"})
    support = await harness.call("person_support", {"xref": "@I5@"})
    claim, = support["assertions"]
    assert (claim["status"], claim["evidence_ids"]) == ("supported", [evidence["id"]])
    brief = await harness.call("research_brief", {"xref": "@I5@"})
    assert evidence["title"] in brief["markdown"]

    correction = await harness.call("correction_add", {
        "person_xref": "@I5@", "field": "birth_date", "current": "3 OCT 1905",
        "proposed": "4 OCT 1905", "rationale": "The birth certificate supports the new date.",
        "evidence_ids": [evidence["id"]],
    })
    await harness.call("correction_update", {
        "correction_id": correction["id"], "status": "applied_in_ancestry",
    })
    assert (await harness.call("corrections_list"))["corrections"] == []
    applied, = (await harness.call("corrections_list", {
        "status": "applied_in_ancestry",
    }))["corrections"]
    assert (applied["proposed"], applied["evidence_ids"]) == ("4 OCT 1905", [evidence["id"]])


@pytest.mark.asyncio
async def test_unknown_person_raises_lookup_error(harness):
    with pytest.raises(LookupError, match="@I9999@.*not found"):
        await harness.call("person_support", {"xref": "@I9999@"})
