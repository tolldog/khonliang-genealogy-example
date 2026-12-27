import json
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external.http import PoliteClient
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person
from genealogy_agent.library_mentions import extract_and_match
from genealogy_agent.library_plan import discover, priority_places
from genealogy_agent.source_queue import SourceWorker
from genealogy_agent.workflow import ResearchWorkflow


class ArchiveSearch:
    def __init__(self, docs):
        self.docs = docs
        self.queries = []

    def get_json(self, params):
        self.queries.append(params["q"])
        docs = self.docs(params["q"])
        return {
            "responseHeader": {"status": 0},
            "response": {
                "numFound": len(docs),
                "start": 0,
                "docs": docs,
            },
        }


def hit(identifier, title, year="1887", subject=(), **fields):
    return {
        "identifier": identifier,
        "title": title,
        "date": f"{year}-01-01T00:00:00Z",
        "subject": list(subject),
        **fields,
    }


COUNTY = dict(country="US", state="indiana", county="adams", start=1840, end=1900)


def test_discover_ranks_and_deduplicates_archive_hits():
    http = ArchiveSearch(
        lambda _: [
            hit("different", "History of Adams County, Colorado", downloads=120000),
            hit("same-state", "Gazetteer of Indiana", downloads=120000),
            hit("abbreviated", "Atlas of Adams County, IN"),
            hit(
                "pa",
                "The history and topography of Dauphin, Cumberland, Franklin, Bedford, "
                "Adams, Perry Counties",
                year="1848",
                subject=["Pennsylvania -- History"],
            ),
            hit(
                "local",
                "History of Adams County, Indiana",
                downloads=33,
                subject=["Adams County (Ind.) -- History"],
            ),
            hit("modern", "History of Adams County, Indiana", year="1950"),
            hit("irrelevant", "Poems", downloads=250000),
        ]
    )
    results = discover(COUNTY, http=http)
    assert [(r["external_id"], r["county"]) for r in results] == [
        ("local", "adams"),
        ("abbreviated", "adams"),
        ("same-state", None),
    ]
    assert results[0]["kind"] == "county_history"
    assert len(http.queries) > 1
    assert all("mediatype:texts" in q and "date:[* TO 1928]" in q for q in http.queries)


@pytest.mark.parametrize(
    ("title", "county"),
    [
        ("Blackford and Grant Counties: a chronicle", "blackford"),
        ("Blackford and Grant Counties: a chronicle", "grant"),
        ("History of Jay and Blackford Counties", "blackford"),
        ("Chronicle of the Counties of Jay, Blackford, and Grant", "jay"),
        ("Chronicle of the Counties of Jay, Blackford, and Grant", "grant"),
        ("Chronicle of the Counties of Jay, Blackford, and New Grant", None),
    ],
)
def test_discovery_finds_joint_histories_and_attributes_requested_county(title, county):
    record = hit(
        "joint-history", title, subject=["Indiana -- History"], volume=["II"], imagecount=["568"]
    )
    http = ArchiveSearch(lambda query: [record] if '"counties"' in query else [])
    (result,) = discover(dict(COUNTY, county=county or "grant"), http=http)
    assert result["county"] == county
    assert result["kind"] == ("county_history" if county else "state_history")
    assert (result["volume_no"], result["imagecount"]) == ("2", 568)


def test_joint_history_ranks_when_one_volume_has_state_only_in_description(workflow, monkeypatch):
    title = "Blackford and Grant Counties: a chronicle"
    place = [{"country": "US", "state": "IN", "county": "Blackford"}]
    records = [
        hit("joint-one", title, description="Biographies of Blackford County (Ind.)", volume="1"),
        hit("joint-two", title, subject=["Blackford County (Ind.) -- History"], volume="2"),
        hit("unrelated", "Indiana Gazetteer", downloads=10000),
    ]
    http = ArchiveSearch(lambda query: records if '"counties"' in query else [])
    monkeypatch.setattr(workflow, "library_http", lambda: http)

    result = workflow.library_plan(places=place, discover_now=True, max_volumes_per_place=2)
    books = result["existing_candidates"]
    assert [
        (book["external_id"], book["places"][0]["county"], book["volume_no"]) for book in books
    ] == [
        ("joint-one", "blackford", "1"),
        ("joint-two", "blackford", "2"),
    ]
    assert all(book["relevance"] >= 0.9 for book in books)


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("Portrait and Biographical Record of Adams County", "biographical"),
        ("Atlas of Adams County", "atlas"),
        ("Church Records of Adams County", "church"),
        ("Adams County Cemetery Inscriptions", "cemetery"),
        ("Directory of Adams County", "directory"),
        ("Genealogies of Adams County", "genealogy"),
    ],
)
def test_classifies_volume_kind(title, kind):
    http = ArchiveSearch(lambda _: [hit("book", title, subject=["Adams County (Indiana)"])])
    (result,) = discover(COUNTY, http=http)
    assert result["kind"] == kind


