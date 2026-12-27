from textwrap import dedent

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gedcom_parser import GedcomTree
from genealogy_agent.verification import TreeVerifier


@pytest.fixture
def verifier(tmp_path):
    def load(records):
        file = tmp_path / "synthetic.ged"
        file.write_text("0 HEAD\n1 GEDC\n2 VERS 5.5.1\n" + records + "0 TRLR\n", encoding="utf-8")
        return TreeVerifier(GedcomTree.from_file(str(file)), current_year=2020)

    return load


def person(xref, name, birth=None, death=None, extra="", birth_place="", birth_citation=""):
    record = f"0 @{xref}@ INDI\n1 NAME {name}\n"
    if birth or birth_place or birth_citation:
        record += "1 BIRT\n"
        if birth:
            record += f"2 DATE {birth}\n"
        if birth_place:
            record += f"2 PLAC {birth_place}\n"
        record += birth_citation
    if death:
        record += f"1 DEAT\n2 DATE {death}\n"
    return record + extra


def signal(score, name):
    return next((item.value for item in score.signals if item.name == name), 0)


@pytest.mark.parametrize(
    "role,born,died,child_born,conflict",
    [
        ("HUSB", 1774, None, 1680, "parent_born_too_late"),
        ("WIFE", 1800, None, 1800, "parent_born_too_late"),
        ("HUSB", 1800, None, 1811, "parent_age_conflict"),
        ("WIFE", 1800, None, 1811, "parent_age_conflict"),
        ("HUSB", 1800, None, 1861, "parent_age_conflict"),
        ("WIFE", 1800, None, 1853, "parent_age_conflict"),
        ("WIFE", 1800, 1824, 1825, "parent_died_too_early"),
        ("HUSB", 1800, 1823, 1825, "parent_died_too_early"),
    ],
)
def test_parent_conflicts_take_priority_over_documentary_support(
    verifier, role, born, died, child_born, conflict
):
    tree = verifier(
        person("P", "Erin /Sample/", born, died)
        + person("C", "Kim /Sample/", child_born, birth_citation="2 SOUR @S@\n")
        + f"0 @F@ FAM\n1 {role} @P@\n1 CHIL @C@\n"
        + "0 @S@ SOUR\n1 TITL Civil Birth Records\n"
    )
    score = tree.score_edge("parent_child", "@P@", "@C@", "@F@")
    assert score.grade == "conflicted"
    assert 0 <= score.score <= 0.15
    assert signal(score, conflict) == -1
    assert signal(score, "documentary_support") == 1
    assert any(str(child_born) in question or "baptism record" in question
               for question in score.questions)


@pytest.mark.parametrize("role,limit", [("WIFE", 52), ("HUSB", 60)])
def test_parent_age_limits_are_inclusive(verifier, role, limit):
    tree = verifier(
        person("P", "Lee /Sample/", 1800)
        + person("C", "Kim /Sample/", 1800 + limit)
        + f"0 @F@ FAM\n1 {role} @P@\n1 CHIL @C@\n"
    )
    score = tree.score_edge("parent_child", "@P@", "@C@")
    assert score.grade != "conflicted"
    assert 0 < signal(score, "parent_age") < 1


def test_father_death_one_year_before_birth_is_not_a_conflict(verifier):
    tree = verifier(
        person("P", "Lee /Sample/", 1800, 1849)
        + person("C", "Kim /Sample/", 1850)
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
    )
    assert tree.verify()[0].grade != "conflicted"


@pytest.mark.parametrize(
    "birth,death,marriage,conflict",
    [(1842, None, 1850, "marriage_age_conflict"), (1800, 1849, 1850, "marriage_after_death")],
)
def test_spouse_chronology_conflicts(verifier, birth, death, marriage, conflict):
    tree = verifier(
        person("A", "Eli /Sample/", birth, death)
        + person("B", "Nora /Sample/", 1830)
        + f"0 @F@ FAM\n1 HUSB @A@\n1 WIFE @B@\n1 MARR\n2 DATE {marriage}\n"
    )
    score = tree.verify()[0]
    assert score.grade == "conflicted"
    assert score.score <= 0.15
    assert signal(score, conflict) == -1


