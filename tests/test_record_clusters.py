"""Synthetic pedigrees and observations for clustering and candidate ranking."""

from dataclasses import replace
from string import ascii_lowercase
from time import perf_counter

from genealogy_agent import cluster_inputs as inputs
from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external import ExternalHit
from genealogy_agent.external.connectors import Connector
from genealogy_agent.external.record_normalization import NormalizedRecord
from genealogy_agent.gedcom_parser import GedcomTree
from genealogy_agent.record_clusters import (
    Observation, Spouse, candidate_pairs, identity_clusters, infer_birth, score_pair,
)
from genealogy_agent.workflow import ResearchWorkflow


def _place(city="Riverton", lat=41.0, lon=-84.0, country="united states"):
    return inputs.StoredPlace(country=country, state="ohio", city=city, precision="city",
                              lat=lat, lon=lon)


def _observation(id_, name=("William", "Toll"), year=1850, birth=(1813, 1817), place=None,
                 **kwargs):
    return Observation(id_, "source_hit", ((*name, "subject"),), sex="M", implied_birth=birth,
                       event_year=(year, year), place=place or _place(), **kwargs)


def test_score_exposes_independent_spelling_time_place_and_geometric_veto():
    profile = _observation("a")
    perfect = score_pair(profile, _observation("b"))
    variations = {
        "spelling": _observation("c", ("William", "Tole")),
        "time": _observation("d", birth=(1804, 1807)),
        "location": _observation("e", place=_place("London", 51.5, -.1, "united kingdom")),
    }
    for key, case in variations.items():
        result = score_pair(profile, case)
        assert result.components[key]["score"] < perfect.components[key]["score"]
        assert result.score < perfect.score
    assert score_pair(profile, variations["location"]).score < .2
    assert score_pair(profile, _observation("f", year=1930, birth=(1893, 1897))).score == 0
    assert "location" not in score_pair(profile, replace(
        profile, id="country",
        place=inputs.StoredPlace(country="united states", precision="country"),
    )).components


def test_census_age_widens_with_rounding_and_era():
    assert infer_birth("census", (1850, 1850), 42) == (1806, 1810)
    assert infer_birth("census", (1850, 1850), 40) == (1805, 1815)
    assert infer_birth("census", (1840, 1840), 42) == (1793, 1803)
    assert infer_birth("marriage", (1850, 1852)) == (1805, 1836)
    assert infer_birth("baptism", (1850, 1851)) == (1849, 1851)
    assert infer_birth("death", (1850, 1850), 40) == (1809, 1810)


def test_matching_uses_the_correct_side_of_an_explicit_move():
    home, destination = _place(), _place("Lakeport", 45.5)
    profile = replace(_observation("profile"), kind="tree_person", event_year=None,
                      presence=((1845, home), (1851, destination)), moves=(1850,))
    old = score_pair(profile, _observation("old", year=1849, place=home))
    new = score_pair(profile, _observation("new", year=1850, place=destination))
    wrong = score_pair(profile, _observation("wrong", year=1850, place=home))
    assert inputs.km(home, destination) > 490
    assert old.components["location"]["score"] == new.components["location"]["score"] == 1
    assert wrong.score < .7


def test_cannot_link_splits_transitive_same_name_household():
    father = _observation("father", birth=(1800, 1800), ref="father", record="census")
    son = _observation("son", birth=(1825, 1825), ref="son", record="census")
    bridge = _observation("bridge", birth=(1799, 1826))
    clusters = list(identity_clusters([father, son, bridge]))
    assert sorted(len(c["members"]) for c in clusters) == [1, 2]
    assert not any({"father", "son"} <= {m["id"] for m in c["members"]} for c in clusters)
    assert score_pair(father, son).blocked == "different people in the same record"
    assert score_pair(father, bridge, excluded={("father", "")}).blocked
    assert score_pair(_observation("same", year=1820), son).blocked


def test_spouse_evidence_is_time_scoped_and_cannot_override_lifespan():
    first = Spouse("Mary", "Toll", "Thomas", (1821, 1825), (1842, 1842), 1858)
    second = Spouse("Jane", "Toll", "Key", (1830, 1834), (1860, 1860), None)
    profile = replace(_observation("tree", spouses=(first, second)), event_year=None)
    wife = Spouse("Polly", "Toll", "", (1820, 1824), None, None)
    early = _observation("census", name=("Wm", "Tole"), spouses=(wife,))
    match = score_pair(profile, early)
    assert match.components["relatives"]["score"] > .8
    assert match.score > .7
    assert score_pair(replace(profile, spouses=(first,)), early).score == match.score
    assert score_pair(replace(profile, implied_birth=(1851, 1851)), early).blocked


