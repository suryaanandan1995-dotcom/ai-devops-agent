# AI DevOps Agent

> An autonomous SRE that watches your Kubernetes cluster, reasons over its state with Claude, and proposes — or applies — safe remediations.

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![LangChain](https://img.shields.io/badge/LangChain-compatible-1C3C3C?style=flat-square&logo=langchain&logoColor=white)](https://www.langchain.com/)
[![Anthropic Claude](https://img.shields.io/badge/Anthropic-Claude%20Opus%204.8-D97757?style=flat-square&logo=anthropic&logoColor=white)](https://www.anthropic.com/)
[![Kubernetes](https://img.shields.io/badge/Kubernetes-SDK-326CE5?style=flat-square&logo=kubernetes&logoColor=white)](https://kubernetes.io/)
[![CI](https://img.shields.io/github/actions/workflow/status/suryaanandan1995-dotcom/ai-devops-agent/ci.yml?branch=main&label=CI&style=flat-square&logo=githubactions&logoColor=white)](https://github.com/suryaanandan1995-dotcom/ai-devops-agent/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](LICENSE)

## Overview

The **AI DevOps Agent** is a small, focused agent that closes the loop between
*detection* and *remediation* of common Kubernetes failures. On each iteration
it inspects the cluster, classifies any problems deterministically, and — when
there is something worth acting on — hands the evidence to Claude in a tool-use
loop. Claude pulls logs, describes deployments, forms a root-cause hypothesis,
and either proposes a fix (the default, dry-run mode) or applies the smallest
safe remediation.

It is intentionally narrow: it does a few things well (crashloops, failed
rollouts, resource pressure) rather than trying to be a general cluster
operator. Every write action is gated behind a dry-run flag, and the agent is
built to be read and trusted during an incident.

## The Problem It Solves

On-call engineers spend a lot of time on the same triage motions: notice a pod
is `CrashLoopBackOff`-ing, `kubectl logs` it, `kubectl describe` the
deployment, decide whether a restart will help or whether the image is simply
broken, then act. It is mechanical, repetitive, and exactly the kind of work
that pages people at 3 a.m.

The AI DevOps Agent automates that first-responder triage:

- **Detects** crashlooping pods, failed deployments, and resource pressure
  without needing a model call (cheap, deterministic classification).
- **Diagnoses** root cause by reading the same signals a human would — logs and
  deployment status — through Claude's tool-use loop.
- **Remediates** with the smallest safe action (rolling restart, scale), or
  cleanly hands off to a human when no automated fix is safe.
- **Defaults to proposing, not doing** — so you can run it in dry-run, read its
  reasoning, and build trust before ever granting it write access.

## Architecture

![Architecture](docs/architecture.png)

The flow is a tight watch loop:

1. **Watch loop** runs on an interval (`--interval`).
2. **Detect anomalies via the K8s API** — `list_unhealthy_pods` and the
   `diagnostics` module classify problems (crashloop / image-pull / failed
   deployment / resource pressure) with no model call.
3. **Claude reasons over the state with tool-use** — when there is something
   actionable, the agent sends the findings to Claude with the Kubernetes tools
   bound. Claude pulls logs, describes deployments, and forms a hypothesis.
4. **Proposes / executes remediation** — Claude calls a write tool
   (`restart_deployment` / `scale_deployment`). In dry-run those tools return
   the *intended* action for human approval instead of mutating the cluster.
5. **Reports** — the agent prints a concise incident report and exposes
   Prometheus metrics on `/metrics`.

> The diagram source is editable at [`docs/architecture.drawio`](docs/architecture.drawio)
> (open at [draw.io](https://app.diagrams.net/)).

## Tech Stack

| Layer            | Technology                          | Purpose                                            |
| ---------------- | ----------------------------------- | -------------------------------------------------- |
| Language         | Python 3.11                         | Agent implementation                               |
| Reasoning        | Anthropic Claude (`claude-opus-4-8`)| Tool-use agentic loop, root-cause diagnosis        |
| Agent framework  | LangChain-compatible tool design    | Tool definitions bind cleanly to LLM tool-calling  |
| Cluster access   | Kubernetes Python SDK (`kubernetes`)| List pods, read logs, patch/scale deployments      |
| Config           | `pydantic` / `pydantic-settings`    | Typed settings from env and CLI flags              |
| Observability    | `prometheus-client`                 | Agent metrics on `/metrics`                        |
| CLI / output     | `argparse` + `rich`                 | Entrypoint and readable incident output            |

## Repository Structure

```text
ai-devops-agent/
├── agent/
│   ├── __init__.py
│   ├── agent.py            # Core agentic loop (Anthropic Messages API + tool use)
│   ├── config.py           # Typed settings via pydantic-settings
│   └── main.py             # CLI entrypoint (--dry-run / --namespace / --interval)
├── tools/
│   ├── __init__.py
│   ├── k8s_tools.py        # Kubernetes SDK tools, gated behind dry_run
│   └── diagnostics.py      # Deterministic issue classification
├── prompts/
│   ├── system_prompt.md    # Agent persona and operating principles
│   └── remediation_prompt.md
├── tests/
│   ├── conftest.py
│   ├── test_tools.py       # Tools + diagnostics (k8s client mocked)
│   └── test_agent.py       # Agentic loop (Anthropic client mocked)
├── docs/
│   └── architecture.drawio # Editable architecture diagram source
├── .github/workflows/ci.yml
├── .env.example
├── requirements.txt
├── pyproject.toml
├── LICENSE
└── README.md
```

## Prerequisites

- **Python 3.11+**
- A working **kubeconfig** (or in-cluster service account when run as a pod).
  The agent loads in-cluster config first, then falls back to `~/.kube/config`.
- An **`ANTHROPIC_API_KEY`** with access to the Messages API.

## Quickstart

```bash
# 1. Clone and enter the repo
git clone https://github.com/suryaanandan1995-dotcom/ai-devops-agent.git
cd ai-devops-agent

# 2. Create a virtual environment
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure
cp .env.example .env
export ANTHROPIC_API_KEY="sk-ant-..."   # or set it in .env

# 5. Run — dry-run is the safe default: it PROPOSES, never mutates
python -m agent.main --dry-run --namespace default
```

By default the agent runs in **dry-run** and **proposes** remediations only —
it will never change your cluster until you explicitly pass `--no-dry-run`.
Run a single cycle and exit with `--once`, watch every namespace with
`--all-namespaces`, and tune cadence with `--interval`.

```bash
# One-shot dry-run across all namespaces
python -m agent.main --dry-run --all-namespaces --once
```

## Safety

This agent can mutate a production cluster. It is designed to make that
deliberate and observable:

- **Dry-run by default.** The write tools (`restart_deployment`,
  `scale_deployment`) are no-ops in dry-run and return the *intended* action so
  a human can review it. You must pass `--no-dry-run` to enable real changes.
- **RBAC least privilege.** Grant the agent only what it needs: `get`/`list` on
  pods and pod logs, and `get`/`patch` on deployments and deployment scales in
  the namespaces it watches. Do **not** grant `delete` or cluster-admin. Run it
  with a dedicated ServiceAccount scoped to those namespaces.
- **Human-in-the-loop for destructive actions.** Restarts and scaling interrupt
  running workloads; the system prompt instructs Claude to justify them and to
  refuse to "fix" problems (like a bad image) that a restart cannot solve,
  recommending a human rollback instead.
- **Bounded loops.** Each remediation is capped at a fixed number of tool-use
  iterations to bound cost and prevent runaway behavior.

## CI/CD

Continuous integration runs on every push and pull request to `main` via
[GitHub Actions](.github/workflows/ci.yml):

1. Check out the repo and set up Python 3.11.
2. `pip install -r requirements.txt`.
3. `ruff check .` for linting.
4. `pytest -q` for the test suite.

The tests **mock the Kubernetes and Anthropic clients**, so the full suite runs
offline with no cluster and no API key — CI never needs secrets.

## License

Released under the [MIT License](LICENSE).

## Author

**Surya** — DevSecOps + AI Infrastructure Engineer

- Email: [suryaanandan1995@gmail.com](mailto:suryaanandan1995@gmail.com)
- LinkedIn: [https://www.linkedin.com/in/surya-devsecops/](https://www.linkedin.com/in/surya-devsecops/)
