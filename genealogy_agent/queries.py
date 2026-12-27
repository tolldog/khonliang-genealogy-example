"""Structured read-only GEDCOM queries shared by agent interfaces."""

import re
from itertools import chain

from genealogy_agent import gedcom_parser
from genealogy_agent.gedcom_parser import GedcomTree, Person
from genealogy_agent.places import parse_place


def resolve_person(tree: GedcomTree, name: str = "", xref: str = "") -> Person:
    """Use an exact xref if supplied, otherwise use the tree's name lookup."""
    name = name.strip()
    xref = xref.strip()
    if not (name or xref):
        raise ValueError("Provide a person name or GEDCOM xref (for example, @I1@).")

    person = tree.persons.get(xref) if xref else tree.find_person(name)
    if person is not None:
        return person

    query = name or xref
    candidates = tree.search_persons(query)[:5]
    if not candidates and name:
        for word in reversed(name.split()):
            if word != query and (candidates := tree.search_persons(word)[:5]):
                break
    hints = ", ".join(f"{p.full_name} ({p.xref})" for p in candidates)
    detail = f"Candidates: {hints}." if hints else "No candidates found; try tree_search."
    raise LookupError(f"Person {xref or name!r} not found. {detail}")


def person_card(tree: GedcomTree, person: Person) -> dict:
    """Return a person and their immediate family without recursive expansion."""
    return {
        **person.to_dict(),
        "parents": [p.to_dict() for p in tree.get_parents(person.xref)],
        "spouses": [p.to_dict() for p in tree.get_spouses(person.xref)],
        "children": [p.to_dict() for p in tree.get_children(person.xref)],
        "siblings": [p.to_dict() for p in tree.get_siblings(person.xref)],
    }


def _legacy_parse_year(date: str) -> int | None:
    match = re.search(r"\d{4}", date)
    return int(match.group()) if match else None


def migration_timeline(tree: GedcomTree, person: Person, generations: int = 10) -> list[dict]:
    """Return dated birth/death places for a person and their ancestors, oldest first."""
    parse_year = getattr(gedcom_parser, "parse_year", _legacy_parse_year)
    ancestors = tree.get_ancestors(person.xref, generations=generations)
    moves = []
    for relative in chain((person,), ancestors):
        if not (parse_place(relative.birth_place).parts or parse_place(relative.death_place).parts):
            continue
        year = parse_year(relative.birth_date) or parse_year(relative.death_date)
        moves.append({
            "name": relative.full_name,
            "year": year,
            "birth_place": relative.birth_place,
            "death_place": relative.death_place,
        })
    moves.sort(key=lambda move: move["year"] or 9999)
    return moves
