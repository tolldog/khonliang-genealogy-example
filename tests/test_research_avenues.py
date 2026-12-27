import json
import sys

import pytest
from khonliang.mcp.server import KhonliangMCPServer

from genealogy_agent.gedcom_parser import Family, GedcomTree, Person, Residence
from genealogy_agent.mcp_server import GenealogyMCPServer
from genealogy_agent.research_avenues import AVENUE_KINDS, ResearchPlanner


@pytest.fixture
def avenue_file(tmp_path):
    path = tmp_path / "avenues.ged"
    path.write_text("""\
0 @Root@ INDI
1 NAME Ada /Example/
1 BIRT
2 DATE 1883
1 FAMC @F1@
0 @Lydia@ INDI
1 NAME Lydia Mae /Example/
1 BIRT
2 DATE 1845
2 PLAC Adams, Indiana, USA
2 SOUR @S1@
1 RESI
2 DATE 1850
2 PLAC Adair City,,Indiana,USA
1 CENS
2 DATE 1870
2 PLAC Adams County, Indiana, United States of America
1 DEAT
2 DATE 1885
2 PLAC Adams, IN
1 FAMC @F2@
0 @Miles@ INDI
1 NAME Miles /Example/
1 DEAT
2 DATE 1910
2 SOUR @S1@
0 @Martin@ INDI
1 NAME Martin /Beispiel/
1 BIRT
2 DATE 1844
2 PLAC Kraichgau, Baden-Württemberg
2 SOUR @S2@
1 RESI
2 DATE 1858
2 PLAC Adams, Pennsylvania
1 DEAT
2 DATE 1860
2 PLAC Adams, PA
2 SOUR @S1@
0 @F1@ FAM
1 HUSB @Miles@
1 WIFE @Lydia@
0 @F2@ FAM
1 HUSB @Martin@
0 @S1@ SOUR
1 TITL Adams County register
0 @S2@ SOUR
1 TITL Kraichgau church register
0 TRLR
""", encoding="utf-8")
    return path


@pytest.fixture
def avenue_tree(avenue_file):
    return GedcomTree.from_file(str(avenue_file))


def test_planner_ranks_and_explains_each_avenue(avenue_tree):
    planner = ResearchPlanner(avenue_tree, current_year=2026)
    results = planner.avenues(root_name="Ada Example")
    keys = [(a.kind, a.person_xref) for a in results]
    assert set(keys) == {
        ("conflict", "@Lydia@"), ("immigrant", "@Martin@"), ("dead_end", "@Miles@"),
        ("dead_end", "@Martin@"), ("census_gap", "@Lydia@"), ("census_gap", "@Martin@"),
        ("unsourced_vital", "@Lydia@"), ("missing_vital", "@Miles@"),
        ("surname_line", "@Miles@"), ("surname_line", "@Martin@"),
    }
    assert {a.kind for a in results} == set(AVENUE_KINDS)
    assert len(keys) == len(set(keys))
    assert keys[:2] == [("conflict", "@Lydia@"), ("immigrant", "@Martin@")]
    assert [a.priority for a in results] == sorted((a.priority for a in results), reverse=True)
    assert results[0].generation == 1
    assert results[1].generation == 2
    assert "about 1" in results[0].rationale
    assert "Kraichgau church register" in " ".join(results[0].record_sets)
    assert "Adams, Pennsylvania" in results[1].rationale
    assert "Passenger" in " ".join(results[1].record_sets)
    assert "Pennsylvania German Pioneers" not in " ".join(results[1].record_sets)
    by_key = {(a.kind, a.person_xref): a for a in results}
    assert by_key["census_gap", "@Lydia@"].metadata["missing_census_years"] == [1860, 1880]
    assert by_key["census_gap", "@Martin@"].metadata["missing_census_years"] == [1850, 1860]
    assert by_key["census_gap", "@Lydia@"].search_queries[0].startswith('"Lydia Example" Adams,')
    assert by_key["unsourced_vital", "@Lydia@"].metadata["events"] == ["death"]
    assert by_key["missing_vital", "@Miles@"].metadata["events"] == ["birth"]
    assert "Archion" in " ".join(by_key["dead_end", "@Martin@"].record_sets)
    assert planner.avenues(root_xref="@Root@", limit=2) == results[:2]
    assert {a.generation for a in planner.avenues()} == {None}
    report = planner.report(results, "Avenues for Ada")
    assert report.startswith("# Avenues for Ada\n\n| Kind | Count |")
    assert "| Total | 10 |" in report
    assert "## Census Gap" in report and "## Surname Line" in report


def test_clean_scoped_ancestor_has_no_avenues():
    tree = GedcomTree()
    tree.persons = {
        "root": Person("root", given_name="Root", family_child=["parents"]),
        "parent": Person("parent", birth_date="1960", birth_place="Ohio", death_date="2018",
                         death_place="Indiana", citations={"BIRT": 1, "DEAT": 1},
                         family_child=["grandparents"]),
        "grandparent": Person("grandparent", birth_date="1936"),
    }
    tree.families = {"parents": Family("parents", wife="parent"),
                     "grandparents": Family("grandparents", husband="grandparent")}
    assert ResearchPlanner(tree, 2026).avenues(root_xref="root", generations=1) == []


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"root_name": "Not Found"}, "Root person 'Not Found' not found"),
    ({"root_xref": "@X@"}, "Root person '@X@' not found"),
    ({"kinds": ["wrong_kind"]}, "Unknown avenue kind\\(s\\): wrong_kind"),
])
def test_invalid_filters(avenue_tree, kwargs, message):
    with pytest.raises(ValueError, match=message):
        ResearchPlanner(avenue_tree).avenues(**kwargs)