def _gedcom_person(num, given, surname, sex, birth, city="Riverton"):
    return (f"0 @{num}@ INDI\n1 NAME {given} /{surname}/\n1 SEX {sex}\n"
            f"1 BIRT\n2 DATE {birth}\n2 PLAC {city}, Ohio, USA\n")


def _gedcom_family(num, man, woman, child, marry, city="Riverton"):
    return (f"0 @{num}@ FAM\n1 HUSB @{man}@\n1 WIFE @{woman}@\n1 CHIL @{child}@\n"
            f"1 MARR\n2 DATE {marry}\n2 PLAC {city}, Ohio, USA\n")


def _workflow(tmp_path, text):
    ged = tmp_path / "synthetic.ged"
    ged.write_text(text, encoding="utf-8")
    return ResearchWorkflow(GedcomTree.from_file(str(ged)),
                            EvidenceStore(str(tmp_path / "overlay.db")), "synthetic")


def test_tasks_rebuild_with_stable_keys_and_refuted_duplicates(tmp_path):
    workflow = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1800)
                         + _gedcom_person("I2", "William", "Toll", "M", 1801)
                         + "1 CENS\n2 DATE 1870\n2 AGE 42\n2 PLAC Riverton, Ohio, USA\n")
    first = workflow.cluster_tasks()
    assert {t["kind"] for t in first["tasks"]} == {"duplicate_profile", "merged_identity"}
    state = {t["key"]: t["id"] for t in workflow.task_list()}
    assert first["created"] == 2
    assert workflow.cluster_tasks()["created"] == 0
    assert state == {t["key"]: t["id"] for t in workflow.task_list()}
    assertion = workflow.assertion_add("@I1@", "same_as", "@I2@", .5)
    workflow.assertion_update(assertion["id"], "refuted")
    assert [t["kind"] for t in workflow.cluster_tasks()["tasks"]] == ["merged_identity"]
    assert [t["kind"] for t in workflow.task_list()] == ["merged_identity"]


def test_household_evidence_link_is_not_participant_attribution(tmp_path):
    workflow = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810))
    workflow.evidence_add(
        "record", "Synthetic household", persons=("@I1@",), date="1850",
        place="Riverton, Ohio, USA", metadata={
            "event_type": "census",
            "persons": [{"name": "William Toll", "age": 40, "role": "head"},
                        {"name": "James Toll", "age": 10, "role": "son"}],
        },
    )
    assert workflow.cluster_tasks(sync=False)["tasks"] == []


def test_open_ended_death_bound_does_not_exclude_later_census(tmp_path):
    workflow = _workflow(
        tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810) + "1 DEAT\n2 DATE AFT 1850\n",
    )
    workflow.evidence_add(
        "record", "Synthetic 1860 census", persons=("@I1@",), date="1860",
        place="Riverton, Ohio, USA", metadata={
            "event_type": "census", "persons": [{"name": "William Toll", "age": 50}],
        },
    )
    matches = workflow.observation_matches("@I1@")["matches"]
    assert [m["observation"]["title"] for m in matches] == ["Synthetic 1860 census"]
    hit, = inputs.record_inputs(
        {"id": 4, "date": "AFT 1850", "year": 1850, "event_type": "death",
         "persons": [{"name": "William Toll"}]},
        "source_hit", workflow.tree.persons,
    )
    assert hit.event_year is None and hit.death is None


def test_overlay_records_are_ranked_and_clusters_persist_by_scope(tmp_path):
    workflow = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810))
    for name, age in (("William Toll", 40), ("William Toll", 15)):
        workflow.evidence_add("record", f"Census age {age}", persons=("@I1@",), date="1850",
                              place="Riverton, Ohio, USA", metadata={
                                  "event_type": "census", "persons": [{"name": name, "age": age}],
                              })
    ranks = workflow.observation_matches("@I1@", 5)["matches"]
    assert [r["observation"]["ref"] for r in ranks] == ["evidence:1", "evidence:2"]
    assert ranks[0]["score"] > .9 > ranks[1]["score"]
    cluster = workflow.cluster_records("identity", "person", xref="@I1@")
    assert len(cluster["clusters"][0]["members"]) == 2
    workflow.cluster_records("identity", "person", xref="@I1@")
    workflow.cluster_records("identity", "surname_line", surname="Toll")
    with workflow.store._transaction() as db:
        persisted = db.execute("SELECT count(DISTINCT scope_key) FROM record_clusters").fetchone()
    assert persisted[0] == 2


