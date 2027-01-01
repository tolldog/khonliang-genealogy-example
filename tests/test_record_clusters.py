"""Synthetic pedigrees and observations for clustering and candidate ranking."""

from dataclasses import replace
from string import ascii_lowercase
from time import perf_counter

from genealogy_agent import cluster_inputs as inputs
from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.external import ExternalHit
from genealogy_agent.external.connectors import Connector
from genealogy_agent.external.record_normalization import NormalizedRecord
from genealogy_agent.gazetteer import Gazetteer, ResolvedPlace
from genealogy_agent.gedcom_parser import GedcomTree
from genealogy_agent.record_clusters import (
    Observation, Spouse, candidate_pairs, identity_clusters, infer_birth, merged_identity,
    score_pair,
)
from genealogy_agent.workflow import ResearchWorkflow


def _place(city="Riverton", lat=41.0, lon=-84.0, country="US"):
    return inputs.StoredPlace(country=country, admin1="ohio", locality=city.casefold(),
                              precision="city", lat=lat, lon=lon, coord_basis="city point")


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
        "location": _observation("e", place=_place("London", 51.5, -.1, "GB")),
    }
    for key, case in variations.items():
        result = score_pair(profile, case)
        assert result.components[key]["score"] < perfect.components[key]["score"]
        assert result.score < perfect.score
    assert score_pair(profile, variations["location"]).score < .2
    assert score_pair(profile, _observation("f", year=1930, birth=(1893, 1897))).score == 0
    for precision, basis in (("country", "none"), ("state", "none"), ("city", "state centroid")):
        compared = score_pair(profile, replace(
            profile, id=precision,
            place=inputs.StoredPlace(country="US", precision=precision, coord_basis=basis),
        ))
        assert "location" not in compared.components


def test_census_age_widens_with_rounding_and_era():
    assert infer_birth("census", (1850, 1850), 42) == (1806, 1810)
    assert infer_birth("census", (1850, 1850), 40) == (1805, 1815)
    assert infer_birth("census", (1840, 1840), 42) == (1793, 1803)
    assert infer_birth("census", (1850, 1850), 0) == (1849, 1850)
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
    first = _observation("head", birth=(1809, 1811), record="household")
    second = _observation("child", birth=(1839, 1841), record="household")
    assert merged_identity(replace(first, id="profile", events=(first, second))) is None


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
    assert hit.event_year == (1850, 1955) and hit.death is None
    assert inputs.interval("BEF 1820", birth=True) == (1795, 1820)
    assert inputs.interval("AFT 1820", birth=True) == (1820, 1845)
    assert inputs.interval("BEF 1900") == (1795, 1900)
    before = _workflow(tmp_path, _gedcom_person("I1", "William", "Toll", "M", "BEF 1820"))
    before.evidence_add(
        "record", "Synthetic 1815 baptism", persons=("@I1@",), date="1815",
        place="Riverton, Ohio, USA", metadata={
            "event_type": "baptism", "persons": [{"name": "William Toll"}],
        },
    )
    scores = {m["observation"]["title"]: m["score"]
              for m in before.observation_matches("@I1@")["matches"]}
    assert scores["Synthetic 1815 baptism"] > .9


def test_presumed_infant_baptism_and_marriage_age_are_soft(tmp_path):
    workflow = _workflow(
        tmp_path, _gedcom_person("I1", "William", "Toll", "M", 1810)
        + "1 CHR\n2 DATE 1830\n2 PLAC Riverton, Ohio, USA\n",
    )
    workflow.evidence_add(
        "record", "Synthetic late marriage", persons=("@I1@",), date="1870",
        place="Riverton, Ohio, USA", metadata={
            "event_type": "marriage", "persons": [{"name": "William Toll"}],
        },
    )
    ranked = workflow.observation_matches("@I1@")["matches"]
    assert [m["observation"]["title"] for m in ranked] == ["Synthetic late marriage"]
    assert 0 < ranked[0]["components"]["time"]["score"] < 1
    assert workflow.cluster_tasks(sync=False)["tasks"] == []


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
        db.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (99)")
    workflow.store = EvidenceStore(str(tmp_path / "overlay.db"))
    assert workflow.cluster_records("identity")["clusters"] == []
    populated = workflow.cluster_records("identity", "person", xref="@I1@")["clusters"]
    assert populated[0]["members"][0]["ref"] == "@I1@"
    with workflow.store._transaction() as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 99
        assert db.execute("SELECT COUNT(*) FROM record_clusters").fetchone()[0] == 1


def test_cluster_rebuild_prunes_old_snapshot_but_keeps_other_current_scopes(tmp_path):
    text = _gedcom_person("I1", "William", "Toll", "M", 1810)
    workflow = _workflow(tmp_path, text)
    first = workflow.cluster_records("identity", "person", xref="@I1@")
    path = tmp_path / "synthetic.ged"
    path.write_text(text + "1 NOTE Exported again\n", encoding="utf-8")
    updated = workflow.for_tree(GedcomTree.from_file(str(path)), "synthetic")
    current = updated.cluster_records("identity", "person", xref="@I1@")
    updated.cluster_records("community", "person", xref="@I1@")
    assert current["snapshot_hash"] != first["snapshot_hash"]
    with workflow.store._transaction() as db:
        rows = db.execute("SELECT snapshot_hash, mode FROM record_clusters").fetchall()
    assert {tuple(row) for row in rows} == {(current["snapshot_hash"], "identity"),
                                           (current["snapshot_hash"], "community")}


