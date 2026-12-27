import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external import ExternalHit
from genealogy_agent.fit_judge import Candidate, FitJudge, person_profile, prepare_geography
from genealogy_agent.gedcom_parser import Event, Family, GedcomTree, Person
from genealogy_agent.workflow import ResearchWorkflow


def judgment(fit="same_person", confidence=0.95):
    return json.dumps({"fit": fit, "confidence": confidence, "agreements": ["Known fact"],
                       "conflicts": [], "decisive_facts": [], "record_role": "head",
                       "questions": []})


@pytest.fixture
def family():
    tree = GedcomTree()
    person = Person("@I1@", "William", "Smith", birth_date="1840", death_date="1910",
                    birth_place="Albany County, New York")
    tree.persons[person.xref] = person
    return tree, person


def candidate(label, **data):
    return Candidate.from_record("records", {"name": "William Smith", "label": label, **data})


def test_rank_calibration_and_impossible_records(family):
    called = []

    def client(prompt, _temperature):
        label = json.loads(prompt)["CANDIDATE"]["label"]
        called.append(label)
        return judgment("different" if label == "different" else "same_person")

    rows = FitJudge(client=client).rank(person_profile(*family), [
        candidate("different", date="1880", birth_date="1840"),
        candidate("name only", date="1880"),
        candidate("late", date="1920"),
        candidate("early", date="1835"),
        candidate("corroborated", date="1880", birth_date="1842"),
    ])
    assert [row["record"]["label"] for row in rows[:3]] == [
        "corroborated", "name only", "different",
    ]
    assert rows[0]["score"] > 0.75
    assert rows[1]["score"] == 0.5
    assert rows[2]["score"] == 0.15
    assert {row["record"]["label"] for row in rows[3:]} == {"early", "late"}
    assert all(row["score"] <= 0.05 and row["route"] == "deterministic" for row in rows[3:])
    assert set(called) == {"corroborated", "name only", "different"}


def test_impossible_exact_name_does_not_displace_viable_hit(family):
    judge = FitJudge(client=lambda *_: judgment())
    row, = judge.rank(person_profile(*family), [
        candidate("impossible", date="1925", birth_date="1840"),
        candidate("viable", name="Bill Smith", date="1880"),
    ], max_candidates=1)
    assert row["record"]["label"] == "viable"
    assert row["route"] == "local"


def test_exact_day_can_exclude_same_year_without_excluding_approximate_dates(family):
    profile = person_profile(*family) | {"birth_date": "15 DEC 1840"}
    judge = FitJudge(client=lambda *_: judgment())
    rows = judge.rank(profile, [candidate("precise", date="1840-02-01"),
                                candidate("approximate", date="ABT 1840"),
                                candidate("year only", date="1840")])
    assert {row["record"]["label"]: row["route"] for row in rows} == {
        "precise": "deterministic", "approximate": "local", "year only": "local",
    }


def test_posthumous_records_can_fit_without_relaxing_before_birth_rule(family):
    profile = person_profile(*family)
    judge = FitJudge(client=lambda *_: judgment())
    rows = judge.rank(profile, [
        candidate("recent", date="1913"),
        candidate("old census", kind="census", date="1920"),
        candidate("probate", kind="probate", date="1920"),
        candidate("obituary", kind="obituary", date="1920"),
        candidate("newspaper before birth", kind="newspaper", date="1830"),
    ])
    assert {r["record"]["label"] for r in rows if r["route"] == "local"} == {
        "recent", "probate", "obituary",
    }


@pytest.mark.parametrize("place", ["New York", "Buffalo, Erie County, New York",
                                   "Buffalo, Erie County, New York, USA", "United States"])
def test_state_or_country_only_place_overlap_cannot_lift_name_only_cap(family, place):
    judge = FitJudge(client=lambda *_: judgment())
    row, = judge.rank(person_profile(*family), [candidate("record", date="1880", place=place)])
    assert row["score"] == 0.5
    assert not any("Shared locality" in reason for reason in row["reasons"])


def test_nonloopback_ollama_config_fails_only_when_judging_locally(family, tmp_path):
    tree, person = family
    workflow = ResearchWorkflow.from_config(
        {"app": {"evidence_db": str(tmp_path / "evidence.db")},
         "ollama": {"url": "http://ollama.lan:11434"}}, tree,
    )
    assert workflow.judge_person_fit(xref=person.xref, sources=()) == []
    with pytest.raises(ValueError, match="requires an Ollama loopback URL"):
        workflow.judge_person_fit(xref=person.xref, sources=(),
                                  records=[{"name": person.full_name, "date": "1880"}])


