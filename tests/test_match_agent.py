"""Tests for MatchAgent — LLM-backed match evaluation and consensus integration."""

import pytest

from khonliang.consensus import AgentVote

from genealogy_agent.forest import TreeForest
from genealogy_agent.match_agent import (
    MatchAgentRole,
    MatchVotingAgent,
)


class FakeModelPool:
    """Minimal model pool stub."""
    pass


class TestMatchVotingAgent:
    """Verify consensus protocol integration."""

    def test_agent_id(self):
        role = MatchAgentRole(FakeModelPool(), TreeForest())
        agent = MatchVotingAgent(role)
        assert agent.agent_id == "match_agent"

    @pytest.mark.asyncio
    async def test_analyze_approve(self):
        class FakeRole:
            role = "match_agent"
            async def handle(self, msg, session_id=None, context=None):
                return {"response": "These are clearly the same person. Match confirmed."}
        agent = MatchVotingAgent(FakeRole())
        vote = await agent.analyze("compare these records")
        assert isinstance(vote, AgentVote)
        assert vote.action == "approve"

    @pytest.mark.asyncio
    async def test_analyze_reject(self):
        class FakeRole:
            role = "match_agent"
            async def handle(self, msg, session_id=None, context=None):
                return {"response": "No match. These are different people."}
        agent = MatchVotingAgent(FakeRole())
        vote = await agent.analyze("compare these records")
        assert vote.action == "reject"
