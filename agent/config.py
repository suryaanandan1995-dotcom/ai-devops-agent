"""Runtime configuration for the AI DevOps Agent.

Settings are read from environment variables (and an optional ``.env`` file)
via ``pydantic-settings``. Every field has a safe default so the agent can be
imported and unit-tested without any environment set up.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-typed agent settings.

    Environment variables are prefixed with ``AIDEVOPS_`` (e.g.
    ``AIDEVOPS_NAMESPACE``), except ``ANTHROPIC_API_KEY`` which keeps the name
    expected by the Anthropic SDK.
    """

    model_config = SettingsConfigDict(
        env_prefix="AIDEVOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Anthropic Claude API ---
    # Read from ANTHROPIC_API_KEY (no prefix) so the Anthropic SDK and this
    # settings object agree on the variable name.
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    model: str = "claude-opus-4-8"
    max_tokens: int = 4096

    # --- Agent behaviour ---
    # Dry-run is the safety default: the agent proposes but never mutates.
    dry_run: bool = True
    namespace: str = "default"
    interval: int = 60
    log_tail_lines: int = 100

    # --- Observability ---
    metrics_port: int = 9090

    @property
    def watch_all_namespaces(self) -> bool:
        """True when the agent should look across every namespace."""
        return self.namespace.strip() == ""


def load_settings(**overrides: object) -> Settings:
    """Build a :class:`Settings` instance, applying any explicit overrides.

    Overrides (typically parsed CLI flags) take precedence over the
    environment so ``--dry-run`` / ``--namespace`` / ``--interval`` behave as
    users expect.
    """
    clean = {key: value for key, value in overrides.items() if value is not None}
    return Settings(**clean)