def test_parse_failure_retries_once(family):
    responses = iter(["not JSON", judgment(confidence=1.01)])
    attempts = []

    def client(prompt, _temperature):
        attempts.append(prompt)
        return next(responses)

    row = FitJudge(client=client).rank(person_profile(*family), [candidate("record")])[0]
    assert row["fit"] == "unparsed" and row["score"] == 0
    assert len(attempts) == 2 and attempts[0] != attempts[1]


def test_cache_reuses_judgment_and_invalidates_by_profile_and_model(tmp_path, family):
    store = EvidenceStore(str(tmp_path / "evidence.db"))
    calls = []

    def client(prompt, _temperature):
        calls.append(prompt)
        return judgment()

    records = [candidate("record", birth_date="1841")]
    profile = person_profile(*family)
    judge = FitJudge(store=store, client=client)
    first = judge.rank(profile, records)
    assert judge.rank(profile, records) == first
    changed = profile | {"birth_place": "Troy, New York"}
    judge.rank(changed, records)
    FitJudge(model="other", store=store, client=client).rank(changed, records)
    assert len(calls) == 3


def test_failed_sample_prevents_caching_even_in_a_multi_vote_majority(tmp_path, family):
    responses = iter(["bad", "still bad", *[judgment()] * 5])
    judge = FitJudge(store=EvidenceStore(str(tmp_path / "evidence.db")),
                     client=lambda *_: next(responses))
    profile, records = person_profile(*family), [candidate("record")]
    first, = judge.rank(profile, records, votes=3)
    second, = judge.rank(profile, records, votes=3)
    assert first["vote_agreement"] == pytest.approx(2 / 3)
    assert second["vote_agreement"] == 1.0
    assert judge.rank(profile, records, votes=3) == [second]


def test_retrieval_ranks_typo_and_nickname_below_exact(family):
    rows = FitJudge(client=lambda *_: judgment()).rank(person_profile(*family), [
        candidate("nickname", name="Bill Smith", birth_date="1840"),
        candidate("typo", name="William Smoth", birth_date="1840"),
        candidate("exact", birth_date="1840"),
    ])
    assert rows[0]["record"]["label"] == "exact"
    assert {row["record"]["label"] for row in rows[1:]} == {"nickname", "typo"}
    assert rows[0]["pre_rank"] > max(row["pre_rank"] for row in rows[1:])


def test_parsed_aliases_and_placed_events_inform_ranking(family):
    tree, target = family
    target.aliases = [("Wyatt", "Example")]
    target.events = [Event("LAND", date="1880", place="Rensselaer County, New York")]
    row, = FitJudge(client=lambda *_: judgment()).rank(person_profile(tree, target), [
        candidate("deed", name="Wyatt Example", date="1880",
                  place="Rensselaer County, New York"),
    ])
    assert row["score"] > 0.75
    assert any("rensselaer" in reason for reason in row["reasons"])


def test_workflow_retrieves_all_sources_and_saves_only_proposed_leads(tmp_path, family):
    tree, person = family
    tree.persons["@I2@"] = Person("@I2@", "William", "Smith", birth_date="1840")
    store = EvidenceStore(str(tmp_path / "evidence.db"))
    store.add_evidence("record", "Albany census", text="William Smith, age 40", date="1880",
                       place="Albany County, New York")
    judge = FitJudge(store=store, client=lambda *_: judgment())
    workflow = ResearchWorkflow(tree, store, fit_judge=judge)
    records = [{"name": "William Smith", "date": "1880", "age": 40, "kind": "census"}]
    hits = [ExternalHit("wikitree", "tree_profile", "Smith-12", "William Smith", "",
                        "1840", "Albany County, New York")]
    rows = workflow.judge_person_fit(xref=person.xref, records=records, external_hits=hits,
                                    record=True)
    assert {row["source"] for row in rows} == {"tree", "evidence", "records", "external"}
    assertions = store.assertions_for(person.xref, "same_as")
    assert {row["id"] for row in assertions} == {row["assertion_id"] for row in rows}
    assert all(row["status"] == "proposed" and row["confidence"] <= 0.6 for row in assertions)
    assert all(row["source"] == "fit_judge:qwen3:14b" for row in assertions)
    assert store.search_evidence(system="fit_judge")[0]["kind"] == "record"
    assert {row["obj"] for row in assertions} >= {"@I2@", "evidence:1", "wikitree:Smith-12"}


