"""Offline unit tests for the Kubernetes tools and diagnostics.

The Kubernetes API clients are replaced with ``unittest.mock`` objects, so
these tests run with no cluster and no network — exactly what CI needs.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.config import Settings, load_settings
from tools.diagnostics import (
    IssueKind,
    classify_pod_problem,
    deployment_is_failing,
    render_findings_text,
    summarize_unhealthy,
)
from tools.k8s_tools import TOOL_DEFINITIONS, WRITE_TOOLS, K8sToolbox


# ---------------------------------------------------------------------------
# Fakes that mimic the shape of kubernetes client objects
# ---------------------------------------------------------------------------
def _container_status(name, *, waiting_reason=None, restart_count=0):
    waiting = SimpleNamespace(reason=waiting_reason) if waiting_reason else None
    state = SimpleNamespace(waiting=waiting)
    return SimpleNamespace(name=name, state=state, restart_count=restart_count)


def _pod(name, namespace, phase, container_statuses=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, namespace=namespace),
        status=SimpleNamespace(phase=phase, container_statuses=container_statuses or []),
    )


def _deployment(name, namespace, *, desired, ready, image="nginx:1.25", conditions=None):
    container = SimpleNamespace(image=image)
    template = SimpleNamespace(spec=SimpleNamespace(containers=[container]))
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, namespace=namespace),
        spec=SimpleNamespace(replicas=desired, template=template),
        status=SimpleNamespace(
            ready_replicas=ready,
            available_replicas=ready,
            unavailable_replicas=max(desired - ready, 0),
            conditions=conditions or [],
        ),
    )


@pytest.fixture
def toolbox():
    core = MagicMock()
    apps = MagicMock()
    return K8sToolbox(core=core, apps=apps, dry_run=True)


# ---------------------------------------------------------------------------
# list_unhealthy_pods
# ---------------------------------------------------------------------------
def test_list_unhealthy_pods_filters_healthy(toolbox):
    healthy = _pod("good", "default", "Running", [_container_status("app")])
    crashing = _pod(
        "bad",
        "default",
        "Running",
        [_container_status("app", waiting_reason="CrashLoopBackOff", restart_count=7)],
    )
    toolbox.core.list_namespaced_pod.return_value = SimpleNamespace(items=[healthy, crashing])

    result = toolbox.list_unhealthy_pods(namespace="default")

    assert result["count"] == 1
    assert result["pods"][0]["name"] == "bad"
    assert any("CrashLoopBackOff" in p for p in result["pods"][0]["problems"])
    toolbox.core.list_namespaced_pod.assert_called_once_with(namespace="default")


def test_list_unhealthy_pods_all_namespaces(toolbox):
    pending = _pod("p", "kube-system", "Pending", [])
    toolbox.core.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=[pending])

    result = toolbox.list_unhealthy_pods(namespace=None)

    assert result["count"] == 1
    toolbox.core.list_pod_for_all_namespaces.assert_called_once()


# ---------------------------------------------------------------------------
# get_pod_logs / describe_deployment
# ---------------------------------------------------------------------------
def test_get_pod_logs(toolbox):
    toolbox.core.read_namespaced_pod_log.return_value = "boom\ntraceback"
    out = toolbox.get_pod_logs("bad", "default", tail_lines=50)
    assert out["logs"] == "boom\ntraceback"
    toolbox.core.read_namespaced_pod_log.assert_called_once()


def test_describe_deployment(toolbox):
    toolbox.apps.read_namespaced_deployment.return_value = _deployment(
        "web", "default", desired=3, ready=1
    )
    out = toolbox.describe_deployment("web", "default")
    assert out["desired_replicas"] == 3
    assert out["ready_replicas"] == 1
    assert out["image"] == "nginx:1.25"


# ---------------------------------------------------------------------------
# Write tools honour dry_run
# ---------------------------------------------------------------------------
def test_restart_deployment_dry_run_does_not_mutate(toolbox):
    out = toolbox.restart_deployment("web", "default")
    assert out["dry_run"] is True
    toolbox.apps.patch_namespaced_deployment.assert_not_called()


def test_restart_deployment_live_patches(toolbox):
    toolbox.dry_run = False
    out = toolbox.restart_deployment("web", "default")
    assert out["applied"] is True
    toolbox.apps.patch_namespaced_deployment.assert_called_once()


def test_scale_deployment_dry_run(toolbox):
    out = toolbox.scale_deployment("web", "default", replicas=5)
    assert out["dry_run"] is True
    assert "5 replicas" in out["would_do"]
    toolbox.apps.patch_namespaced_deployment_scale.assert_not_called()


def test_scale_deployment_live(toolbox):
    toolbox.dry_run = False
    out = toolbox.scale_deployment("web", "default", replicas=2)
    assert out["applied"] is True
    assert out["replicas"] == 2
    toolbox.apps.patch_namespaced_deployment_scale.assert_called_once()


def test_scale_deployment_rejects_negative(toolbox):
    out = toolbox.scale_deployment("web", "default", replicas=-1)
    assert "error" in out


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
def test_dispatch_unknown_tool(toolbox):
    assert "error" in toolbox.dispatch("nope", {})


def test_dispatch_missing_argument(toolbox):
    out = toolbox.dispatch("get_pod_logs", {"namespace": "default"})  # missing name
    assert "missing required argument" in out["error"]


def test_dispatch_routes_to_handler(toolbox):
    toolbox.core.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    out = toolbox.dispatch("list_unhealthy_pods", {"namespace": "default"})
    assert out["count"] == 0


def test_write_tools_set_matches_definitions():
    assert WRITE_TOOLS == {"restart_deployment", "scale_deployment"}


def test_tool_definitions_have_required_keys():
    for tool in TOOL_DEFINITIONS:
        assert {"name", "description", "input_schema"} <= tool.keys()
        assert tool["input_schema"]["type"] == "object"


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------
def test_classify_pod_problem():
    assert classify_pod_problem("app: CrashLoopBackOff") is IssueKind.CRASHLOOP
    assert classify_pod_problem("app: ImagePullBackOff") is IssueKind.IMAGE_PULL
    assert classify_pod_problem("app: OOMKilled") is IssueKind.RESOURCE_PRESSURE
    assert classify_pod_problem("app: 3 restarts") is IssueKind.CRASHLOOP
    assert classify_pod_problem("phase=Pending") is IssueKind.NOT_READY


def test_summarize_unhealthy_rolls_up():
    payload = {
        "count": 2,
        "pods": [
            {"name": "a", "namespace": "default", "problems": ["app: CrashLoopBackOff"]},
            {"name": "b", "namespace": "default", "problems": ["app: ImagePullBackOff"]},
        ],
    }
    summary = summarize_unhealthy(payload)
    assert summary["actionable"] is True
    assert summary["by_kind"]["crashloop"] == 1
    assert summary["by_kind"]["image_pull"] == 1
    assert len(summary["findings"]) == 2


def test_summarize_unhealthy_empty():
    summary = summarize_unhealthy({"count": 0, "pods": []})
    assert summary["actionable"] is False


def test_deployment_is_failing_replica_shortfall():
    assert deployment_is_failing({"desired_replicas": 3, "ready_replicas": 1, "conditions": []})


def test_deployment_is_failing_healthy():
    assert not deployment_is_failing(
        {"desired_replicas": 2, "ready_replicas": 2, "conditions": []}
    )


def test_deployment_is_failing_on_condition():
    payload = {
        "desired_replicas": 1,
        "ready_replicas": 1,
        "conditions": [{"type": "Available", "status": "False", "reason": "MinimumReplicasUnavailable"}],
    }
    assert deployment_is_failing(payload)


def test_render_findings_text():
    summary = summarize_unhealthy(
        {"count": 1, "pods": [{"name": "a", "namespace": "ns", "problems": ["app: CrashLoopBackOff"]}]}
    )
    text = render_findings_text(summary)
    assert "crashloop" in text
    assert "ns/a" in text


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def test_settings_defaults():
    s = Settings(_env_file=None)
    assert s.dry_run is True
    assert s.namespace == "default"
    assert s.model == "claude-opus-4-8"
    assert s.watch_all_namespaces is False


def test_load_settings_overrides_win():
    s = load_settings(dry_run=False, namespace="", interval=15, metrics_port=None)
    assert s.dry_run is False
    assert s.watch_all_namespaces is True
    assert s.interval == 15
