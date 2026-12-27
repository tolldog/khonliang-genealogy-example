import json
import sqlite3
from contextlib import closing

import pytest

from genealogy_agent.evidence_store import EvidenceStore
from genealogy_agent.gazetteer import SCHEMA
from genealogy_agent.gedcom_parser import Family, GedcomTree, Person, Residence
from genealogy_agent.spacetime import build_layers, person_detail, search_roots
from genealogy_agent.workflow import ResearchWorkflow

HOME = "Asterwick, Loom County, MD"
AWAY = "Thimbleford, Bobbin County, OH"
UNKNOWN = "Lostfield, Missing County, MD"


@pytest.fixture
def workflow(tmp_path):
    gazetteer = tmp_path / "gazetteer.db"
    with closing(sqlite3.connect(gazetteer)) as db, db:
        db.executescript(SCHEMA)
        db.executemany(
            "INSERT INTO admin_codes VALUES (?,?,?,?,?,?)",
            [
                ("US", "MD", "", "Maryland", "Maryland", 101),
                ("US", "MD", "001", "Loom County", "Loom County", 102),
                ("US", "OH", "", "Ohio", "Ohio", 103),
                ("US", "OH", "001", "Bobbin County", "Bobbin County", 104),
            ],
        )
        db.executemany(
            "INSERT INTO geonames VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    1,
                    "Asterwick",
                    "Asterwick",
                    "",
                    "US",
                    "MD",
                    "001",
                    "P",
                    "PPL",
                    39.0000123,
                    -77.0000567,
                    100,
                ),
                (2, "Thimbleford", "Thimbleford", "", "US", "OH", "001", "P", "PPL", 40, -83, 100),
            ],
        )
        db.execute("INSERT INTO names(names) VALUES ('rebuild')")
    tree = GedcomTree()
    for person in (
        Person(
            "@R@",
            "Pippin",
            "Quillmere",
            "M",
            birth_date="1800",
            birth_place=HOME,
            death_date="1870",
            death_place=AWAY,
            family_child=["@F@"],
            residences=[Residence("1820", HOME, 1820), Residence("1830", UNKNOWN, 1830)],
        ),
        Person("@FATHER@", "Alder", "Quillmere", "M", birth_date="1774", family_spouse=["@F@"]),
        Person(
            "@MOTHER@",
            "Linden",
            "Purlgrove",
            "F",
            birth_date="1779",
            family_spouse=["@F@"],
            residences=[Residence("1801", HOME, 1801)],
        ),
        Person(
            "@S@",
            "Bramble",
            "Quillmere",
            "F",
            birth_date="1802",
            birth_place=HOME,
            family_child=["@F@"],
        ),
        Person(
            "@PRIVATE@",
            "Kestrel",
            "Silkwhorl",
            "F",
            family_child=["@F@"],
            residences=[Residence("1801", HOME, 1801), Residence("1850", AWAY, 1850)],
        ),
    ):
        tree.persons[person.xref] = person
    tree.families["@F@"] = Family(
        "@F@", "@FATHER@", "@MOTHER@", ["@R@", "@S@", "@PRIVATE@"], marriage_date="1799"
    )
    return ResearchWorkflow(
        tree,
        EvidenceStore(str(tmp_path / "evidence.db"), gazetteer=gazetteer),
        "synthetic",
        current_year=2026,
    )


def test_geojson_coordinates_and_unlocated_presence(workflow):
    layers = build_layers(workflow, include_inferred=False)
    [birth] = [
        point
        for point in layers["people"]["features"]
        if point["properties"]["xref"] == "@R@" and point["properties"]["event_type"] == "birth"
    ]
    assert birth["geometry"] == {"type": "Point", "coordinates": [-77.0001, 39]}
    assert set(birth["properties"]) == {
        "xref",
        "event_type",
        "basis",
        "year_from",
        "year_to",
        "confidence",
        "place",
        "precision",
        "radius_km",
        "site",
    }
    pippin = layers["persons"]["@R@"]
    assert (pippin["name"], pippin["surname"], pippin["sex"]) == (
        "Pippin Quillmere",
        "Quillmere",
        "M",
    )
    assert (pippin["birth_year"], pippin["death_year"]) == (1800, 1870)
    assert set(pippin["groups"]) & layers["meta"]["colors"].keys()
    [move] = layers["moves"]["features"]
    assert move["geometry"]["type"] == "LineString"
    assert move["geometry"]["coordinates"][0] == [-77.0001, 39]
    assert move["geometry"]["coordinates"][1] == pytest.approx([-83, 40])
    assert layers["meta"]["unlocated"] == 1
    json.dumps(layers, allow_nan=False)


