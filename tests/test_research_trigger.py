"""Tests for research policy registered by genealogy chat."""

from unittest.mock import Mock

import pytest

from genealogy_agent.server import _create_research_trigger
from khonliang.research import ResearchPool


@pytest.mark.parametrize(
    ("command", "task_type"),
    [("!lookup", "person_lookup"), ("!history", "historical_context")],
)
def test_genealogy_prefixes(command, task_type):
    pool = Mock(spec=ResearchPool)
    pool.submit.return_value = "task-id"
    trigger = _create_research_trigger(pool)

    assert trigger.check_message(f"{command}: county records", scope="tree") == ["task-id"]
    task = pool.submit.call_args.args[0]
    assert (task.task_type, task.query, task.scope) == (task_type, "county records", "tree")


@pytest.mark.parametrize(
    "response",
    ["I don't have enough information.", "No records found.", "Could not verify the date."],
)
def test_genealogy_uncertainty_queues_original_query(response):
    pool = Mock(spec=ResearchPool)
    pool.submit.return_value = "task-id"
    trigger = _create_research_trigger(pool)

    assert trigger.check_response(response, original_query="find the census", scope="tree") == [
        "task-id"
    ]
    pool.submit.assert_called_once()
    task = pool.submit.call_args.args[0]
    assert (task.task_type, task.query, task.scope) == ("web_search", "find the census", "tree")
    assert (task.source, task.priority) == ("agent_implicit", -1)
