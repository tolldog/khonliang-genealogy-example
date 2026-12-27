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
        f"app:\n  gedcom: {Path(sample_gedcom_path).name}\n"
        f"  evidence_db: {tmp_path / 'evidence.db'}\n"
    )
    return AgentTestHarness(
        GenealogyAgent, agent_id="genealogy-primary", config_path=str(config_path),
    )


def test_skills_disclose_parameters(harness):
    person = {"tree", "name", "xref"}
    expected = {
        "tree_summary": {"tree"},
        "tree_search": {"tree", "query", "limit"},
        "tree_person": person,
        "tree_ancestors": person | {"generations"},
        "tree_descendants": person | {"generations"},
        "tree_migration": person | {"generations"},
        "tree_gaps": {"tree", "name"},
        "research_avenues": person | {"generations", "kinds", "limit", "format"},
        "forest_list": {"tree"},
        "reload": {"tree"},
    }
    for name, parameters in expected.items():
        skill = harness.assert_skill_exists(name)
        assert set(skill.input_schema) == parameters
        assert skill.metadata["read_only"] is (name != "reload")
        assert skill.description
    assert harness.assert_skill_exists("tree_search").input_schema["query"]["required"]


@pytest.mark.asyncio
async def test_person_lookup_by_name_with_family(harness):
    william = await harness.call("tree_person", {"name": "william smith"})
    assert william["xref"] == "@I3@"
    assert {p["name"] for p in william["parents"]} == {"John Smith", "Mary Jones"}
    assert [p["name"] for p in william["spouses"]] == ["Sarah Brown"]
    assert {p["name"] for p in william["children"]} == {"James Smith", "Elizabeth Smith"}


@pytest.mark.asyncio
async def test_person_lookup_by_xref_and_unknown_name(harness):
    james = await harness.call("tree_person", {"xref": "@I5@"})
    assert james["name"] == "James Smith"
    assert [p["name"] for p in james["siblings"]] == ["Elizabeth Smith"]
    with pytest.raises(LookupError, match=r"Joseph Smith.*Candidates:.*John Smith \(@I1@\)"):
        await harness.call("tree_person", {"name": "Joseph Smith"})


@pytest.mark.asyncio
async def test_ancestor_generations_and_cutoff(harness):
    result = await harness.call("tree_ancestors", {"xref": "@I5@", "generations": 2})
    assert result["root"] == "James Smith"
    assert {(p["xref"], p["generation"]) for p in result["ancestors"]} == {
        ("@I3@", 1), ("@I4@", 1), ("@I1@", 2), ("@I2@", 2), ("@I7@", 2), ("@I8@", 2),
    }
    result = await harness.call("tree_ancestors", {"xref": "@I5@", "generations": 1})
    assert {p["xref"] for p in result["ancestors"]} == {"@I3@", "@I4@"}


@pytest.mark.asyncio
async def test_migration_timeline_is_chronological(harness):
    result = await harness.call("tree_migration", {"xref": "@I5@", "generations": 2})
    assert result["root"] == "James Smith"
    assert [p["year"] for p in result["timeline"]] == [1850, 1855, 1860, 1862, 1878, 1882, 1905]
    assert result["timeline"][4]["death_place"] == "Denver, Colorado"


@pytest.mark.asyncio
async def test_search_descendants_and_tree_gaps(harness):
    result = await harness.call("tree_search", {"query": "Denver", "limit": 1})
    assert [p["name"] for p in result["people"]] == ["William Smith"]
    assert result["count"] == 1
    result = await harness.call("tree_descendants", {"xref": "@I1@", "generations": 1})
    assert [p["name"] for p in result["descendants"]] == ["William Smith"]
    result = await harness.call("tree_gaps", {"name": "William Smith"})
    assert result["dead_ends"] == 2
    assert "John Smith" in result["summary"]
    assert "Robert Brown" not in result["summary"]


@pytest.mark.asyncio
async def test_research_avenues_supports_filters_and_markdown(harness):
    pytest.importorskip("genealogy_agent.research_avenues")
    result = await harness.call("research_avenues", {
        "xref": "@I5@", "kinds": "unsourced_vital, missing_vital", "format": "markdown", "limit": 2,
    })
    assert result["root"] == "James Smith"
    assert 0 < result["count"] == len(result["avenues"]) <= 2
    assert all(a["kind"] in {"unsourced_vital", "missing_vital"} for a in result["avenues"])
    assert all(a["record_sets"] and a["search_queries"] for a in result["avenues"])
    assert result["avenues"][0]["title"] in result["markdown"]
    whole_tree = await harness.call("research_avenues", {"kinds": ["unsourced_vital"], "limit": 1})
    assert whole_tree["root"] is None
    assert whole_tree["avenues"][0]["generation"] is None
    assert "markdown" not in whole_tree
    with pytest.raises(ValueError, match="Unknown avenue kind"):
        await harness.call("research_avenues", {"kinds": ["unsupported"]})


@pytest.mark.asyncio
async def test_surname_lines_stop_at_the_scoped_generation(harness):
    result = await harness.call("surname_lines", {"xref": "@I5@", "generations": 1})
    line = next(row for row in result["lines"] if row["oldest_xref"] == "@I3@")
    assert [row["xref"] for row in line["generations"]] == ["@I3@", "@I5@"]
    assert line["end"] == "generation_limit"
    ancestry = await harness.call("lines_for", {"xref": "@I5@", "max_generations": 1})
    assert [row["junction"]["side"] for row in ancestry["lines"]] == ["paternal", "maternal"]