def test_spouse_marriage_evidence_outweighs_a_plausible_large_age_gap(verifier):
    people = (person("A", "Eli /Sample/", 1800) + person("B", "Nora /Sample/", 1833)
              + person("C", "Kit /Sample/"))
    family = "0 @F@ FAM\n1 HUSB @A@\n1 WIFE @B@\n"
    records = ("1 MARR\n2 DATE 1855\n2 PLAC Exampleville, Ohio\n2 SOUR @S@\n1 CHIL @C@\n"
               "0 @S@ SOUR\n1 TITL County Marriage Registers\n")
    bare = verifier(people + family).score_edge("spouse", "@A@", "@B@")
    documented = verifier(people + family + records).score_edge("spouse", "@A@", "@B@")
    assert signal(bare, "spouse_age_gap") < 0
    assert bare.grade != "conflicted"
    assert documented.grade == "strong"
    assert documented.score > bare.score


def test_census_residence_normalization_and_inconsistent_year(verifier):
    def score(year):
        return verifier(
            person("P", "Lee /Sample/", 1820,
                   extra="1 RESI\n2 DATE 1850\n2 PLAC Mílo, Sample County, OH, U.S.A.\n")
            + person("C", "Kim /Sample/", 1845,
                     extra=f"1 CENS\n2 DATE {year}\n2 PLAC Milo, Sample, Ohio, United States\n")
            + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
        ).verify()[0]

    same, different = score(1850), score(1860)
    assert signal(same, "census_co_residence") == 1
    assert signal(different, "census_co_residence") == 0
    assert same.score > different.score
    assert any("1850 census" in question and "Milo" in question for question in same.questions)


@pytest.mark.parametrize(
    "source,first_apid,other_source,other_apid,other_page,expected",
    [
        ("S1", "", "S1", "", "Town, Ward 2, Page 5", 1),
        ("S1", "42::123", "S2", "42::987", "Town, Ward 2, Page 5", 1),
        ("S1", "1,42::123", "S2", "2,42::987", "Town, Ward 2, Page 5", 1),
        ("S1", "42::123", "S2", "43::123", "Town, Ward 2, Page 5", 0),
        ("S1", "42::123", "S2", "42::123", "Town, Ward 2, Page 8", 0),
        ("T", "", "T", "", "Town, Ward 2, Page 5", 0),
    ],
)
def test_shared_page_requires_same_collection_and_same_page(
    verifier, source, first_apid, other_source, other_apid, other_page, expected
):
    def cited(xref, apid, page):
        return f"1 SOUR @{xref}@\n2 PAGE {page}\n" + (f"2 _APID {apid}\n" if apid else "")

    def score(page):
        return verifier(
            person("P", "Lee /Sample/", 1820,
                   extra=cited(source, first_apid, "town, Ward 2, Page 5"))
            + person("C", "Kim /Sample/", 1845, extra=cited(other_source, other_apid, page))
            + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
            + "0 @S1@ SOUR\n1 TITL 1850 Federal Census\n"
            + "0 @S2@ SOUR\n1 TITL 1850 Federal Census (Second Source)\n"
            + "0 @T@ SOUR\n1 TITL Ancestry Family Trees\n"
        ).verify()[0]

    with_page = score(other_page)
    without_page = score("")
    assert signal(with_page, "same_record_page") == expected
    if expected:
        assert with_page.score > without_page.score
    else:
        assert with_page.score == without_page.score


def test_overlay_matches_refuted_spouse_in_reverse_order(verifier, tmp_path):
    tree = verifier(
        person("A", "Nora /Sample/", 1850)
        + person("B", "Eli /Sample/", 1851)
        + "0 @F@ FAM\n1 HUSB @B@\n1 WIFE @A@\n"
    ).tree
    store = EvidenceStore(tmp_path / "overlay.db")
    assertion_id = store.add_assertion(
        "@A@", "spouse_of", "@B@", confidence=0.95, status="refuted",
        note="The license names a different spouse.", tree_name="sample",
    )
    score, = TreeVerifier(tree, overlay=store.verification_overlay("sample")).verify()
    assert score.grade == "conflicted"
    research = next(item for item in score.signals if item.name == "overlay_research")
    assert f"Assertion {assertion_id} (refuted)" in research.detail
    assert "The license names a different spouse." in research.detail
    other, = TreeVerifier(tree, overlay=store.verification_overlay("other")).verify()
    assert other.grade != "conflicted"