def test_source_hits_use_the_search_tree_and_participant_roles(tmp_path):
    gedcom = _gedcom_person("I1", "William", "Toll", "M", 1810).replace(
        "Riverton, Ohio, USA", "Mannheim, Baden-Württemberg, Germany",
    )
    workflow = _workflow(tmp_path, gedcom)
    store = workflow.store
    connector = Connector("fixture", ("birth",), ("DE",), (1800, 1900), 10, 0)
    store.enqueue_source_searches([
        {"tree": tree, "source": connector.name, "person_xref": "@I1@", "query": {}}
        for tree in ("synthetic", "different")
    ], now=0)
    url = "https://example.invalid/record"
    hit = ExternalHit(connector.name, "record", "one", "Reference card", url, date="1810")
    normalized = NormalizedRecord(
        "one", url, "birth", 1810, "", country="DE", state="baden wurttemberg", city="mannheim",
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
    assert matches[0]["components"]["location"]["score"] == 1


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
    def resolve(self, key):
        return ResolvedPlace(lat=43 if key.locality == "hilltown" else 41, lon=-84,
                             coord_basis="city point")

    monkeypatch.setattr(Gazetteer, "resolve", resolve)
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
    assert {n[1] for n in remarried.names_at(None)} == {"Thomas", "Toll", "Reed"}


def test_undated_marriage_uses_children_or_unscoped_surname(tmp_path):
    text = _gedcom_person("I1", "William", "Toll", "M", 1810)
    text += _gedcom_person("I2", "Mary", "Jones", "F", 1815)
    text += _gedcom_person("I3", "Charles", "Toll", "M", 1845)
    family = "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n"
    workflow = _workflow(tmp_path, text + family + "1 CHIL @I3@\n")
    mother = next(o for o, _ in inputs.tree_inputs(workflow.tree) if o.ref == "@I2@")
    assert mother.names_at(1844)[0][1] == "Jones"
    assert mother.names_at(1845)[0][1] == "Toll"
    workflow = _workflow(tmp_path, text + family)
    mother = next(o for o, _ in inputs.tree_inputs(workflow.tree) if o.ref == "@I2@")
    assert {n[1] for n in mother.names_at(1860)} == {"Jones", "Toll"}
    record = replace(_observation("census", ("Mary", "Toll"), 1860, (1810, 1820)), sex="F")
    assert score_pair(mother, record).score > .85


def test_neighborhood_radius_requires_overlapping_family_periods(tmp_path, monkeypatch):
    places = {
        "riverton": (41.00, 0), "hilltown": (41.08, 0), "lakeside": (41.15, 0),
        "greentown": (41.30, 0), "broad": (41.05, 55), "moderate": (41.36, 26),
    }

    def resolve(self, key):
        lat, radius = places[key.locality or key.admin2]
        basis = "city point" if key.locality else "county centroid"
        return ResolvedPlace(lat=lat, lon=-84, radius_km=radius, coord_basis=basis)

    monkeypatch.setattr(Gazetteer, "resolve", resolve)
    rows = []
    for i, (city, marriage) in enumerate(
        (("Riverton", 1845), ("Hilltown", 1847), ("Lakeside", 1849), ("Riverton", 1910),
         ("Greentown", 1848), ("Broad County", 1849), ("Moderate", 1849)),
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
    assert {m["family"] for m in broad["members"]} == {"@F0@", "@F1@", "@F2@", "@F6@"}
    narrow = workflow.cluster_records(
        "community", "person", xref="@I00@", radius_km=5,
    )["clusters"][0]
    assert [m["family"] for m in narrow["members"]] == ["@F0@"]


def test_blocking_crosses_a_country_border_only_for_nearby_coordinates():
    a = _observation("a", place=_place(country="US"))
    b = _observation("b", place=_place(lat=42, country="CA"))
    c = _observation("c", place=_place(lat=46, country="MX"))
    assert list(candidate_pairs([a, b, c])) == [(0, 1)]


def test_blocking_at_twelve_thousand_observations():
    places = [_place(f"City {i}", 30 + i, country=f"synthetic-{i}") for i in range(20)]
    observations = []
    for i in range(12000):
        group = i % 2000
        state = group % 20
        surname = "".join(ascii_lowercase[(group // (26 ** k)) % 26] for k in range(3))
        year = 1600 + (group // 20) * 12
        place = places[state]
        observation = _observation(str(i), ("Abel", surname), year=year + 40,
                                   birth=(year, year), place=place)
        if i < 2000:
            observation = replace(observation, kind="tree_person", event_year=None,
                                  presence=((year + 40, place),))
        observations.append(observation)
    started = perf_counter()
    pairs = sum(1 for _ in candidate_pairs(observations))
    elapsed = perf_counter() - started
    assert 100_000 <= pairs < 500_000
    assert elapsed < 30, f"{pairs} pairs in {elapsed:.3f}s"
    print(f"Blocked 2,000 + 10,000 observations to {pairs:,} pairs in {elapsed:.3f}s")
    started = perf_counter()
    clusters = list(identity_clusters(observations))
    identity_elapsed = perf_counter() - started
    assert len(clusters) < 3000
    assert identity_elapsed < 30, f"Identity clustering took {identity_elapsed:.3f}s"
    print(f"Identity clustering took {identity_elapsed:.3f}s")
