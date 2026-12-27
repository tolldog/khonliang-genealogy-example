"""External research leads from supported public APIs and manual links."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ExternalHit:
    system: str
    kind: str
    external_id: str
    title: str
    url: str
    date: str = ""
    place: str = ""
    snippet: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_evidence(self, persons: Iterable[str] = (), tree_name: str = "") -> dict:
        """Map a lead to EvidenceStore keyword arguments; check source terms before storing."""
        return {
            "kind": self.kind,
            "title": self.title,
            "url": self.url,
            "system": self.system,
            "external_id": self.external_id,
            "date": self.date,
            "place": self.place,
            "text": "",
            "snippet": self.snippet,
            "persons": persons,
            "tree_name": tree_name,
            "metadata": self.metadata,
        }