def test_supported_birth_place_invalidates_cached_layers(workflow):
    def father_births(layers):
        return [
            feature["properties"]
            for feature in layers["people"]["features"]
            if feature["properties"]["xref"] == "@FATHER@"
            and feature["properties"]["event_type"] == "birth"
        ]

    first = build_layers(workflow, include_inferred=False)
    assert not father_births(first)

    workflow.store.add_assertion(
        "@FATHER@",
        "birth_place",
        HOME,
        confidence=1,
        status="supported",
        tree_name=workflow.tree_name,
    )

    second = build_layers(workflow, include_inferred=False)
    [birth] = father_births(second)
    assert birth["year_from"] == 1774
    assert birth["basis"] == "direct"
    assert second["meta"]["generated_at"] > first["meta"]["generated_at"]


def test_time_window_filters_by_overlap(workflow):
    layers = build_layers(workflow, start=1810, end=1810, include_inferred=False)
    assert layers["people"]["features"] == []
    ranges = layers["ranges"]["features"]
    [home] = [row["properties"] for row in ranges if row["properties"]["xref"] == "@R@"]
    assert (home["year_from"], home["year_to"]) == (1800, 1820)
    assert layers["moves"]["features"] == []
    assert all(row["start"] <= 1810 <= row["end"] for row in layers["neighbourhoods"])
    assert (
        build_layers(workflow, start=1830, end=1830, include_inferred=False)["meta"]["unlocated"]
        == 1
    )


def test_inferred_points_can_be_hidden(workflow):
    inferred = build_layers(workflow)["people"]["features"]
    direct = build_layers(workflow, include_inferred=False)["people"]["features"]
    assert any(
        point["properties"]["xref"] == "@FATHER@" and point["properties"]["basis"] == "child_birth"
        for point in inferred
    )
    assert direct == [point for point in inferred if point["properties"]["basis"] == "direct"]


def test_privacy_applies_to_layers_and_details(workflow):
    public = build_layers(workflow)
    full = build_layers(workflow, include_private=True)
    assert public["meta"]["private_excluded"] == 1
    assert full["meta"]["private_excluded"] == 0
    for key in ("people", "ranges", "moves"):
        assert all(f["properties"]["xref"] != "@PRIVATE@" for f in public[key]["features"])
        assert any(f["properties"]["xref"] == "@PRIVATE@" for f in full[key]["features"])
    for key in ("groups", "neighbourhoods"):
        assert all("@PRIVATE@" not in group["members"] for group in public[key])
        assert all("Silkwhorl" not in group["surnames"] for group in public[key])
        assert any("@PRIVATE@" in group["members"] for group in full[key])
    assert "@PRIVATE@" not in json.dumps(public)
    father = person_detail(workflow, "@FATHER@")
    assert {"xref": "@R@", "name": "Pippin Quillmere"} in father["children"]
    assert all(child["xref"] != "@PRIVATE@" for child in father["children"])
    assert {"xref": "@PRIVATE@", "name": "Kestrel Silkwhorl"} in person_detail(
        workflow,
        "@FATHER@",
        include_private=True,
    )["children"]
    with pytest.raises(KeyError):
        person_detail(workflow, "@PRIVATE@")


def test_public_parent_does_not_reveal_private_children_through_presence(workflow):
    tree = GedcomTree()
    for person in (
        Person(
            "@PARENT@",
            "Rowan",
            "Spindlefen",
            "M",
            birth_date="1970",
            death_recorded=True,
            family_spouse=["@FAMILY@"],
        ),
        Person(
            "@HIDDEN1@",
            "Indigo",
            "Spindlefen",
            birth_date="2000",
            birth_place=HOME,
            family_child=["@FAMILY@"],
        ),
        Person(
            "@HIDDEN2@",
            "Saffron",
            "Spindlefen",
            birth_date="2010",
            birth_place=HOME,
            family_child=["@FAMILY@"],
        ),
    ):
        tree.persons[person.xref] = person
    tree.families["@FAMILY@"] = Family("@FAMILY@", "@PARENT@", children=["@HIDDEN1@", "@HIDDEN2@"])
    work = ResearchWorkflow(tree, workflow.store, "private-presence", current_year=2026)

    unredacted = person_detail(work, "@PARENT@", include_private=True)
    assert {row["basis"] for row in unredacted["presence"]} >= {
        "child_birth",
        "extrapolated",
        "interpolated",
    }
    assert any(row["source_ref"] == "@HIDDEN1@" for row in unredacted["presence"])

    layers = build_layers(work)
    detail = person_detail(work, "@PARENT@")
    assert detail["presence"] == []
    assert detail["home_ranges"] == []
    assert all(not layers[key]["features"] for key in ("people", "ranges", "moves"))
    public_json = json.dumps({"detail": detail, "layers": layers})
    assert "@HIDDEN1@" not in public_json
    assert "@HIDDEN2@" not in public_json
    public_direct = person_detail(workflow, "@R@")["presence"]
    assert any(row["basis"] == "direct" for row in public_direct)
    assert all("source_ref" not in row for row in public_direct)


