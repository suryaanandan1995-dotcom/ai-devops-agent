"""CLI entrypoint for the AI DevOps Agent.

Examples:
    # Safe default: propose remediations for the `default` namespace, watch forever
    python -m agent.main --dry-run --namespace default

    # One-shot run across all namespaces
    python -m agent.main --all-namespaces --once

    # Actually apply remediations (disables the dry-run safety default)
    python -m agent.main --no-dry-run --namespace staging --interval 30
"""

from __future__ import annotations

import argparse
import sys
import time

from prometheus_client import Counter, Gauge, start_http_server
from rich.console import Console

from agent.agent import DevOpsAgent
from agent.config import Settings, load_settings
from tools.k8s_tools import K8sToolbox

console = Console()

# Prometheus metrics exposed on the agent's /metrics endpoint.
ITERATIONS = Counter("aidevops_iterations_total", "Watch-loop iterations completed.")
ISSUES_DETECTED = Counter(
    "aidevops_issues_detected_total", "Total actionable issues detected."
)
REMEDIATIONS = Counter(
    "aidevops_remediations_total",
    "Remediation runs invoked (proposed or applied).",
    ["mode"],
)
UNHEALTHY_PODS = Gauge(
    "aidevops_unhealthy_pods", "Unhealthy pods seen in the most recent iteration."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-devops-agent",
        description="Detect and remediate Kubernetes issues with Claude.",
    )

    dry = parser.add_mutually_exclusive_group()
    dry.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=None,
        help="Propose remediations only; never mutate the cluster (default).",
    )
    dry.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Allow the agent to actually apply remediations.",
    )

    ns = parser.add_mutually_exclusive_group()
    ns.add_argument(
        "--namespace",
        dest="namespace",
        default=None,
        help="Kubernetes namespace to watch (default: %(default)s from env).",
    )
    ns.add_argument(
        "--all-namespaces",
        dest="all_namespaces",
        action="store_true",
        help="Watch every namespace.",
    )

    parser.add_argument(
        "--interval",
        dest="interval",
        type=int,
        default=None,
        help="Seconds between watch-loop iterations.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single detect/remediate cycle and exit.",
    )
    parser.add_argument(
        "--metrics-port",
        dest="metrics_port",
        type=int,
        default=None,
        help="Port to expose Prometheus metrics on.",
    )
    return parser


def settings_from_args(args: argparse.Namespace) -> Settings:
    """Merge CLI flags over environment-derived settings (CLI wins)."""
    overrides: dict[str, object] = {
        "dry_run": args.dry_run,
        "interval": args.interval,
        "metrics_port": args.metrics_port,
    }
    if args.all_namespaces:
        overrides["namespace"] = ""
    elif args.namespace is not None:
        overrides["namespace"] = args.namespace
    return load_settings(**overrides)


def run(settings: Settings, *, once: bool) -> int:
    """Run the agent. Returns a process exit code."""
    if not settings.anthropic_api_key:
        # The Anthropic() client also reads the env var directly, but warn early.
        console.log(
            "[yellow]Warning:[/] ANTHROPIC_API_KEY is not set. "
            "The agent can detect issues but cannot call Claude to remediate."
        )

    try:
        toolbox = K8sToolbox.from_cluster(dry_run=settings.dry_run)
    except Exception as exc:  # noqa: BLE001 - surface any kube-config failure cleanly
        console.print(f"[bold red]Failed to load Kubernetes config:[/] {exc}")
        return 2

    agent = DevOpsAgent(settings=settings, toolbox=toolbox, console=console)

    mode = "DRY-RUN (propose only)" if settings.dry_run else "LIVE (will apply changes)"
    scope = settings.namespace or "all namespaces"
    console.print(
        f"[bold cyan]AI DevOps Agent[/] starting — mode=[bold]{mode}[/], "
        f"scope=[bold]{scope}[/], interval={settings.interval}s, model={settings.model}"
    )

    start_http_server(settings.metrics_port)
    console.log(f"Metrics on :{settings.metrics_port}/metrics")

    while True:
        _iterate(agent, settings)
        if once:
            return 0
        try:
            time.sleep(settings.interval)
        except KeyboardInterrupt:
            console.print("\n[bold]Interrupted — shutting down.[/]")
            return 0


def _iterate(agent: DevOpsAgent, settings: Settings) -> None:
    ITERATIONS.inc()
    summary = agent.detect()
    UNHEALTHY_PODS.set(summary.get("total_unhealthy_pods", 0))

    if not summary.get("actionable"):
        console.log("[green]Cluster healthy — nothing to do.[/]")
        return

    ISSUES_DETECTED.inc(len(summary.get("findings", [])))
    REMEDIATIONS.labels(mode="dry_run" if settings.dry_run else "live").inc()
    agent.remediate(summary)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = settings_from_args(args)
    return run(settings, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
