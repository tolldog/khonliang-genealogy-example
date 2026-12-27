"""Consumer-level tests for the research overlay workflow."""

from hashlib import sha256
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import pytest

from genealogy_agent.external import ExternalHit
from genealogy_agent.external.http import PoliteClient, RateLimited
from genealogy_agent.external.nara import MissingCredentials
from genealogy_agent.gedcom_parser import Citation, Family, GedcomTree, Person, Residence, Source
from genealogy_agent.verification import TreeVerifier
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


@pytest.fixture
def graph_workflow(workflow):
    tree = GedcomTree()
    county = "Somerset County, Maryland"
    people = [
        Person("@P@", "Nora", "Ross", birth_date="1860", residences=[Residence("1884", county)]),
        Person("@D1@", "Jamie", "Ross", birth_date="1885", birth_place=county,
               citation_details=[Citation("BIRT", "@S@", "Birth 1")]),
        Person("@D2@", "Jamie", "Ross", birth_date="1886", birth_place=county,
               citation_details=[Citation("BIRT", "@S@", "Birth 2")]),
        Person("@G1@", "Joan", "Clark", birth_date="1900", birth_place="York County, Virginia"),
        Person("@G2@", "Drew", "Clark", birth_date="1880", birth_place=county),
    ]
    for group, pages in (
        ("C", (("1", "2"), ("1",), ("2",))),
        ("X", (("3", "4", "5"), ("3", "5"), ("4",))),
    ):
        people.extend(Person(
            f"@{group}{i}@", citation_details=[Citation("INDI", "@S@", f"Record {p}") for p in ps],
        ) for i, ps in enumerate(pages, 1))
    tree.persons.update((person.xref, person) for person in people)
    tree.families["@F1@"] = Family("@F1@", "@P@", children=["@D1@", "@D2@"])
    tree.families["@F2@"] = Family("@F2@", "@G1@", children=["@G2@"])
    tree.sources["@S@"] = Source("@S@", "County Birth Register")
    return workflow.for_tree(tree, "graph")


def test_graph_clusters_filter_and_apply_reviewed_overlay(graph_workflow):
    workflow = graph_workflow

    def cluster():
        row, = workflow.graph_clusters(
            "place_decade", min_size=4, place="Somerset County, MD", decade=1880, limit=1,
        )
        return row

    before = cluster()
    assert before["members"] == ["@D1@", "@D2@", "@G2@", "@P@"]
    assert before["kin_components"] == 2
    assert all('"somerset, maryland" 1880s' in key for key in before["search_keys"])
    assert '"Drew Clark"' in before["search_keys"][0]
    assert not workflow.graph_clusters("place_decade", place="Somerset, MD", decade=1890)
    assert not workflow.graph_clusters("place_decade", min_size=5)

    _assertion(workflow, "@D1@", "child_of", "@P@", status="refuted")
    assert cluster()["kin_components"] == 3
    _assertion(workflow, "@G2@", "child_of", "@P@", status="confirmed")
    assert cluster()["kin_components"] == 2
    assert not workflow.graph_anomalies(["name_set_duplicate"])
    other = workflow.for_tree(workflow.tree, "other")
    duplicate, = other.graph_anomalies(["name_set_duplicate"])
    assert duplicate["persons"] == ["@D1@", "@D2@"]
    split, = workflow.graph_anomalies("shared_record_split", limit=1)
    assert split["persons"][0] == "@X1@"
    assert not workflow.graph_anomalies([], limit=2)
    with pytest.raises(ValueError, match="Unknown graph kind"):
        workflow.graph_anomalies("unrecognized")


