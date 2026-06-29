"""Lightweight, deterministic diagnostics over Kubernetes state.

These helpers run *before* the LLM is invoked. They turn raw pod/deployment
data into a compact, classified summary so the agent only spends model tokens
when there is something worth reasoning about. They are pure functions of their
inputs, which keeps them trivial to unit-test offline.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class IssueKind(StrEnum):
    """Categories of issues the agent knows how to triage."""

    CRASHLOOP = "crashloop"
    IMAGE_PULL = "image_pull"
    FAILED_DEPLOYMENT = "failed_deployment"
    RESOURCE_PRESSURE = "resource_pressure"
    NOT_READY = "not_ready"


# Container waiting-state reasons that map to a known issue kind.
_WAITING_REASON_KIND = {
    "CrashLoopBackOff": IssueKind.CRASHLOOP,
    "ImagePullBackOff": IssueKind.IMAGE_PULL,
    "ErrImagePull": IssueKind.IMAGE_PULL,
    "CreateContainerConfigError": IssueKind.FAILED_DEPLOYMENT,
    "OOMKilled": IssueKind.RESOURCE_PRESSURE,
}


def classify_pod_problem(problem: str) -> IssueKind:
    """Map one problem string (from ``list_unhealthy_pods``) to an IssueKind."""
    for reason, kind in _WAITING_REASON_KIND.items():
        if reason in problem:
            return kind
    if "restarts" in problem:
        return IssueKind.CRASHLOOP
    return IssueKind.NOT_READY


def summarize_unhealthy(pods_payload: dict[str, Any]) -> dict[str, Any]:
    """Roll up the ``list_unhealthy_pods`` payload into a classified summary.

    Returns a dict with a per-kind count and a flat ``findings`` list that the
    agent can drop straight into a prompt.
    """
    findings: list[dict[str, Any]] = []
    by_kind: dict[str, int] = {}

    for pod in pods_payload.get("pods", []):
        for problem in pod.get("problems", []):
            kind = classify_pod_problem(problem)
            by_kind[kind.value] = by_kind.get(kind.value, 0) + 1
            findings.append(
                {
                    "kind": kind.value,
                    "pod": pod.get("name"),
                    "namespace": pod.get("namespace"),
                    "detail": problem,
                }
            )

    return {
        "total_unhealthy_pods": pods_payload.get("count", 0),
        "by_kind": by_kind,
        "findings": findings,
        "actionable": bool(findings),
    }


def deployment_is_failing(deployment_payload: dict[str, Any]) -> bool:
    """True if a ``describe_deployment`` payload shows an unhealthy rollout."""
    if "error" in deployment_payload:
        return False
    desired = deployment_payload.get("desired_replicas") or 0
    ready = deployment_payload.get("ready_replicas") or 0
    if desired > 0 and ready < desired:
        return True
    for cond in deployment_payload.get("conditions", []):
        if cond.get("type") == "Available" and cond.get("status") == "False":
            return True
        if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
            return True
    return False


def render_findings_text(summary: dict[str, Any]) -> str:
    """Human-/LLM-readable rendering of a summary, for the initial prompt."""
    if not summary.get("actionable"):
        return "No unhealthy pods detected in the watched scope."

    lines = [f"Detected {summary.get('total_unhealthy_pods', 0)} unhealthy pod(s):"]
    for finding in summary["findings"]:
        lines.append(
            f"  - [{finding['kind']}] {finding['namespace']}/{finding['pod']}: {finding['detail']}"
        )
    return "\n".join(lines)