def test_overlay_support_and_open_corrections_move_the_score(verifier, tmp_path):
    tree = verifier(
        person("P", "Lee /Sample/") + person("C", "Kim /Sample/")
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
    ).tree
    store = EvidenceStore(tmp_path / "overlay.db")

    def score():
        edge, = TreeVerifier(tree, overlay=store.verification_overlay("sample")).verify()
        return edge

    baseline = score()
    # Only the child→parent assertion matches, not the otherwise identical reversed assertion.
    store.add_assertion(
        "@P@", "child_of", "@C@", confidence=1, status="refuted", tree_name="sample",
    )
    assert score() == baseline
    correction_id = store.add_correction("@P@", "birth_date", "", "1850", "", tree_name="sample")
    store.add_correction("@C@", "birth_date", "", "1880", "", tree_name="other")
    weak = score()
    assert weak.score < baseline.score and weak.grade == "weak"
    assert signal(weak, "overlay_research") == pytest.approx(-0.25)
    evidence_id = store.add_evidence("record", "County Birth Register")
    assertion_id = store.add_assertion(
        "@C@", "child_of", "@P@", confidence=0.9, evidence_ids=[evidence_id],
        status="supported", tree_name="sample",
    )
    raised = score()
    assert raised.grade in {"moderate", "strong"}
    research = next(item for item in raised.signals if item.name == "overlay_research")
    assert f"Assertion {assertion_id} (supported), evidence {evidence_id}" in research.detail
    assert f"Open correction {correction_id}" in research.detail
    store.set_correction_status(correction_id, "applied_in_ancestry", tree_name="sample")
    assert score().score > raised.score


@pytest.mark.parametrize(
    "status,confidence,change",
    [("proposed", 0.5, 1), ("needs_review", 0.2, -1), ("proposed", 0.4, 0)],
)
def test_provisional_assertions_apply_only_weak_directional_evidence(
    verifier, tmp_path, status, confidence, change,
):
    bare = verifier(
        person("P", "Lee /Sample/") + person("C", "Kim /Sample/")
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
    )
    store = EvidenceStore(tmp_path / "overlay.db")
    store.add_assertion(
        "@C@", "child_of", "@P@", confidence=confidence, status=status, tree_name="sample",
    )
    edge, = TreeVerifier(bare.tree, overlay=store.verification_overlay("sample")).verify()
    baseline, = bare.verify()
    assert abs(edge.score - baseline.score) < 0.1
    assert (edge.score > baseline.score) - (edge.score < baseline.score) == change
    assert edge.supporting_assertion_id is None


def test_same_scholarly_citation_meets_later_but_not_earlier_era_standard(verifier):
    def score(year):
        return verifier(
            person("P", "Lee /Sample/", year - 30)
            + person("C", "Kim /Sample/", year, birth_citation="2 SOUR @S@\n2 SOUR @S@\n")
            + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
            + "0 @S@ SOUR\n1 TITL The American Genealogist, vol. 42\n"
        ).verify()[0]

    modern, medieval = score(1880), score(1450)
    assert modern.grade == "strong" and medieval.grade == "moderate"
    for edge, expected in (
        (modern, "1850+: standard met"), (medieval, "before 1600: standard not met"),
    ):
        assert signal(edge, "documentary_support") == 0.8
        era = next(item for item in edge.signals if item.name == "era_standard")
        assert era.detail.startswith(expected)


@pytest.mark.parametrize("kind,parent_birth,parent_death,marriage,basis", [
    ("parent_child", 1450, None, None, "parent birth year plus 12 (1462)"),
    ("parent_child", None, 1499, None, "parent death year (1499)"),
    ("spouse", None, None, 1480, "marriage year (1480)"),
])
def test_missing_birth_uses_related_year_for_era_standard(
    verifier, tmp_path, kind, parent_birth, parent_death, marriage, basis,
):
    relation = f"1 WIFE @B@\n1 MARR\n2 DATE {marriage}\n" if marriage else "1 CHIL @B@\n"
    tree = verifier(
        person("A", "First /Sample/", parent_birth, parent_death) + person("B", "Second /Sample/")
        + "0 @F@ FAM\n1 HUSB @A@\n" + relation
    ).tree
    store = EvidenceStore(tmp_path / "overlay.db")
    predicate = "child_of" if kind == "parent_child" else "spouse_of"
    store.add_assertion("@B@", predicate, "@A@", confidence=1, status="confirmed", tree_name="test")
    scored, = TreeVerifier(tree, overlay=store.verification_overlay("test")).verify()
    assert scored.grade == "weak"
    era = next(item.detail for item in scored.signals if item.name == "era_standard")
    assert era.startswith("before 1600: standard not met")
    assert basis in era


