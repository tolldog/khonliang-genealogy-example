"""Immutable subset of the research overlay used by relationship verification."""

from collections import defaultdict
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .source_quality import classify_source

SUPPORTED = frozenset({"supported", "confirmed"})


def supported_name_variants(rows) -> dict[str, tuple[str, ...]]:
    """Use only variants supported by a linked source, never proposed/refuted guesses."""
    variants = defaultdict(dict)
    for row in rows:
        if (row["predicate"] == "name_variant" and row["status"] in SUPPORTED
                and row["evidence_ids"] and (value := row["obj"].strip())):
            variants[row["subject"]][value] = None
    return {xref: tuple(sorted(values)) for xref, values in variants.items()}


@dataclass(frozen=True)
class ResearchAssertion:
    id: int
    status: str
    confidence: float
    note: str
    evidence_ids: tuple[int, ...]
    source: str


@dataclass(frozen=True)
class VerificationOverlay:
    relationships: Mapping[tuple[str, str, str], tuple[ResearchAssertion, ...]]
    vitals: Mapping[str, tuple[ResearchAssertion, ...]]
    corrections: Mapping[str, tuple[int, ...]]
    evidence_tiers: Mapping[int, str]
    name_variants: Mapping[str, tuple[str, ...]]

    @staticmethod
    def edge_key(kind: str, a: str, b: str) -> tuple[str, str, str]:
        if kind in {"spouse", "same_as"} and a > b:
            a, b = b, a
        return kind, a, b

    @classmethod
    def from_rows(cls, rows, corrections) -> "VerificationOverlay":
        relationships = defaultdict(list)
        vitals = defaultdict(list)
        evidence_tiers = {}
        grouped_corrections = defaultdict(list)
        for row in corrections:
            grouped_corrections[row["person_xref"]].append(row["id"])
        grouped_assertions = {}
        for row in rows:
            if row["id"] not in grouped_assertions:
                grouped_assertions[row["id"]] = (row, [])
            if (evidence_id := row["evidence_id"]) is not None:
                grouped_assertions[row["id"]][1].append(evidence_id)
                if evidence_id not in evidence_tiers:
                    tier = classify_source(row["evidence_title"]).tier
                    if row["evidence_kind"] in {"tree_profile", "note", "catalog"}:
                        tier = "authored"
                    evidence_tiers[evidence_id] = tier
        aliases = supported_name_variants(
            {**row, "evidence_ids": ids} for row, ids in grouped_assertions.values()
            if row["predicate"] == "name_variant"
        )
        for row, ids in grouped_assertions.values():
            if row["predicate"] == "name_variant":
                continue
            assertion = ResearchAssertion(
                row["id"], row["status"], row["confidence"], row["note"], tuple(ids), row["source"],
            )
            if row["predicate"] == "child_of":
                relationships[("parent_child", row["obj"], row["subject"])].append(assertion)
            elif row["predicate"] in {"spouse_of", "same_as"}:
                kind = "spouse" if row["predicate"] == "spouse_of" else "same_as"
                key = cls.edge_key(kind, row["subject"], row["obj"])
                relationships[key].append(assertion)
            else:
                vitals[row["subject"]].append(assertion)

        def freeze(mapping):
            return MappingProxyType({key: tuple(values) for key, values in mapping.items()})

        return cls(freeze(relationships), freeze(vitals), freeze(grouped_corrections),
                   MappingProxyType(evidence_tiers), MappingProxyType(aliases))
