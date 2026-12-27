"""
MatchAgent — dedicated LLM role for evaluating genealogical record matches.

Extends BaseRole with a match-specific system prompt and structured
output parsing. Integrates with consensus via MatchVotingAgent wrapper.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from khonliang.consensus import AgentVote
from khonliang.roles.base import BaseRole

from genealogy_agent.fit_judge import Candidate, FitJudge, person_profile
from genealogy_agent.forest import QualifiedPerson, TreeForest
from genealogy_agent.gedcom_parser import GedcomTree


@dataclass
class MatchAssessment:
    """Structured result from MatchAgent evaluation."""

    confidence: float
    verdict: str         # "match" | "possible_match" | "no_match"
    evidence: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    recommendation: str = "review"  # "link" | "review" | "skip"
    reasoning: str = ""
    model: str = ""
    route: str = ""

    def to_dict(self) -> dict:
        return {
            "confidence": self.confidence,
            "verdict": self.verdict,
            "evidence": self.evidence,
            "conflicts": self.conflicts,
            "recommendation": self.recommendation,
            "reasoning": self.reasoning,
            "model": self.model,
            "route": self.route,
        }


class MatchAgentRole(BaseRole):
    """Dedicated agent for evaluating genealogical record matches.

    Has its own system prompt focused on comparing person records
    side-by-side and producing structured match assessments.
    """

    def __init__(self, model_pool, forest: TreeForest, triple_store=None,
                 heuristic_pool=None, fit_judge=None, **kwargs):
        super().__init__(role="match_agent", model_pool=model_pool, **kwargs)
        self.forest = forest
        self.triple_store = triple_store
        self.heuristic_pool = heuristic_pool
        self.fit_judge = fit_judge or FitJudge()
        self._system_prompt = (
            "You are a genealogy record matching specialist. Your job is to "
            "evaluate whether two person records from different family trees "
            "refer to the same historical individual.\n\n"
            "EVALUATION CRITERIA:\n"
            "1. Name similarity — exact match, spelling variants (Wm/William, "
            "   Eliz/Elizabeth), maiden vs married names\n"
            "2. Date consistency — birth/death years within reasonable tolerance "
            "   (records often differ by 1-3 years)\n"
            "3. Place overlap — same region, county, or specific location\n"
            "4. Family structure — matching spouse surnames, parent names, "
            "   number of children\n"
            "5. Conflicts — sex mismatch, impossible date overlaps, different "
            "   parents with same surname\n\n"
            "OUTPUT FORMAT (use exactly these labels):\n"
            "VERDICT: match | possible_match | no_match\n"
            "CONFIDENCE: 0.0-1.0\n"
            "EVIDENCE: bullet list of supporting facts\n"
            "CONFLICTS: bullet list of conflicting facts (or 'none')\n"
            "RECOMMENDATION: link | review | skip\n"
            "REASONING: brief explanation of your conclusion"
        )

    def _effective_system_prompt(self) -> str:
        prompt = self.system_prompt
        if self.heuristic_pool:
            rules = self.heuristic_pool.build_prompt_context(
                max_rules=3, min_confidence=0.6
            )
            if rules:
                prompt = f"{prompt}\n\n[LEARNED PATTERNS]\n{rules}"
        return prompt

    async def handle(
        self,
        message: str,
        session_id: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Standard role handle — interprets message as match request."""
        response, elapsed_ms = await self._timed_generate(
            prompt=message, system=self._effective_system_prompt()
        )
        return {
            "response": response.strip(),
            "metadata": {
                "role": self.role,
                "generation_time_ms": elapsed_ms,
            },
        }

    async def evaluate_match(
        self,
        person_a: QualifiedPerson,
        person_b: QualifiedPerson,
        context: Optional[str] = None,
    ) -> MatchAssessment:
        """Evaluate a specific pair using the record fit judge and its score caps."""
        tree_a = self.forest.get_tree(person_a.tree_name) or GedcomTree()
        tree_b = self.forest.get_tree(person_b.tree_name) or GedcomTree()
        target = person_profile(tree_a, person_a.person, person_a.tree_name)
        if context:
            target.update(context=context, privacy="private")
        candidate = Candidate.from_record(
            "tree", person_profile(tree_b, person_b.person, person_b.tree_name),
        )
        result = await asyncio.to_thread(self.fit_judge.compare, target, candidate)
        fit = result["fit"]
        score = result["score"]
        verdict = ("match" if fit == "same_person" and score > 0.5
                   else "no_match" if fit == "different" else "possible_match")
        return MatchAssessment(
            confidence=score, verdict=verdict, evidence=result["agreements"],
            conflicts=result["conflicts"],
            recommendation="skip" if verdict == "no_match" else "review",
            reasoning="; ".join(result["decisive_facts"] or result["reasons"]),
            model=result["model"], route=result["route"],
        )


class MatchVotingAgent:
    """Wraps MatchAgentRole for consensus integration.

    Follows the same protocol as GenealogyVotingAgent so it can
    participate in AgentTeam and DebateOrchestrator.
    """

    def __init__(self, match_role: MatchAgentRole):
        self._role = match_role
        self._agent_id = "match_agent"

    @property
    def agent_id(self) -> str:
        return self._agent_id

    async def analyze(self, subject: str, context: Optional[Dict] = None) -> AgentVote:
        """Evaluate a match and vote approve/reject."""
        context = context or {}

        result = await self._role.handle(subject, session_id="consensus")
        response = result.get("response", "")
        response_lower = response.lower()

        # Check reject first — "no match" contains "match" so order matters
        rejection = ("no match", "not a match", "different", "reject", "skip")
        if any(w in response_lower for w in rejection):
            action = "reject"
            confidence = 0.8
        elif any(w in response_lower for w in ["match", "same person", "approve", "link"]):
            action = "approve"
            confidence = 0.8
        else:
            action = "defer"
            confidence = 0.5

        return AgentVote(
            agent_id=self.agent_id,
            action=action,
            confidence=confidence,
            reasoning=response[:300],
        )

    async def reconsider(
        self, original_vote: AgentVote, debate_context, round_num: int
    ) -> AgentVote:
        """Reconsider after debate challenge."""
        challenge = debate_context.payload.get("challenge", "")
        prompt = (
            f"You previously voted {original_vote.action} with reasoning:\n"
            f'"{original_vote.reasoning}"\n\n'
            f"Challenge: {challenge}\n\n"
            f"Reconsider your position on whether these records match."
        )

        result = await self._role.handle(prompt, session_id="debate")
        response = result.get("response", "")
        response_lower = response.lower()

        action = original_vote.action
        if "approve" in response_lower and original_vote.action != "approve":
            action = "approve"
        elif "reject" in response_lower and original_vote.action != "reject":
            action = "reject"

        return AgentVote(
            agent_id=self.agent_id,
            action=action,
            confidence=min(1.0, original_vote.confidence + 0.05),
            reasoning=response[:300],
        )
