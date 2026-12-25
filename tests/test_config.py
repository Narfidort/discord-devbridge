"""harness.toml loader: TOML parsing, `.env` fallback, env expansion, validation."""
from __future__ import annotations

from pathlib import Path

from devbridge.config import (
    HarnessConfig,
    InstanceConfig,
    LoopConfig,
    ProviderConfig,
    RuntimeConfig,
    ServiceTarget,
    VerificationConfig,
    load_config,
    validate_config,
)


def test_missing_harness_toml_falls_back_to_env_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("DEVBRIDGE_DEFAULT_PROJECT", raising=False)
    monkeypatch.delenv("DEVBRIDGE_CLAUDE_BACKENDS", raising=False)
    cfg = load_config(path=tmp_path / "does-not-exist.toml", env={})
    assert cfg.source == "env"
    assert cfg.instance.default_project == "app"
    assert cfg.runtime.eco_5h_pct == 10.0 and cfg.runtime.exhausted_pct == 1.0
    assert cfg.providers == []
    assert cfg.services == {}


def test_env_fallback_reads_documented_devbridge_vars(tmp_path):
    env = {
        "DEVBRIDGE_DEFAULT_PROJECT": "widgets",
        "DEVBRIDGE_WORKSPACE_ROOT": str(tmp_path / "work"),
        "DEVBRIDGE_GLOBAL_ROOT": str(tmp_path / "home"),
        "DEVBRIDGE_SAFETY_RULES": "no prod edits",
        "DEVBRIDGE_SERVICE_NAME": "widgets.service",
        "DEVBRIDGE_ECO_5H_PCT": "20",
        "DEVBRIDGE_ECO_1W_PCT": "5",
        "DEVBRIDGE_EXHAUSTED_PCT": "2",
    }
    cfg = load_config(path=tmp_path / "missing.toml", env=env)
    assert cfg.instance.default_project == "widgets"
    assert cfg.instance.default_workspace == tmp_path / "work"
    assert cfg.instance.global_workspace == tmp_path / "home"
    assert cfg.instance.safety_rules == "no prod edits"
    assert cfg.services["widgets.service"].unit == "widgets.service"
    assert cfg.runtime.eco_5h_pct == 20.0 and cfg.runtime.eco_1w_pct == 5.0 and cfg.runtime.exhausted_pct == 2.0


def test_env_fallback_parses_claude_backends_list(tmp_path):
    env = {"DEVBRIDGE_CLAUDE_BACKENDS": "primary=~/.claude-primary:Claude Primary,secondary=~/.claude-secondary"}
    cfg = load_config(path=tmp_path / "missing.toml", env=env)
    ids = [p.id for p in cfg.providers]
    assert ids == ["primary", "secondary"]
    first = cfg.providers[0]
    assert first.kind == "claude_oauth" and first.label == "Claude Primary" and first.fallback_capable
    assert first.config_dir == Path.home() / ".claude-primary"
    assert cfg.providers[1].label == "secondary"  # no explicit label -> id


def test_load_harness_toml_full_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVBRIDGE_TEST_WORKSPACE", str(tmp_path / "ws"))
    toml_text = """
[instance]
name = "acme-bridge"
default_project = "acme-app"
default_workspace = "${DEVBRIDGE_TEST_WORKSPACE}"
global_workspace = "~"
safety_rules = "be careful"
default_service = "acme-app.service"

[services.acme-app]
unit = "acme-app.service"
label = "Acme App"

[[providers]]
id = "agy"
kind = "agy"
priority = 10
model = "gemini-4-neon-high"
quota_capable = true

[[providers]]
id = "claude-max"
label = "Claude Max"
kind = "claude_oauth"
priority = 20
config_dir = "~/.claude-max"
usage_file = "usage-claude-max.json"
fallback_capable = true

[runtime]
primary_adapter = "agy"
fallback_order = ["claude-max"]
eco_5h_pct = 15
eco_1w_pct = 4
exhausted_pct = 1.5

[loop]
default_concurrency = 2
max_concurrency = 8
reconcile_interval_sec = 30
stall_timeout_sec = 900
max_retries = 5
circuit_breaker_failures = 3
auto_worktree = true

[verification]
default_timeout_sec = 120

[verification.commands]
acme-app = ["pytest", "-q"]
"""
    toml_path = tmp_path / "harness.toml"
    toml_path.write_text(toml_text, encoding="utf-8")

    cfg = load_config(path=toml_path)
    assert cfg.source == "harness.toml"
    assert cfg.instance.name == "acme-bridge"
    assert cfg.instance.default_workspace == tmp_path / "ws"
    assert cfg.instance.global_workspace == Path.home()
    assert cfg.services["acme-app"] == ServiceTarget(unit="acme-app.service", label="Acme App")
    assert [p.id for p in cfg.providers] == ["agy", "claude-max"]
    assert cfg.providers[1].config_dir == Path.home() / ".claude-max"
    assert cfg.runtime.fallback_order == ["claude-max"]
    assert cfg.runtime.eco_5h_pct == 15.0
    assert cfg.loop.max_concurrency == 8 and cfg.loop.auto_worktree is True
    assert cfg.verification.default_timeout_sec == 120
    assert cfg.verification.commands == {"acme-app": ["pytest", "-q"]}


def test_malformed_toml_falls_back_to_env(tmp_path):
    bad = tmp_path / "harness.toml"
    bad.write_text("this is [not valid toml", encoding="utf-8")
    cfg = load_config(path=bad, env={})
    assert cfg.source == "env"


def test_instance_resolved_safety_rules_prefers_file(tmp_path):
    rules_file = tmp_path / "AGENTS.md"
    rules_file.write_text("file rules\n", encoding="utf-8")
    inst = InstanceConfig(safety_rules="inline rules", safety_rules_file=str(rules_file))
    assert inst.resolved_safety_rules() == "file rules"
    assert InstanceConfig(safety_rules="inline rules").resolved_safety_rules() == "inline rules"
    missing = InstanceConfig(safety_rules="inline rules", safety_rules_file=str(tmp_path / "nope.md"))
    assert missing.resolved_safety_rules() == "inline rules"


def test_validate_config_accepts_clean_config():
    cfg = HarnessConfig(
        providers=[
            ProviderConfig(id="agy", kind="agy", priority=10),
            ProviderConfig(id="claude-max", kind="claude_oauth", priority=20, fallback_capable=True),
        ],
        runtime=RuntimeConfig(primary_adapter="agy", fallback_order=["claude-max"]),
    )
    assert validate_config(cfg) == []


def test_validate_config_flags_problems():
    cfg = HarnessConfig(
        providers=[
            ProviderConfig(id="dup", kind="bogus-kind", priority=-1),
            ProviderConfig(id="dup", kind="agy"),
        ],
        runtime=RuntimeConfig(primary_adapter="not-a-real-adapter", fallback_order=["nope"], exhausted_pct=50.0, eco_5h_pct=10.0),
        loop=LoopConfig(default_concurrency=5, max_concurrency=2),
        verification=VerificationConfig(default_timeout_sec=0),
    )
    problems = validate_config(cfg)
    joined = " | ".join(problems)
    assert "duplicate provider id" in joined
    assert "unknown kind" in joined
    assert "negative priority" in joined
    assert "primary_adapter" in joined
    assert "unknown provider id" in joined
    assert "exhausted_pct" in joined
    assert "max_concurrency" in joined
    assert "default_timeout_sec" in joined
