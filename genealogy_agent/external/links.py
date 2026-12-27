"""Build manual research links from identifiers already on hand; never fetch them."""

import re
from urllib.parse import quote

from ..gedcom_parser import GedcomTree, Person

_APID = re.compile(r"\s*(?:[0-9]+\s*,\s*)?([0-9]+)\s*::\s*([0-9]+)\s*")
_FINDAGRAVE = re.compile(
    r"(?<![\w.])https?://(?:www\.)?findagrave\.com/memorial/([0-9]+)"
    r"(?=$|[/#?\s<>)\]}\"',;:!]|\.(?![\w.]))",
    re.IGNORECASE,
)
_ARK_PREFIXES = {"person": "4:1", "persona": "1:1", "record": "1:2", "image": "3:1"}


def parse_apid(apid: str) -> tuple[str, str] | None:
    """Return (database ID, record ID) from an Ancestry GEDCOM citation."""
    match = _APID.fullmatch(apid) if apid else None
    return (match[1], match[2]) if match else None


def ancestry_record_url(apid: str) -> str | None:
    ids = parse_apid(apid)
    if ids is None:
        return None
    dbid, recordid = ids
    return f"https://www.ancestry.com/discoveryui-content/view/{recordid}:{dbid}"


def familysearch_ark_url(id: str, kind: str = "person") -> str:
    if kind not in _ARK_PREFIXES:
        raise ValueError(f"Unknown FamilySearch ARK kind: {kind}")
    identifier = quote(id.strip(), safe="")
    return f"https://www.familysearch.org/ark:/61903/{_ARK_PREFIXES[kind]}:{identifier}"


def findagrave_url(memorial_id: str | int) -> str:
    return f"https://www.findagrave.com/memorial/{quote(str(memorial_id).strip(), safe='')}"


def wikitree_url(wikitree_id: str) -> str:
    return f"https://www.wikitree.com/wiki/{quote(wikitree_id.strip(), safe='')}"


def nara_url(naid: str | int) -> str:
    return f"https://catalog.archives.gov/id/{quote(str(naid).strip(), safe='')}"


def citation_links(person: Person, tree: GedcomTree) -> list[dict]:
    """List the valid Ancestry record links for a person's GEDCOM citations."""
    links = []
    for citation in person.citation_details:
        url = ancestry_record_url(citation.apid)
        if url is not None:
            source = tree.sources.get(citation.source_xref)
            title = source.title if source else ""
            links.append({
                "system": "ancestry",
                "label": title or "Ancestry record",
                "url": url,
                "source_title": title,
                "tag": citation.tag,
                "page": citation.page,
            })
    return links


def detect_findagrave_ids(text: str) -> list[str]:
    """Extract unique memorial IDs in order of appearance from note or page text."""
    return list(dict.fromkeys(_FINDAGRAVE.findall(text)))
