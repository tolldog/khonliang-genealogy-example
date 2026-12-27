from datetime import date

import pytest

from genealogy_agent.gedcom_parser import Family, GedcomTree, Person, Residence
from genealogy_agent.privacy import classify


@pytest.mark.parametrize(("birth", "death", "expected"), [
    ("1970", "2010", "public"),
    ("1810", "", "public"),
    ("1926", "", "public"),
    ("1970", "", "private"),
    ("AFT 1920", "", "private"),
    ("After 1920", "", "private"),
    ("BET 1920 AND 1960", "", "private"),
    ("ABT 1925", "", "private"),
    ("ABT 1910", "", "public"),
    ("AFT 1920", "2010", "public"),
    ("", "", "private"),
    ("", "2010", "public"),
])
def test_vital_privacy_rules(birth, death, expected):
    tree = GedcomTree()
    person = Person("@I1@", birth_date=birth, death_date=death)
    assert classify(person, tree, today=date(2026, 12, 27)) == expected


@pytest.mark.parametrize("recent_fact", ["child", "spouse", "residence"])
def test_unknown_birth_with_recent_context_is_private(recent_fact):
    tree = GedcomTree()
    person = Person("@I1@")
    relative = Person("@I2@", birth_date="1980", death_date="2020")
    tree.persons.update({p.xref: p for p in (person, relative)})
    if recent_fact == "residence":
        person.residences.append(Residence("1980", "Example County"))
    else:
        family = Family("@F1@", husband=person.xref)
        tree.families[family.xref] = family
        person.family_spouse.append(family.xref)
        if recent_fact == "child":
            family.children.append(relative.xref)
        else:
            family.wife = relative.xref
    assert classify(person, tree, today=date(2026, 12, 27)) == "private"


def test_gedcom_undated_recorded_death_is_public(tmp_path):
    export = tmp_path / "synthetic.ged"
    export.write_text("0 HEAD\n0 @I1@ INDI\n1 NAME Newt /Example/\n1 DEAT Y\n0 TRLR\n")
    tree = GedcomTree.from_file(str(export))
    assert classify(tree.persons["@I1@"], tree) == "public"
