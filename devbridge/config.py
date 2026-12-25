"""harness.toml loader: type-safe, generic configuration for devbridge.

Every person running devbridge has a different AI-plan combination (Antigravity
only, Claude only, several plans at once), different monitored services, and a
different set of projects. This module is the single place that owns that
variability: it reads `harness.toml` (path from `DEVBRIDGE_CONFIG_PATH`, else
`<repo>/harness.toml`) and turns it into typed dataclasses. When no harness.toml
exists yet, it falls back to the legacy `.env` variables (see `.env.example`)
plus safe generic defaults, so an existing `.env`-only setup keeps working
unmodified.

No third-party dependencies: parsing uses the stdlib `tomllib` (Python 3.11+).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import ROOT, load_env

CONFIG_PATH_ENV_VAR = "DEVBRIDGE_CONFIG_PATH"


def _expand(value: str) -> str:
    """Expand `${VAR}` / `$VAR` and `~` in a config string value."""
    return os.path.expanduser(os.path.expandvars(value))


def _expand_path(value: str | os.PathLike[str]) -> Path:
    return Path(_expand(str(value)))


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------- schema

@dataclass
class InstanceConfig:
    name: str = "devbridge"
    default_project: str = "app"
    default_workspace: Path = field(default_factory=lambda: ROOT)
    global_workspace: Path = field(default_factory=Path.home)
    safety_rules: str = ""
    safety_rules_file: str = ""
    default_service: str = ""

    def resolved_safety_rules(self) -> str:
        if self.safety_rules_file:
            path = _expand_path(self.safety_rules_file)
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError:
                return self.safety_rules
        return self.safety_rules


@dataclass
class ServiceTarget:
    unit: str
    label: str = ""


@dataclass
class ProviderConfig:
    id: str
    label: str = ""
    kind: str = "command"  # "agy" | "claude_oauth" | "command" | "api_key"
    enabled: bool = True
    priority: int = 100
    config_dir: Path | None = None
    usage_file: str = ""
    env_key: str = ""
    command: str = ""
    model: str = ""
    quota_capable: bool = False
    fallback_capable: bool = False


@dataclass
class RuntimeConfig:
    primary_adapter: str = "command"  # "agy" | "claude" | "command"
    fallback_order: list[str] = field(default_factory=list)
    eco_5h_pct: float = 10.0
    eco_1w_pct: float = 3.0
    exhausted_pct: float = 1.0


@dataclass
class LoopConfig:
    default_concurrency: int = 1
    max_concurrency: int = 4
    reconcile_interval_sec: int = 60
    stall_timeout_sec: int = 1800
    max_retries: int = 3
    circuit_breaker_failures: int = 5
    auto_worktree: bool = False


@dataclass
class VerificationConfig:
    default_timeout_sec: int = 600
    commands: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class HarnessConfig:
    instance: InstanceConfig = field(default_factory=InstanceConfig)
    services: dict[str, ServiceTarget] = field(default_factory=dict)
    providers: list[ProviderConfig] = field(default_factory=list)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    loop: LoopConfig = field(default_factory=LoopConfig)
    verification: VerificationConfig = field(default_factory=VerificationConfig)
    source: str = "defaults"  # "harness.toml" | "env" | "defaults"


KNOWN_PROVIDER_KINDS = ("agy", "claude_oauth", "command", "api_key")
KNOWN_PRIMARY_ADAPTERS = ("agy", "claude", "command")


# --------------------------------------------------------------------- builders

def _build_instance(d: dict[str, Any]) -> InstanceConfig:
    base = InstanceConfig()
    return InstanceConfig(
        name=str(d.get("name", base.name)),
        default_project=str(d.get("default_project", base.default_project)),
        default_workspace=_expand_path(d.get("default_workspace", base.default_workspace)),
        global_workspace=_expand_path(d.get("global_workspace", base.global_workspace)),
        safety_rules=str(d.get("safety_rules", base.safety_rules)),
        safety_rules_file=str(d.get("safety_rules_file", base.safety_rules_file)),
        default_service=str(d.get("default_service", base.default_service)),
    )


def _build_services(d: dict[str, Any]) -> dict[str, ServiceTarget]:
    out: dict[str, ServiceTarget] = {}
    for name, raw in d.items():
        if not isinstance(raw, dict):
            continue
        unit = str(raw.get("unit") or name)
        out[name] = ServiceTarget(unit=unit, label=str(raw.get("label") or name))
    return out


def _build_provider(raw: dict[str, Any]) -> ProviderConfig | None:
    pid = str(raw.get("id") or "").strip()
    if not pid:
        return None
    config_dir = raw.get("config_dir")
    return ProviderConfig(
        id=pid,
        label=str(raw.get("label") or pid),
        kind=str(raw.get("kind") or "command"),
        enabled=bool(raw.get("enabled", True)),
        priority=_as_int(raw.get("priority"), 100),
        config_dir=_expand_path(config_dir) if config_dir else None,
        usage_file=str(raw.get("usage_file") or ""),
        env_key=str(raw.get("env_key") or ""),
        command=str(raw.get("command") or ""),
        model=str(raw.get("model") or ""),
        quota_capable=bool(raw.get("quota_capable", False)),
        fallback_capable=bool(raw.get("fallback_capable", False)),
    )


def _build_providers(raw: list[Any]) -> list[ProviderConfig]:
    out: list[ProviderConfig] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        p = _build_provider(entry)
        if p is not None:
            out.append(p)
    return out


def _build_runtime(d: dict[str, Any]) -> RuntimeConfig:
    base = RuntimeConfig()
    order = d.get("fallback_order")
    return RuntimeConfig(
        primary_adapter=str(d.get("primary_adapter", base.primary_adapter)),
        fallback_order=[str(x) for x in order] if isinstance(order, list) else list(base.fallback_order),
        eco_5h_pct=_as_float(d.get("eco_5h_pct"), base.eco_5h_pct),
        eco_1w_pct=_as_float(d.get("eco_1w_pct"), base.eco_1w_pct),
        exhausted_pct=_as_float(d.get("exhausted_pct"), base.exhausted_pct),
    )


def _build_loop(d: dict[str, Any]) -> LoopConfig:
    base = LoopConfig()
    return LoopConfig(
        default_concurrency=_as_int(d.get("default_concurrency"), base.default_concurrency),
        max_concurrency=_as_int(d.get("max_concurrency"), base.max_concurrency),
        reconcile_interval_sec=_as_int(d.get("reconcile_interval_sec"), base.reconcile_interval_sec),
        stall_timeout_sec=_as_int(d.get("stall_timeout_sec"), base.stall_timeout_sec),
        max_retries=_as_int(d.get("max_retries"), base.max_retries),
        circuit_breaker_failures=_as_int(d.get("circuit_breaker_failures"), base.circuit_breaker_failures),
        auto_worktree=bool(d.get("auto_worktree", base.auto_worktree)),
    )


def _build_verification(d: dict[str, Any]) -> VerificationConfig:
    base = VerificationConfig()
    commands_raw = d.get("commands")
    commands: dict[str, list[str]] = {}
    if isinstance(commands_raw, dict):
        for key, cmd in commands_raw.items():
            if isinstance(cmd, list):
                commands[str(key)] = [str(x) for x in cmd]
    return VerificationConfig(
        default_timeout_sec=_as_int(d.get("default_timeout_sec"), base.default_timeout_sec),
        commands=commands,
    )


def _from_toml(data: dict[str, Any]) -> HarnessConfig:
    return HarnessConfig(
        instance=_build_instance(data.get("instance") or {}),
        services=_build_services(data.get("services") or {}),
        providers=_build_providers(data.get("providers") or []),
        runtime=_build_runtime(data.get("runtime") or {}),
        loop=_build_loop(data.get("loop") or {}),
        verification=_build_verification(data.get("verification") or {}),
        source="harness.toml",
    )


def _parse_claude_backends_env(raw: str) -> list[ProviderConfig]:
    """`DEVBRIDGE_CLAUDE_BACKENDS=name=~/.claude-dir[:Label],...` -> claude_oauth providers."""
    out: list[ProviderConfig] = []
    for i, entry in enumerate(x.strip() for x in raw.split(",") if x.strip()):
        name, _, rest = entry.partition("=")
        name = name.strip()
        if not name or not rest:
            continue
        cfg_dir_str, _, label = rest.partition(":")
        out.append(ProviderConfig(
            id=name,
            label=label.strip() or name,
            kind="claude_oauth",
            priority=10 + i,
            config_dir=_expand_path(cfg_dir_str.strip()),
            usage_file=f"usage-{name}.json",
            fallback_capable=True,
        ))
    return out


def _from_env(env: dict[str, str]) -> HarnessConfig:
    """Legacy fallback: build an equivalent config from `.env` / os.environ
    (see `.env.example`), used until the person writes a harness.toml."""
    instance = InstanceConfig(
        default_project=env.get("DEVBRIDGE_DEFAULT_PROJECT") or InstanceConfig.default_project,
        default_workspace=_expand_path(env.get("DEVBRIDGE_WORKSPACE_ROOT") or ROOT),
        global_workspace=_expand_path(env.get("DEVBRIDGE_GLOBAL_ROOT") or Path.home()),
        safety_rules=env.get("DEVBRIDGE_SAFETY_RULES") or "",
        default_service=env.get("DEVBRIDGE_SERVICE_NAME") or "",
    )
    runtime = RuntimeConfig(
        eco_5h_pct=_as_float(env.get("DEVBRIDGE_ECO_5H_PCT"), RuntimeConfig.eco_5h_pct),
        eco_1w_pct=_as_float(env.get("DEVBRIDGE_ECO_1W_PCT"), RuntimeConfig.eco_1w_pct),
        exhausted_pct=_as_float(env.get("DEVBRIDGE_EXHAUSTED_PCT"), RuntimeConfig.exhausted_pct),
    )
    services: dict[str, ServiceTarget] = {}
    if instance.default_service:
        services[instance.default_service] = ServiceTarget(unit=instance.default_service)
    providers = _parse_claude_backends_env(env.get("DEVBRIDGE_CLAUDE_BACKENDS") or "")
    return HarnessConfig(instance=instance, services=services, providers=providers, runtime=runtime, source="env")


def config_path() -> Path:
    return _expand_path(os.environ.get(CONFIG_PATH_ENV_VAR) or (ROOT / "harness.toml"))


def load_config(path: Path | None = None, env: dict[str, str] | None = None) -> HarnessConfig:
    """Load harness.toml; fall back to `.env` + generic defaults when absent."""
    import tomllib

    cfg_path = path or config_path()
    if cfg_path.exists():
        try:
            with open(cfg_path, "rb") as f:
                data = tomllib.load(f)
            return _from_toml(data)
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return _from_env(env if env is not None else load_env())


def get_config() -> HarnessConfig:
    """Convenience accessor. Cheap enough to call fresh every time (no caching),
    so tests and hot-reload both see the current environment / harness.toml."""
    return load_config()


# --------------------------------------------------------------------- validation

def validate_config(cfg: HarnessConfig) -> list[str]:
    """Return a list of human-readable problems; empty list = valid."""
    problems: list[str] = []

    seen_ids: set[str] = set()
    for p in cfg.providers:
        if not p.id:
            problems.append("provider entry is missing an `id`")
            continue
        if p.id in seen_ids:
            problems.append(f"duplicate provider id: {p.id!r}")
        seen_ids.add(p.id)
        if p.kind not in KNOWN_PROVIDER_KINDS:
            problems.append(f"provider {p.id!r} has unknown kind {p.kind!r} (expected one of {KNOWN_PROVIDER_KINDS})")
        if p.priority < 0:
            problems.append(f"provider {p.id!r} has a negative priority")

    if cfg.runtime.primary_adapter not in KNOWN_PRIMARY_ADAPTERS:
        problems.append(
            f"runtime.primary_adapter {cfg.runtime.primary_adapter!r} is not one of {KNOWN_PRIMARY_ADAPTERS}"
        )
    for pid in cfg.runtime.fallback_order:
        if seen_ids and pid not in seen_ids:
            problems.append(f"runtime.fallback_order references unknown provider id: {pid!r}")

    for pct_name, pct_val in (
        ("runtime.eco_5h_pct", cfg.runtime.eco_5h_pct),
        ("runtime.eco_1w_pct", cfg.runtime.eco_1w_pct),
        ("runtime.exhausted_pct", cfg.runtime.exhausted_pct),
    ):
        if not (0.0 <= pct_val <= 100.0):
            problems.append(f"{pct_name}={pct_val} is outside the 0-100 range")
    if cfg.runtime.exhausted_pct > cfg.runtime.eco_5h_pct:
        problems.append("runtime.exhausted_pct should not exceed runtime.eco_5h_pct")

    if cfg.loop.max_concurrency < cfg.loop.default_concurrency:
        problems.append("loop.max_concurrency is lower than loop.default_concurrency")
    if cfg.loop.default_concurrency < 1:
        problems.append("loop.default_concurrency must be at least 1")

    if cfg.verification.default_timeout_sec <= 0:
        problems.append("verification.default_timeout_sec must be positive")

    return problems
