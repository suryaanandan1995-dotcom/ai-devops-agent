"""Core agentic loop for the AI DevOps Agent.

Uses the Anthropic Messages API with tool use. The loop is the standard
manual agentic loop:

    1. Send the conversation + tool definitions to ``client.messages.create``.
    2. If ``stop_reason == "tool_use"``, execute every requested tool against
       the cluster and feed the results back as ``tool_result`` blocks.
    3. Repeat until the model finishes (``end_turn``) or a safety cap is hit.

We use adaptive thinking (recommended for Claude 4.6+ / Opus 4.8) so the model
decides how much to reason per step, and we keep all write actions gated behind
the toolbox's ``dry_run`` flag.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any

from anthropic import Anthropic
from rich.console import Console

from agent.config import Settings
from tools.diagnostics import (
    deployment_is_failing,
    render_findings_text,
    summarize_unhealthy,
)
from tools.k8s_tools import TOOL_DEFINITIONS, WRITE_TOOLS, K8sToolbox

# Hard cap on tool-use round trips per iteration, to bound cost and prevent
# a runaway loop if the model keeps requesting tools.
MAX_TOOL_ITERATIONS = 12


def _load_prompt(name: str) -> str:
    """Read a prompt template from the ``prompts/`` directory.

    Works whether the package is run from source or installed: falls back to a
    filesystem path relative to the repo root.
    """
    try:
        return (resources.files("prompts") / name).read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError):
        root = Path(__file__).resolve().parent.parent
        return (root / "prompts" / name).read_text(encoding="utf-8")


class DevOpsAgent:
    """Detects Kubernetes issues and proposes/applies remediations via Claude."""

    def __init__(
        self,
        settings: Settings,
        toolbox: K8sToolbox,
        client: Anthropic | None = None,
        console: Console | None = None,
    ) -> None:
        self.settings = settings
        self.toolbox = toolbox
        # The Anthropic() client reads ANTHROPIC_API_KEY from the environment;
        # pass it explicitly if it was loaded into settings from a .env file.
        self.client = client or Anthropic(api_key=settings.anthropic_api_key or None)
        self.console = console or Console()
        self.system_prompt = _load_prompt("system_prompt.md")
        self.remediation_template = _load_prompt("remediation_prompt.md")

    # -- Detection ----------------------------------------------------------
    def detect(self) -> dict[str, Any]:
        """Run deterministic detection over the watched scope.

        Returns the classified summary from :func:`summarize_unhealthy`,
        enriched with any failing deployments inferred from pod findings.
        """
        namespace = None if self.settings.watch_all_namespaces else self.settings.namespace
        raw = self.toolbox.list_unhealthy_pods(namespace=namespace)
        summary = summarize_unhealthy(raw)
        return summary

    # -- Remediation (LLM agentic loop) -------------------------------------
    def remediate(self, summary: dict[str, Any]) -> str:
        """Run the tool-use loop to diagnose and remediate the findings.

        Returns the model's final text report.
        """
        findings_text = render_findings_text(summary)
        user_prompt = self.remediation_template.format(
            findings=findings_text,
            namespace=self.settings.namespace or "(all namespaces)",
            dry_run=str(self.settings.dry_run).lower(),
        )

        messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]

        for _ in range(MAX_TOOL_ITERATIONS):
            response = self.client.messages.create(
                model=self.settings.model,
                max_tokens=self.settings.max_tokens,
                system=self.system_prompt,
                thinking={"type": "adaptive"},
                tools=TOOL_DEFINITIONS,
                messages=messages,
            )

            # Persist the assistant turn verbatim (preserves tool_use blocks
            # and thinking blocks for the next request).
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason != "tool_use":
                return self._final_text(response.content)

            tool_results = self._run_tool_calls(response.content)
            messages.append({"role": "user", "content": tool_results})

        return (
            "Reached the tool-iteration cap without a final answer. "
            "Review the partial transcript and re-run if needed."
        )

    def _run_tool_calls(self, content: list[Any]) -> list[dict[str, Any]]:
        """Execute every tool_use block and return matching tool_result blocks."""
        results: list[dict[str, Any]] = []
        for block in content:
            if getattr(block, "type", None) != "tool_use":
                continue

            if block.name in WRITE_TOOLS:
                mode = "DRY-RUN proposal" if self.toolbox.dry_run else "EXECUTING"
                self.console.log(f"[bold yellow]{mode}[/] {block.name} {dict(block.input)}")
            else:
                self.console.log(f"[dim]tool[/] {block.name} {dict(block.input)}")

            output = self.toolbox.dispatch(block.name, dict(block.input))
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": _to_text(output),
                    "is_error": "error" in output,
                }
            )
        return results

    @staticmethod
    def _final_text(content: list[Any]) -> str:
        parts = [b.text for b in content if getattr(b, "type", None) == "text"]
        return "\n".join(parts).strip() or "(no textual response)"

    # -- One full cycle -----------------------------------------------------
    def run_once(self) -> str | None:
        """Detect, and if there is anything actionable, remediate.

        Returns the report text, or ``None`` if the cluster looked healthy.
        """
        summary = self.detect()
        if not summary.get("actionable"):
            self.console.log("[green]No actionable issues detected.[/]")
            return None

        self.console.log(
            f"[bold red]Issues detected[/] — {summary['total_unhealthy_pods']} unhealthy pod(s)"
        )
        report = self.remediate(summary)
        self.console.print(report)
        return report


def _to_text(payload: dict[str, Any]) -> str:
    """Serialize a tool result dict to a compact JSON string for the model."""
    import json

    return json.dumps(payload, default=str, sort_keys=True)


__all__ = ["DevOpsAgent", "deployment_is_failing", "MAX_TOOL_ITERATIONS"]