@pytest.mark.parametrize(("role", "parent_birth", "parent_death", "birth", "death", "expected"), [
    ("father", "1810", "", "1810", "1880", "same year"),
    ("father", "1811", "", "1810", "1880", "before"),
    ("father", "1798", "", "1810", "1880", "about 12"),
    ("mother", "1754", "", "1810", "1880", "about 56"),
    ("father", "1780", "1808", "1810", "1880", "follows"),
    ("father", "1780", "1809", "1810", "1880", None),
    ("father", "1780", "1 JAN 1809", "2 JAN 1810", "1880", "follows"),
    ("mother", "1780", "1809", "1810", "1880", "follows"),
    ("mother", "1780", "1 JAN 1810", "2 JAN 1810", "1880", "follows"),
    ("mother", "1780", "", "1810", "1809", "precedes"),
    ("mother", "1780", "", "29/04/1810", "1 Apr 1810", "precedes"),
    ("mother", "1780", "", "1810", "1921", "111 years"),
])
def test_chronology_checks(role, parent_birth, parent_death, birth, death, expected):
    tree = GedcomTree()
    tree.persons = {
        "parent": Person("parent", birth_date=parent_birth, death_date=parent_death),
        "child": Person("child", birth_date=birth, death_date=death, family_child=["fam"]),
    }
    tree.families["fam"] = Family("fam", **{"husband" if role == "father" else "wife": "parent"})
    avenues = ResearchPlanner(tree, 2026).avenues(kinds=["conflict"])
    if expected:
        assert len(avenues) == 1 and expected in avenues[0].rationale
    else:
        assert avenues == []


def test_historical_immigration_and_census_records():
    tree = GedcomTree()
    tree.persons = {
        "colonial": Person("colonial", birth_date="1743", birth_place="Pfalz",
                           death_date="1810", death_place="Lancaster, Pennsylvania"),
        "outbound": Person("outbound", birth_date="1850", birth_place="Adams, IN",
                           death_date="1910", death_place="Bern, Switzerland",
                           residences=[Residence("1870", "Bern, Switzerland", 1870)]),
        "modern": Person("modern", birth_date="1877", birth_place="England", sex="M",
                         death_date="1964", death_place="IN",
                         residences=[Residence("1895", "IN", 1895)]),
        "elder": Person("elder", birth_date="1790", birth_place="USA"),
    }
    records = {(a.person_xref, a.kind): a for a in ResearchPlanner(tree, 2026).avenues()}
    assert "Pennsylvania German Pioneers" in " ".join(records["colonial", "immigrant"].record_sets)
    assert "Bern" in records["outbound", "immigrant"].rationale
    assert records["outbound", "census_gap"].metadata["missing_census_years"] == [1850, 1860]
    assert records["elder", "census_gap"].metadata["missing_census_years"] == [
        1850, 1860, 1870, 1880,
    ]
    assert "1900, 1910, 1920, 1930" in " ".join(records["modern", "immigrant"].record_sets)
    modern_records = " ".join(records["modern", "dead_end"].record_sets)
    assert "US federal census: 1880, 1890, 1900" in modern_records
    assert "Old Man’s Draft" in modern_records and "SSDI" in modern_records


def test_mcp_tool_registered_and_serves_research_avenues(avenue_tree, monkeypatch):
    class App:
        def __init__(self):
            self.registered = {}

        def tool(self):
            def register(fn):
                self.registered[fn.__name__] = fn
                return fn
            return register

        def resource(self, uri):
            return lambda fn: fn

    server = GenealogyMCPServer(tree=avenue_tree)
    monkeypatch.setattr(KhonliangMCPServer, "create_app", lambda self: App())
    tools = server.create_app().registered
    tool = tools["research_avenues"]
    result = json.loads(tool("Ada Example", kinds="conflict, census_gap", limit=1, format="json"))
    assert result[0]["kind"] == "conflict"
    assert "Root person 'missing' not found" in tool("missing")
    assert "Unknown avenue kind" in tool(kinds="nope")
    assert "Format must be" in tool(format="yaml")
    assert "research_avenues" in tools["genealogy_guide"](topic="tools")
    assert "research_avenues" in tools["genealogy_guide"](topic="workflow")


@pytest.mark.parametrize("interface", ["cli", "tool"])
def test_command_interfaces(avenue_file, interface, monkeypatch, capsys):
    argv = ["genealogy", "avenues"]
    if interface == "cli":
        from genealogy_agent.cli import main

        argv.append(str(avenue_file))
    else:
        from genealogy_agent import tool

        monkeypatch.setattr(tool, "_tree", None)
        monkeypatch.setenv("GEDCOM_FILE", str(avenue_file))
        main = tool.main
    monkeypatch.setattr(sys, "argv", argv + ["Ada Example", "--kinds", "census_gap", "--json",
                                             "--limit", "1", "--generations", "1"])
    main()
    response = json.loads(capsys.readouterr().out)
    assert response[0]["metadata"]["missing_census_years"] == [1860, 1880]
