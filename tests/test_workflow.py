"""Consumer-level tests for the research overlay workflow."""

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from genealogy_agent.external import ExternalHit
from genealogy_agent.external.http import PoliteClient, RateLimited
from genealogy_agent.external.nara import MissingCredentials
from genealogy_agent.gedcom_parser import Citation, Source
from genealogy_agent.workflow import ResearchWorkflow


@pytest.fixture
def workflow(tree, config, tmp_path):
    config["app"]["evidence_db"] = str(tmp_path / "research" / "evidence.db")
    return ResearchWorkflow.from_config(config, tree, "sample")


@pytest.fixture
def cited_workflow(workflow):
    source = Source("@S1@", "Sample census")
    person = workflow.tree.persons["@I1@"]
    person.citation_details.append(Citation("BIRT", source.xref, "Page 4", apid="1,432::123"))
    workflow.tree.sources[source.xref] = source
    return workflow


def test_register_snapshot_is_idempotent(workflow):
    export = Path(workflow.tree.source_file)
    expected_digest = sha256(export.read_bytes()).hexdigest()
    first = workflow.register_snapshot()
    assert first["sha256"] == expected_digest
    assert first["persons"] == 8
    assert first["families"] == 3
    assert first["tree_name"] == "sample"
    assert workflow.register_snapshot() == first
    assert workflow.store.list_snapshots() == [first]


def test_verify_counts_and_records_every_edge_before_filtering(workflow, monkeypatch):
    scored = []
    score_edge = workflow.verifier.score_edge

    def track_edge(*edge):
        score = score_edge(*edge)
        scored.append(score)
        return score

    monkeypatch.setattr(workflow.verifier, "score_edge", track_edge)
    result = workflow.verify_tree(name="William Smith", limit=1)
    assert result["root"]["xref"] == "@I3@"
    assert result["total_edges"] == len(scored) == 3  # Two parents and their spouse edge.
    assert sum(result["histogram"].values()) == 3
    weakest, = result["edges"]
    assert weakest["score"] == min(edge.score for edge in scored)
    assert "All 3 scored relationships" in result["markdown"]
    stored = workflow.store.latest_scores()
    assert len(stored) == 3
    snapshot_id = workflow.store.list_snapshots()[0]["id"]
    assert {row["run_id"] for row in stored} == {result["run_id"]}
    assert {row["snapshot_id"] for row in stored} == {snapshot_id}

    preview = workflow.verify_tree(xref="@I3@", grades=[], record=False)
    assert preview["run_id"] is None
    assert preview["edges"] == []
    assert preview["histogram"] == result["histogram"]
    assert workflow.store.latest_scores() == stored
    with pytest.raises(ValueError, match="grade"):
        workflow.verify_tree(grades=["ungraded"])


def test_person_support_combines_links_and_tree_qualified_evidence(cited_workflow):
    workflow = cited_workflow
    evidence = workflow.evidence_add("record", "Sample census record", persons=["John Smith"])
    other = ResearchWorkflow(workflow.tree, workflow.store, "another-tree")
    other.evidence_add("note", "Unrelated research", persons=["@I1@"])
    support = workflow.person_support(xref="@I1@")
    assert set(support) == {
        "person", "support", "edges", "links", "evidence", "assertions", "tasks", "external_ids",
    }
    assert support["person"]["name"] == "John Smith"
    assert {edge["kind"] for edge in support["edges"]} == {"spouse", "parent_child"}
    assert support["links"][0]["url"] == "https://www.ancestry.com/discoveryui-content/view/123:432"
    assert support["evidence"] == [evidence]
    assert workflow.evidence_search("Sample census", person="John Smith") == [evidence]