def test_sync_graph_tasks_use_confidence_before_anomaly_strength(graph_workflow):
    workflow = graph_workflow
    workflow.sync_tasks()
    first = workflow.task_list(origin="graph", limit=None)
    assert [task["key"] for task in first] == [
        "graph:kin_place_gap:@G1@",
        "graph:kin_place_gap:@G2@",
        "graph:shared_record_split:@X1@",
        "graph:shared_record_split:@C1@",
        "graph:duplicate_profile:@F1@|@D1@|@D2@",
    ]
    gap, child_gap, more_records, fewer_records, duplicate = first
    assert gap["details"]["confidence_grade"] == "conflicted"
    assert duplicate["details"]["confidence_grade"] == "strong"
    assert gap["details"]["score"] < duplicate["details"]["score"]
    conflict, = workflow.task_list(kind="verify_conflicted")
    assert conflict["priority"] > gap["priority"] > duplicate["priority"]
    assert gap["priority"] == pytest.approx(conflict["priority"] * 0.85)
    assert more_records["priority"] == fewer_records["priority"]
    assert more_records["details"]["score"] > fewer_records["details"]["score"]
    assert gap["details"]["persons"] == ["@G1@", "@G2@"]
    assert "county and decade" in gap["details"]["detail"]
    place_cluster, = workflow.graph_clusters("place_decade", place="Somerset")
    assert not gap["details"]["search_keys"]
    assert child_gap["details"]["search_keys"] == duplicate["details"]["search_keys"]
    assert child_gap["details"]["search_keys"] == place_cluster["search_keys"]
    assert fewer_records["details"]["search_keys"] == []

    workflow.task_update(gap["id"], "in_progress", "Checking the locations.")
    result = workflow.sync_tasks()
    assert result["created"] == 0
    second = workflow.task_list(origin="graph", status="", limit=None)
    assert [(task["key"], task["id"]) for task in second] == [
        (task["key"], task["id"]) for task in first
    ]
    assert second[0]["status"] == "in_progress"


def test_branch_sync_queues_only_touching_anomalies_with_full_edge_confidence(graph_workflow):
    graph_workflow.sync_tasks(xref="@G2@", generations=0)
    gaps = graph_workflow.task_list(origin="graph")
    assert [task["key"] for task in gaps] == [
        "graph:kin_place_gap:@G1@", "graph:kin_place_gap:@G2@",
    ]
    assert all(task["details"]["confidence_grade"] == "conflicted" for task in gaps)


def test_graph_task_ids_survive_changes_to_the_member_list(graph_workflow):
    workflow = graph_workflow
    workflow.sync_tasks()
    before = {row["key"]: row for row in workflow.task_list(origin="graph")}
    workflow.tree.persons["@G3@"] = Person(
        "@G3@", "Dale", "Clark", birth_date="1881", birth_place="York County, Virginia",
    )
    workflow.tree.families["@F2@"].children.append("@G3@")
    workflow.tree.persons["@X4@"] = Person(
        "@X4@", citation_details=[Citation("INDI", "@S@", "Record 5")],
    )

    workflow.sync_tasks()
    after = {row["key"]: row for row in workflow.task_list(origin="graph")}
    for key, added in (
        ("graph:kin_place_gap:@G1@", "@G3@"), ("graph:shared_record_split:@X1@", "@X4@"),
    ):
        assert after[key]["id"] == before[key]["id"]
        assert added not in before[key]["details"]["persons"]
        assert added in after[key]["details"]["persons"]


def test_duplicate_task_id_uses_the_family_match_not_its_current_members(workflow):
    tree = GedcomTree()
    names = ("Alec", "Nora", "Jamie")
    for family in (1, 2):
        refs = [f"@D{family}{i}@" for i in range(3)]
        for xref, name in zip(refs, names, strict=True):
            tree.persons[xref] = Person(xref, name, "Sample")
        family_xref = f"@F{family}@"
        tree.families[family_xref] = Family(family_xref, refs[0], refs[1], [refs[2]])
    workflow = workflow.for_tree(tree, "duplicates")
    workflow.sync_tasks()
    before, = workflow.task_list(kind="duplicate_profile")
    assert before["key"] == "graph:duplicate_profile:@F1@|@F2@"

    tree.persons["@D13@"] = Person("@D13@", "Chase", "Sample")
    tree.families["@F1@"].children.append("@D13@")
    workflow.sync_tasks()
    after, = workflow.task_list(kind="duplicate_profile")
    assert after["id"] == before["id"]
    assert "@D13@" in after["details"]["persons"]