@pytest.mark.parametrize(("start", "end", "expected"), [(1862, 1864, True), (1880, 1890, False)])
def test_discovers_state_roster_only_during_relevant_period(start, end, expected):
    def results(query):
        if "adjutant general" in query:
            return [hit("roster", "Report of the Adjutant General of the State of Indiana")]
        return [hit("gaz", "Gazetteer of Indiana")]

    http = ArchiveSearch(results)
    rows = discover(dict(COUNTY, county=None, start=start, end=end), http=http)
    assert any(row["kind"] == "roster" for row in rows) is expected
    assert all(row["county"] is None for row in rows)
    assert any(row["external_id"] == "gaz" for row in rows)


def test_priority_places_counts_distinct_people_and_unions_their_years():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE places(place_id INTEGER PRIMARY KEY, raw, normalized, match_confidence);
            INSERT INTO places VALUES (1, 'Test place', 'test place', 1);
            CREATE TABLE person_presence(place_id, tree, snapshot_hash, xref, country,
                admin1, admin2, basis, start_year, end_year);
        """)
        db.executemany(
            "INSERT INTO person_presence VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("synthetic", "active", "@A@", "US", "indiana", "adams", "direct", 1850, 1855),
                ("synthetic", "active", "@A@", "US", "indiana", "adams", "relative", 1853, 1860),
                ("synthetic", "active", "@B@", "US", "indiana", "adams", "relative", 1840, 1843),
                ("synthetic", "active", "@C@", "US", "indiana", "", "direct", 1830, 1830),
                ("synthetic", "stale", "@D@", "US", "indiana", "adams", "direct", 1750, 1750),
            ],
        )

        @contextmanager
        def transaction():
            yield db

        index = SimpleNamespace(
            scope=("synthetic", "active"),
            build_presence=lambda: None,
            store=SimpleNamespace(_transaction=transaction),
        )
        workflow = SimpleNamespace(
            _presence=index, _place_ancestors=lambda root: {"@B@"} if root else None
        )
        assert priority_places(workflow, min_people=2) == [
            dict(COUNTY, people=2, start=1840, end=1860, ancestor_years=15)
        ]
        (state,) = priority_places(workflow, min_people=2, level="state")
        assert (state["county"], state["people"], state["start"], state["ancestor_years"]) == (
            None,
            3,
            1830,
            16,
        )
        (ancestor,) = priority_places(workflow, ancestors_of="@ROOT@", min_people=1)
        assert (
            ancestor["people"],
            ancestor["start"],
            ancestor["end"],
            ancestor["ancestor_years"],
        ) == (1, 1840, 1843, 4)


@pytest.fixture
def workflow(tmp_path):
    tree = GedcomTree()
    tree.persons["@I1@"] = Person(
        "@I1@",
        given_name="Ada",
        surname="Example",
        birth_date="1850",
        birth_place="Adams County, Indiana, USA",
    )
    return ResearchWorkflow(tree, EvidenceStore(str(tmp_path / "evidence.db")), "synthetic")


@pytest.mark.parametrize(
    ("skill", "args", "error"),
    [
        ("library_plan", {"max_volumes_per_place": 0}, "max_volumes_per_place"),
        ("library_plan", {"min_people": True}, "min_people"),
        ("library_plan", {"discover_now": True}, "at most five"),
        (
            "library_plan",
            {
                "discover_now": True,
                "places": [{"country": "US", "state": "Ohio", "county": str(i)} for i in range(6)],
            },
            "at most five",
        ),
        ("library_plan", {"places": [{"country": "US"}]}, "country and state"),
        ("library_enqueue", {"volume_ids": [1], "all_candidates_above": 0.6}, "not both"),
        ("library_enqueue", {"volume_ids": [-1]}, "positive integer"),
        ("library_enqueue", {"all_candidates_above": float("nan")}, "number from 0 to 1"),
        ("library_dedupe", {"dry_run": "true"}, "dry_run must be a boolean"),
        ("library_search", {"query": " "}, "nonempty FTS"),
        ("library_search", {"query": "Adams", "kind": "newspaper"}, "volume kind"),
        ("library_mentions", {"xref": "@I1@", "limit": 0}, "limit"),
        ("library_promote", {"mention_id": 7}, "mention_id and xref"),
        ("library_promote", {"match_id": 4, "mention_id": 7}, "not both"),
    ],
)
def test_library_skill_validation(workflow, skill, args, error):
    with pytest.raises(ValueError, match=error):
        getattr(workflow, skill)(**args)


def test_plan_persists_deduped_candidates_without_resetting_queued_books(workflow, monkeypatch):
    http = ArchiveSearch(
        lambda query: (
            [
                hit(
                    "county",
                    "History of Adams County, Indiana",
                )
            ]
            if "Adams County" in query
            else []
        )
    )
    monkeypatch.setattr(workflow, "library_http", lambda: http)
    explicit = [{"country": "USA", "state": "IN", "county": "Adams County"}]
    plan = workflow.library_plan(places=explicit, discover_now=True, max_volumes_per_place=1)
    (book,) = plan["existing_candidates"]
    assert plan["queued_discoveries"] == []
    assert [p["county"] for p in plan["places"]] == ["adams"]
    assert book["status"] == "candidate"
    assert book["places"] == [{"country": "US", "state": "indiana", "county": "adams"}]
    workflow.library_enqueue([book["id"]])
    (repeat,) = workflow.library_plan(places=explicit, discover_now=True)["existing_candidates"]
    assert (repeat["id"], repeat["status"]) == (book["id"], "queued")


@pytest.mark.asyncio
async def test_second_county_discovery_refreshes_existing_joint_volume_matches(
    workflow, monkeypatch
):
    tree = GedcomTree()
    for xref, given, county in (
        ("@A@", "Eleanor", "Blackford"),
        ("@B@", "Ada", "Grant"),
        ("@C@", "Joseph", "Adams"),
    ):
        tree.persons[xref] = Person(
            xref,
            given,
            "Example",
            birth_date="1830",
            birth_place=f"Mockville, {county} County, Indiana, USA",
        )
    workflow = workflow.for_tree(tree, workflow.tree_name)
    http = ArchiveSearch(
        lambda _: [
            hit(
                "joint", "Blackford and Grant Counties: a chronicle", subject=["Indiana -- History"]
            )
        ]
    )
    monkeypatch.setattr(workflow, "library_http", lambda: http)

    def plan(county):
        return workflow.library_plan(
            places=[{"country": "US", "state": "IN", "county": county}], discover_now=True
        )

    [book] = plan("Grant")["existing_candidates"]
    volume_id = book["id"]
    library = workflow.library_store()
    library.add_pages(volume_id, [(0, "1", "Eleanor Example, Ada Example, and Joseph Example.")])
    library.set_status(volume_id, "indexed")
    extract_and_match(volume_id, workflow=workflow, store=library)
    library.mark_volume_matched(volume_id, workflow.tree_name, "2026-01-01")
    assert {row["xref"] for row in library.matches(workflow.tree_name)} == {"@B@"}

    result = plan("Blackford")
    [same_book] = result["existing_candidates"]
    assert same_book["id"] == volume_id
    assert {place["county"] for place in same_book["places"]} == {"blackford", "grant"}
    for county in ("Blackford", "Grant"):
        assert [row["volume_id"] for row in workflow.library_search("Eleanor", county=county)] == [
            volume_id
        ]
    assert [row["volume_id"] for row in workflow.library_search("Eleanor", state="IN")] == [
        volume_id
    ]
    assert workflow.library_search("Eleanor", state="OH", county="Blackford") == []

    worker = SourceWorker(workflow.store, workflow_for=lambda tree: workflow)
    assert await worker.process_one(worker.sources["library_match"])
    assert {row["xref"] for row in library.matches(workflow.tree_name)} == {"@A@", "@B@"}


@pytest.mark.asyncio
async def test_plan_returns_before_http_and_worker_persists_discovery(workflow, monkeypatch):
    http = ArchiveSearch(lambda _: [hit("state", "Gazetteer of Ohio")])
    monkeypatch.setattr(PoliteClient, "get_json", lambda _, params: http.get_json(params))
    places = [{"country": "US", "state": "Ohio"}]
    plan = workflow.library_plan(places=places)
    assert not http.queries
    assert plan["existing_candidates"] == []
    (job_id,) = plan["queued_discoveries"]
    assert workflow.library_plan(places=places)["queued_discoveries"] == [job_id]

    worker = SourceWorker(workflow.store)
    assert await worker.process_one(worker.sources["library_discover"])
    assert len(http.queries) == 1
    (book,) = workflow.library_plan(places=places)["existing_candidates"]
    assert (book["external_id"], book["status"]) == ("state", "candidate")
    with workflow.store._transaction() as db:
        row = db.execute("SELECT status FROM source_searches WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "done"


def test_focused_plan_includes_line_places_under_density_threshold(workflow):
    tree = workflow.tree
    tree.persons["@I2@"] = Person("@I2@", birth_date="1820", birth_place="Harrison County, Ohio")
    tree.families["@F@"] = Family("@F@", "@I2@", None, ["@I1@"])
    workflow = workflow.for_tree(tree, workflow.tree_name)
    assert workflow.library_plan(min_people=8)["places"] == []
    focused = workflow.library_plan(xref="@I1@", min_people=8)
    counties = {(p["county"], p["state"]) for p in focused["places"] if p["county"]}
    assert counties >= {("adams", "indiana"), ("harrison", "ohio")}
    assert len(focused["queued_discoveries"]) == len(focused["places"])


def test_enqueue_persists_one_job_at_threshold_for_shared_library(workflow):
    store = workflow.library_store()
    local = store.upsert_volume(
        source="internet_archive", external_id="local", year=1887, relevance=0.8
    )
    distant = store.upsert_volume(
        source="internet_archive", external_id="distant", year=1887, relevance=0.5
    )
    queued = workflow.library_enqueue()
    (job_id,) = queued["job_ids"]
    assert queued["volume_ids"] == [local]
    assert store.volume(local)["status"] == "queued"
    assert store.volume(distant)["status"] == "candidate"
    other_tree = workflow.for_tree(workflow.tree, "other")
    assert other_tree.library_enqueue([local]) == {"volume_ids": [], "job_ids": []}
    with workflow.store._transaction() as db:
        (job,) = db.execute("SELECT id, tree, source, query, status FROM source_searches")
    assert (job["id"], job["tree"], job["source"], job["status"]) == (
        job_id,
        "synthetic",
        "library_ia",
        "queued",
    )
    assert json.loads(job["query"]) == {
        "volume_id": local,
        "library_db": str(workflow.library_path()),
    }


@pytest.mark.parametrize("selector", [{"match_id": 4}, {"mention_id": 7, "xref": "@I1@"}])
def test_promote_writes_evidence_and_marks_match(workflow, monkeypatch, selector):
    match = dict(
        match_id=4,
        mention_id=7,
        xref="@I1@",
        status="candidate",
        volume_id=2,
        page_no=12,
        label="9",
        snippet="Ada Example appears in the biographical record.",
    )
    marked = []
    store = SimpleNamespace(
        matches=lambda tree, xref=None: [match],
        volume=lambda volume_id: dict(title="Adams County", year=1887, external_id="adamscounty"),
        set_match_status=lambda *args: marked.append(args),
    )
    monkeypatch.setattr(workflow, "library_store", lambda: store)
    result = workflow.library_promote(**selector, note="Standalone citation")
    evidence = workflow.store.get_evidence(result["evidence_id"])
    assert evidence["kind"] == "document"
    assert evidence["title"] == "Adams County (1887), p. 9"
    assert evidence["url"] == "https://archive.org/details/adamscounty/page/n12"
    assert evidence["text"] == match["snippet"]
    assert evidence["person_links"] == [
        dict(person_xref="@I1@", tree_name="synthetic", role="subject")
    ]
    assert evidence["metadata"]["note"] == "Standalone citation"
    assert marked == [(7, "synthetic", "@I1@", "promoted")]