def test_pre_1600_user_tree_support_cannot_grade_higher_than_weak(verifier, tmp_path):
    tree = verifier(
        person("P", "Lee /Sample/", 1420)
        + person("C", "Kim /Sample/", 1450, birth_citation="2 SOUR @T@\n")
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
        + "0 @T@ SOUR\n1 TITL Public Member Trees\n"
    ).tree
    store = EvidenceStore(tmp_path / "overlay.db")
    evidence_id = store.add_evidence("tree_profile", "Public Member Trees")
    store.add_assertion(
        "@C@", "child_of", "@P@", confidence=1, status="confirmed",
        evidence_ids=[evidence_id], tree_name="sample",
    )
    edge, = TreeVerifier(tree, overlay=store.verification_overlay("sample")).verify()
    assert edge.grade == "weak"
    assert edge.score < 0.6


def test_only_user_trees_lower_documentary_confidence(verifier):
    def score(citations):
        return verifier(
            person("P", "Lee /Sample/", 1820)
            + person("C", "Kim /Sample/", 1845, birth_citation=citations)
            + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
            + "0 @T@ SOUR\n1 TITL Ancestry Family Trees\n"
            + "0 @S@ SOUR\n1 TITL Ohio Birth Index\n"
        ).verify()[0]

    missing = score("")
    tree_only = score("2 SOUR @T@\n")
    mixed = score("2 SOUR @T@\n2 SOUR @S@\n2 SOUR @S@\n")
    assert tree_only.score < missing.score < mixed.score
    assert signal(mixed, "documentary_support") == 0.6
    assert any("Only user-tree citations" in question for question in tree_only.questions)


@pytest.mark.parametrize(
    "place,year,expected",
    [
        ("Different Town, Sample County, OH, United States of America", 1840, 1),
        ("Different Town, Indiana, USA", 1840, -0.35),
        ("United States", 1840, 0.35),
        ("Different Town, Ohio, USA", 1829, 0),
    ],
)
def test_place_compares_nearby_dated_events_by_jurisdiction(verifier, place, year, expected):
    tree = verifier(
        person("P", "Lee /Sample/", 1820, extra=f"1 RESI\n2 DATE {year}\n2 PLAC {place}\n")
        + person("C", "Kim /Sample/", 1845, birth_place="Exampleville, Ohio, USA")
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
    )
    assert signal(tree.verify()[0], "place") == expected


def test_surname_distinguishes_exact_one_edit_and_different_names(verifier):
    def score(surname):
        return verifier(
            person("P", "Lee /Töll/", 1820) + person("C", f"Kim /{surname}/", 1845)
            + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n"
        ).verify()[0]

    exact, variant, different = score("TOLL"), score("Tolle"), score("Sample")
    assert signal(exact, "surname") == 1
    assert signal(variant, "surname") == 0.45
    assert exact.score > variant.score > different.score
    assert signal(different, "surname") == -0.55
    assert all(item.name != "surname" for item in score("?").signals)


@pytest.mark.parametrize("birth,expected", [(1845, 1), (1847, -0.45), (1863, -1)])
def test_sibling_spacing_detects_outliers(verifier, birth, expected):
    tree = verifier(
        person("P", "Lee /Sample/", 1820) + person("C", "Kim /Sample/", birth)
        + person("S", "Pax /Sample/", 1842)
        + "0 @F@ FAM\n1 HUSB @P@\n1 CHIL @C@\n1 CHIL @S@\n"
    )
    edge = tree.score_edge("parent_child", "@P@", "@C@")
    assert signal(edge, "sibling_spacing") == expected
    if expected < 0:
        assert any("recorded siblings (1842–1842)" in question for question in edge.questions)


