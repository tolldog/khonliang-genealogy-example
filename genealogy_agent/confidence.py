"""Map scored relationships to anchors and the next ancestor links to check."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import Iterable

from .verification import EdgeScore

GRADE_ORDER = ("conflicted", "doubtful", "weak", "moderate", "strong")
_GRADE_RANK = {grade: rank for rank, grade in enumerate(GRADE_ORDER)}


def confidence_order(edge: EdgeScore) -> tuple[int, float]:
    return _GRADE_RANK[edge.grade], edge.score


def verification_priority(edge: EdgeScore) -> float:
    """Keep grade bands separate; a lower score takes priority within its band."""
    return (len(GRADE_ORDER) - _GRADE_RANK[edge.grade] - edge.score) / len(GRADE_ORDER)


def location_order(frontier: bool, distance: int | None) -> tuple[bool, float]:
    return not frontier, distance if distance is not None else float("inf")


@dataclass
class ConfidenceMap:
    histogram_by_generation: dict[int, dict[str, int]]
    anchors: set[str]
    frontier: list[EdgeScore]
    anchor_distances: dict[str, int]
    weakest_parent_links: dict[str, EdgeScore]

    @classmethod
    def build(cls, scores: Iterable[EdgeScore], root_anchor: str = "") -> "ConfidenceMap":
        counts = defaultdict(Counter)
        parents = defaultdict(set)
        anchors = {root_anchor} if root_anchor else set()
        weakest = {}
        parent_links = []
        for edge in scores:
            counts[edge.generation][edge.grade] += 1
            if edge.kind != "parent_child":
                continue
            parents[edge.b_xref].add(edge.a_xref)
            parent_links.append(edge)
            if edge.grade == "strong" or edge.supporting_assertion_id is not None:
                anchors.add(edge.a_xref)
            previous = weakest.get(edge.a_xref)
            if previous is None or confidence_order(edge) < confidence_order(previous):
                weakest[edge.a_xref] = edge

        frontier = [edge for edge in parent_links
                    if edge.b_xref in anchors and edge.a_xref not in anchors]
        frontier.sort(key=lambda edge: (edge.generation, edge.score, edge.a_xref,
                                        edge.b_xref, edge.family_xref))
        distances = dict.fromkeys(anchors, 0)
        queue = deque(anchors)
        while queue:
            child = queue.popleft()
            for parent in parents.get(child, ()):
                if parent not in distances:
                    distances[parent] = distances[child] + 1
                    queue.append(parent)

        return cls({gen: dict(counts[gen]) for gen in sorted(counts)}, anchors, frontier,
                   distances, weakest)

    def edge_location(self, edge: EdgeScore) -> tuple[bool, int | None]:
        if edge.kind == "parent_child":
            return (edge.b_xref in self.anchors and edge.a_xref not in self.anchors,
                    self.anchor_distances.get(edge.a_xref))
        distance = min((self.anchor_distances[xref] for xref in (edge.a_xref, edge.b_xref)
                        if xref in self.anchor_distances), default=None)
        return False, distance

    def person_location(self, xref: str) -> tuple[bool, int | None]:
        distance = self.anchor_distances.get(xref)
        return distance == 1, distance
