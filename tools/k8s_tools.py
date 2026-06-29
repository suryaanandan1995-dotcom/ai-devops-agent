"""Kubernetes tools the LLM can call during the agentic loop.

Each public function maps to one Anthropic tool definition (see
:data:`TOOL_DEFINITIONS`). Read-only tools always execute. Write tools
(``restart_deployment``, ``scale_deployment``) are gated behind a ``dry_run``
flag: when dry-run is on they return a description of what *would* happen
without touching the cluster — this is the agent's human-in-the-loop safety
default.

The functions are deliberately thin wrappers over the official ``kubernetes``
Python SDK so they are easy to mock in tests (see ``tests/test_tools.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException


# ---------------------------------------------------------------------------
# Client bootstrap
# ---------------------------------------------------------------------------
def load_kube_clients() -> tuple[client.CoreV1Api, client.AppsV1Api]:
    """Load kube config (in-cluster first, then local kubeconfig) and return
    the Core and Apps v1 API clients.

    Raises:
        kubernetes.config.ConfigException: if neither config source is usable.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.CoreV1Api(), client.AppsV1Api()


@dataclass
class K8sToolbox:
    """Bundles the API clients plus the dry-run flag.

    The agent constructs one ``K8sToolbox`` and dispatches tool calls through
    :meth:`dispatch`. Tests construct it directly with mock clients.
    """

    core: client.CoreV1Api
    apps: client.AppsV1Api
    dry_run: bool = True

    @classmethod
    def from_cluster(cls, *, dry_run: bool = True) -> K8sToolbox:
        core, apps = load_kube_clients()
        return cls(core=core, apps=apps, dry_run=dry_run)

    # -- Read-only tools ----------------------------------------------------
    def list_unhealthy_pods(self, namespace: str | None = None) -> dict[str, Any]:
        """List pods that are not healthy.

        A pod is considered unhealthy if it is not in ``Running``/``Succeeded``
        phase, or if any container is waiting (e.g. ``CrashLoopBackOff``) or has
        restarted more than zero times recently.
        """
        if namespace:
            pods = self.core.list_namespaced_pod(namespace=namespace).items
        else:
            pods = self.core.list_pod_for_all_namespaces().items

        unhealthy: list[dict[str, Any]] = []
        for pod in pods:
            problems = _pod_problems(pod)
            if problems:
                unhealthy.append(
                    {
                        "name": pod.metadata.name,
                        "namespace": pod.metadata.namespace,
                        "phase": pod.status.phase,
                        "problems": problems,
                    }
                )
        return {"count": len(unhealthy), "pods": unhealthy}

    def get_pod_logs(
        self,
        name: str,
        namespace: str,
        tail_lines: int = 100,
        container: str | None = None,
    ) -> dict[str, Any]:
        """Return the last ``tail_lines`` log lines of a pod's container."""
        try:
            logs = self.core.read_namespaced_pod_log(
                name=name,
                namespace=namespace,
                tail_lines=tail_lines,
                container=container,
            )
        except ApiException as exc:
            return {"error": f"could not read logs: {exc.reason}", "status": exc.status}
        return {"name": name, "namespace": namespace, "logs": logs}

    def describe_deployment(self, name: str, namespace: str) -> dict[str, Any]:
        """Return a compact description of a deployment's spec and status."""
        try:
            dep = self.apps.read_namespaced_deployment(name=name, namespace=namespace)
        except ApiException as exc:
            return {"error": f"deployment not found: {exc.reason}", "status": exc.status}

        status = dep.status
        spec = dep.spec
        conditions = [
            {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
            for c in (status.conditions or [])
        ]
        return {
            "name": dep.metadata.name,
            "namespace": dep.metadata.namespace,
            "desired_replicas": spec.replicas,
            "ready_replicas": status.ready_replicas or 0,
            "available_replicas": status.available_replicas or 0,
            "unavailable_replicas": status.unavailable_replicas or 0,
            "image": _first_container_image(spec),
            "conditions": conditions,
        }

    # -- Write tools (gated behind dry_run) ---------------------------------
    def restart_deployment(self, name: str, namespace: str) -> dict[str, Any]:
        """Trigger a rolling restart of a deployment.

        Implemented as a patch to ``spec.template.metadata.annotations`` (the
        same mechanism ``kubectl rollout restart`` uses). No-op in dry-run.
        """
        if self.dry_run:
            return {
                "dry_run": True,
                "action": "restart_deployment",
                "name": name,
                "namespace": namespace,
                "would_do": "patch spec.template with a restartedAt annotation",
            }

        from datetime import UTC, datetime

        now = datetime.now(UTC).isoformat()
        patch = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {"aidevops.kubectl.kubernetes.io/restartedAt": now}
                    }
                }
            }
        }
        try:
            self.apps.patch_namespaced_deployment(name=name, namespace=namespace, body=patch)
        except ApiException as exc:
            return {"error": f"restart failed: {exc.reason}", "status": exc.status}
        return {"applied": True, "action": "restart_deployment", "name": name, "namespace": namespace}

    def scale_deployment(self, name: str, namespace: str, replicas: int) -> dict[str, Any]:
        """Scale a deployment to ``replicas``. No-op in dry-run."""
        if replicas < 0:
            return {"error": "replicas must be >= 0"}

        if self.dry_run:
            return {
                "dry_run": True,
                "action": "scale_deployment",
                "name": name,
                "namespace": namespace,
                "would_do": f"scale to {replicas} replicas",
            }

        patch = {"spec": {"replicas": replicas}}
        try:
            self.apps.patch_namespaced_deployment_scale(
                name=name, namespace=namespace, body=patch
            )
        except ApiException as exc:
            return {"error": f"scale failed: {exc.reason}", "status": exc.status}
        return {
            "applied": True,
            "action": "scale_deployment",
            "name": name,
            "namespace": namespace,
            "replicas": replicas,
        }

    # -- Dispatch -----------------------------------------------------------
    def dispatch(self, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
        """Route an LLM tool call to the matching method.

        Returns a structured dict (never raises for an unknown tool — instead
        returns an error payload the model can reason about).
        """
        handlers = {
            "list_unhealthy_pods": lambda i: self.list_unhealthy_pods(
                namespace=i.get("namespace")
            ),
            "get_pod_logs": lambda i: self.get_pod_logs(
                name=i["name"],
                namespace=i["namespace"],
                tail_lines=i.get("tail_lines", 100),
                container=i.get("container"),
            ),
            "describe_deployment": lambda i: self.describe_deployment(
                name=i["name"], namespace=i["namespace"]
            ),
            "restart_deployment": lambda i: self.restart_deployment(
                name=i["name"], namespace=i["namespace"]
            ),
            "scale_deployment": lambda i: self.scale_deployment(
                name=i["name"], namespace=i["namespace"], replicas=i["replicas"]
            ),
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return {"error": f"unknown tool: {tool_name}"}
        try:
            return handler(tool_input)
        except KeyError as exc:
            return {"error": f"missing required argument: {exc.args[0]}"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _pod_problems(pod: Any) -> list[str]:
    """Return human-readable problem strings for a pod, or [] if healthy."""
    problems: list[str] = []
    phase = getattr(pod.status, "phase", None)
    if phase not in ("Running", "Succeeded"):
        problems.append(f"phase={phase}")

    for cs in getattr(pod.status, "container_statuses", None) or []:
        waiting = getattr(cs.state, "waiting", None) if cs.state else None
        if waiting is not None and waiting.reason:
            problems.append(f"{cs.name}: {waiting.reason}")
        if (cs.restart_count or 0) > 0:
            problems.append(f"{cs.name}: {cs.restart_count} restarts")
    return problems


def _first_container_image(spec: Any) -> str | None:
    containers = getattr(spec.template.spec, "containers", None) or []
    return containers[0].image if containers else None


# ---------------------------------------------------------------------------
# Anthropic tool definitions (JSON schema the model sees)
# ---------------------------------------------------------------------------
TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_unhealthy_pods",
        "description": (
            "List pods that are not healthy (not Running/Succeeded, in "
            "CrashLoopBackOff or another waiting state, or with restarts). "
            "Read-only. Use this first to understand cluster state."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to inspect. Omit to scan all namespaces.",
                }
            },
        },
    },
    {
        "name": "get_pod_logs",
        "description": (
            "Read the most recent log lines from a pod's container. Read-only. "
            "Use this to diagnose why a pod is crashlooping or failing."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Pod name."},
                "namespace": {"type": "string", "description": "Pod namespace."},
                "tail_lines": {
                    "type": "integer",
                    "description": "Number of trailing log lines to return.",
                },
                "container": {
                    "type": "string",
                    "description": "Container name (optional; defaults to the first container).",
                },
            },
            "required": ["name", "namespace"],
        },
    },
    {
        "name": "describe_deployment",
        "description": (
            "Return a deployment's desired vs ready replicas, image, and "
            "status conditions. Read-only. Use this to confirm a failed "
            "rollout or replica shortfall."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Deployment name."},
                "namespace": {"type": "string", "description": "Deployment namespace."},
            },
            "required": ["name", "namespace"],
        },
    },
    {
        "name": "restart_deployment",
        "description": (
            "Trigger a rolling restart of a deployment (like "
            "`kubectl rollout restart`). WRITE ACTION — only takes effect when "
            "the agent is NOT in dry-run mode; otherwise it returns the "
            "intended action for human approval."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Deployment name."},
                "namespace": {"type": "string", "description": "Deployment namespace."},
            },
            "required": ["name", "namespace"],
        },
    },
    {
        "name": "scale_deployment",
        "description": (
            "Scale a deployment to a target replica count. WRITE ACTION — only "
            "takes effect when the agent is NOT in dry-run mode; otherwise it "
            "returns the intended action for human approval."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Deployment name."},
                "namespace": {"type": "string", "description": "Deployment namespace."},
                "replicas": {
                    "type": "integer",
                    "description": "Target replica count (>= 0).",
                },
            },
            "required": ["name", "namespace", "replicas"],
        },
    },
]

# Names of tools that mutate the cluster — useful for callers that want to log
# or extra-gate write actions.
WRITE_TOOLS = frozenset({"restart_deployment", "scale_deployment"})
