import pytest

from genealogy_agent.gedcom_parser import Citation, GedcomTree, Residence, Source, parse_year


@pytest.mark.parametrize(("date_text", "year"), [
    ("15 MAR 1850", 1850),
    ("abt   1656", 1656),
    ("29/04/2014", 2014),
    ("1 Oct 1976", 1976),
    ("BEF 1700", 1700),
    ("BET 1800 AND 1805", 1800),
    ("", None),
    ("unknown", None),
])
def test_parse_year(date_text, year):
    assert parse_year(date_text) == year


def test_gedcom_evidence(tmp_path):
    path = tmp_path / "evidence.ged"
    path.write_text("""\
0 @I1@ INDI
1 NAME Alice /Example/
2 SOUR @S1@
1 BIRT
2 SOUR Uncatalogued family bible
3 PAGE Inside cover
3 _APID 1,1234::6789
2 DATE 29/04/1842
2 SOUR @S1@
3 PAGE   County  Register,
4 CONC  p. 27
4 CONT Line 8
3 _APID 1,7602::12345
1 SOUR @S2@
2 PAGE Household 17
2 _APID 1,9999::123
1 RESI
2 DATE 1850
2 PLAC Adams, Indiana, USA
2 SOUR @S2@
3 DATE 2025
3 DATA
4 SOUR @S3@
4 PLAC unrelated citation place
1 CENS
2 PLAC Ohio, USA
2 SOUR @S2@
3 PAGE Household 43
2 DATE 1860
1 RESI
2 PLAC Adair City,,Indiana,USA
1 OBJE @O1@
1 OBJE @O2@
1 DEAT
2 DATE BEF 1920
1 FAMS @F1@
0 @F1@ FAM
1 WIFE @I1@
1 MARR
2 SOUR @S1@
3 PAGE p. 9
3 _APID 1,9876::789
2 DATE ABT 1862
2 SOUR @S2@
1 DIV
2 SOUR @S1@
0 @S1@ SOUR
1 TITL County
2 CONC  records
2 CONT Volume 2
1 AUTH County clerk
1 PUBL Archive
2 CONC  edition
1 _APID 1,7602::4321
0 @S2@ SOUR
1 TITL Federal Census
0 TRLR
""", encoding="utf-8")
    tree = GedcomTree.from_file(str(path))
    person = tree.persons["@I1@"]
    assert (person.birth_year, person.death_year) == (1842, 1920)
    assert person.citations == {"NAME": 1, "BIRT": 2, "INDI": 1, "RESI": 1, "CENS": 1}
    assert person.source_xrefs == ["@S1@", "@S2@", "@S3@"]
    assert person.media_count == 2
    assert person.residences == [
        Residence("1850", "Adams, Indiana, USA", 1850, 1),
        Residence("1860", "Ohio, USA", 1860, 1),
        Residence(place="Adair City,,Indiana,USA"),
    ]
    assert person.citation_details == [
        Citation("NAME", "@S1@"),
        Citation("BIRT", "", "Inside cover", 1842, "1,1234::6789"),
        Citation("BIRT", "@S1@", "County  Register, p. 27\nLine 8", 1842, "1,7602::12345"),
        Citation("INDI", "@S2@", "Household 17", apid="1,9999::123"),
        Citation("RESI", "@S2@", event_year=1850),
        Citation("CENS", "@S2@", "Household 43", 1860),
    ]
    family = tree.families["@F1@"]
    assert family.citations == {"MARR": 2, "DIV": 1}
    assert family.citation_details == [
        Citation("MARR", "@S1@", "p. 9", 1862, "1,9876::789"),
        Citation("MARR", "@S2@", event_year=1862),
        Citation("DIV", "@S1@"),
    ]
    assert tree.sources == {
        "@S1@": Source("@S1@", "County records\nVolume 2", "County clerk", "Archive edition",
                        "1,7602::4321"),
        "@S2@": Source("@S2@", "Federal Census"),
    }


def test_ancestor_generations_keep_shortest_path_and_ignore_cycles(tmp_path):
    path = tmp_path / "collapse.ged"
    path.write_text("""\
0 @Root@ INDI
1 FAMC @F1@
0 @Parent@ INDI
1 FAMC @F2@
0 @Shared@ INDI
1 FAMC @F3@
0 @Grand@ INDI
1 FAMC @F4@
0 @F1@ FAM
1 HUSB @Parent@
1 WIFE @Shared@
0 @F2@ FAM
1 HUSB @Grand@
1 WIFE @Shared@
0 @F3@ FAM
1 HUSB @Root@
1 WIFE @Grand@
0 @F4@ FAM
1 HUSB @Shared@
0 TRLR
""", encoding="utf-8")
    tree = GedcomTree.from_file(str(path))
    assert [(n, p.xref) for n, p in tree.get_ancestor_generations("@Root@")] == [
        (1, "@Parent@"), (1, "@Shared@"), (2, "@Grand@"),
    ]
    assert [(n, p.xref) for n, p in tree.get_ancestor_generations("@Root@", 1)] == [
        (1, "@Parent@"), (1, "@Shared@"),
    ]