def test_sync_tasks_upserts_priorities_and_preserves_work(workflow):
    # A parent born after the child yields a conflicted verifier task.
    workflow.tree.persons["@I1@"].birth_date = "1 JAN 1880"
    first = workflow.sync_tasks(xref="@I3@")
    tasks = {task["key"]: task for task in workflow.task_list(status="", limit=None)}
    assert first == {"created": len(tasks), "updated": 0, "total_open": len(tasks)}
    for avenue in workflow.planner.avenues(root_xref="@I3@"):
        assert tasks[f"avenue:{avenue.kind}:{avenue.person_xref}"]["priority"] == avenue.priority
    key = "verify:parent_child:@I1@>@I3@"
    task = tasks[key]
    assert task["kind"] == "verify_conflicted"
    assert task["priority"] == max(0.9, 1 - task["details"]["score"])
    assert task["details"]["signals"] and task["details"]["questions"]
    evidence = workflow.evidence_add("note", "Check the birth date", persons=["@I3@"])
    changed = workflow.task_update(task["id"], "in_progress", "Checking sources", [evidence["id"]])
    assert changed["status"] == "in_progress"
    assert changed["notes"][-1]["note"] == "Checking sources"
    assert changed["evidence_ids"] == [evidence["id"]]

    second = workflow.sync_tasks(xref="@I3@")
    assert second == {"created": 0, "updated": len(tasks), "total_open": len(tasks) - 1}
    after = {task["key"]: task for task in workflow.task_list(status="", limit=None)}
    assert {key: row["id"] for key, row in after.items()} == {
        key: row["id"] for key, row in tasks.items()
    }
    assert after[key]["status"] == changed["status"]
    assert after[key]["notes"] == changed["notes"]
    assert after[key]["evidence_ids"] == changed["evidence_ids"]
    with pytest.raises(ValueError, match="status"):
        workflow.task_update(task["id"], "invalid")


def test_avenue_only_sync_starts_a_research_brief(workflow):
    workflow.sync_tasks(xref="@I3@", include_verifier=False, limit=1)
    tasks = workflow.task_list()
    assert len(tasks) == 1
    assert tasks[0]["origin"] == "avenue"
    brief = workflow.research_brief(xref=tasks[0]["person_xref"])
    name = workflow.tree.persons[tasks[0]["person_xref"]].full_name
    assert name in brief
    assert "## Open tasks" in brief
    assert tasks[0]["title"] in brief
    assert "## Suggested next lookups" in brief


