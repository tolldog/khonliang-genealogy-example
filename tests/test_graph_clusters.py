"""Synthetic graph clusters and their consumer-facing results."""

import json
import re
from collections import Counter
from time import perf_counter

import pytest
from khonliang.knowledge.triples import TripleStore

from genealogy_agent.gedcom_parser import Citation, Family, GedcomTree, Person, Residence, Source
from genealogy_agent.graph_clusters import TreeGraph, main


def _tree(*people, families=()):
    tree = GedcomTree()
    tree.persons.update((person.xref, person) for person in people)
    tree.families.update((family.xref, family) for family in families)
    return tree


@pytest.fixture
def fan_tree():
    people = [
        Person("@I1@", "John", "Smith", birth_date="1731",
               birth_place="Rehoboth, Somérset County, Md., U.S.A."),
        Person("@I2@", "Mary", "Ross",
               residences=[Residence("ABT 1737", "Somerset County, Maryland")]),
        Person("@I3@", "Adam", "Lee", death_date="1739",
               death_place="Somerset County, Maryland, United States"),
        Person("@I4@", "Vrouw Jane", "Unknown", birth_date="1733",
               birth_place="Somerset County, MD"),
        Person("@I5@", "NN", "Lee", birth_date="1738", birth_place="Somerset County, Maryland"),
        Person("@I6@", "Unknown", "Brown", birth_date="1736",
               birth_place="Somerset County, Maryland"),
        Person("@I7@", "Charles", "Chen", birth_date="1735", birth_place="Maryland"),
    ]
    return _tree(*people, families=[Family("@F1@", "@I1@", "@I2@"),
                                  Family("@F2@", "@I3@", "@I4@", ["@I5@", "@I6@"])])


def test_county_decade_groups_and_state_nodes(fan_tree):
    graph = TreeGraph(fan_tree)
    cluster, = graph.clusters("place_decade")
    assert cluster.key == "somerset, maryland|1730s"
    assert cluster.members == [f"@I{i}@" for i in range(1, 7)]
    assert cluster.kin_components == 2
    assert graph.person_clusters("@I2@") == [cluster]
    assert graph.person_clusters("@I7@") == []
    assert cluster.to_dict()["decades"] == [1730]
    assert {row["obj"] for row in graph.triples()
            if row["subject"] == "@I1@" and row["predicate"] == "born_in"} == {
        "place:somerset, maryland", "place:maryland",
    }


def test_graph_location_uses_foreign_districts_and_does_not_guess_us_counties():
    graph = TreeGraph(_tree(
        Person("@A@", birth_date="1830", birth_place="Toronto, York, Ontario, Canada"),
        Person("@B@", birth_date="1831", birth_place="Scarborough, York, Ontario, Canada"),
        Person("@C@", birth_date="1832", birth_place="Ottawa, Carleton, Ontario, Canada"),
        Person("@D@", birth_date="1833", birth_place="Springfield, Illinois"),
        Person("@E@", birth_date="1833", birth_place="Springfield, Illinois, USA"),
        Person("@F@", birth_date="1833", birth_place="Springfield, Sangamon County, Illinois"),
        Person("@G@", birth_date="1833", birth_place="Sangamon County, IL"),
    ))
    clusters = graph.clusters("place_decade", min_size=2)
    assert {row.key: row.members for row in clusters} == {
        "york, ontario|1830s": ["@A@", "@B@"],
        "sangamon, illinois|1830s": ["@F@", "@G@"],
    }


def test_research_keys_mix_surnames_and_skip_placeholders(fan_tree):
    graph = TreeGraph(fan_tree)
    cluster, = graph.clusters()
    key, = graph.search_keys(cluster, limit=1)
    assert "1730s" in key
    assert set(re.findall(r'"([^"]+)"', key)) == {
        "somerset, maryland", "John Smith", "Mary Ross", "Adam Lee",
    }


def test_shared_record_keeps_apid_database_and_source_page_namespaces():
    tree = _tree(
        Person("@I1@", citation_details=[Citation("INDI", "@S1@", "p. 3", apid="1,42::51")]),
        Person("@I2@", citation_details=[Citation("INDI", "@S2@", apid="42 :: 51")]),
        Person("@I3@", citation_details=[Citation("BIRT", "@S3@", apid="42::51")]),
        Person("@I4@", citation_details=[Citation("INDI", "@S1@", " p.  3 ", apid="43::51")]),
        Person("@I5@", citation_details=[Citation("INDI", "@S2@", "p. 3")]),
    )
    graph = TreeGraph(tree)
    assert {c.key: c.members for c in graph.clusters("shared_record", min_size=2)} == {
        "@S1@|p. 3": ["@I1@", "@I4@"],
        "APID:42::51": ["@I1@", "@I2@", "@I3@"],
    }