def test_record_cluster_migration_repairs_a_higher_version_database(tmp_path):
    workflow = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810))
    with workflow.store._transaction(write=True) as db:
        db.execute("DROP TABLE record_clusters")
        db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (5)")
    workflow.store = EvidenceStore(str(tmp_path / "overlay.db"))
    populated = workflow.cluster_records("identity")["clusters"]
    assert populated[0]["members"][0]["ref"] == "@I1@"
    with workflow.store._transaction() as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 5
        assert db.execute("SELECT COUNT(*) FROM record_clusters").fetchone()[0] == 1


def test_source_hits_use_the_search_tree_and_participant_roles(tmp_path):
    workflow = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810))
    store = workflow.store
    connector = Connector("fixture", ("birth",), ("US",), (1800, 1900), 10, 0)
    store.enqueue_source_searches([
        {"tree": tree, "source": connector.name, "person_xref": "@I1@", "query": {}}
        for tree in ("synthetic", "different")
    ], now=0)
    url = "https://example.invalid/record"
    hit = ExternalHit(connector.name, "record", "one", "Reference card", url, date="1810")
    normalized = NormalizedRecord(
        "one", url, "birth", 1810, "", country="US", state="ohio", city="riverton",
        precision="city", persons=(
            {"name": "William Toll", "role": "subject"},
            {"name": "William Toll", "role": "creator"},
        ),
    )
    for i in range(2):
        claim = store.claim_source_search(connector, i, network=False)
        assert store.finish_source_search(
            claim, "done", i, hits=[(hit, normalized)], storage=connector.storage,
        )
    matches = workflow.observation_matches("@I1@")["matches"]
    assert [m["observation"]["id"] for m in matches] == ["source_hit:1:0"]
    assert matches[0]["observation"]["title"] == "Reference card"


def _ancestry(tmp_path):
    people = (
        ("I1", "Abe", "Toll", "M", 1795), ("I2", "Ann", "Lane", "F", 1798),
        ("I3", "Ben", "Thomas", "M", 1800), ("I4", "Beth", "Reed", "F", 1802),
        ("I5", "Carl", "Toll", "M", 1825), ("I6", "Cora", "Thomas", "F", 1830),
        ("I7", "Drew", "Toll", "M", 1855), ("I8", "Cal", "Thomas", "M", 1828),
        ("I9", "Cy", "Lake", "F", 1830), ("I10", "Dara", "Thomas", "F", 1855),
        ("I11", "Dan", "Lake", "M", 1805), ("I12", "Deb", "West", "F", 1806),
    )
    families = (
        ("F1", "I1", "I2", "I5", 1824, "Riverton"),
        ("F2", "I3", "I4", "I6", 1827, "Hilltown"),
        ("F3", "I5", "I6", "I7", 1852, "Riverton"),
        ("F4", "I8", "I9", "I10", 1850, "Hilltown"),
        ("F5", "I11", "I12", "I9", 1829, "Hilltown"),
    )
    text = "".join(_gedcom_person(*p, city="Riverton" if p[2] in {"Toll", "Lane"} else "Hilltown")
                   for p in people)
    text += "".join(_gedcom_family(*f) for f in families)
    text += "0 @F2@ FAM\n1 HUSB @I3@\n1 WIFE @I4@\n1 CHIL @I6@\n1 CHIL @I8@\n1 MARR\n2 DATE 1827\n"
    return _workflow(tmp_path, text)


def test_affinal_groups_bridge_distance_and_expose_fragment_path(tmp_path, monkeypatch):
    def normalize(raw, year=None):
        if not raw:
            return None
        return _place("Hilltown", 43) if "Hilltown" in raw else _place()
    monkeypatch.setattr(inputs, "normalize_place", normalize)
    workflow = _ancestry(tmp_path)
    workflow.evidence_add("tree_profile", "Synthetic Thomas pedigree fragment", persons=("@I3@",),
                          date="1840", place="Hilltown, Ohio, USA")
    narrow = workflow.family_groups(xref="@I5@", affinal_hops=0)["groups"][0]
    broad = workflow.family_groups(xref="@I5@", affinal_hops=2)["groups"][0]
    assert "Reed" not in narrow["surnames"] and "Reed" in broad["surnames"]
    assert "Lake" in broad["surnames"] and "West" in broad["surnames"]
    assert any(e["kind"] == "affinal" and e["year"] == 1852 for e in broad["components"]["edges"])
    assert any(k["surnames"] == ["Thomas", "Toll"] for k in broad["search_keys"])
    route = next(f["path"] for f in broad["fragments"] if f["matched_xref"] == "@I3@")
    assert [hop["relation"] for hop in route] == ["spouse", "father"]
    assert len(broad["centroids"]) > 1


