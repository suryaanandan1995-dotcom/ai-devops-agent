"""Offline tests for the agentic loop with a mocked Anthropic client."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.agent import DevOpsAgent
from agent.config import Settings
from tools.k8s_tools import K8sToolbox


def _text_block(text):
    return SimpleNamespace(type="text", text=text)


def _tool_use_block(block_id, name, tool_input):
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=tool_input)


def _response(content, stop_reason):
    return SimpleNamespace(content=content, stop_reason=stop_reason)


@pytest.fixture
def settings():
    return Settings(_env_file=None, dry_run=True, namespace="default", model="claude-opus-4-8")


@pytest.fixture
def toolbox():
    core = MagicMock()
    apps = MagicMock()
    core.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    return K8sToolbox(core=core, apps=apps, dry_run=True)


def test_remediate_runs_tool_loop_then_finishes(settings, toolbox):
    client = MagicMock()
    # First response: model asks to list pods. Second: final text.
    client.messages.create.side_effect = [
        _response(
            [_tool_use_block("t1", "list_unhealthy_pods", {"namespace": "default"})],
            stop_reason="tool_use",
        ),
        _response([_text_block("All clear. No action needed.")], stop_reason="end_turn"),
    ]

    agent = DevOpsAgent(settings=settings, toolbox=toolbox, client=client)
    report = agent.remediate({"actionable": True, "total_unhealthy_pods": 1, "findings": []})

    assert "No action needed" in report
    assert client.messages.create.call_count == 2
    # Adaptive thinking and tools were passed.
    _, kwargs = client.messages.create.call_args_list[0]
    assert kwargs["thinking"] == {"type": "adaptive"}
    assert kwargs["model"] == "claude-opus-4-8"
    assert kwargs["tools"]


def test_remediate_respects_iteration_cap(settings, toolbox, monkeypatch):
    monkeypatch.setattr("agent.agent.MAX_TOOL_ITERATIONS", 2)
    client = MagicMock()
    # Always ask for a tool → never finishes → cap kicks in.
    client.messages.create.return_value = _response(
        [_tool_use_block("t", "list_unhealthy_pods", {})], stop_reason="tool_use"
    )
    agent = DevOpsAgent(settings=settings, toolbox=toolbox, client=client)
    report = agent.remediate({"actionable": True, "findings": []})
    assert "iteration cap" in report


def test_run_once_skips_when_healthy(settings, toolbox):
    client = MagicMock()
    agent = DevOpsAgent(settings=settings, toolbox=toolbox, client=client)
    # No pods → not actionable → no LLM call.
    assert agent.run_once() is None
    client.messages.create.assert_not_called()


def test_write_tool_result_flags_dry_run_proposal(settings, toolbox):
    client = MagicMock()
    client.messages.create.side_effect = [
        _response(
            [_tool_use_block("t1", "restart_deployment", {"name": "web", "namespace": "default"})],
            stop_reason="tool_use",
        ),
        _response([_text_block("Proposed a restart.")], stop_reason="end_turn"),
    ]
    agent = DevOpsAgent(settings=settings, toolbox=toolbox, client=client)
    agent.remediate({"actionable": True, "findings": []})

    # The tool_result fed back to the model should describe a dry-run proposal,
    # and the cluster must not have been mutated.
    toolbox.apps.patch_namespaced_deployment.assert_not_called()
    second_call_messages = client.messages.create.call_args_list[1].kwargs["messages"]
    tool_results = [
        m
        for m in second_call_messages
        if m["role"] == "user"
        and isinstance(m["content"], list)
        and m["content"][0].get("type") == "tool_result"
    ]
    assert tool_results, "expected a tool_result message fed back to the model"
    assert '"dry_run": true' in tool_results[-1]["content"][0]["content"]