def test_overlay_text_does_not_mistake_a_longer_surname_for_exact_match(tmp_path):
    tree = GedcomTree()
    person = Person("@I1@", "John", "Smith", birth_date="1840")
    tree.persons[person.xref] = person
    store = EvidenceStore(str(tmp_path / "evidence.db"))
    exact = store.add_evidence("record", "Albany return", text="Listed: John Smith, age 40.")
    other = store.add_evidence("record", "Surrogate docket", text="Listed: John Smithson, age 40.")
    workflow = ResearchWorkflow(tree, store, fit_judge=FitJudge(client=lambda *_: judgment()))
    results = workflow.judge_person_fit(xref=person.xref, sources=("evidence",))
    assert any(row["record"]["id"] == exact and row["record"]["name"] == "John Smith"
               for row in results)
    assert not any(row["record"]["id"] == other and row["record"]["name"] == "John Smith"
                   for row in results)


def test_external_newspaper_name_is_found_in_snippet(tmp_path, family):
    tree, person = family
    store = EvidenceStore(str(tmp_path / "evidence.db"))
    judge = FitJudge(client=lambda *_: judgment())
    workflow = ResearchWorkflow(tree, store, fit_judge=judge)
    hit = ExternalHit("loc", "newspaper", "issue-1", "The Albany News", "", "1880",
                      snippet="Attending was William Smith, age 40.")
    row, = workflow.judge_person_fit(xref=person.xref, sources=(), external_hits=[hit])
    assert row["record"]["name"] == "William Smith"
    assert row["record"]["title"] == "The Albany News"
    assert row["route"] == "local"


def test_fit_review_appends_ranked_leads_without_changing_task_status(tmp_path, family):
    tree, target = family
    tree.persons["@I2@"] = Person("@I2@", "Bill", "Smith", birth_date="1840")
    store = EvidenceStore(str(tmp_path / "evidence.db"))
    store.upsert_tasks([{"key": "identity", "kind": "duplicate_profile", "person_xref": target.xref,
                         "title": "Check identity", "priority": 0.8, "details": {},
                         "origin": "manual"}], tree_name="default")
    task = store.list_tasks()[0]
    store.update_task(task["id"], "in_progress", "Initial note", tree_name="default")
    workflow = ResearchWorkflow(tree, store, fit_judge=FitJudge(client=lambda *_: judgment()))
    review = workflow.fit_review(task["id"])
    assert review["task"]["status"] == "in_progress"
    assert [row["note"] for row in review["task"]["notes"]][0] == "Initial note"
    assert "same_person: Bill Smith" in review["task"]["notes"][-1]["note"]
    assert not store.assertions_for(target.xref)


def test_semaphore_is_shared_across_concurrent_rankings(family):
    barrier = Barrier(2, timeout=2)
    lock = Lock()
    counts = []
    active = 0

    def client(_prompt, _temperature):
        nonlocal active
        with lock:
            active += 1
            counts.append(active)
        barrier.wait()
        with lock:
            active -= 1
        return judgment()

    judge = FitJudge(client=client, concurrency=2)
    profile = person_profile(*family)
    with ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(judge.rank, profile, [candidate(f"{i}:{j}") for j in range(2)])
                   for i in range(2)]
        for future in futures:
            future.result()
    assert len(counts) == 4 and max(counts) == 2


def test_votes_averaged_with_reported_disagreement(family):
    temperatures = []
    responses = iter([judgment(confidence=0.9), judgment("possibly", 0.7),
                      judgment(confidence=0.8)])

    def client(_prompt, temperature):
        temperatures.append(temperature)
        return next(responses)

    rows = FitJudge(client=client).rank(person_profile(*family), [candidate("mixed")], votes=3)
    assert rows[0]["fit"] == "same_person"
    assert rows[0]["vote_agreement"] == pytest.approx(2 / 3)
    assert rows[0]["confidence"] == pytest.approx(0.8)
    assert len(temperatures) == 3 and min(temperatures) > 0


def test_remote_requires_all_people_public_including_relatives(family):
    tree, target = family
    public = Person("@I2@", "William", "Smith", birth_date="1840")
    private = Person("@I3@", "William", "Smith", birth_date="1990", family_spouse=["@F1@"])
    tree.persons.update({p.xref: p for p in (public, private)})
    judge = FitJudge(client=lambda *_: judgment(), remote_model="remote",
                     remote_client=lambda *_: judgment(confidence=0.88))
    profile = person_profile(tree, target)
    records = [Candidate.from_person(tree, public, "tree")]
    result = judge.rank(profile, records)[0]
    assert result["route"] == "remote" and result["confidence"] == 0.88
    mixed = [*records, Candidate.from_person(tree, private, "tree")]
    assert {row["route"] for row in judge.rank(profile, mixed)} == {"local"}
    assert judge.rank(person_profile(tree, private), records)[0]["route"] == "local"
    tree.families["@F1@"] = Family("@F1@", husband=public.xref, children=[private.xref])
    public.family_spouse.append("@F1@")
    assert judge.rank(profile, records)[0]["route"] == "local"