@pytest.mark.asyncio
async def test_reloads_changed_gedcom(harness, sample_gedcom_path):
    initial = await harness.call("tree_summary")
    assert (initial["persons"], initial["families"], initial["sources"]) == (8, 3, 0)
    Path(sample_gedcom_path).write_text(
        "0 HEAD\n0 @I9@ INDI\n1 NAME Ella /Lee/\n1 SOUR @S1@\n"
        "0 @S1@ SOUR\n1 TITL Register of Births\n0 TRLR\n"
    )
    assert (await harness.call("tree_summary"))["persons"] == 8
    reloaded = await harness.call("reload")
    assert (reloaded["persons"], reloaded["families"], reloaded["sources"]) == (1, 0, 1)
    assert (await harness.call("tree_person", {"name": "Ella Lee"}))["xref"] == "@I9@"


@pytest.mark.asyncio
async def test_multi_tree_selection_and_scoped_reload(harness, sample_gedcom_path, tmp_path):
    branch = tmp_path / "branch.ged"
    branch.write_text("0 HEAD\n0 @I1@ INDI\n1 NAME Jane /Lee/\n0 TRLR\n")
    config = Path(harness.agent.config_path)
    config.write_text(
        f"app:\n  gedcoms:\n    main: {sample_gedcom_path}\n    branch: {branch.name}\n"
        f"  evidence_db: {tmp_path / 'evidence.db'}\n"
    )
    multi = AgentTestHarness(GenealogyAgent, config_path=str(config))

    assert (await multi.call("tree_person", {"xref": "@I1@"}))["name"] == "John Smith"
    branch_person = await multi.call("tree_person", {"xref": "@I1@", "tree": "branch"})
    assert branch_person["name"] == "Jane Lee"
    listing = await multi.call("forest_list")
    assert [(t["name"], t["persons"], t["is_default"]) for t in listing["trees"]] == [
        ("main", 8, True), ("branch", 1, False),
    ]
    with pytest.raises(LookupError, match=r"unknown.*Available trees: main, branch"):
        await multi.call("tree_summary", {"tree": "unknown"})

    default_support = await multi.call("person_support", {"xref": "@I1@"})
    branch_support = await multi.call("person_support", {"xref": "@I1@", "tree": "branch"})
    assert default_support["person"]["name"] == "John Smith"
    assert branch_support["person"]["name"] == "Jane Lee"

    assert (await multi.call("reload"))["count"] == 2
    store = EvidenceStore(tmp_path / "evidence.db")
    assert {row["tree_name"] for row in store.list_snapshots()} == {"main", "branch"}

    branch.write_text("0 HEAD\n0 @I1@ INDI\n1 NAME Robert /Lee/\n0 TRLR\n")
    Path(sample_gedcom_path).unlink()
    assert (await multi.call("reload", {"tree": "branch"}))["count"] == 1
    branch_person = await multi.call("tree_person", {"xref": "@I1@", "tree": "branch"})
    assert branch_person["name"] == "Robert Lee"
    assert (await multi.call("tree_person", {"xref": "@I1@"}))["name"] == "John Smith"
    assert len(store.list_snapshots("branch")) == 2
    assert len(store.list_snapshots("main")) == 1


@pytest.mark.asyncio
async def test_invalid_arguments_raise_value_errors(harness):
    with pytest.raises(ValueError, match="non-empty search query"):
        await harness.call("tree_search", {"query": "  "})
    with pytest.raises(ValueError, match="nonnegative integer"):
        await harness.call("tree_migration", {"xref": "@I5@", "generations": -1})


@pytest.mark.asyncio
async def test_concurrent_cold_tree_and_workflow_calls_parse_once(harness, monkeypatch):
    import asyncio
    import time

    load = GenealogyAgent._load_forest
    calls = []

    def slow_load(agent):
        calls.append(agent)
        time.sleep(0.05)
        return load(agent)

    monkeypatch.setattr(GenealogyAgent, "_load_forest", slow_load)
    summary, forest, verification = await asyncio.gather(
        harness.call("tree_summary"),
        harness.call("forest_list"),
        harness.call("verify_tree", {"record": False}),
    )
    assert summary["persons"] == forest["trees"][0]["persons"]
    assert verification["total_edges"] > 0
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_slow_tree_work_does_not_block_the_event_loop(harness, monkeypatch):
    import asyncio
    import time

    from genealogy_agent.research_avenues import ResearchPlanner

    def slow_avenues(self, **kwargs):
        time.sleep(0.4)
        return []

    monkeypatch.setattr(ResearchPlanner, "avenues", slow_avenues)
    await harness.call("tree_summary")  # load the forest before timing
    started = time.monotonic()
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while time.monotonic() - started < 0.35:
            await asyncio.sleep(0.05)
            ticks += 1

    await asyncio.gather(
        harness.call("research_avenues"), harness.call("research_avenues"), heartbeat(),
    )
    # Both slow calls overlap in worker threads, and the loop keeps running meanwhile.
    assert time.monotonic() - started < 0.75
    assert ticks >= 5
