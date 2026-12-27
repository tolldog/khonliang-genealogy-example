import json
from string import ascii_lowercase

import pytest
from khonliang.mcp.server import KhonliangMCPServer

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.forest import TreeForest
from genealogy_agent.gedcom_parser import Citation
from genealogy_agent.importer import GedcomImporter
from genealogy_agent.mcp_server import GenealogyMCPServer
from genealogy_agent.workflow import ResearchWorkflow
from tests.test_genealogy_guide import _FakeApp


WORKFLOW_TOOLS = {
    "verify_tree", "confidence_report", "person_support", "tasks_sync", "task_list", "task_update",
    "evidence_add", "evidence_search", "external_lookup", "assertion_add", "assertion_update",
    "correction_add", "corrections_list", "correction_update", "research_brief",
    "snapshot_register", "graph_clusters", "graph_anomalies", "judge_person_fit", "fit_review",
    "people_by_place", "events_by_place", "probable_locations", "nearest_presence",
    "place_summary", "home_ranges", "migrations", "neighbourhoods", "rank_sources",
    "coverage_report",
}


@pytest.fixture
def workflow(tree, tmp_path):
    return ResearchWorkflow(tree, EvidenceStore(tmp_path / "evidence.db"), current_year=2026)


@pytest.fixture
def create_tools(monkeypatch, tree):
    def create(**kwargs):
        app = _FakeApp()
        monkeypatch.setattr(KhonliangMCPServer, "create_app", lambda self: app)
        return GenealogyMCPServer(tree=tree, **kwargs).create_app().registered

    return create


