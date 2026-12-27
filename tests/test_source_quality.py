import pytest

from genealogy_agent.source_quality import classify_source


@pytest.mark.parametrize(
    "title,category,tier,weight",
    [
        ("1880 United States Federal Census", "census", "original", 1.0),
        ("U.S. World War II Draft Registration Cards, 1942", "military_draft", "original", 1.0),
        ("Web: Ohio, Find A Grave Index, 1803-2011", "cemetery_index", "derivative", 0.6),
        ("Ancestry Family Trees", "user_tree", "authored", 0.15),
        ("Family Data Collection - Individual Records", "compiled_index", "derivative", 0.6),
        ("Web: Netherlands, GenealogieOnline Trees Index", "user_tree", "authored", 0.15),
        ("U.S., Social Security Applications and Claims Index, 1936-2007",
         "ssdi_ss", "derivative", 0.6),
        ("U.S. and International Marriage Records, 1560-1900", "vital_marriage", "original", 1.0),
        ("OHIO BIRTH CERTIFICATES", "vital_birth", "original", 1.0),
        ("Civil Death Index", "vital_death", "derivative", 0.6),
        ("Parish Baptism Registers", "church", "original", 1.0),
        ("TAG, vol. 88", "scholarly_genealogy", "scholarly", 0.8),
        ("NEHGR: Parish baptisms of Sampletown", "scholarly_genealogy", "scholarly", 0.8),
        ("New England Historical and Genealogical Register", "scholarly_genealogy", "scholarly",
         0.8),
        ("The Genealogist, vol. 12", "scholarly_genealogy", "scholarly", 0.8),
        ("Richardson, Royal Ancestry", "scholarly_genealogy", "scholarly", 0.8),
        ("Richardson, Plantagenet Ancestry", "scholarly_genealogy", "scholarly", 0.8),
        ("Richardson, Magna Carta Ancestry", "scholarly_genealogy", "scholarly", 0.8),
        ("Foundation for Medieval Genealogy: Medieval Lands", "scholarly_genealogy", "scholarly",
         0.8),
        ("U.S. Navy Muster Rolls", "military_service", "original", 1.0),
        ("Passenger Arrival Lists", "immigration", "original", 1.0),
        ("Petitions for Naturalization", "naturalization", "original", 1.0),
        ("Wills and Probate Records", "probate_land", "original", 1.0),
        ("Web: Regional Newspaper Obituaries", "newspaper_obituary", "derivative", 0.6),
        ("BillionGraves", "cemetery_index", "derivative", 0.6),
        ("City Directories and Yearbooks", "directory_yearbook", "original", 1.0),
        ("U.S. Public Records Index", "public_records_index", "derivative", 0.6),
        ("The Example Family History", "compiled_genealogy", "authored", 0.15),
        ("Public Member Trees", "user_tree", "authored", 0.15),
        ("WikiTree Profiles", "user_tree", "authored", 0.15),
        ("Geni.com", "user_tree", "authored", 0.15),
        ("FamilySearch Family Tree", "user_tree", "authored", 0.15),
        ("  wEb: 1880 census  ", "census", "derivative", 0.6),
        ("Web: Mysterious Collection", "unknown", "derivative", 0.6),
        ("Mysterious Collection", "unknown", "unknown", 0.3),
        ("", "unknown", "unknown", 0.3),
    ],
)
def test_classifies_collections(title, category, tier, weight):
    source = classify_source(title)
    assert (source.category, source.tier, source.weight) == (category, tier, weight)