def test_geographic_ranking_respects_the_move_and_caps_distant_records(family):
    points = {"Old home": 0, "New home": 10, "Neighbouring county": 10.3,
              "Far county": 15}
    ranges = [
        {"place": name, "lat": points[name], "lon": 0, "radius_km": 10,
         "start_year": start, "end_year": end}
        for name, start, end in [("Old home", 1840, 1869), ("New home", 1870, 1910)]
    ]

    def normalize(raw, *, year):
        return SimpleNamespace(lat=points[raw], lon=0, radius_km=5, precision="county")

    def proximity(a, b, *, years_apart=0):
        return max(0.1, 1 - abs(a.lat - b.lat) / 10 - years_apart / 100)

    workflow = SimpleNamespace(normalize_place=normalize, home_ranges=lambda xref: ranges,
                               nearest_presence=lambda xref, year: ranges[0])
    api = SimpleNamespace(place_proximity=proximity,
                          distance_km=lambda a, _b, c, _d: abs(a - c) * 100)
    profile = person_profile(*family)
    profile["home_ranges"], fit = prepare_geography(workflow, profile["xref"], places_api=api)
    payloads = []

    def client(prompt, _temperature):
        payloads.append(json.loads(prompt))
        return judgment(confidence=1)

    rows = FitJudge(client=client).rank(profile, [
        candidate("far", date="1880", place="Far county", birth_date="1840"),
        candidate("near", date="1880", place="Neighbouring county", birth_date="1840"),
        candidate("old period", date="1850", place="Old home", birth_date="1840"),
        candidate("new period", date="1880", place="New home", birth_date="1840"),
    ], place_fit=fit)
    assert {row["record"]["label"] for row in rows[:2]} == {"old period", "new period"}
    nearby, far = rows[2:]
    assert nearby["record"]["label"] == "near" and nearby["score"] > 0.75
    assert far["record"]["label"] == "far" and far["score"] == 0.4
    assert far["geography"]["home_place"] == "New home"
    assert far["geography"]["distance_km"] == pytest.approx(485)
    payload = next(p for p in payloads if p["CANDIDATE"]["label"] == "far")
    assert payload["TARGET"]["home_ranges"][1]["start_year"] == 1870
    assert payload["CANDIDATE"]["geography"]["distance_km"] == pytest.approx(485)


def test_spouse_corroboration_only_in_historical_marriage_span():
    tree = GedcomTree()
    target = Person("@I1@", "Elizabeth", "Jones", "F", "1844", family_spouse=["@F1@", "@F2@"])
    spouse = Person("@I2@", "William", "Smith", "M", "1840", death_date="1878")
    next_spouse = Person("@I3@", "Robert", "Johnson", "M", "1835")
    child = Person("@I4@", "Alex", "Smith", birth_date="1873")
    tree.persons.update({p.xref: p for p in (target, spouse, next_spouse, child)})
    tree.families["@F1@"] = Family("@F1@", spouse.xref, target.xref, [child.xref], "1870")
    tree.families["@F2@"] = Family("@F2@", next_spouse.xref, target.xref, [], "1879")
    couple = {"name": "Bill Smith", "role": "spouse", "birth_year": 1841}
    records = [
        candidate("correct spouse", name="Elizabeth Smith", date="1874", household=[couple]),
        candidate("no spouse", name="Elizabeth Smith", date="1874"),
        candidate("wrong span", name="Elizabeth Johnson", date="1880", household=[couple]),
        candidate("maiden", name="Elizabeth Jones", date="1868"),
    ]
    profile = person_profile(tree, target)
    rows = FitJudge(client=lambda *_: judgment()).rank(profile, records)
    assert rows[0]["record"]["label"] == "correct spouse" and rows[0]["score"] > 0.75
    others = {row["record"]["label"]: row for row in rows[1:]}
    assert others["wrong span"]["score"] == others["no spouse"]["score"] == 0.5
    assert others["maiden"]["pre_rank"] == others["no spouse"]["pre_rank"]
    assert profile["spouses"][0]["children"] == [{"name": "Alex Smith", "birth_year": 1873}]
    assert profile["spouses"][0]["end_year"] == 1878


def test_caller_supplied_privacy_labels_do_not_enable_remote(family):
    judge = FitJudge(client=lambda *_: judgment(), remote_model="remote",
                     remote_client=lambda *_: pytest.fail("caller data sent to remote"))
    rows = judge.rank(person_profile(*family), [candidate("record", privacy="public")])
    assert rows[0]["route"] == "local"
