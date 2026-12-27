"""Heuristic evidence classes for genealogy collection titles."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SourceClass:
    category: str
    tier: str
    weight: float
    label: str


# Specific collection types precede broad terms (e.g. military draft before military service).
_RULES = tuple(
    (category, label, tier, re.compile(pattern, re.IGNORECASE))
    for category, label, tier, pattern in (
        ("user_tree", "User-submitted tree", "authored",
         r"\b(?:ancestry family trees?|(?:public |private )?member trees?|genealogie\s*online|"
         r"wikitree|geni(?:\.com)?|familysearch(?:\.org)?(?:'s)? family tree|"
         r"oneworldtree|family tree (?:index|collection))\b"),
        ("scholarly_genealogy", "Scholarly genealogical publication", "scholarly",
         r"\b(?:the american genealogist|tag|nehgr|"
         r"new england historical and genealogical register|the genealogist|"
         r"royal ancestry|plantagenet ancestry|magna carta ancestry|"
         r"foundations? for medieval genealogy|medieval lands)\b"),
        ("compiled_index", "Compiled family data index", "derivative",
         r"\b(?:family data collection|family group (?:records?|sheets?|index)|"
         r"international genealogical index)\b"),
        ("cemetery_index", "Cemetery or memorial collection", "derivative",
         r"\b(?:find[ -]a[ -]grave|billion\s*graves|cemeter(?:y|ies)|funeral home|"
         r"grave(?:stone|yard)s?|burial index)\b"),
        ("ssdi_ss", "Social Security collection", "derivative",
         r"\b(?:social security|ssdi|ssaci)\b"),
        ("newspaper_obituary", "Newspaper or obituary", "original",
         r"\b(?:obituar(?:y|ies)|newspapers?(?:\.com)?|death notices?)\b"),
        ("military_draft", "Military draft registration", "original",
         r"\b(?:draft|selective service|conscription)\b"),
        ("military_service", "Military service records", "original",
         r"\b(?:military|muster rolls?|service records?|veterans?|army|navy|pension files?)\b"),
        ("naturalization", "Naturalization records", "original",
         r"\b(?:naturali[sz]ations?|citizenship|declarations? of intention)\b"),
        ("immigration", "Immigration and passenger records", "original",
         r"\b(?:immigration|emigration|passenger (?:lists?|arrivals?)|border crossings?|"
         r"ship manifests?|alien arrivals?)\b"),
        ("census", "Census or enumeration", "original",
         r"\b(?:census(?:es)?|enumerations?|population schedules?)\b"),
        ("church", "Church and parish records", "original",
         r"\b(?:church|parish|bapti[sz]ms?|christenings?|sacramental)\b"),
        ("vital_marriage", "Marriage records", "original",
         r"\b(?:marriages?|matrimony|weddings?|divorces?)\b"),
        ("vital_birth", "Birth records", "original", r"\bbirths?\b"),
        ("vital_death", "Death records", "original", r"\bdeaths?\b"),
        ("probate_land", "Probate or land records", "original",
         r"\b(?:probate|wills?|estates?|deeds?|land (?:records?|grants?|patents?|tax))\b"),
        ("directory_yearbook", "Directory or yearbook", "original",
         r"\b(?:director(?:y|ies)|yearbooks?)\b"),
        ("public_records_index", "Public records index", "derivative",
         r"\b(?:public records?|voter (?:lists?|registrations?)|people finder)\b"),
        ("compiled_genealogy", "Compiled genealogy", "authored",
         r"\b(?:genealog(?:y|ies|ical)|family histor(?:y|ies)|descendants of|"
         r"ancestry of|family chronicles?|history of (?:the )?[^,]{1,60} family)\b"),
    )
)
_INDEX = re.compile(r"\b(?:index(?:es|ed)?|indices|transcriptions?|abstracts?|extracts?)\b", re.I)
_WEIGHTS = {"original": 1.0, "scholarly": 0.8, "derivative": 0.6, "authored": 0.15, "unknown": 0.3}
_UNKNOWN = SourceClass("unknown", "unknown", _WEIGHTS["unknown"], "Unclassified source")


def classify_source(title: str) -> SourceClass:
    """Estimate a collection's category and evidence tier from its title, not its contents."""
    title = title.strip()
    indexed = title.lower().startswith("web:") or bool(_INDEX.search(title))
    for category, label, tier, pattern in _RULES:
        if pattern.search(title):
            if tier == "original" and indexed:
                tier = "derivative"
            return SourceClass(category, tier, _WEIGHTS[tier], label)
    if indexed:
        return SourceClass("unknown", "derivative", _WEIGHTS["derivative"], "Unclassified index")
    return _UNKNOWN