def test_kin_gaps_need_a_low_confidence_subject_and_respect_their_cap(graph_workflow):
    workflow = graph_workflow
    workflow.tree.persons["@D1@"].birth_place = "York County, Virginia"
    assert any(row["persons"][0] == "@D1@" for row in workflow.graph_anomalies("kin_place_gap"))
    workflow.sync_tasks(kin_place_gap_limit=1)
    gap, = workflow.task_list(kind="kin_place_gap")
    assert gap["person_xref"] in {"@G1@", "@G2@"}

    workflow.sync_tasks(kin_place_gap_limit=0)
    assert not workflow.task_list(kind="kin_place_gap")
    superseded, = workflow.task_list(kind="kin_place_gap", status="wontfix")
    assert superseded["id"] == gap["id"]
    workflow.sync_tasks(kin_place_gap_limit=2)
    gaps = workflow.task_list(kind="kin_place_gap")
    assert {row["person_xref"] for row in gaps} == {"@G1@", "@G2@"}
    assert any(row["id"] == gap["id"] for row in gaps)


def test_sync_supersedes_stale_tasks_without_touching_research_history(graph_workflow):
    workflow = graph_workflow
    legacy = "graph:kin_place_gap:@G1@,@G2@"
    missing_edge = "verify:parent_child:@G2@>@D2@"
    protected = {
        "graph:duplicate_profile:working": ("in_progress", ""),
        "graph:duplicate_profile:blocked": ("blocked", ""),
        "graph:duplicate_profile:noted": ("open", "I checked the register."),
    }
    for key in (legacy, missing_edge, *protected):
        kind = "verify_weak" if key.startswith("verify:") else "kin_place_gap"
        task_id = workflow.store.upsert_task(
            key, kind, "@G2@", "Old lead", priority=0.5, tree_name=workflow.tree_name,
        )
        if key in protected:
            workflow.task_update(task_id, *protected[key])
    workflow.sync_tasks()
    rows = {row["key"]: row for row in workflow.task_list(status="", limit=None)}
    for key in (legacy, missing_edge):
        row = rows[key]
        assert row["status"] == "wontfix"
        note, = row["notes"]
        assert note["note"] == f"superseded by sync {row['updated_at']}"
    assert rows[legacy]["updated_at"] == rows[missing_edge]["updated_at"]
    for key, (status, note) in protected.items():
        assert rows[key]["status"] == status
        assert [row["note"] for row in rows[key]["notes"]] == ([note] if note else [])


def test_large_sync_queues_about_two_thousand_tasks_under_five_seconds(workflow):
    tree = GedcomTree()
    for i in range(700):
        parent, child, family = f"@P{i}@", f"@C{i}@", f"@F{i}@"
        county = f"District {i % 25} County, Ohio"
        tree.persons[parent] = Person(
            parent, "Parent", f"Sample{i}", birth_date="1860", birth_place=county,
        )
        tree.persons[child] = Person(
            child, "Child", f"Sample{i}", birth_date="1890", birth_place=county,
        )
        tree.families[family] = Family(family, parent, children=[child])
    large = workflow.for_tree(tree, "large")
    start = perf_counter()
    result = large.sync_tasks(limit=1400)
    elapsed = perf_counter() - start
    assert result["created"] == result["total_open"] == 2100
    assert elapsed < 5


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
    score_edge = TreeVerifier.score_edge

    def track_edge(verifier, *edge, **kwargs):
        score = score_edge(verifier, *edge, **kwargs)
        scored.append(score)
        return score

    monkeypatch.setattr(TreeVerifier, "score_edge", track_edge)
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
    for avenue in workflow.research_avenues(xref="@I3@")["avenues"]:
        avenue_task = tasks[f"avenue:{avenue['kind']}:{avenue['person_xref']}"]
        assert avenue_task["priority"] == avenue["priority"]
        assert avenue_task["details"]["frontier"] is avenue["metadata"]["frontier"]
    key = "verify:parent_child:@I1@>@I3@"
    task = tasks[key]
    assert task["kind"] == "verify_conflicted"
    assert task["priority"] == max(row["priority"] for row in tasks.values())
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


def _assertion(workflow, subject, predicate, obj, status="supported"):
    return workflow.store.add_assertion(
        subject, predicate, obj, confidence=0.95, status=status, tree_name=workflow.tree_name,
    )