def test_group_colors_stable_across_distinct_requests(workflow):
    direct = build_layers(workflow, include_inferred=False)
    inferred = build_layers(workflow, include_inferred=True)
    colors = direct["meta"]["colors"]
    assert colors == inferred["meta"]["colors"]
    assert colors == {group["id"]: group["color"] for group in direct["groups"]}
    assert colors and all(
        len(color) == 7 and color.startswith("#") and int(color[1:], 16) >= 0
        for color in colors.values()
    )


def test_root_groups_use_junction_metadata(workflow):
    layers = build_layers(workflow, root="@R@")
    branches = {(g["kind"], g["generation"], g["side"], g["ahnentafel"]) for g in layers["groups"]}
    assert ("surname_line", 1, "paternal", 2) in branches
    assert ("surname_line", 1, "maternal", 3) in branches
    assert layers["persons"]["@MOTHER@"]["side"] == "maternal"


def test_root_relationship_distances(workflow):
    tree = GedcomTree()
    for name, birth in {
        "Elder": 1730,
        "Grandpa": 1755,
        "Grandma": 1757,
        "GreatUncle": 1760,
        "Cousin": 1784,
        "CousinInLaw": 1790,
        "Father": 1780,
        "Mother": 1782,
        "Stepmother": 1785,
        "Root": 1804,
        "Sibling": 1807,
        "HalfSibling": 1810,
        "SiblingSpouse": 1806,
        "RootSpouse": 1808,
        "OtherPartner": 1805,
        "Stepchild": 1827,
        "Child": 1830,
        "Unrelated": 1811,
    }.items():
        xref = f"@{name}@"
        tree.persons[xref] = Person(
            xref, name, "Quillmere", birth_date=str(birth), birth_place=HOME
        )
    for idx, (father, mother, children) in enumerate(
        [
            ("Elder", None, ("Grandpa", "GreatUncle")),
            ("Grandpa", "Grandma", ("Father",)),
            ("GreatUncle", None, ("Cousin", "CousinInLaw")),
            ("Father", "Mother", ("Root", "Sibling")),
            ("Father", "Stepmother", ("HalfSibling",)),
            ("SiblingSpouse", "Sibling", ()),
            ("HalfSibling", "CousinInLaw", ()),
            ("Root", "RootSpouse", ("Child",)),
            ("OtherPartner", "RootSpouse", ("Stepchild",)),
        ]
    ):
        ref = f"@F{idx}@"
        father = f"@{father}@"
        mother = f"@{mother}@" if mother else None
        children = [f"@{name}@" for name in children]
        tree.families[ref] = Family(ref, father, mother, children)
        tree.persons[father].sex = "M"
        tree.persons[father].family_spouse.append(ref)
        if mother:
            tree.persons[mother].sex = "F"
            tree.persons[mother].family_spouse.append(ref)
        for xref in children:
            tree.persons[xref].family_child.append(ref)

    work = ResearchWorkflow(tree, workflow.store, "synthetic-kin", current_year=2026)
    layers = build_layers(work, root="@Root@")
    expected = {
        "@Elder@": (0, False),
        "@Grandpa@": (0, False),
        "@Grandma@": (0, False),
        "@Father@": (0, False),
        "@Mother@": (0, False),
        "@Root@": (0, False),
        "@RootSpouse@": (0, True),
        "@Child@": (0, False),
        "@Stepmother@": (0, True),
        "@GreatUncle@": (1, False),
        "@Sibling@": (1, False),
        "@HalfSibling@": (1, False),
        "@SiblingSpouse@": (1, True),
        "@CousinInLaw@": (1, True),
        "@Cousin@": (2, False),
    }
    assert {
        xref: (person["distance"], person["in_law"])
        for xref, person in layers["persons"].items()
        if xref != "@Stepchild@"
    } == expected
    stepchild = layers["persons"].get("@Stepchild@")
    assert stepchild is None or stepchild["in_law"]
    assert layers["meta"]["max_distance_present"] == 2

    closest = build_layers(work, root="@Root@", max_distance=0)
    direct = {xref for xref, kin in expected.items() if kin == (0, False)}
    visible = direct | {"@Stepmother@", "@RootSpouse@"}
    assert closest["persons"].keys() - {"@Stepchild@"} == visible
    assert {xref for xref, person in closest["persons"].items() if not person["in_law"]} == direct
    assert closest["meta"]["max_distance_present"] == 0
    for key in ("groups", "neighbourhoods"):
        assert all(closest["persons"].keys() >= set(group["members"]) for group in closest[key])
    for key in ("people", "ranges", "moves"):
        assert all(f["properties"]["xref"] in closest["persons"] for f in closest[key]["features"])

    unrooted = build_layers(work, max_distance=0)
    assert {"@Cousin@", "@Stepchild@", "@Unrelated@"} <= unrooted["persons"].keys()
    assert all(p["distance"] is None and not p["in_law"] for p in unrooted["persons"].values())
    assert unrooted["meta"]["max_distance_present"] is None


