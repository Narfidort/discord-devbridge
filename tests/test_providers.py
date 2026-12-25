"""Provider/adapter resolution: generic defaults, enable/disable, readiness skip."""
from __future__ import annotations

from pathlib import Path

from devbridge.config import HarnessConfig, ProviderConfig, RuntimeConfig
from devbridge.providers import (
    DEFAULT_PROVIDERS,
    AgyAdapter,
    ClaudeCliAdapter,
    CommandAdapter,
    all_providers,
    build_adapter,
    enabled_providers,
    fallback_providers,
    find_provider,
    is_provider_ready,
    quota_capable_providers,
    ready_providers,
    worker_state_dir,
)


def test_all_providers_falls_back_to_generic_defaults():
    cfg = HarnessConfig(providers=[])
    assert all_providers(cfg) == list(DEFAULT_PROVIDERS)


def test_antigravity_only_setup_has_no_claude_providers():
    """A person who only uses Antigravity should see exactly one, ready-or-not, provider."""
    cfg = HarnessConfig(providers=[ProviderConfig(id="agy", kind="agy", priority=10, quota_capable=True)])
    providers = enabled_providers(cfg)
    assert [p.id for p in providers] == ["agy"]
    assert fallback_providers(cfg) == []


def test_claude_only_setup_has_no_agy_provider():
    cfg = HarnessConfig(providers=[
        ProviderConfig(id="claude-max", kind="claude_oauth", priority=10, fallback_capable=True),
    ])
    providers = enabled_providers(cfg)
    assert [p.id for p in providers] == ["claude-max"]
    assert [p.id for p in quota_capable_providers(cfg)] == []  # not marked quota_capable


def test_disabled_and_unregistered_providers_are_skipped():
    cfg = HarnessConfig(providers=[
        ProviderConfig(id="agy", kind="agy", priority=10),
        ProviderConfig(id="shelved", kind="command", priority=20, enabled=False),
    ])
    ids = [p.id for p in enabled_providers(cfg)]
    assert ids == ["agy"] and "shelved" not in ids


def test_enabled_providers_sorted_by_priority():
    cfg = HarnessConfig(providers=[
        ProviderConfig(id="b", kind="command", priority=5),
        ProviderConfig(id="a", kind="command", priority=1),
    ])
    assert [p.id for p in enabled_providers(cfg)] == ["a", "b"]


def test_fallback_order_reorders_fallback_capable_providers():
    cfg = HarnessConfig(
        providers=[
            ProviderConfig(id="max", kind="claude_oauth", priority=10, fallback_capable=True),
            ProviderConfig(id="pro", kind="claude_oauth", priority=20, fallback_capable=True),
            ProviderConfig(id="other", kind="command", priority=5, fallback_capable=True),
        ],
        runtime=RuntimeConfig(fallback_order=["pro", "max"]),
    )
    assert [p.id for p in fallback_providers(cfg)] == ["pro", "max", "other"]


def test_fallback_order_empty_uses_priority():
    cfg = HarnessConfig(providers=[
        ProviderConfig(id="max", kind="claude_oauth", priority=20, fallback_capable=True),
        ProviderConfig(id="pro", kind="claude_oauth", priority=10, fallback_capable=True),
    ])
    assert [p.id for p in fallback_providers(cfg)] == ["pro", "max"]


def test_find_provider():
    cfg = HarnessConfig(providers=[ProviderConfig(id="agy", kind="agy")])
    assert find_provider("agy", cfg) is not None
    assert find_provider("missing", cfg) is None


def test_build_adapter_dispatches_by_kind():
    assert isinstance(build_adapter(ProviderConfig(id="a", kind="agy")), AgyAdapter)
    assert isinstance(build_adapter(ProviderConfig(id="b", kind="claude_oauth")), ClaudeCliAdapter)
    assert isinstance(build_adapter(ProviderConfig(id="c", kind="api_key")), CommandAdapter)
    assert isinstance(build_adapter(ProviderConfig(id="d", kind="command")), CommandAdapter)


def test_claude_cli_adapter_ready_requires_credentials_file(tmp_path):
    cfg = ProviderConfig(id="claude-max", kind="claude_oauth", config_dir=tmp_path)
    assert is_provider_ready(cfg) is False
    (tmp_path / ".credentials.json").write_text("{}", encoding="utf-8")
    assert is_provider_ready(cfg) is True


def test_claude_cli_adapter_without_config_dir_is_never_ready():
    assert is_provider_ready(ProviderConfig(id="x", kind="claude_oauth")) is False


def test_api_key_adapter_ready_reflects_env_var(monkeypatch):
    cfg = ProviderConfig(id="backend", kind="api_key", env_key="MY_TEST_BACKEND_KEY")
    monkeypatch.delenv("MY_TEST_BACKEND_KEY", raising=False)
    assert is_provider_ready(cfg) is False
    monkeypatch.setenv("MY_TEST_BACKEND_KEY", "secret")
    assert is_provider_ready(cfg) is True


def test_command_adapter_ready_checks_path(monkeypatch):
    cfg = ProviderConfig(id="tool", kind="command", command="definitely-not-a-real-binary-xyz")
    assert is_provider_ready(cfg) is False
    cfg2 = ProviderConfig(id="tool2", kind="command", command="sh")
    assert is_provider_ready(cfg2) is True


def test_ready_providers_filters_out_unauthenticated(tmp_path, monkeypatch):
    monkeypatch.delenv("UNSET_KEY_XYZ", raising=False)
    cfg = HarnessConfig(providers=[
        ProviderConfig(id="claude-max", kind="claude_oauth", config_dir=tmp_path, priority=10),
        ProviderConfig(id="backend", kind="api_key", env_key="UNSET_KEY_XYZ", priority=20),
    ])
    assert ready_providers(cfg=cfg) == []
    (tmp_path / ".credentials.json").write_text("{}", encoding="utf-8")
    ready = ready_providers(cfg=cfg)
    assert [p.id for p in ready] == ["claude-max"]


def test_worker_state_dir_default_and_env_override(monkeypatch):
    monkeypatch.delenv("DEVBRIDGE_AI_WORKER_CONFIG_DIR", raising=False)
    assert worker_state_dir() == Path.home() / ".config" / "ai-worker"
    monkeypatch.setenv("DEVBRIDGE_AI_WORKER_CONFIG_DIR", "~/custom-worker-dir")
    assert worker_state_dir() == Path.home() / "custom-worker-dir"


def test_default_providers_cover_agy_and_claude_and_api_key_kinds():
    kinds = {p.kind for p in DEFAULT_PROVIDERS}
    assert {"agy", "claude_oauth", "api_key"} <= kinds
    ids = [p.id for p in DEFAULT_PROVIDERS]
    assert len(ids) == len(set(ids))  # no duplicate ids in the built-in defaults