def test_collection_citations_do_not_create_shared_records():
    tree = GedcomTree()
    sources = ["Ancestry Family Trees", "OneWorldTree", "Family Data Collection - Marriages",
               "1880 Census Index"]
    for i, title in enumerate(sources):
        xref = f"@S{i}@"
        tree.sources[xref] = Source(xref, title)
    for i in range(13):
        xref = f"@I{i}@"
        tree.persons[xref] = Person(xref, citation_details=[
            Citation("INDI", "@S3@", "Entire collection"),
            Citation("INDI", "@S3@", "  ", apid="not an APID"),
        ])
        if i < 3:
            for j in range(4):
                tree.persons[xref].citation_details.append(
                    Citation("INDI", f"@S{j}@", "Record page", apid=f"10::{j}"),
                )
    graph = TreeGraph(tree)
    assert {c.key for c in graph.clusters("shared_record", min_size=2)} == {
        "@S3@|Record page", "APID:10::3",
    }
    assert {a["persons"][0] for a in graph.anomalies()} == {"@I0@", "@I1@", "@I2@"}


def test_components_connect_cousins_through_nonmembers_within_bound():
    tree = _tree(
        Person("@I1@", birth_date="1731", birth_place="Somerset County, Maryland"),
        Person("@I2@", birth_date="1732", birth_place="Somerset County, Maryland"),
        Person("@I3@"), Person("@I4@"), Person("@I5@"),
        Person("@I6@", birth_date="1733", birth_place="Somerset County, Maryland"),
        families=[Family("@F1@", "@I5@", children=["@I3@", "@I4@"]),
                  Family("@F2@", "@I3@", children=["@I1@"]),
                  Family("@F3@", "@I4@", children=["@I2@"])],
    )
    cluster, = TreeGraph(tree).clusters("place_decade")
    assert cluster.kin_components == 2
    shorter, = TreeGraph(tree, kin_hops=3).clusters("place_decade")
    assert shorter.kin_components == 3


def test_person_side_famc_link_counts_as_kinship():
    child = Person("@I3@", birth_date="1735", birth_place="Somerset County, Maryland")
    child.family_child.append("@F1@")  # no reciprocal FAM/CHIL
    tree = _tree(
        Person("@I1@", birth_date="1731", birth_place="Somerset County, Maryland"),
        Person("@I2@", birth_date="1732", birth_place="Somerset County, Maryland"),
        child,
        families=[Family("@F1@", "@I1@", "@I2@")],
    )
    cluster, = TreeGraph(tree).clusters("place_decade")
    assert cluster.kin_components == 1


def test_record_anomaly_detects_disconnected_cociters_across_records():
    def cite(page):
        return Citation("INDI", "@S1@", page)

    graph = TreeGraph(_tree(
        Person("@I1@", citation_details=[cite("page 1"), cite("page 2")]),
        Person("@I2@", citation_details=[cite("page 1")]),
        Person("@I3@", citation_details=[cite("page 2")]),
    ))
    flagged, = graph.anomalies()
    assert flagged["kind"] == "shared_record_split"
    assert flagged["persons"] == ["@I1@", "@I2@", "@I3@"]


def test_name_set_matches_spelling_variant_and_maiden_surname_across_generations():
    tree = _tree(
        Person("@I1@", "John", "Smith"), Person("@I2@", "Éliza", "Wright"),
        Person("@I3@", "Anne", "Smith"), Person("@I4@", "John", "Smith"),
        Person("@I5@", "John", "Smyth"), Person("@I6@", "Eliza", "Wright"),
        Person("@I7@", "Anne", "Smyth"), Person("@I8@", "John", "Smyth"),
        families=[Family("@F1@", "@I1@", "@I2@", ["@I3@"]),
                  Family("@F2@", "@I5@", "@I6@", ["@I7@"]),
                  Family("@F3@", "@I4@", children=["@I1@"]),
                  Family("@F4@", "@I8@", children=["@I5@"])],
    )
    graph = TreeGraph(tree)
    cluster, = graph.clusters("name_set")
    assert cluster.key == "@F1@|@F2@"
    assert cluster.members == [f"@I{i}@" for i in range(1, 9)]
    assert cluster.surnames == ["Smith", "Smyth", "Wright"]
    anomaly, = graph.anomalies()
    assert anomaly["kind"] == "name_set_duplicate"
    assert "1 repeated name occurrences" in anomaly["detail"]
    assert anomaly["score"] == 1.0


