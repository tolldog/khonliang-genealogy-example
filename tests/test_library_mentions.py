from time import perf_counter

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person
from genealogy_agent.library_mentions import (
    extract_and_match,
    extract_mentions,
    library_mentions_for,
)
from genealogy_agent.library_store import LibraryStore
from genealogy_agent.names import dm_soundex, soundex
from genealogy_agent.workflow import ResearchWorkflow


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("John Uhrick, who was born in Tuscarawas county, Ohio, May 8, 1800", {("John", "Uhrick")}),
        ("Mr. and Mrs. Henry Uhrick", {("Henry", "Uhrick")}),
        ("Mrs. Sarah (Carpenter) Uhrick", {("Sarah", "Carpenter"), ("Sarah", "Uhrick")}),
        ("The widow, née Carpenter, was born here.", {("", "Carpenter")}),
        ("Urick, John, Pvt., Co. C", {("John", "Urick")}),
        ("Smith, John Henry", {("John Henry", "Smith")}),
        ("J. C. Uhrick", {("J. C.", "Uhrick")}),
        ("HENRY UHRICK", {("HENRY", "UHRICK")}),
        (
            "Adams County, Ohio. January 1801. Bethany Church. Union Township. "
            "National Company. New York.",
            set(),
        ),
    ],
)
def test_extract_names(text, names):
    rows = extract_mentions(text)
    assert {(r["given"], r["surname"]) for r in rows} == names
    for row in rows:
        assert row["soundex"] == soundex(row["surname"])
        assert row["dm"] in dm_soundex(row["surname"])
        assert text[row["start"] : row["end"]] in row["snippet"]


def test_hyphenated_ocr_preserves_source_offsets():
    prefix = "words in the previous passage. " * 20
    original = "John Uh-\r\n  rick"
    text = prefix + original + ", was born in the county." + prefix
    rows = extract_mentions(text)
    assert rows
    for row in rows:
        assert (row["given"], row["surname"]) == ("John", "Uhrick")
        assert (row["start"], row["end"]) == (len(prefix), len(prefix) + len(original))
        assert original in row["snippet"]
        assert 220 <= len(row["snippet"]) <= 240


def _person(xref, given="John", surname="Uhrick", *, year=1800, county="Tuscarawas", **fields):
    return Person(
        xref,
        given,
        surname,
        birth_date=str(year),
        death_date=str(year + 60),
        birth_place=f"Mockville, {county} County, Ohio, USA",
        **fields,
    )


def _library(tmp_path, people, pages, family=None):
    tree = GedcomTree()
    tree.persons = {p.xref: p for p in people}
    if family:
        tree.families[family.xref] = family
    workflow = ResearchWorkflow(tree, EvidenceStore(tmp_path / "evidence.db"), "synthetic")
    store = LibraryStore(tmp_path / "library.db")
    volume_id = store.upsert_volume(
        source="internet_archive",
        external_id="synthetic-counties",
        title="Synthetic County History",
        year=1890,
        url="https://archive.org/details/synthetic-counties",
        country="US",
        state="ohio",
        county="tuscarawas",
    )
    store.add_pages(volume_id, ((i, str(i + 1), page) for i, page in enumerate(pages)))
    return workflow, store, volume_id


