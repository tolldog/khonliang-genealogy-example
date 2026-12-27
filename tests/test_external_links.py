import pytest

from genealogy_agent.external.links import (
    ancestry_record_url,
    citation_links,
    detect_findagrave_ids,
    familysearch_ark_url,
    findagrave_url,
    nara_url,
    parse_apid,
    wikitree_url,
)
from genealogy_agent.gedcom_parser import GedcomTree


@pytest.mark.parametrize("value", ["7602::2771226", "1,7602::2771226", " 2, 7602 :: 2771226 \t"])
def test_apid_to_record_link(value):
    assert parse_apid(value) == ("7602", "2771226")
    assert ancestry_record_url(value) == (
        "https://www.ancestry.com/discoveryui-content/view/2771226:7602"
    )


@pytest.mark.parametrize("value", ["", "7602", "7602:5", "a,7602::5", "7602::5::1", "7602::x"])
def test_malformed_apid_has_no_link(value):
    assert parse_apid(value) is None
    assert ancestry_record_url(value) is None


@pytest.mark.parametrize(("kind", "prefix"), [
    ("person", "4:1"), ("persona", "1:1"), ("record", "1:2"), ("image", "3:1"),
])
def test_familysearch_links(kind, prefix):
    assert familysearch_ark_url("TEST-123", kind) == (
        f"https://www.familysearch.org/ark:/61903/{prefix}:TEST-123"
    )


def test_other_record_links():
    assert findagrave_url(101) == "https://www.findagrave.com/memorial/101"
    assert wikitree_url("Faíl-5") == "https://www.wikitree.com/wiki/Fa%C3%ADl-5"
    assert nara_url("525") == "https://catalog.archives.gov/id/525"


def test_detect_findagrave_memorial_links_only():
    assert detect_findagrave_ids(
        "See (https://www.findagrave.com/memorial/101/example) and "
        "http://findagrave.com/memorial/212. Duplicate: https://findagrave.com/memorial/101?x=1. "
        "Not memorials: https://notfindagrave.com/memorial/303, "
        "https://www.findagrave.com/memorial/404abc, https://findagrave.com/cemetery/888."
    ) == ["101", "212"]


def test_citation_links_read_gedcom_apids_and_source_title(tmp_path):
    path = tmp_path / "sample.ged"
    path.write_text("""\
0 HEAD
0 @I1@ INDI
1 NAME Delta /Example/
1 BIRT
2 DATE 1842
2 SOUR @S1@
3 PAGE Page 22
3 _APID 1,701::810
2 SOUR @S1@
3 _APID malformed
1 SOUR @S9@
2 _APID 702::811
1 SOUR @S1@
0 @S1@ SOUR
1 TITL Example County Register
0 TRLR
""", encoding="utf-8")
    tree = GedcomTree.from_file(str(path))
    assert citation_links(tree.persons["@I1@"], tree) == [
        {
            "system": "ancestry",
            "label": "Example County Register",
            "url": "https://www.ancestry.com/discoveryui-content/view/810:701",
            "source_title": "Example County Register",
            "tag": "BIRT",
            "page": "Page 22",
        },
        {
            "system": "ancestry",
            "label": "Ancestry record",
            "url": "https://www.ancestry.com/discoveryui-content/view/811:702",
            "source_title": "",
            "tag": "INDI",
            "page": "",
        },
    ]