def test_private_root_scopes_public_ancestor_groups(workflow):
    layers = build_layers(workflow, root="@PRIVATE@")
    assert layers["meta"]["root"] == "@PRIVATE@"
    assert layers["meta"]["private_excluded"] == 1
    families = {(group["side"], tuple(group["members"])) for group in layers["groups"]}
    assert any(side == "paternal" and "@FATHER@" in members for side, members in families)
    assert any(side == "maternal" and "@MOTHER@" in members for side, members in families)
    assert "@PRIVATE@" not in layers["persons"]
    assert all(
        "@PRIVATE@" not in group["members"]
        for key in ("groups", "neighbourhoods")
        for group in layers[key]
    )
    assert all(
        feature["properties"]["xref"] != "@PRIVATE@"
        for key in ("people", "ranges", "moves")
        for feature in layers[key]["features"]
    )


def test_private_junctions_keep_public_line_and_merge_duplicates(workflow):
    tree = GedcomTree()
    for person in (
        Person("@ROOT@", "Wren", "Stitchvale", "M", birth_date="2003", family_child=["@K@"]),
        Person("@DAD@", "Finch", "Stitchvale", "M", birth_date="1974", family_spouse=["@K@"]),
        Person("@MOM@", "Lark", "Stitchvale", "F", birth_date="1976", family_spouse=["@K@"]),
        Person(
            "@KIN@",
            "Robin",
            "Stitchvale",
            "M",
            birth_date="2001",
            birth_place=HOME,
            death_date="2010",
            family_child=["@K@"],
        ),
    ):
        tree.persons[person.xref] = person
    tree.families["@K@"] = Family("@K@", "@DAD@", "@MOM@", ["@ROOT@", "@KIN@"])
    work = ResearchWorkflow(tree, workflow.store, "private-junctions", current_year=2026)
    layers = build_layers(work, root="@ROOT@")

    [group] = layers["groups"]
    assert group["members"] == ["@KIN@"]
    assert group["label"] == "Stitchvale"
    assert (group["generation"], group["side"], group["ahnentafel"]) == (1, "paternal", 2)
    assert layers["persons"]["@KIN@"]["groups"] == [group["id"]]
    assert layers["meta"]["private_excluded"] == 3
    assert "@DAD@" not in json.dumps(layers)
    assert "@MOM@" not in json.dumps(layers)


def test_whole_tree_defaults_to_surname_lines_and_allows_community(workflow):
    [line] = build_layers(workflow)["groups"]
    assert line["kind"] == "surname_line"
    assert line["members"] == ["@FATHER@", "@R@", "@S@"]
    assert line["surnames"] == ["Quillmere"]

    [community] = build_layers(workflow, group_mode="community")["groups"]
    assert community["kind"] == "affinal"
    assert community["members"] == ["@FATHER@", "@MOTHER@", "@R@", "@S@"]
    assert community["surnames"] == ["Purlgrove", "Quillmere"]


def test_person_detail_unknown_xref(workflow):
    with pytest.raises(KeyError):
        person_detail(workflow, "@ABSENT@")


def test_root_search_matches_name_without_exposing_private_people(workflow):
    assert search_roots(workflow, "  QUIllmere pippin ", limit=1) == [
        {"xref": "@R@", "name": "Pippin Quillmere", "birth": "1800", "death": "1870"},
    ]
    assert search_roots(workflow, "silkwhorl") == []
    assert search_roots(workflow, "silkwhorl", include_private=True)[0]["xref"] == "@PRIVATE@"