def test_sync_queues_confident_grades_after_conflicted_regardless_of_distance(workflow):
    source = Source("@S1@", "County birth register")
    workflow.tree.sources[source.xref] = source
    workflow.tree.persons["@I3@"].citation_details.append(Citation("NAME", source.xref))
    _assertion(workflow, "@I5@", "birth_date", "1905")
    _assertion(workflow, "@I4@", "child_of", "@I7@", status="refuted")

    workflow.sync_tasks(xref="@I5@", grades=["strong"])
    selected = workflow.task_list(origin="verifier", limit=None)
    assert selected and all(row["kind"] == "verify_strong" for row in selected)

    workflow.sync_tasks(xref="@I5@")
    rows = workflow.task_list(origin="verifier", limit=None)
    assert rows[0]["key"] == "verify:parent_child:@I7@>@I4@"
    assert rows[0]["kind"] == "verify_conflicted"
    expected = ["verify_conflicted", "verify_doubtful", "verify_weak", "verify_moderate",
                "verify_strong"]
    assert rows == sorted(rows, key=lambda row: (expected.index(row["kind"]),
                                               row["details"]["score"]))
    by_key = {row["key"]: row for row in rows}
    near = by_key["verify:parent_child:@I3@>@I5@"]
    assert near["details"]["anchor_distance"] == 0 < rows[0]["details"]["anchor_distance"]
    assert rows[0]["details"]["frontier"] is False
    assert near["id"] in {row["id"] for row in selected}
    assert any(row["kind"] == "verify_moderate" for row in rows)


def test_unlinked_avenue_uses_weak_confidence_band(workflow):
    avenues = workflow.research_avenues(kinds=["unsourced_vital"])["avenues"]
    unlinked = next(row for row in avenues if row["person_xref"] == "@I5@")
    assert unlinked["metadata"]["confidence_grade"] == "weak"
    assert unlinked["metadata"]["confidence_score"] == 0.55
    workflow.sync_tasks()
    tasks = workflow.task_list(limit=None)
    leaf = next(row for row in tasks if row["key"] == "avenue:unsourced_vital:@I5@")
    moderate = next(row for row in tasks if row["kind"] == "verify_moderate")
    assert leaf["priority"] == unlinked["priority"] > moderate["priority"]


@pytest.mark.parametrize("predicate,obj", [
    ("child_of", "John Smith"), ("spouse_of", "@i1@"), ("same_as", "John Smith"),
])
def test_relationship_assertion_resolves_the_object(workflow, predicate, obj):
    row = workflow.assertion_add("@I3@", predicate, obj, 0.9, note="Check the register")
    assert row["obj"] == "@I1@"
    if predicate == "child_of":
        workflow.assertion_update(row["id"], "refuted")
        scores = workflow.verify_tree(xref="@I3@", record=False)["edges"]
        assert scores[0]["grade"] == "conflicted"
        assert scores[0]["a_xref"] == "@I1@"


def test_small_sync_limit_still_queues_confident_verification_grades(workflow):
    source = Source("@S1@", "County birth register")
    workflow.tree.sources[source.xref] = source
    workflow.tree.persons["@I3@"].citation_details.append(Citation("BIRT", source.xref))

    _assertion(workflow, "@I2@", "spouse_of", "@I1@", status="refuted")
    workflow.sync_tasks(xref="@I3@", limit=1)
    tasks = workflow.task_list(origin="verifier")
    assert [task["kind"] for task in tasks] == [
        "verify_conflicted", "verify_strong",
    ]
    workflow.sync_tasks(xref="@I5@", limit=1)
    tasks = workflow.task_list(origin="verifier")
    assert "verify_moderate" in [task["kind"] for task in tasks]