def test_variants_require_presence_in_volume_county_and_era(tmp_path):
    workflow, store, volume_id = _library(
        tmp_path,
        [
            _person("@I1@"),
            _person("@I2@", county="Coshocton"),
            _person("@I3@", year=1920),
            _person("@I4@", year=1650),
        ],
        ["John Uhrick", "Urick, John, Pvt.", "John Uhrich"],
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    matches = store.matches("synthetic")
    assert {(m["xref"], m["page_no"]) for m in matches} == {("@I1@", i) for i in range(3)}
    assert all(0.35 <= m["score"] <= 1 for m in matches)
    passages = library_mentions_for("@I1@", store=store, tree="synthetic")
    assert len(passages) == 3
    assert passages[0]["snippet"] == "John Uhrick"
    assert passages[0]["volume"]["id"] == volume_id


def test_disambiguation_by_relative_place_and_occupation(tmp_path):
    family = Family("@F1@", husband="@I2@", wife="@I3@")
    workflow, store, volume_id = _library(
        tmp_path,
        [
            _person("@I1@", occupation="farmer"),
            _person("@I2@", family_spouse=[family.xref]),
            _person("@I3@", "Sarah", "Carpenter", family_spouse=[family.xref]),
        ],
        [
            "John Uhrick was a farmer in Mockville. His wife was Sarah Carpenter.",
            "John Uhrick lived many years.",
        ],
        family,
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    matches = {(m["xref"], m["page_no"]): m for m in store.matches("synthetic")}
    unrelated, related = matches["@I1@", 0], matches["@I2@", 0]
    assert related["score"] > unrelated["score"] > matches["@I1@", 1]["score"]
    assert any("Sarah Carpenter" in r for r in related["reasons"])
    assert any("mockville" in r for r in unrelated["reasons"])
    assert any("farmer" in r for r in unrelated["reasons"])


def test_same_name_ambiguity_is_capped_unless_one_has_era_evidence(tmp_path):
    workflow, store, volume_id = _library(
        tmp_path,
        [_person("@I1@"), _person("@I2@", year=1835)],
        ["John Uhrick lived in Mockville.", "John Uhrick lived in Mockville in 1865."],
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    matches = {(m["xref"], m["page_no"]): m for m in store.matches("synthetic")}
    for xref in ("@I1@", "@I2@"):
        match = matches[xref, 0]
        assert match["score"] == 0.6
        assert "ambiguous among 2 tree people" in match["reasons"]
    assert matches["@I1@", 1]["score"] == 0.5
    assert matches["@I2@", 1]["score"] > 0.8
    assert "passage dated within lifespan" in matches["@I2@", 1]["reasons"]


def test_passage_years_consider_only_the_window_around_the_name(tmp_path):
    gap = " some background " * 25
    workflow, store, volume_id = _library(
        tmp_path,
        [_person("@I1@")],
        [
            f"John Uhrick was in Mockville.{gap} in 1782.{gap} in 1810.",
            "John Uhrick was in Mockville.",
            "John Uhrick was in Mockville in 1810 and again in 1782.",
        ],
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    matches = {m["page_no"]: m for m in store.matches("synthetic")}
    assert matches[0]["score"] == pytest.approx(matches[1]["score"] * 0.5)
    assert "passage dated outside lifespan" in matches[0]["reasons"]
    assert matches[2]["score"] == pytest.approx(matches[1]["score"] + 0.05)
    assert "passage dated within lifespan" in matches[2]["reasons"]


def test_inferred_presence_is_eligible(tmp_path):
    family = Family("@F1@", husband="@I1@", wife="@I2@")
    workflow, store, volume_id = _library(
        tmp_path,
        [
            _person("@I1@", family_spouse=[family.xref]),
            Person("@I2@", "Sarah", "Carpenter", family_spouse=[family.xref]),
        ],
        ["Sarah Carpenter"],
        family,
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    passages = store.matches("synthetic", xref="@I2@")
    assert len(passages) == 1
    assert any("relative presence" in r for r in passages[0]["reasons"])


def test_limits_matches_per_passage(tmp_path):
    workflow, store, volume_id = _library(
        tmp_path, [_person(f"@I{i}@") for i in range(6)], ["John Uhrick"]
    )
    extract_and_match(volume_id, workflow=workflow, store=store)
    assert {row["xref"] for row in store.matches("synthetic")} == {"@I0@", "@I1@", "@I2@"}


def test_indexes_thousand_pages_in_seconds(tmp_path):
    body = "He came to the county at an early age and worked here for many years. " * 45
    workflow, store, volume_id = _library(
        tmp_path,
        [_person("@I1@")],
        (f"{body}\nJohn Uhrick worked on the farm.\n{body}" for _ in range(1000)),
    )
    start = perf_counter()
    extract_and_match(volume_id, workflow=workflow, store=store)
    assert perf_counter() - start < 8
    assert {m["page_no"] for m in store.matches("synthetic")} == set(range(1000))