def test_name_set_accepts_three_matches_even_at_low_jaccard_overlap():
    people = [
        Person("@I1@", "Johannes", "Muller"), Person("@I2@", "Catharina", "Bruck"),
        Person("@I3@", "Elisabetha", "Mueller"), Person("@I4@", "Hans", "Mueller"),
        Person("@I5@", "Catherine", "Bruk"), Person("@I6@", "Elizabeth", "Mulle"),
    ]
    extras = [Person(f"@I{i}@", name, "Jones") for i, name in enumerate(
        ["Brian", "Donald", "Elizabeth", "Freda", "Gloria", "Helen"], 10,
    )]
    tree = _tree(*people, *extras, families=[
        Family("@F1@", "@I1@", "@I2@", ["@I3@", "@I10@", "@I11@", "@I12@"]),
        Family("@F2@", "@I4@", "@I5@", ["@I6@", "@I13@", "@I14@", "@I15@"]),
    ])
    graph = TreeGraph(tree)
    match, = graph.anomalies()
    assert match["kind"] == "name_set_duplicate"
    assert "3 matching names (33% overlap)" in match["detail"]


def test_name_set_matches_split_spouse_profiles_only_for_same_decades():
    tree = _tree(
        Person("@I1@", "Johann", "Ross"), Person("@I2@", "Maria", "Rucker"),
        Person("@I3@", "Mary", "Ruke"), Person("@I4@", "Mary", "Rucke"),
        families=[Family("@F1@", "@I1@", "@I2@", marriage_date="1732"),
                  Family("@F2@", "@I1@", "@I3@", marriage_date="1736"),
                  Family("@F3@", "@I1@", "@I4@", marriage_date="1776")],
    )
    graph = TreeGraph(tree)
    cluster, = graph.clusters("name_set")
    assert cluster.members == ["@I1@", "@I2@", "@I3@"]
    match, = graph.anomalies()
    assert "both partners' names match in the 1730s" in match["detail"]


@pytest.mark.parametrize("name_a,name_b", [
    (("Emil", "Rose", "M"), ("Emil", "Ross", "M")),
    (("Emil", "Webb", "M"), ("Emil", "Weber", "M")),
    (("Emil", "Park", "M"), ("Emil", "Parker", "M")),
    (("John", "Clark", "M"), ("Joan", "Clark", "F")),
    (("Paul", "Clark", "M"), ("Paula", "Clark", "F")),
    (("Francis", "Clark", "M"), ("Frances", "Clark", "F")),
    (("Elise", "Clark", "F"), ("Elisa", "Clark", "")),
])
def test_name_set_does_not_equate_distinct_surnames_or_fuzzy_given_names_of_unknown_sex(
    name_a, name_b,
):
    first, second = (
        Person(xref, given, surname, sex=sex)
        for xref, (given, surname, sex) in (("@A@", name_a), ("@B@", name_b))
    )
    tree = _tree(
        first, second, Person("@C@", "Nora", "Jones"), Person("@D@", "Nora", "Jones"),
        families=[Family("@F1@", "@A@", "@C@", marriage_date="1831"),
                  Family("@F2@", "@B@", "@D@", marriage_date="1832")],
    )
    assert not TreeGraph(tree).anomalies(kinds="name_set_duplicate")


def test_name_set_allows_a_given_name_edit_when_recorded_sex_matches():
    tree = _tree(
        Person("@A@", "Christina", "Clark", sex="F"), Person("@B@", "Cristina", "Clark", sex="F"),
        Person("@C@", "Nora", "Jones"), Person("@D@", "Nora", "Jones"),
        families=[Family("@F1@", "@A@", "@C@", marriage_date="1831"),
                  Family("@F2@", "@B@", "@D@", marriage_date="1832")],
    )
    anomaly, = TreeGraph(tree).anomalies(kinds="name_set_duplicate")
    assert anomaly["match_key"] == "@F1@|@F2@"