def test_frontier_breaks_equal_confidence_task_ties(workflow):
    for person in workflow.tree.persons.values():
        person.birth_date = ""
        person.death_date = ""
    near_key = "verify:parent_child:@I3@>@I5@"
    far_key = "verify:parent_child:@I7@>@I4@"
    workflow.sync_tasks(xref="@I4@")
    workflow.sync_tasks(xref="@I5@")
    before = workflow.task_list(origin="verifier", limit=None)
    assert [row["key"] for row in before if row["key"] in (near_key, far_key)] == [
        far_key, near_key,
    ]

    _assertion(workflow, "@I5@", "birth_date", "1905")
    workflow.sync_tasks(xref="@I5@")
    near, far = (row for row in workflow.task_list(origin="verifier", limit=None)
                 if row["key"] in (near_key, far_key))
    assert (near["key"], far["key"]) == (near_key, far_key)
    assert near["details"]["score"] == far["details"]["score"]
    assert near["details"]["frontier"] is True and far["details"]["frontier"] is False
    assert (near["details"]["anchor_distance"], far["details"]["anchor_distance"]) == (1, 2)


@pytest.mark.parametrize("initial_grade", ["strong", "moderate", "weak"])
def test_only_initially_confident_tasks_auto_close_when_supported(workflow, initial_grade):
    if initial_grade == "strong":
        source = Source("@S1@", "County birth register")
        workflow.tree.sources[source.xref] = source
        workflow.tree.persons["@I3@"].citation_details.append(Citation("BIRT", source.xref))
    elif initial_grade == "weak":
        workflow.store.add_correction(
            "@I1@", "birth_date", "1850", "1851", "Check the register",
            tree_name=workflow.tree_name,
        )
    assertion_id = _assertion(workflow, "@I3@", "child_of", "@I1@", status="proposed")
    key = "verify:parent_child:@I1@>@I3@"

    def get_task():
        return next(row for row in workflow.task_list(status="", origin="verifier") if
                    row["key"] == key)

    workflow.sync_tasks(xref="@I3@")
    before = get_task()
    assert before["kind"] == f"verify_{initial_grade}"
    assert before["status"] == "open"
    workflow.assertion_update(assertion_id, "supported")
    for _ in range(2):
        workflow.sync_tasks(xref="@I3@")
        after = get_task()
        assert after["id"] == before["id"]
        assert after["kind"] == "verify_strong"
        if initial_grade == "weak":
            assert after["status"] == "open" and not after["notes"]
        else:
            assert after["status"] == "done"
            assert [note["note"] for note in after["notes"]] == [
                f"confirmed by assertion {assertion_id}",
            ]


def test_confidence_report_compares_runs_and_moves_the_frontier(workflow):
    first = workflow.verify_tree(xref="@I5@", generations=2)
    before = workflow.confidence_report(xref="@I5@")
    assert before["anchors"] == []
    assert before["frontier"] == []
    assert before["trend"]["delta"] is None

    _assertion(workflow, "@I5@", "birth_date", "1905")
    rooted = workflow.confidence_report(xref="@I5@")
    assert rooted["anchors"] == ["@I5@"]
    assert {(e["a_xref"], e["b_xref"]) for e in rooted["frontier"]} == {
        ("@I3@", "@I5@"), ("@I4@", "@I5@"),
    }

    _assertion(workflow, "@I5@", "child_of", "@I3@")
    _assertion(workflow, "@I8@", "spouse_of", "@I7@")
    second = workflow.verify_tree(xref="@I5@", generations=3)
    workflow.verify_tree(xref="@I4@")
    workflow.for_tree(workflow.tree, "other").verify_tree(xref="@I5@")
    report = workflow.confidence_report(xref="@I5@")
    assert report["anchors"] == ["@I3@", "@I5@"]
    frontier = report["frontier"]
    assert [(e["a_xref"], e["b_xref"]) for e in frontier] == [
        ("@I4@", "@I5@"), ("@I2@", "@I3@"), ("@I1@", "@I3@"),
    ]
    assert all(e["frontier"] and e["anchor_distance"] == 1 for e in frontier)
    assert report["histogram_by_generation"][1]["strong"] == 1
    trend = report["trend"]
    assert trend["latest"]["run_id"] == second["run_id"]
    assert trend["previous"]["run_id"] == first["run_id"]
    assert trend["latest"]["generations"] == 2
    assert trend["delta"] == {"strong_or_moderate": 1, "anchors": 2}
    assert "+1 strong or moderate links, +2 anchors" in report["markdown"]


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
    "method",
    ["person_support", "verify_tree", "confidence_report", "sync_tasks", "research_brief"],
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