def test_links_use_local_citations_only(cited_workflow, monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Link building must not initialize an external client")

    monkeypatch.setattr(cited_workflow, "_client", fail)
    person = cited_workflow.tree.persons["@I1@"]
    person.notes.append("Memorial: https://www.findagrave.com/memorial/2866/sample")
    result = cited_workflow.external_lookup("links", xref=person.xref, attach=True)
    assert {hit["url"] for hit in result["hits"]} == {
        "https://www.ancestry.com/discoveryui-content/view/123:432",
        "https://www.findagrave.com/memorial/2866",
    }
    assert result["attached_ids"] == []
    assert cited_workflow.evidence_search() == []


def test_live_lookup_adapter_attaches_wikitree_and_loc_but_not_nara(workflow):
    def search_wikitree(first, last, birth_year, death_year):
        assert (first, last, birth_year, death_year) == ("John", "Smith", 1850, 1920)
        return [{"Name": "Smith-1", "FirstName": "John", "LastNameAtBirth": "Smith"}]

    def search_loc(name, place, year_from, year_to, limit):
        assert (name, place, year_from, year_to) == (
            "John Smith", "Springfield, Illinois", 1850, 1920,
        )
        assert limit == 1
        return [ExternalHit("loc", "newspaper", "newspaper-id", "Sample newspaper",
                            "https://www.loc.gov/item/example/")]

    def search_nara(query, limit):
        assert "John Smith" in query and "Springfield, Illinois" in query
        assert "1850" in query and "1920" in query
        return [ExternalHit("nara", "catalog", "42", "Sample catalog lead",
                            "https://catalog.archives.gov/id/42")]

    xref = "@I1@"
    workflow = ResearchWorkflow(workflow.tree, workflow.store, "sample", clients={
        "wikitree": SimpleNamespace(search_person=search_wikitree),
        "loc": lambda: SimpleNamespace(search=search_loc),
        "nara": SimpleNamespace(search=search_nara),
    })
    for system in ("wikitree", "loc"):
        result = workflow.external_lookup(system, xref=xref, limit=1, attach=True)
        assert result["hits"][0]["url"].startswith("https://")
        evidence, = workflow.evidence_search(person=xref, system=system)
        assert result["attached_ids"] == [evidence["id"]]
        assert evidence["persons"] == [xref]
    nara = workflow.external_lookup("nara", name="John Smith", attach=True)
    assert nara["hits"][0]["external_id"] == "42"
    assert nara["attached_ids"] == []
    assert any("transient" in note for note in nara["notes"])
    assert workflow.evidence_search(system="nara") == []


def test_wikitree_lookup_uses_configured_app_id(workflow, monkeypatch):
    def fake_get_json(self, params):
        assert params["appId"] == "sample-workflow"
        assert params["FirstName"] == "John"
        assert params["LastName"] == "Smith"
        return [{"matches": [{"Name": "Smith-1"}]}]

    monkeypatch.setattr(PoliteClient, "get_json", fake_get_json)
    client = ResearchWorkflow(workflow.tree, workflow.store, external={
        "wikitree_app_id": "sample-workflow", "cache_dir": None,
    })
    result = client.external_lookup("wikitree", query="John Smith")
    assert result["hits"][0]["url"] == "https://www.wikitree.com/wiki/Smith-1"


@pytest.mark.parametrize("error", [RateLimited(90), MissingCredentials("NARA key is required")])
def test_external_client_errors_become_value_errors(workflow, error):
    def search(*args, **kwargs):
        raise error

    workflow = ResearchWorkflow(workflow.tree, workflow.store, clients={
        "nara": SimpleNamespace(search=search),
    })
    with pytest.raises(ValueError, match=str(error)):
        workflow.external_lookup("nara", query="Sample query")


def test_assertion_and_correction_lifecycle(workflow):
    evidence = workflow.evidence_add("document", "Sample deed", persons=["@I1@"])
    cited = [evidence["id"]]
    assertion = workflow.assertion_add("John Smith", "external_id", "wikitree:Smith-1", 0.8, cited)
    assert assertion["status"] == "proposed"
    assert assertion["evidence_ids"] == cited
    reviewed = workflow.assertion_update(assertion["id"], "supported", "Compared with deed")
    assert reviewed["note"] == "Compared with deed"
    assert reviewed["status"] == "supported"
    support = workflow.person_support(xref="@I1@")
    assert support["assertions"] == support["external_ids"] == [reviewed]

    correction = workflow.correction_add(
        "@I1@", "birth_place", "Springfield, Illinois", "Decatur, Illinois", "See deed", cited,
    )
    assert workflow.corrections_list() == [correction]
    assert correction["evidence_ids"] == cited
    applied = workflow.correction_update(correction["id"], "applied_in_ancestry", "Edited manually")
    assert applied["status"] == "applied_in_ancestry"
    assert applied["note"] == "Edited manually"
    assert not workflow.corrections_list()
    assert workflow.corrections_list(status="applied_in_ancestry") == [applied]
    assert workflow.tree.persons["@I1@"].birth_place == "Springfield, Illinois"


@pytest.mark.parametrize(
    "method", ["person_support", "verify_tree", "sync_tasks", "research_brief"],
)
def test_unknown_person_reports_lookup_error(workflow, method):
    with pytest.raises(LookupError, match="Candidates:.*John Smith"):
        getattr(workflow, method)(name="Missing Smith")


def test_updates_cannot_touch_another_trees_records(workflow, tree):
    other = ResearchWorkflow(tree, workflow.store, "other")
    workflow.sync_tasks(xref="@I3@")
    task_id = workflow.task_list()[0]["id"]

    with pytest.raises(ValueError, match="Unknown task ID"):
        other.task_update(task_id, "done")
    assert workflow.task_update(task_id, "done")["status"] == "done"


def test_negative_limit_returns_empty_list(workflow):
    workflow.sync_tasks(xref="@I3@")
    assert workflow.task_list(limit=-1) == []
    assert workflow.evidence_search(person="@I1@", limit=-1) == []


def test_unknown_evidence_ids_are_rejected(workflow):
    workflow.sync_tasks(xref="@I3@")
    task_id = workflow.task_list()[0]["id"]
    with pytest.raises(ValueError, match="Unknown evidence ID: 9999"):
        workflow.task_update(task_id, "done", evidence_ids=[9999])
    assert workflow.task_list()[0]["status"] == "open"
    with pytest.raises(ValueError, match="Unknown evidence ID: 9999"):
        workflow.correction_add("@I1@", "birth_date", "1850", "1851", "typo", evidence_ids=[9999])
    assert workflow.corrections_list() == []


def test_snapshot_identity_is_the_parsed_export(workflow, tmp_path):
    parsed = workflow.register_snapshot()
    Path(workflow.tree.source_file).write_text("0 HEAD\n0 TRLR\n")
    assert workflow.register_snapshot() == parsed