def test_descendant_gets_four_ancestral_lines_and_fragment_path(tmp_path):
    workflow = _ancestry(tmp_path)
    workflow.evidence_add("tree_profile", "Synthetic maternal fragment", persons=("@I4@",),
                          date="1840", place="Hilltown, Ohio, USA")
    result = workflow.ancestral_groups("@I7@", 2)
    groups = {item["surname"]: item for item in result["groups"]}
    assert {name: line["junction"]["generation"] for name, line in groups.items()} == {
        "Toll": 1, "Thomas": 1, "Lane": 2, "Reed": 2,
    }
    assert groups["Reed"]["junction"]["child_xref"] == "@I6@"
    fragment = next(f for f in groups["Reed"]["group"]["fragments"] if f["matched_xref"] == "@I4@")
    assert [hop["relation"] for hop in fragment["path"]] == ["mother", "mother"]


def test_married_names_follow_each_marriage(tmp_path):
    workflow = _ancestry(tmp_path)
    profile = next(p for p, _ in inputs.tree_inputs(workflow.tree) if p.ref == "@I6@")
    assert profile.names_at(1845)[0][:2] == ("Cora", "Thomas")
    assert profile.names_at(1853)[0][:2] == ("Cora", "Toll")
    new_spouse = Spouse("Charles", "Reed", "Reed", (1820, 1820), (1866, 1866), None,
                        married_surname="Reed")
    remarried = replace(profile, spouses=(*profile.spouses, new_spouse),
                        names=(*profile.names, ("Cora", "Toll", "alias"),
                               ("Cora", "Reed", "alias")))
    assert {n[1] for n in remarried.names_at(1845)} == {"Thomas"}
    assert {n[1] for n in remarried.names_at(1853)} == {"Thomas", "Toll"}
    assert remarried.names_at(1867)[0][:2] == ("Cora", "Reed")
    assert "Toll" not in {n[1] for n in remarried.names_at(1867)}


def test_neighborhood_radius_requires_overlapping_family_periods(tmp_path, monkeypatch):
    coords = {"Riverton": 41.00, "Hilltown": 41.08, "Lakeside": 41.15}

    def normalize(raw, year=None):
        return _place(raw.partition(",")[0], coords[raw.partition(",")[0]]) if raw else None

    monkeypatch.setattr(inputs, "normalize_place", normalize)
    rows = []
    for i, (city, marriage) in enumerate(
        (("Riverton", 1845), ("Hilltown", 1847), ("Lakeside", 1849), ("Riverton", 1910)),
    ):
        man, woman, child = (f"I{i}{j}" for j in range(3))
        rows.extend((
            _gedcom_person(man, "Hector", f"Name{i}", "M", marriage - 24, city),
            _gedcom_person(woman, "Mira", f"Other{i}", "F", marriage - 23, city),
            _gedcom_person(child, "Alex", f"Name{i}", "M", marriage + 10, city),
            _gedcom_family(f"F{i}", man, woman, child, marriage, city),
        ))
    workflow = _workflow(tmp_path, "".join(rows))
    broad = workflow.cluster_records("community", "person", xref="@I00@")["clusters"][0]
    assert {m["family"] for m in broad["members"]} == {"@F0@", "@F1@", "@F2@"}
    narrow = workflow.cluster_records(
        "community", "person", xref="@I00@", radius_km=5,
    )["clusters"][0]
    assert [m["family"] for m in narrow["members"]] == ["@F0@"]


def test_blocking_crosses_a_country_border_only_for_nearby_coordinates():
    a = _observation("a", place=_place(country="united states"))
    b = _observation("b", place=_place(lat=42, country="canada"))
    c = _observation("c", place=_place(lat=46, country="mexico"))
    assert list(candidate_pairs([a, b, c])) == [(0, 1)]


def test_blocking_at_twelve_thousand_observations():
    places = [inputs.StoredPlace(country=f"synthetic-{i}", precision="country") for i in range(20)]
    observations = []
    for i in range(12000):
        group = i % 2000
        state = group % 20
        surname = "".join(ascii_lowercase[(group // (26 ** k)) % 26] for k in range(3))
        year = 1600 + (group // 20) * 12
        observations.append(_observation(str(i), ("Abel", surname), year=year + 40,
                                         birth=(year, year), place=places[state]))
    started = perf_counter()
    pairs = sum(1 for _ in candidate_pairs(observations))
    elapsed = perf_counter() - started
    assert 30_000 <= pairs < 120_000
    assert elapsed < 5, f"{pairs} pairs in {elapsed:.3f}s"
    print(f"Blocked 2,000 + 10,000 observations to {pairs:,} pairs in {elapsed:.3f}s")
    started = perf_counter()
    clusters = list(identity_clusters(observations))
    identity_elapsed = perf_counter() - started
    assert len(clusters) < 3000
    assert identity_elapsed < 5, f"Identity clustering took {identity_elapsed:.3f}s"
    print(f"Identity clustering took {identity_elapsed:.3f}s")