def test_root_scope_generations_and_generation_orders_ties(verifier):
    records = person("R", "Primary Root", extra="1 FAMC @F1@\n")
    records += "".join(person(xref, name) for xref, name in (
        ("Z", "Father"), ("Z2", "Mother"), ("S", "Sibling"),
        ("A", "Grandfather"), ("A2", "Grandmother"), ("U", "Uncle"), ("N", "New Partner"),
        ("M", "Root Partner"),
    ))
    records += dedent("""\
        0 @F2@ FAM
        1 HUSB @A@
        1 WIFE @A2@
        1 CHIL @Z@
        1 CHIL @U@
        0 @F4@ FAM
        1 HUSB @R@
        1 WIFE @M@
        0 @F1@ FAM
        1 HUSB @Z@
        1 WIFE @Z2@
        1 CHIL @S@
        0 @F3@ FAM
        1 HUSB @Z@
        1 WIFE @N@
        """)
    tree = verifier(records)
    level_one = [
        ("parent_child", "@Z2@", "@R@", "@F1@"),
        ("parent_child", "@Z@", "@R@", "@F1@"),
        ("spouse", "@Z@", "@Z2@", "@F1@"),
    ]
    assert tree.edges(root_name="Primary Root", generations=1) == level_one
    level_two = tree.edges(root_xref="@R@", generations=2)
    assert level_two == level_one + [
        ("parent_child", "@A2@", "@Z@", "@F2@"),
        ("parent_child", "@A@", "@Z@", "@F2@"),
        ("spouse", "@A@", "@A2@", "@F2@"),
    ]
    assert tree.edges(root_name="Primary Root", generations=0) == []
    assert tree.edges(root_xref="@absent@") == []
    assert ("parent_child", "@Z@", "@S@", "@F1@") in tree.edges()
    ordered = tree.verify(root_xref="@R@", generations=2)
    assert [s.family_xref for s in ordered] == ["@F1@", "@F1@", "@F2@", "@F2@", "@F1@", "@F2@"]
    assert [s.score for s in ordered[:4]] == [pytest.approx(0.55)] * 4
    weakest = tree.verify(root_xref="@R@", max_score=0.6, limit=2)
    assert [s.a_xref for s in weakest] == ["@Z2@", "@Z@"]
    moderate = tree.verify(root_xref="@R@", min_score=0.6, grades=["moderate"])
    assert {s.kind for s in moderate} == {"spouse"}


def test_report_support_and_triples(verifier):
    tree = verifier(
        person("A", "Nora /Sample/", 1820, extra="1 RESI\n2 DATE 1850\n2 SOUR @S@\n1 OBJE\n")
        + person("B", "Eli /Sample/", 1818)
        + person("C", "Kit /Sample/", 1845)
        + "0 @F@ FAM\n1 HUSB @B@\n1 WIFE @A@\n1 CHIL @C@\n"
        + "0 @S@ SOUR\n1 TITL 1850 United States Federal Census\n"
    )
    mother = tree.score_edge("parent_child", "@A@", "@C@")
    spouses = tree.score_edge("spouse", "@B@", "@A@")
    assert tree.to_triples([mother, spouses]) == [
        {"subject": "@C@", "predicate": "child_of", "obj": "@A@",
         "confidence": mother.score, "source": "verifier:v1"},
        {"subject": "@B@", "predicate": "spouse_of", "obj": "@A@",
         "confidence": spouses.score, "source": "verifier:v1"},
    ]
    assert tree.person_support("@A@") == {
        "xref": "@A@", "name": "Nora Sample", "citations": {"RESI": 1},
        "by_category": {"census": 1}, "by_tier": {"original": 1},
        "distinct_sources": 1, "residences": 1, "media_count": 1,
    }
    report = tree.report([mother, spouses], "Synthetic review")
    assert report.startswith("# Synthetic review\n")
    assert "| strong | 1 |" in report
    assert report.index("Eli Sample — spouse of") < report.index("Nora Sample — parent of")
    assert "Which marriage license" in report
    edge_data = mother.to_dict()
    assert edge_data["family_xref"] == "@F@"
    assert next(s for s in edge_data["signals"] if s["name"] == "documentary_support")["value"] == 1
