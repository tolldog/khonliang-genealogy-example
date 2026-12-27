import pytest

from genealogy_agent.queries import migration_timeline, resolve_person


def test_resolve_person_matches_names_and_prioritizes_exact_xrefs(tree):
    assert resolve_person(tree, name="  william smith ").xref == "@I3@"
    assert resolve_person(tree, name="William Smith", xref="@I4@").full_name == "Sarah Brown"


def test_resolve_person_offers_search_candidates(tree):
    with pytest.raises(LookupError, match=r"Joseph Smith.*Candidates:.*John Smith \(@I1@\)"):
        resolve_person(tree, name="Joseph Smith")
    with pytest.raises(LookupError, match=r"@I99@.*No candidates found"):
        resolve_person(tree, xref="@I99@")
    with pytest.raises(ValueError, match="name or GEDCOM xref"):
        resolve_person(tree, name="   ")


def test_migration_timeline_filters_locations_and_uses_first_parseable_vital_year(tree):
    root = tree.persons["@I5@"]
    william = tree.persons["@I3@"]
    william.birth_date = "unknown"
    sarah = tree.persons["@I4@"]
    sarah.birth_place = ""
    root.birth_date = ""

    timeline = migration_timeline(tree, root, generations=1)
    assert timeline == [
        {
            "name": "William Smith", "year": 1945,
            "birth_place": "Springfield, Illinois", "death_place": "Denver, Colorado",
        },
        {
            "name": "James Smith", "year": None,
            "birth_place": "Denver, Colorado", "death_place": "",
        },
    ]