def test_workflow_tools_and_guide_follow_configuration(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    assert WORKFLOW_TOOLS <= tools.keys()
    assert "tree_summary" in tools
    for topic in ("tools", "workflow"):
        guide = tools["genealogy_guide"](topic=topic)
        assert all(name in guide for name in WORKFLOW_TOOLS)
    integrations = tools["genealogy_guide"](topic="integrations")
    assert "links for manual review only" in integrations
    assert "NARA results are transient" in integrations

    basic = create_tools()
    assert WORKFLOW_TOOLS.isdisjoint(basic.keys())
    for topic in ("tools", "workflow"):
        guide = basic["genealogy_guide"](topic=topic)
        assert not any(name in guide for name in WORKFLOW_TOOLS)


def test_library_dedupe_mcp_preview_does_not_remove_search_results(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    store = workflow.library_store()
    text = "Quarry " + " ".join(
        f"synthetic{first}{second}" for first in "abcd" for second in ascii_lowercase
    )
    scans = []
    for external_id in ("earlier", "later"):
        volume = store.upsert_volume(
            source="internet_archive",
            external_id=external_id,
            title="Synthetic County History",
            state="Ohio",
            status="indexed",
        )
        store.add_pages(volume, [(0, "1", text)])
        scans.append(volume)

    preview = json.loads(tools["library_dedupe"](dry_run=True))
    assert preview["pairs"][0]["duplicate_id"] == scans[1]
    hits = json.loads(tools["library_search"]("quarry"))
    assert [row["volume_id"] for row in hits] == scans
    applied = json.loads(tools["library_dedupe"]())
    assert applied["pairs"] == preview["pairs"]
    hits = json.loads(tools["library_search"]("quarry"))
    assert [row["volume_id"] for row in hits] == scans[:1]


def test_verify_tree_returns_markdown_and_filtered_json(create_tools, workflow):
    verify = create_tools(workflow=workflow)["verify_tree"]
    result = json.loads(verify(name="William Smith", limit=1, format="json"))
    assert result["total_edges"] > 1
    edge, = result["edges"]
    grade = edge["grade"]
    assert result["run_id"] is not None
    report = verify(name="William Smith", grades=f" {grade}, {grade} ")
    assert "| Grade | Edges |" in report
    assert f"{grade} (" in report
    assert "markdown" in verify(format="html")


def test_confidence_report_renders_branch_as_json_and_markdown(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    verify = json.loads(tools["verify_tree"](name="William Smith", generations=1, format="json"))
    report = tools["confidence_report"]
    result = json.loads(report(xref="@I3@", generations=1, format="json"))
    assert result["histogram_by_generation"]["1"] == verify["histogram"]
    assert result["trend"]["latest"]["run_id"] == verify["run_id"]
    assert "Relationship confidence" in report(xref="@I3@")


def test_place_tools_filter_and_return_documented_events(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    results = json.loads(tools["events_by_place"](event_type="birth", admin1="IL", limit=1))
    event, = results
    assert event["admin1"] == "illinois" and event["event_type"] == "birth"
    assert any(p["source_ref"] == event["source_ref"] for p in json.loads(
        tools["probable_locations"](xref=event["xref"]),
    ))


def test_graph_tools_filter_clusters_and_anomalies(create_tools, workflow):
    for xref in ("@I1@", "@I2@"):
        workflow.tree.persons[xref].birth_place = "Springfield, Sangamon County, Illinois"
    tools = create_tools(workflow=workflow)
    row, = json.loads(tools["graph_clusters"](
        kinds="place_decade", place="Sangamon", decade=1850, min_size=2,
    ))
    assert row["key"] == "sangamon, illinois|1850s"
    assert row["kin_components"] == 1
    anomaly, = json.loads(tools["graph_anomalies"](kinds="kin_place_gap", limit=1))
    assert anomaly["kind"] == "kin_place_gap"


def test_surname_lines_reads_reviewed_overlay(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    evidence = workflow.store.add_evidence("record", "Synthetic marriage record")
    claim = json.loads(tools["assertion_add"](
        subject="@I3@", predicate="name_variant", obj="Smithe", confidence=.9,
        evidence_ids=str(evidence),
    ))
    tools["assertion_update"](assertion_id=claim["id"], status="confirmed")
    result = json.loads(tools["surname_lines"](xref="@I5@"))
    line = next(row for row in result["lines"] if row["oldest_xref"] == "@I1@")
    assert {"Smith", "Smithe"} <= set(line["search_keys"]["surnames"])
    ancestry = json.loads(tools["lines_for"](xref="@I5@"))
    assert ancestry["lines"][0]["junction"]["ancestor_xref"] == "@I3@"
    assert {"Smith", "Smithe"} <= set(ancestry["lines"][0]["search_keys"]["surnames"])


def test_sync_tasks_and_link_evidence(create_tools, workflow):
    tools = create_tools(workflow=workflow)
    summary = json.loads(tools["tasks_sync"](name="William Smith"))
    assert summary["total_open"] > 0
    task = json.loads(tools["task_list"]())[0]
    assert task["status"] == "open"

    evidence = json.loads(tools["evidence_add"](
        kind="note", title="Synthetic research note", persons=" @I3@, @I4@ ",
    ))
    for person in ("@I3@", "@I4@"):
        matches = json.loads(tools["evidence_search"](person=person))
        assert [item["id"] for item in matches] == [evidence["id"]]
    updated = json.loads(tools["task_update"](
        task_id=task["id"], status="done", evidence_ids=f" {evidence['id']}, ",
    ))
    assert updated["evidence_ids"] == [evidence["id"]]
    assert all(item["id"] != task["id"] for item in json.loads(tools["task_list"]()))
    assert "comma-separated integers" in tools["task_update"](
        task_id=task["id"], status="done", evidence_ids="not an id",
    )


def test_manual_lookup_links_and_person_errors(create_tools, workflow, tree):
    tree.persons["@I3@"].citation_details.append(Citation("BIRT", "@S1@", apid="1, 123::456"))
    tools = create_tools(workflow=workflow)
    result = json.loads(tools["external_lookup"](system="links", xref="@I3@"))
    assert result["system"] == "links"
    assert result["hits"][0]["url"] == "https://www.ancestry.com/discoveryui-content/view/456:123"
    assert result["attached_ids"] == []
    error = tools["person_support"](xref="@I9999@")
    assert "@I9999@" in error and "not found" in error


def test_import_registers_the_imported_tree_in_the_shared_store(
    create_tools, workflow, sample_gedcom_path, tmp_path,
):
    forest = TreeForest()
    forest.load("ancestry", sample_gedcom_path)
    tools = create_tools(workflow=workflow, forest=forest, importer=GedcomImporter(forest))
    original = json.loads(tools["snapshot_register"]())
    assert json.loads(tools["snapshot_register"]())["id"] == original["id"]

    assert "rejected" not in tools["import_gedcom"](sample_gedcom_path, name="research_export")
    imported, = workflow.store.list_snapshots("research_export")
    assert imported["id"] != original["id"]
    assert imported["sha256"] == original["sha256"]
    assert "rejected" in tools["import_gedcom"](str(tmp_path / "missing.ged"), name="missing")
    assert not workflow.store.list_snapshots("missing")


def test_import_of_active_tree_refreshes_workflow_tools(
    create_tools, workflow, sample_gedcom_path, tmp_path,
):
    from tests.conftest import SAMPLE_GEDCOM

    forest = TreeForest()
    forest.load("ancestry", sample_gedcom_path)
    tools = create_tools(workflow=workflow, forest=forest, importer=GedcomImporter(forest))
    newer = tmp_path / "newer.ged"
    newer.write_text(SAMPLE_GEDCOM.replace(
        "0 TRLR", "0 @I99@ INDI\n1 NAME Zed /Newcomer/\n1 BIRT\n2 DATE 1901\n0 TRLR",
    ))

    assert "rejected" not in tools["import_gedcom"](str(newer), name=workflow.tree_name)
    assert json.loads(tools["snapshot_register"]())["persons"] == 9
    assert "Zed Newcomer" in tools["person_support"](xref="@I99@")


def test_verify_tree_preview_does_not_record(create_tools, workflow):
    verify = create_tools(workflow=workflow)["verify_tree"]
    assert json.loads(verify(format="json", record=False))["run_id"] is None
    assert json.loads(verify(format="json"))["run_id"] is not None