def test_name_set_child_duplicates_need_folded_given_name_and_nearby_birth_years():
    tree = _tree(
        Person("@I1@", "Jacob", "Gayle", birth_date="1734"),
        Person("@I2@", "Jakob", birth_date="1736"),
        Person("@I3@", "Jakob", "Gail", birth_date="1739"),
        Person("@I4@", "Georg", "Gail", birth_date="1748"), Person("@I5@"),
        Person("@I6@", "George", "Gail", birth_date="1750"),
        families=[Family("@F1@", "@I5@", children=["@I1@", "@I2@", "@I3@", "@I4@", "@I6@"])],
    )
    graph = TreeGraph(tree)
    assert [cluster.members for cluster in graph.clusters("name_set", min_size=2)] == [
        ["@I1@", "@I2@"], ["@I4@", "@I6@"],
    ]
    matches = graph.anomalies()
    assert {match["kind"] for match in matches} == {"name_set_duplicate"}
    assert "1734 and 1736" in matches[0]["detail"]
    assert "1748 and 1750" in matches[1]["detail"]


def test_kin_place_gap_uses_even_two_person_place_clusters():
    tree = _tree(
        Person("@I1@", "John", "Crow", birth_place="York County, Virginia", birth_date="1705"),
        Person("@I2@", "Ivy", "Fox", birth_place="York County, Virginia", birth_date="1709"),
        Person("@I3@", "Amy", "Crow", birth_place="Essex County, Massachusetts", birth_date="1739"),
        families=[Family("@F1@", "@I1@", "@I2@", ["@I3@"])],
    )
    graph = TreeGraph(tree)
    assert not graph.clusters()
    anomaly, = graph.anomalies()
    assert anomaly["kind"] == "kin_place_gap"
    assert anomaly["persons"] == ["@I3@", "@I1@", "@I2@"]


def test_overlay_adds_and_removes_kinship_without_writing_tree():
    tree = _tree(Person("@I1@"), Person("@I2@"), Person("@I3@"),
                 families=[Family("@F1@", "@I1@", children=["@I2@"])])
    assertions = [
        dict(subject="@I2@", predicate="child_of", obj="@I1@", status="refuted"),
        dict(subject="@I2@", predicate="child_of", obj="@I3@", status="confirmed",
             confidence=0.91, source="research"),
        dict(subject="@I1@", predicate="same_as", obj="@I3@", status="supported"),
        dict(subject="@I1@", predicate="spouse_of", obj="@I2@", status="proposed"),
    ]
    assert TreeGraph(tree, assertions).triples() == [
        dict(subject="@I1@", predicate="same_as", obj="@I3@", confidence=1.0, source="overlay"),
        dict(subject="@I3@", predicate="parent_of", obj="@I2@", confidence=0.91, source="research"),
    ]
    assert TreeGraph(tree).triples()[0]["subject"] == "@I1@"


def test_triples_persist_in_triple_store(fan_tree, tmp_path):
    store = TripleStore(str(tmp_path / "triples.sqlite"))
    for row in TreeGraph(fan_tree).triples():
        store.add(**row)
    assert store.get(subject="@I1@", predicate="spouse_of", obj="@I2@")
    assert store.get(subject="@I3@", predicate="died_decade", obj="decade:1730s")


def test_cli_loads_named_tree_and_emits_json(sample_gedcom_path, tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"app": {"gedcoms": {"sample": sample_gedcom_path}}}))
    main(["--config", str(config), "--tree", "sample", "--anomalies", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert any(row["kind"] == "kin_place_gap" for row in rows)


def _scale_tree():
    tree = GedcomTree()
    for i in range(2000):
        xref = f"@I{i}@"
        tree.persons[xref] = Person(
            xref, ["John", "Mary", "Eliza", "Charles", "William"][i % 5],
            ["Smith", "Ross", "Lee", "Chen", "Wright", "Ward", "Miller"][i % 7],
            birth_date=str(1700 + i % 150), birth_place=f"District {i % 9} County, Maryland, USA",
            citation_details=[Citation("BIRT", "@S1@", f"p. {i % 241}", apid=f"42::{i % 271}")],
        )
    for i in range(600):
        xref = f"@F{i}@"
        tree.families[xref] = Family(xref, f"@I{3 * i}@", f"@I{3 * i + 1}@", [f"@I{3 * i + 2}@"])
    return tree


def test_graph_clusters_at_synthetic_tree_scale():
    tree = _scale_tree()
    start = perf_counter()
    graph = TreeGraph(tree)
    clusters = graph.clusters()
    assert {c.kind for c in clusters} == {"place_decade", "shared_record", "name_set"}
    anomalies = graph.anomalies(limit=12)
    assert Counter(a["kind"] for a in anomalies) == {
        "name_set_duplicate": 4, "kin_place_gap": 4, "shared_record_split": 4,
    }
    assert [item["score"] for item in anomalies] == sorted(
        (item["score"] for item in anomalies), reverse=True,
    )
    assert graph.triples()
    assert perf_counter() - start < 5
