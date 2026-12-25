"""Thin runtime-adapter abstraction over `harness.toml` [[providers]] entries.

This module never hardcodes a particular person's AI plan. Instead it resolves,
from `HarnessConfig.providers` (or the generic built-in defaults below when the
person has not written a harness.toml yet), which backends are:

- quota-capable (should show up on the quota dashboard),
- fallback-capable (can be tried when the primary adapter is exhausted),
- or simply "ready" (credentials / env var present).

A plan nobody configured, that is disabled, or that has no credentials is
skipped automatically — so the same code works whether someone runs a single
Antigravity-only setup, a single Claude-only setup, or several plans at once.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .config import HarnessConfig, ProviderConfig, get_config

WORKER_CONFIG_DIR_ENV_VAR = "DEVBRIDGE_AI_WORKER_CONFIG_DIR"


def worker_state_dir() -> Path:
    """Base dir for the optional external worker-delegation tool's own state
    (secrets.env / state.json) — a separate concern from the providers below,
    kept configurable via the documented env var instead of a fixed path."""
    raw = os.environ.get(WORKER_CONFIG_DIR_ENV_VAR)
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    return Path.home() / ".config" / "ai-worker"


# --------------------------------------------------------------------- adapters

@runtime_checkable
class AgentAdapter(Protocol):
    cfg: ProviderConfig

    def is_ready(self) -> bool: ...


@dataclass
class AgyAdapter:
    """Antigravity CLI (`agy`): local login state, no per-provider config_dir."""
    cfg: ProviderConfig

    def is_ready(self) -> bool:
        import shutil

        if self.cfg.command:
            return bool(shutil.which(self.cfg.command)) or Path(self.cfg.command).exists()
        return shutil.which("agy") is not None


@dataclass
class ClaudeCliAdapter:
    """Claude Code CLI signed in via `CLAUDE_CONFIG_DIR` (OAuth credentials file)."""
    cfg: ProviderConfig

    def is_ready(self) -> bool:
        cfg_dir = self.cfg.config_dir
        if cfg_dir is None:
            return False
        return (cfg_dir / ".credentials.json").exists()


@dataclass
class CommandAdapter:
    """Generic command-line backend, or an API-key-gated backend."""
    cfg: ProviderConfig

    def is_ready(self) -> bool:
        if self.cfg.env_key:
            return bool(os.environ.get(self.cfg.env_key))
        if self.cfg.command:
            import shutil

            return shutil.which(self.cfg.command) is not None
        return False


def build_adapter(cfg: ProviderConfig) -> AgentAdapter:
    if cfg.kind == "agy":
        return AgyAdapter(cfg)
    if cfg.kind == "claude_oauth":
        return ClaudeCliAdapter(cfg)
    return CommandAdapter(cfg)


def is_provider_ready(cfg: ProviderConfig) -> bool:
    return build_adapter(cfg).is_ready()


# --------------------------------------------------------------------- defaults

def _default_config_dir(provider_id: str) -> Path:
    return Path.home() / f".{provider_id}"


DEFAULT_PROVIDERS: tuple[ProviderConfig, ...] = (
    ProviderConfig(
        id="agy", label="Antigravity", kind="agy", priority=10,
        model="gemini-4-neon-high", quota_capable=True,
    ),
    ProviderConfig(
        id="claude-max", label="Max", kind="claude_oauth", priority=20,
        config_dir=_default_config_dir("claude-max"), usage_file="usage-claude-max.json",
        fallback_capable=True,
    ),
    ProviderConfig(
        id="claude-pro", label="Pro", kind="claude_oauth", priority=30,
        config_dir=_default_config_dir("claude-pro"), usage_file="usage-claude-pro.json",
        fallback_capable=True,
    ),
    ProviderConfig(
        id="opencode-go", label="OpenCode Go", kind="api_key", priority=40,
        env_key="OPENCODE_API_KEY",
    ),
    ProviderConfig(
        id="claude-api", label="Claude API", kind="api_key", priority=50,
        env_key="ANTHROPIC_API_KEY", fallback_capable=True,
    ),
)


# --------------------------------------------------------------------- resolution

def all_providers(cfg: HarnessConfig | None = None) -> list[ProviderConfig]:
    cfg = cfg or get_config()
    return list(cfg.providers) if cfg.providers else list(DEFAULT_PROVIDERS)


def enabled_providers(cfg: HarnessConfig | None = None) -> list[ProviderConfig]:
    """Configured/default providers, enabled ones only, by ascending priority.
    Does not check readiness — unregistered plans still show up here with
    `enabled=True`; call `is_provider_ready` before actually using one."""
    return sorted((p for p in all_providers(cfg) if p.enabled), key=lambda p: p.priority)


def quota_capable_providers(cfg: HarnessConfig | None = None) -> list[ProviderConfig]:
    return [p for p in enabled_providers(cfg) if p.quota_capable]


def fallback_providers(cfg: HarnessConfig | None = None) -> list[ProviderConfig]:
    """Fallback-capable providers, in `runtime.fallback_order` when set,
    else by ascending priority."""
    candidates = {p.id: p for p in enabled_providers(cfg) if p.fallback_capable}
    order = (cfg or get_config()).runtime.fallback_order
    if not order:
        return sorted(candidates.values(), key=lambda p: p.priority)
    ordered = [candidates[pid] for pid in order if pid in candidates]
    remaining = sorted((p for p in candidates.values() if p.id not in order), key=lambda p: p.priority)
    return ordered + remaining


def find_provider(provider_id: str, cfg: HarnessConfig | None = None) -> ProviderConfig | None:
    for p in all_providers(cfg):
        if p.id == provider_id:
            return p
    return None


def ready_providers(providers: list[ProviderConfig] | None = None, cfg: HarnessConfig | None = None) -> list[ProviderConfig]:
    source = providers if providers is not None else enabled_providers(cfg)
    return [p for p in source if is_provider_ready(p)]
