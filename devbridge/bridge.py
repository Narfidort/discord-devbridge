"""Discord control plane (devbridge): smartphone-first agent bridge with ownership model.

Instance-specific settings (instance name, default project / workspace, safety
rules, monitored services, loop + verification settings) all come from
`devbridge.config.load_config()` (harness.toml, or the legacy `.env` fallback).

Commands:
  python -m devbridge.bridge setup           # Organize Discord server categories/channels & dashboard
  python -m devbridge.bridge serve           # Run persistent daemon (systemd devbridge.service)
  python -m devbridge.bridge once            # Process pending messages once and exit
  python -m devbridge.bridge check           # Verify .env, Discord connectivity, and agy CLI
  python -m devbridge.bridge usage           # Show Antigravity quota
  python -m devbridge.bridge reset           # Reset stored agy conversation IDs
  python -m devbridge.bridge status-preview  # Render the 2 #status boards locally (no Discord post)
  python -m devbridge.bridge status-refresh  # Force-update the 2 pinned #status boards once
"""
from __future__ import annotations

import argparse
import os
import py_compile
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .agy_runner import (
    DEFAULT_MODEL,
    Progress,
    agy_env,
    check_usage,
    find_agy,
    format_usage_bars,
    get_usage_data,
    run_agy,
)
from .approval import (
    DEFAULT_TTL as APPROVAL_DEFAULT_TTL,
    MAX_TTL as APPROVAL_MAX_TTL,
    MIN_TTL as APPROVAL_MIN_TTL,
    ApprovalError,
    approve_request,
    deny_request,
    format_approvals_summary,
    list_approvals,
    revoke_approval,
)
from .audit import format_audit_summary, safe_log_event, summarize_audit
from .bg_jobs import (
    ack_notified,
    claim_unnotified_batch,
    consume_bg_context,
    format_bg_completion_prompt,
    format_jobs_list,
    format_plain_completion,
    get_jobs,
    kill_job,
)
from .config import HarnessConfig, load_config
from .loop_engine import (
    LoopEngine,
    format_outbox_prompt,
    handle_loop_command,
    parse_loop_command,
)
from .verifier import audit_verification, format_verification_feedback, run_verification
from .quota_guard import (
    MODE_LABEL,
    Thresholds,
    decide_mode,
    downgrade_model,
    group_remaining,
    model_family,
    quota_group_for_model,
    rotation_reason,
    run_claude_fallback,
    usage_delta,
    write_mode_file,
)
from .common import (
    LOG_FILE,
    NO_WINDOW,
    ROOT,
    STATE_DIR,
    atomic_json,
    ensure_state_dir,
    load_env,
    log,
    read_json,
    display_width,
    touch_alive,
)
from .discord_api import DiscordClient
from .gateway import GatewayWatcher
from .layout import (
    build_system_board,
    host_info,
    load_layout,
    post_deploy_log,
    service_states,
    setup_guild_layout,
    status_services,
    update_status_boards,
)
from .bg_jobs import list_jobs
from .locks import format_locks_summary, list_locks
from .ownership import (
    format_ownership_summary,
    load_ownership,
    register_project,
    resolve_domain,
    unregister_project,
    writable_paths,
)
from .quota_board import build_quota_board
from .requests_queue import format_pending_for_prompt, format_requests_summary, list_requests

STATE_FILE = STATE_DIR / "bridge.json"
PROJECTS_FILE = STATE_DIR / "projects.json"
DEFAULT_PROJECTS_DIR = Path.home() / "projects"
STOP_FILE = STATE_DIR / "bridge.stop"
ATTACH_DIR = STATE_DIR / "attachments"

POLL_INTERVAL_SEC = 15.0
DASHBOARD_REFRESH_SEC = 180.0
MAX_PARALLEL = int(os.environ.get("BRIDGE_MAX_PARALLEL", "100") or "100")
EXIT_RESTART = 42  # Recognized by the service wrapper (systemd Restart=) for an immediate restart
MAX_DELIVERY_ATTEMPTS = 3  # agent re-tries for a loop outbox notification before a plain Discord fallback
ROOM_KINDS = ("project", "global")

ATTACH_RE = re.compile(r"\[ATTACH:\s*([^\]]+?)\s*\]")
NON_WEB_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((?:file|ftp|ftps|sidecar)://[^)\s]+\)",
    re.IGNORECASE,
)
BARE_FILE_URL_RE = re.compile(r"(?<![`\w])file://(/[^\s)`]+)", re.IGNORECASE)
DEEP_HEADING_RE = re.compile(r"^[ \t]{0,3}#{4,6}[ \t]+(.+?)[ \t#]*$", re.MULTILINE)
HRULE_RE = re.compile(r"^[ \t]{0,3}(?:-[ \t]*){3,}$|^[ \t]{0,3}(?:\*[ \t]*){3,}$|^[ \t]{0,3}(?:_[ \t]*){3,}$", re.MULTILINE)

AGENT_LABELS = {"agy": "Antigravity CLI", "claude": "Claude Code CLI", "command": "CLI エージェント"}


def agent_label(cfg: HarnessConfig | None = None) -> str:
    cfg = cfg or load_config()
    return AGENT_LABELS.get(cfg.runtime.primary_adapter, cfg.runtime.primary_adapter or "CLI エージェント")


def normalize_kind(kind: str | None) -> str:
    """Room kinds are `project` | `global`. Anything else (legacy per-deployment kinds
    persisted by older versions) is read back as `project`, so old state never breaks."""
    k = str(kind or "").strip().lower()
    return k if k in ROOM_KINDS else "project"


@dataclass
class Room:
    cid: str
    name: str
    is_thread: bool
    parent_id: str | None = None
    cwd: Path | None = None  # None -> harness.toml instance.default_workspace
    kind: str = "project"  # "project" | "global" (legacy values are normalized to "project")
    project_name: str = ""  # "" -> harness.toml instance.default_project
    domain: str | None = None  # ownership domain (threads inherit the parent's)

    def __post_init__(self) -> None:
        self.kind = normalize_kind(self.kind)
        if self.cwd is None or not self.project_name:
            inst = load_config().instance
            if self.cwd is None:
                self.cwd = inst.global_workspace if self.kind == "global" else inst.default_workspace
            if not self.project_name:
                self.project_name = "global" if self.kind == "global" else inst.default_project
        self.cwd = Path(self.cwd)


def room_domain(room: Room, data: dict[str, Any] | None = None) -> str | None:
    if room.domain:
        return room.domain
    return resolve_domain(room.cid, room.parent_id, data if data is not None else load_ownership())


def room_env(room: Room) -> dict[str, str]:
    """Env passed to agy (read by agy_hook / bg-task / ops-lock / ops-req)."""
    return {
        "DEVBRIDGE_CHANNEL_ID": room.cid,
        "DEVBRIDGE_CHANNEL_NAME": room.name,
        "DEVBRIDGE_PARENT_CHANNEL_ID": room.parent_id or "",
        "DEVBRIDGE_DOMAIN": room_domain(room) or "",
    }


BG_TASK_GUIDANCE = (
    "重い実装・調査・並列検証など数分以上かかる作業は、チャットを長時間ロックせず "
    "`bg-task run --title \"<タスク名>\" -- <コマンド>`（または `bg-task run --title \"<タスク名>\" --worker auto --prompt \"<指示>\"`）"
    "でバックグラウンドジョブとして起動し、すぐチャットに戻ること。"
    "裏ジョブの進行状況と完了結果は自動的にこの会話へ共有され、完了時には Discord にも通知される。"
)


POLICY_NORMAL = (
    "[devbridge 運用ルール] サブエージェント/スウォームは使用禁止（フックで拒否される）。"
    "数分以上かかる実装・調査・検証は自分で抱え込まず "
    "`bg-task run --title \"<名前>\" --worker auto --prompt \"<指示>\"` で ai-worker（Claude Max/Pro 等）に委任し、"
    "あなたは方針決め・指示・結果確認・要約に徹すること。会話履歴が長いほど毎回の消費が増えるので、返答は簡潔に。"
)
POLICY_ECO = (
    "[devbridge 省エネモード] Neon の残量が少ない（{detail}）。今回は応答のみ："
    "手元の情報と読み取りで答えられる範囲で簡潔に答え、編集・実行が必要な作業は ai-worker に委任すること"
    "（それ以外のツールはフックで拒否される）。"
)


def build_fallback_preamble(room: Room) -> str:
    """Preamble for the fallback CLI acting on behalf of the primary agent while its quota is exhausted."""
    base = build_system_preamble(room).replace(f"（{agent_label()}）", "（フォールバック CLI による代行）")
    return (
        base
        + "\n補足: 現在は主エージェントの利用枠が尽きているため、あなたが一時的に代行している。"
        "フォールバック枠は ai-worker 等と共有なので、必要以上に長い作業は避けること。\n"
    )


MARKDOWN_101 = (
    "Discord Markdown 101: 見出しは `#`〜`###` のみ（`####` 以下や `---` 水平線は使わない）、"
    "表は作らず箇条書き、固定幅が必要なら ```text ブロック（1 行 48 桁以内）、ファイルパスはバッククォート。"
)


def build_ownership_preamble(room: Room, data: dict[str, Any] | None = None) -> str:
    """Rust-style ownership rules for this room (domain, writable paths, &T / ops-req)."""
    data = data if data is not None else load_ownership()
    dom = room_domain(room, data)
    dinfo = (data.get("domains") or {}).get(dom or "") or {}
    protected = [str(p) for p in ((data.get("owner_only") or {}).get("protected_paths") or [])]
    protected_txt = ", ".join(f"`{p}`" for p in protected[:6]) or "なし"
    own = ", ".join(f"`{p}`" for p in writable_paths(dom, data)) or "なし"
    tags = ", ".join(dinfo.get("owned_domains") or []) or "-"
    if dinfo.get("can_borrow_mut"):
        borrow = (
            "あなたは `global`（`&mut` 借用可）。他ドメインのパスも編集できるが、`ops-lock` 保持中の箇所は不可。"
            "他ドメインのファイルを編集する前に `ops-lock acquire <path> --reason \"...\"` を取り、終わったら `release` すること。"
            f"オーナー専用領域（{protected_txt}）は明示指示とオーナー承認（`!approve`）がある時だけ触れること。"
        )
    else:
        borrow = (
            "自ドメイン外のパスは `&T`（読み取り専用）。書き込み・`sudo`・`systemctl restart` 等はフックで拒否される。"
            "他ドメインや共通基盤の変更・障害報告は `ops-req submit --to <ドメイン> --kind incident|change --code <識別子> --severity low|normal|high --title \"<要点>\" --data '{...}'` で構造化イベントとして記録すること（敬語の依頼文は書かない）。"
        )
    return (
        "[所有権ルール（devbridge borrow-checker）]\n"
        f"- 所有ドメイン: `{dom or '未登録'}`（担当: {tags}）\n"
        f"- 書き込み可: {own} と `/tmp/`\n"
        f"- {borrow}\n"
        "- 共通機能（bg-task / ai-worker / ダッシュボード / クォータ監視 / Discord レイアウト）は `global` が唯一の実装。"
        "各プロジェクトで重複実装しないこと。\n"
        "- 共有資源を長時間変更する時は `ops-lock acquire` で排他し、`ops-lock list` で他の作業と衝突しないか確認すること。\n"
        f"- {MARKDOWN_101}\n"
    )


def build_system_preamble(room: Room) -> str:
    """Return room-appropriate system preamble (global vs project) + ownership rules."""
    return _base_preamble(room) + "\n" + build_ownership_preamble(room)


DEFAULT_SAFETY_RULE = (
    "オーナーの明示指示なく既存サービスの停止・再起動・ポート変更、"
    "`.env` や認証情報・顧客データ等の機密情報の公開を行わないこと。"
)


def _safety_rule(cfg: HarnessConfig) -> str:
    rule = cfg.instance.resolved_safety_rules().strip()
    return rule or DEFAULT_SAFETY_RULE


def _base_preamble(room: Room, cfg: HarnessConfig | None = None) -> str:
    cfg = cfg or load_config()
    label = agent_label(cfg)
    inst = cfg.instance
    safety = _safety_rule(cfg).replace("\n", "\n   ")
    style = (
        "返答はそのまま Discord に投稿される。日本語で要点から簡潔に書くこと（絵文字の多用や過剰な装飾は避け、"
        "余白のある落ち着いた構成にすること）。ファイルパスは `file://` リンクにせずバッククォートで書くこと。"
    )
    if room.kind == "global":
        return (
            f"あなたは `{inst.name}` インスタンスの横断開発・運用エージェント（{label}）です。\n"
            f"現在の作業ディレクトリ: `{room.cwd}`\n"
            "オーナーはスマホの Discord（#global）からあなたに指示を出しています。\n\n"
            "必須ルール:\n"
            f"1. 安全ルール: {safety}\n"
            "2. 複数プロジェクトの調査・コード編集・スクリプト実行・サーバ確認など幅広く対応できる。\n"
            f"3. {style}\n"
            "4. 画像やグラフを添付したいときは、返答本文に `[ATTACH: パス]` を含めること。\n"
            f"5. {BG_TASK_GUIDANCE}\n"
        )
    return (
        f"あなたはプロジェクト `{room.project_name}` の開発・運用エージェント（{label}）です。\n"
        f"作業ディレクトリ: `{room.cwd}`\n"
        "オーナーはスマホの Discord からあなたに指示を出しています。\n\n"
        "必須ルール:\n"
        f"1. 安全ルール: {safety}\n"
        "2. 作業ディレクトリに `AGENTS.md` 等があればその方針にも従い、変更後はテストや構文確認を行うこと。\n"
        f"3. {style}\n"
        "4. 画像やグラフを添付したいときは、返答本文に `[ATTACH: 相対パス]` を含めること。\n"
        f"5. {BG_TASK_GUIDANCE}\n"
    )


# State-changing commands: re-checked against DISCORD_OWNER_ID inside `_handle_builtin`.
OWNER_ONLY_COMMANDS = frozenset({
    "!approve", "!deny", "!revoke", "!loop", "!deploy", "!restart", "!stop", "!abort",
})

HELP_TEXT = (
    "## devbridge コマンド\n"
    "### 会話・スレッド\n"
    "- `!b <名前> [指示]` スレッド分岐\n"
    "- `!branches` 開いているスレッド\n"
    "- `!merge [メモ]` / `!archive` 合流・保管\n"
    "- `!p list|add|rm` ワークスペース\n"
    "### 作業ループ\n"
    "- `!loop start <並列数> <目標>` 開始\n"
    "- `!loop add <id> <指示>` タスク追加\n"
    "- `!loop status [id]` / `!loops` 状態\n"
    "- `!loop pause|resume|stop|done <id>`\n"
    "- `!loop target <id> <n>` 並列数変更\n"
    "- `!jobs [all]` 裏ジョブ一覧\n"
    "### 承認・監査（オーナー専用）\n"
    "- `!approve <REQ> [ttl=30m] [uses=1]`\n"
    "- `!deny <REQ> [理由]`\n"
    "- `!revoke <AP-ID>` 承認取消\n"
    "- `!approvals` 有効な承認一覧\n"
    "- `!audit [24h]` 監査サマリ\n"
    "### 状態・運用\n"
    "- `!req [all]` · `!owner` · `!locks`\n"
    "- `!peek [room]` · `!abort <room|job>`\n"
    "- `!status` · `!usage` · `!mode` · `!model`\n"
    "- `!reset` · `!deploy` · `!logs` · `!restart`"
)

LOOP_FALLBACK_HELP = "使い方: `!loop help`"

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$", re.IGNORECASE)
_UNIT_SEC = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str, *, default_unit: str = "s") -> int | None:
    """`30m` / `2h` / `90s` / `1d` / `1800` -> seconds (None if malformed or <= 0)."""
    m = _DURATION_RE.match(str(text or "").strip())
    if not m:
        return None
    unit = (m.group(2) or default_unit).lower()
    sec = int(float(m.group(1)) * _UNIT_SEC[unit])
    return sec if sec > 0 else None


def parse_hours(text: str) -> float | None:
    """`!audit` window: `24h` / `7d` / `48` (bare = hours). 1..720h, else None."""
    sec = parse_duration(text, default_unit="h")
    if sec is None:
        return None
    hours = sec / 3600
    return hours if 1 <= hours <= 720 else None


def verification_command(cfg: HarnessConfig, *keys: str | None) -> str | None:
    """harness.toml `[verification.commands]` entry for the first matching key, as a shell string."""
    for key in keys:
        if key and cfg.verification.commands.get(key):
            return shlex.join(cfg.verification.commands[key])
    return None


def deploy_script(room: Room) -> Path | None:
    """`DEVBRIDGE_DEPLOY_SCRIPT`, else `<room cwd>/scripts/deploy.{sh,ps1}`."""
    raw = os.environ.get("DEVBRIDGE_DEPLOY_SCRIPT", "").strip()
    cands = [Path(raw).expanduser()] if raw else []
    suffix = ".ps1" if os.name == "nt" else ".sh"
    cands.append(Path(room.cwd or ROOT) / "scripts" / f"deploy{suffix}")
    return next((c for c in cands if c.is_file()), None)


def parse_branch_command(text: str) -> tuple[str, str] | None:
    """Parse `!branch <name> [initial prompt]` or `!b <name> [initial prompt]`."""
    stripped = text.strip()
    m = re.match(r"^!(?:branch|b)\s+(\S+)(?:\s+([\s\S]+))?$", stripped, re.IGNORECASE)
    if not m:
        return None
    raw_name = m.group(1).strip()
    initial = (m.group(2) or "").strip()
    # Normalize branch thread title cleanly
    branch_title = raw_name
    return branch_title[:95], initial


def _src_mtimes() -> dict[str, float]:
    out: dict[str, float] = {}
    for p in sorted((ROOT / "devbridge").glob("*.py")):
        try:
            out[p.name] = p.stat().st_mtime
        except OSError:
            pass
    return out


def _verify_devbridge_syntax() -> str | None:
    for p in sorted((ROOT / "devbridge").glob("*.py")):
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as exc:
            return str(exc)
    return None


def sanitize_discord_markdown(text: str) -> str:
    """Make agent output render cleanly in Discord (outside fenced code blocks only):

    - `[label](file://...)` / ftp / sidecar links -> inline code; bare `file:///x` -> `` `/x` ``
    - H4-H6 headings (`#### x`) -> `**x**` (Discord renders only #..###)
    - standalone horizontal rules (`---`, `***`, `___`) -> blank line
    """

    def _repl(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        if label.startswith("`") and label.endswith("`") and len(label) >= 2:
            return label
        return f"`{label}`"

    def _heading(m: re.Match[str]) -> str:
        title = m.group(1).strip().strip("*").strip()
        return f"**{title}**" if title else ""

    # Preserve fenced code blocks untouched
    parts = re.split(r"(```[\s\S]*?```)", text)
    for i in range(0, len(parts), 2):
        seg = NON_WEB_MD_LINK_RE.sub(_repl, parts[i])
        seg = BARE_FILE_URL_RE.sub(lambda m: f"`{m.group(1)}`", seg)
        seg = DEEP_HEADING_RE.sub(_heading, seg)
        seg = HRULE_RE.sub("", seg)
        parts[i] = seg
    out = "".join(parts)
    return re.sub(r"\n{4,}", "\n\n\n", out)


def extract_attachments(text: str, base_dir: Path | None = None) -> tuple[str, list[Path]]:
    """Extract `[ATTACH: relative/path]` directives safely restricted inside base_dir."""
    files: list[Path] = []
    base = (base_dir or ROOT).resolve()
    root_resolved = base

    def _repl(m: re.Match[str]) -> str:
        raw = m.group(1).strip().strip("`\"'")
        p = Path(raw).expanduser()
        cand = (p if p.is_absolute() else (base / p)).resolve()
        try:
            cand.relative_to(root_resolved)
        except ValueError:
            return ""
        if cand.exists() and cand.is_file() and cand.name != ".env":
            files.append(cand)
        return ""

    cleaned = ATTACH_RE.sub(_repl, text).strip()
    return cleaned, files


def _run_short(cmd: list[str], timeout: int = 30, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(ROOT),
            env=env,
            creationflags=NO_WINDOW,
        )
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as exc:
        return 1, str(exc)


class DevBridge:
    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.token = env.get("DISCORD_BOT_TOKEN", "").strip()
        self.guild_id = env.get("DISCORD_GUILD_ID", "").strip()
        self.dev_channel_id = env.get("DISCORD_DEV_CHANNEL_ID", "").strip()
        self.owner_id = env.get("DISCORD_OWNER_ID", "").strip()
        self.default_model = env.get("AGY_MODEL", "").strip() or DEFAULT_MODEL
        self.agy_exe = env.get("AGY_EXE", "").strip() or None
        self.timeout_min = int(env.get("AGY_TIMEOUT_MIN", "0") or "0")
        self.th = Thresholds.from_env(env)
        self.fallback_model = env.get("FALLBACK_CLAUDE_MODEL", "sonnet").strip() or None
        self._agy_models: list[str] = []

        if not all([self.token, self.guild_id, self.dev_channel_id, self.owner_id]):
            raise RuntimeError(
                "`.env` の必須設定が不足しています: "
                "DISCORD_BOT_TOKEN, DISCORD_GUILD_ID, DISCORD_DEV_CHANNEL_ID, DISCORD_OWNER_ID"
            )

        self.cfg: HarnessConfig = load_config()
        self.discord = DiscordClient(self.token)
        self.layout: dict[str, Any] = load_layout()
        self.loops = LoopEngine()
        self.loop_tick_interval = max(5.0, float(self.cfg.loop.reconcile_interval_sec or 60))
        self.last_loop_tick = 0.0
        self.loop_tick_lock = threading.Lock()  # held while a tick runs -> ticks never overlap
        self.loop_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loop")
        self.started_at = time.time()
        self.boot_mtimes = _src_mtimes()
        self.state_lock = threading.RLock()
        self.active_lock = threading.Lock()
        self.active_rooms: dict[str, dict[str, Any]] = {}
        self.wake_event = threading.Event()
        self.restart_requested = threading.Event()
        self.stop_requested = threading.Event()
        self.last_dash_update = 0.0
        self.dash_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="room")

    def load_state(self) -> dict[str, Any]:
        with self.state_lock:
            st = read_json(STATE_FILE, {})
            st.setdefault("seen", {})
            st.setdefault("conversations", {})
            st.setdefault("pending_merges", {})
            st.setdefault("model", self.default_model)
            st.setdefault("conv_meta", {})
            st.setdefault("engine", {})
            st.setdefault("claude_sessions", {})
            st.setdefault("claude_cooldowns", {})
            st.setdefault("quota_block", {})
            st.setdefault("pending_delivery", {})
            st.setdefault("pending_reloads", [])
            return st

    def update_state(self, fn) -> dict[str, Any]:
        with self.state_lock:
            st = self.load_state()
            fn(st)
            atomic_json(STATE_FILE, st)
            return st

    def current_status(self) -> tuple[str, str]:
        with self.active_lock:
            rooms = list(self.active_rooms.values())
        if rooms:
            names = " / ".join(r["where"] for r in rooms)
            mins = int((time.time() - min(r["since"] for r in rooms)) // 60)
            suffix = f" ({mins}分)" if mins else ""
            return "online", f"作業中: {names}{suffix}"
        return "idle", f"待機中 ({socket.gethostname()})"

    def _is_owner(self, msg: dict[str, Any] | None) -> bool:
        if not msg:
            return False
        author = msg.get("author") or {}
        if author.get("bot"):
            return False
        return str(author.get("id") or "") == self.owner_id

    def load_projects(self) -> dict[str, dict[str, str]]:
        with self.state_lock:
            data = read_json(PROJECTS_FILE, {})
            return data if isinstance(data, dict) else {}

    def save_projects(self, projects: dict[str, dict[str, str]]) -> None:
        with self.state_lock:
            atomic_json(PROJECTS_FILE, projects)

    def _base_channels(self) -> list[Room]:
        channels = self.layout.get("channels") or {}
        inst = self.cfg.instance
        rooms = [
            Room(
                cid=self.dev_channel_id,
                name="#main",
                is_thread=False,
                cwd=inst.default_workspace,
                kind="project",
                project_name=inst.default_project,
            )
        ]
        sandbox_cid = channels.get("sandbox")
        if sandbox_cid and str(sandbox_cid) != self.dev_channel_id:
            rooms.append(
                Room(
                    cid=str(sandbox_cid),
                    name="#sandbox",
                    is_thread=False,
                    cwd=inst.default_workspace,
                    kind="project",
                    project_name=inst.default_project,
                )
            )
        global_cid = channels.get("global")
        if global_cid and str(global_cid) not in {r.cid for r in rooms}:
            rooms.append(
                Room(
                    cid=str(global_cid),
                    name="#global",
                    is_thread=False,
                    cwd=inst.global_workspace,
                    kind="global",
                    project_name="global",
                )
            )
        seen_cids = {r.cid for r in rooms}
        for cid, info in self.load_projects().items():
            cid_s = str(cid)
            if cid_s in seen_cids:
                continue
            pname = str(info.get("name") or cid_s)
            pcwd = Path(str(info.get("cwd") or inst.global_workspace)).expanduser()
            rooms.append(
                Room(
                    cid=cid_s,
                    name=f"#{pname}",
                    is_thread=False,
                    cwd=pcwd,
                    kind=normalize_kind(info.get("kind")),
                    project_name=pname,
                )
            )
            seen_cids.add(cid_s)
        own = load_ownership()
        for r in rooms:
            r.domain = resolve_domain(r.cid, None, own)
        return rooms

    def _collect_rooms(self) -> list[Room]:
        base = self._base_channels()
        rooms = list(base)
        parent_map = {r.cid: r for r in base}
        try:
            threads = self.discord.get_active_threads(self.guild_id, set(parent_map.keys()))
            for t in threads:
                pid = str(t.get("parent_id") or self.dev_channel_id)
                parent = parent_map.get(pid) or base[0]
                rooms.append(
                    Room(
                        cid=str(t["id"]),
                        name=str(t.get("name") or t["id"]),
                        is_thread=True,
                        parent_id=pid,
                        cwd=parent.cwd,
                        kind=parent.kind,
                        project_name=parent.project_name,
                        domain=parent.domain if pid in parent_map else None,
                    )
                )
        except Exception as exc:
            log(f"Failed to list active threads: {exc}")
        return rooms

    def _cmd_project(self, args: list[str]) -> str:
        projects = self.load_projects()
        sub = args[0].lower() if args else "list"

        if sub in ("list", "ls"):
            lines = ["**Workspaces**"]
            for r in self._base_channels():
                lines.append(f"- <#{r.cid}> (`{r.project_name}`) — `{r.cwd}`")
            lines.append("")
            lines.append("追加: `!p add <名前> [ディレクトリパス | git URL]` / 解除: `!p rm <名前>`")
            return "\n".join(lines)

        if sub == "add":
            if len(args) < 2:
                return "使い方: `!p add <名前> [ディレクトリパス | git URL]`\n例: `!p add my-app ~/projects/my-app`"
            raw_name = args[1].strip().lower()
            safe_name = re.sub(r"[^a-z0-9_-]+", "-", raw_name).strip("-")
            if not safe_name:
                return "プロジェクト名は英数字・`-`・`_` で指定してください。"
            target_arg = args[2].strip() if len(args) >= 3 else ""
            if not target_arg:
                cwd = DEFAULT_PROJECTS_DIR / safe_name
                cwd.mkdir(parents=True, exist_ok=True)
            elif target_arg.startswith(("http://", "https://", "git@", "ssh://")):
                cwd = DEFAULT_PROJECTS_DIR / safe_name
                if not cwd.exists():
                    DEFAULT_PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
                    rc, out = _run_short(["git", "clone", target_arg, str(cwd)], timeout=180)
                    if rc != 0:
                        return f"`git clone` failed (rc={rc}):\n```\n{out[-1000:]}\n```"
            else:
                cwd = Path(target_arg).expanduser()
                cwd.mkdir(parents=True, exist_ok=True)

            ws_cat_id = (self.layout.get("categories") or {}).get("workspace")
            ch_name = safe_name
            existing_cid: str | None = None
            for cid, info in projects.items():
                if info.get("name") == safe_name:
                    existing_cid = cid
                    break
            if not existing_cid:
                guild_channels = self.discord.list_guild_channels(self.guild_id)
                for ch in guild_channels:
                    if ch.get("type") == 0 and ch.get("name") == ch_name:
                        existing_cid = str(ch["id"])
                        break
            if existing_cid:
                cid = existing_cid
            else:
                payload: dict[str, Any] = {
                    "name": ch_name,
                    "type": 0,
                    "topic": f"PJ `{safe_name}` 専用チャンネル (cwd: {cwd})。`!b <名前> <指示>` でスレッド分岐も可。",
                }
                if ws_cat_id:
                    payload["parent_id"] = ws_cat_id
                created = self.discord.create_guild_channel(self.guild_id, payload)
                cid = str(created["id"])

            projects[cid] = {"name": safe_name, "cwd": str(cwd)}
            self.save_projects(projects)
            try:
                dom, note = register_project(safe_name, cid, cwd)
                own_line = f"\n-# ownership: `{dom}`（{note}）"
            except Exception as exc:
                log(f"ownership sync (add) failed: {exc}")
                own_line = "\n-# ownership 同期に失敗しました（`!owner` で確認）"
            return f"Added `{safe_name}` → <#{cid}> (`{cwd}`){own_line}"

        if sub in ("rm", "remove", "del", "delete"):
            if len(args) < 2:
                return "使い方: `!p rm <名前>`"
            target = args[1].strip().lower()
            hit_cid = next((cid for cid, info in projects.items() if str(info.get("name", "")).lower() == target), None)
            if not hit_cid:
                return f"`{target}` は未登録です。`!p list` で確認してください。"
            removed = projects.pop(hit_cid)
            self.save_projects(projects)
            try:
                dom = unregister_project(hit_cid)
                own_line = f"\n-# ownership: `{dom}` から解除" if dom else ""
            except Exception as exc:
                log(f"ownership sync (rm) failed: {exc}")
                own_line = "\n-# ownership 同期に失敗しました（`!owner` で確認）"
            return f"Removed `{removed.get('name')}` (channel and `{removed.get('cwd')}` kept).{own_line}"

        return "使い方: `!p list` / `!p add <名前> [パス | git URL]` / `!p rm <名前>`"

    def _git_and_service_summary(self, room: Room) -> tuple[str, str, str, str]:
        """(git head, dirty text, default service name, its state) for `!status`."""
        _, head = _run_short(["git", "-C", str(room.cwd), "log", "-1", "--oneline"])
        _, dirty = _run_short(["git", "-C", str(room.cwd), "status", "--short"])
        if "not a git repository" in (head or ""):
            head, dirty = "", ""
        dirty_text = f"未コミット {len(dirty.splitlines())} 件" if dirty else "clean"
        svc = self.cfg.instance.default_service
        state = ""
        if svc:
            if os.name == "nt":
                state = "N/A"
            else:
                state = service_states(((svc, svc),)).get(svc, "unknown")
        return head or "-", dirty_text, svc, state

    def _active_threads(self) -> list[dict[str, Any]]:
        parent_ids = {r.cid for r in self._base_channels()}
        try:
            return self.discord.get_active_threads(self.guild_id, parent_ids)
        except Exception:
            return []

    def build_status_boards(self, *, allow_network: bool = True, threads: list[dict[str, Any]] | None = None) -> tuple[str, str]:
        """Render Board 1 (<INSTANCE> STATUS) and Board 2 (AI QUOTA & LINEAR PACE)."""
        st = self.load_state()
        mode = st.get("last_mode") or read_json(STATE_DIR / "neon-mode.json", {}).get("mode") or "normal"
        mode_label = MODE_LABEL.get(mode, mode)
        _, busy = self.current_status()
        if allow_network:
            get_usage_data(self.agy_exe, max_age_sec=900.0)  # refresh Neon cache when stale
        cfg = load_config()
        spec = status_services(cfg)
        board1 = build_system_board(
            host=host_info(),
            model=st.get("model") or self.default_model,
            mode_label=mode_label,
            busy=busy,
            services=service_states(spec),
            jobs=list_jobs(limit=200),
            requests=list_requests(),
            locks=list_locks(),
            threads=self._active_threads() if threads is None else threads,
            loops=self._safe(lambda: self.loops.list_loops(), []),
            approvals=self._safe(lambda: list_approvals(active_only=True), []),
            audit=self._safe(lambda: summarize_audit(24), None),
            service_spec=spec,
            title=cfg.instance.name,
        )
        board2 = build_quota_board(allow_network=allow_network, thresholds=self.th, neon_mode=mode_label)
        return board1, board2

    @staticmethod
    def _safe(fn, default):
        try:
            return fn()
        except Exception as exc:
            log(f"dashboard section failed: {exc!r}")
            return default

    def refresh_dashboard(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_dash_update < DASHBOARD_REFRESH_SEC:
            return
        self.last_dash_update = now
        if not self.layout:
            return
        # Serialize: room threads refresh concurrently and must not double-post a missing board
        if not self.dash_lock.acquire(timeout=1.0 if not force else 30.0):
            return
        try:
            board1, board2 = self.build_status_boards()
            self.layout = update_status_boards(self.discord, self.layout, board1, board2)
        except Exception as exc:
            log(f"Dashboard update failed: {exc!r}")
        finally:
            self.dash_lock.release()

    # ------------------------------------------------------------ quota guard

    def _neon_mode(self, model: str) -> tuple[str, str, str]:
        """Return (mode, quota group, detail) for the model's agy quota group."""
        group = quota_group_for_model(model)
        st = self.load_state()
        blocked_until = float((st.get("quota_block") or {}).get(group) or 0)
        usage = get_usage_data(self.agy_exe, max_age_sec=300.0)
        mode = decide_mode(usage, group, self.th, exhausted_until=blocked_until)
        r5, r1w = group_remaining(usage, group)
        parts = []
        if r5 is not None:
            parts.append(f"5h {r5:.0f}%")
        if r1w is not None:
            parts.append(f"1w {r1w:.0f}%")
        if blocked_until > time.time():
            parts.append(f"429 解除 {datetime.fromtimestamp(blocked_until):%H:%M}")
        return mode, group, " / ".join(parts) or "残量不明"

    def _announce_mode(self, room: Room, mode: str, detail: str) -> None:
        st = self.load_state()
        prev = st.get("last_mode") or "normal"
        if prev == mode:
            return
        self.update_state(lambda s: s.__setitem__("last_mode", mode))
        msg = f"-# Neon モード: {MODE_LABEL.get(prev, prev)} → **{MODE_LABEL.get(mode, mode)}**（{detail}）"
        log(f"mode change {prev} -> {mode} ({detail})")
        try:
            self.discord.send_message(room.cid, msg)
            post_deploy_log(self.discord, self.layout, msg)
        except Exception as exc:
            log(f"mode announce failed: {exc}")

    def _mode_line(self) -> str:
        st = self.load_state()
        mode = st.get("last_mode") or "normal"
        return (
            f"-# Neon モード: {MODE_LABEL.get(mode, mode)}"
            f"（省エネ: 5h<{self.th.eco_5h:g}% / 1w<{self.th.eco_1w:g}%）"
        )

    def _build_handoff(self, room: Room, reason: str, exclude_ids: set[str] | None = None) -> str:
        """Context carried into a fresh session: recent Discord messages + git log (no LLM call)."""
        exclude_ids = exclude_ids or set()
        lines = [f"[引き継ぎコンテキスト（{reason}のため新しいセッションで再開）]"]
        try:
            recent = self.discord.get_messages(room.cid, limit=15)
            snippet = []
            for m in recent:
                if str(m.get("id")) in exclude_ids:
                    continue
                txt = (m.get("content") or "").strip()
                if not txt or txt.startswith(("-# ", "Error:")):
                    continue
                role = "Bot" if (m.get("author") or {}).get("bot") else "Owner"
                snippet.append(f"- {role}: {txt[:400].replace(chr(10), ' ')}")
            if snippet:
                lines.append("■ このチャンネルの直近の会話（古い順）:\n" + "\n".join(snippet[-10:]))
        except Exception as exc:
            log(f"handoff snapshot failed: {exc}")
        _, git_recent = _run_short(["git", "-C", str(room.cwd), "log", "-3", "--oneline"])
        if git_recent and "not a git repository" not in git_recent:
            lines.append(f"■ 直近の Git コミット（{room.cwd}）:\n{git_recent}")
        lines.append("必要な詳細はファイルや `git log` を読んで確認すること。")
        return "\n".join(lines)

    def _list_agy_models(self) -> list[str]:
        if self._agy_models:
            return self._agy_models
        exe = find_agy(self.agy_exe)
        if not exe:
            return []
        rc, out = _run_short([exe, "models"], timeout=60, env=agy_env())
        models = [ln.split("\t", 1)[0].strip() for ln in out.splitlines() if "\t" in ln]
        if rc == 0 and models:
            self._agy_models = models
        return models

    def _build_parent_snapshot(self, parent_cid: str, starter_msg_id: str | None = None, cwd: Path | None = None) -> str:
        """Capture recent parent messages so a newly branched thread inherits clean context."""
        lines: list[str] = ["[親チャンネルからのブランチ引き継ぎコンテキスト]"]
        if starter_msg_id:
            starter = self.discord.get_message(parent_cid, starter_msg_id)
            if starter and (starter.get("content") or "").strip():
                who = (starter.get("author") or {}).get("username") or "user"
                lines.append(f"■ 分岐元の起点メッセージ ({who}):\n{starter['content'][:600]}")
        try:
            recent = self.discord.get_messages(parent_cid, limit=8)
            snippet_lines = []
            for m in recent[-6:]:
                txt = (m.get("content") or "").strip()
                if not txt:
                    continue
                role = "Bot" if (m.get("author") or {}).get("bot") else "Owner"
                snippet_lines.append(f"- {role}: {txt[:260].replace(chr(10), ' ')}")
            if snippet_lines:
                lines.append("■ 直近の親チャンネル会話:\n" + "\n".join(snippet_lines))
        except Exception:
            pass
        _, git_recent = _run_short(["git", "-C", str(cwd or self.cfg.instance.default_workspace), "log", "-3", "--oneline"])
        if git_recent and "not a git repository" not in git_recent:
            lines.append(f"■ 直近の Git コミット:\n{git_recent}")
        return "\n".join(lines)

    def _cmd_branch(self, room: Room, text: str) -> str | None:
        parsed = parse_branch_command(text)
        if not parsed:
            return None
        title, initial_prompt = parsed
        target_parent = room.parent_id if room.is_thread and room.parent_id else room.cid
        try:
            thread = self.discord.create_thread(target_parent, title, auto_archive_duration=10080)
        except Exception as exc:
            return f"Thread creation failed: `{exc}`"

        tid = str(thread["id"])
        self.discord.send_message(room.cid, f"Thread → <#{tid}>")

        # Mark thread seen so poll_once won't double-process our seed post
        seed_text = f"-# Branched from <#{target_parent}> · `{room.cwd}`"
        sent = self.discord.send_message(tid, seed_text)
        if sent:
            last_id = str(sent[-1]["id"])
            self.update_state(lambda s, _t=tid, _lid=last_id: s["seen"].__setitem__(_t, _lid))

        self.refresh_dashboard(force=True)

        if initial_prompt:
            # Inherit parent workspace cwd, kind, and project_name!
            branch_room = Room(
                cid=tid,
                name=title,
                is_thread=True,
                parent_id=target_parent,
                cwd=room.cwd,
                kind=room.kind,
                project_name=room.project_name,
                domain=room.domain,
            )
            synthetic = [{"id": f"branch-{int(time.time())}", "content": initial_prompt, "attachments": []}]
            with self.active_lock:
                self.active_rooms[tid] = {"where": title, "since": time.time()}
            self.pool.submit(self._process_room, branch_room, synthetic)
        return ""  # Already replied

    def _cmd_merge(self, room: Room, extra_note: str) -> str | None:
        if not room.is_thread:
            return "`!merge` はスレッド内でのみ使えます。"
        parent_cid = room.parent_id or self.dev_channel_id
        st = self.load_state()
        conv_id = st["conversations"].get(room.cid)
        model = st.get("model") or self.default_model

        merge_prompt = (
            "このスレッドの作業を完了し、親チャンネルへ要約を合流します。\n"
            "成果・変更ファイル・決定事項・残タスクがあれば、日本語の箇条書き 3〜5 行で簡潔にまとめてください（絵文字なし）。"
        )
        if extra_note:
            merge_prompt += f"\n補足メモ: {extra_note}"

        self.discord.send_message(room.cid, "-# Merging summary to parent...")
        mode, _, _ = self._neon_mode(model)
        if mode == "normal" and conv_id and (st.get("engine") or {}).get(room.cid) != "claude":
            res = run_agy(
                prompt=merge_prompt,
                conversation_id=conv_id,
                model=model,
                cwd=room.cwd,
                timeout_min=10,
                agy_exe=self.agy_exe,
                extra_env=room_env(room),
            )
            summary = (res.text or extra_note or "完了").strip()
        else:
            # Eco/exhausted (or no agy session): no LLM call, use the note or the last bot reply.
            last_bot = ""
            try:
                for m in reversed(self.discord.get_messages(room.cid, limit=15)):
                    txt = (m.get("content") or "").strip()
                    if (m.get("author") or {}).get("bot") and txt and not txt.startswith("-# "):
                        last_bot = txt[:600]
                        break
            except Exception:
                pass
            summary = (extra_note or last_bot or "完了").strip()
            if mode != "normal":
                summary += "\n-# 省エネのため自動要約なし（メモ/最後の返答を転記）"
        parent_msg = f"**Merged** `{room.name}` (<#{room.cid}>)\n\n{summary}"
        self.discord.send_message(parent_cid, parent_msg)
        post_deploy_log(self.discord, self.layout, parent_msg)

        def _record_merge(s):
            merges = s.setdefault("pending_merges", {}).setdefault(parent_cid, [])
            merges.append(f"[{room.name}] {summary[:600]}")
            s["pending_merges"][parent_cid] = merges[-5:]

        self.update_state(_record_merge)
        self.discord.send_message(room.cid, f"-# Merged to <#{parent_cid}>. Archiving thread.")
        try:
            self.discord.archive_thread(room.cid)
        except Exception as exc:
            log(f"Archive thread failed ({room.cid}): {exc}")
        self.refresh_dashboard(force=True)
        return ""

    def _handle_builtin(self, room: Room, text: str, msg: dict[str, Any] | None = None) -> str | None:
        """Built-in `!` commands. `msg` is the originating Discord message: commands that
        change state (approval gate, loops, deploy, restart, stop) are re-checked against
        the owner id here, independently of the poll-time filter."""
        stripped = text.strip()
        if not stripped.startswith("!"):
            return None
        parts = stripped.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in OWNER_ONLY_COMMANDS and not self._is_owner(msg):
            log(f"denied non-owner command {cmd} in {room.name}")
            safe_log_event("command", channel_id=room.cid, actor=str(((msg or {}).get("author") or {}).get("id") or "?"),
                           action=cmd, decision="deny", reason="not owner")
            return f"`{cmd}` はオーナー専用コマンドです。"

        if cmd in ("!loop", "!loops"):
            return self._cmd_loop(room, stripped if cmd == "!loop" else "!loop status")

        if cmd == "!approve":
            return self._cmd_approve(args, msg)

        if cmd == "!deny":
            return self._cmd_deny(args, msg)

        if cmd == "!revoke":
            return self._cmd_revoke(args, msg)

        if cmd == "!approvals":
            return format_approvals_summary()

        if cmd == "!audit":
            hours = parse_hours(args[0]) if args else 24.0
            if hours is None:
                return "使い方: `!audit [24h|7d|48]`（1〜720 時間）"
            return format_audit_summary(since_hours=hours)

        if cmd in ("!project", "!p"):
            return self._cmd_project(args)

        if cmd in ("!branch", "!b"):
            return self._cmd_branch(room, stripped) or "Usage: `!b <name> [prompt]`"

        if cmd == "!branches":
            parent_ids = {r.cid for r in self._base_channels()}
            threads = self.discord.get_active_threads(self.guild_id, parent_ids)
            if not threads:
                return "No active threads. Use `!b <name> [prompt]` to start one."
            lines = [f"**Threads** ({len(threads)})"]
            for t in threads:
                tid = str(t["id"])
                busy = "  ·  active" if tid in self.active_rooms else ""
                lines.append(f"- <#{tid}> `{t.get('name')}`{busy}")
            return "\n".join(lines)

        if cmd == "!merge":
            extra = stripped[len(parts[0]):].strip()
            return self._cmd_merge(room, extra)

        if cmd == "!archive":
            if not room.is_thread:
                return "`!archive` はスレッド内でのみ使えます。"
            self.discord.send_message(room.cid, "-# Archiving thread.")
            try:
                self.discord.archive_thread(room.cid)
            except Exception as exc:
                return f"Archive failed: `{exc}`"
            self.refresh_dashboard(force=True)
            return ""

        if cmd == "!help":
            return HELP_TEXT

        if cmd == "!req":
            show_all = bool(args and args[0].lower() == "all")
            return format_requests_summary(include_closed=show_all)

        if cmd in ("!owner", "!owners", "!ownership"):
            return format_ownership_summary()

        if cmd in ("!locks", "!lock"):
            return format_locks_summary()

        if cmd == "!jobs":
            show_all = bool(args and args[0].lower() == "all")
            return format_jobs_list(channel_id=None if show_all else room.cid)

        if cmd == "!peek":
            target_q = args[0].strip().lstrip("#").lower() if args else ""
            with self.active_lock:
                snapshot_items = list(self.active_rooms.items())
            if not snapshot_items:
                return "現在処理中のチャットセッションはありません。\n" + format_jobs_list(channel_id=None, limit=5)
            lines = ["**Active Sessions**"]
            matched = 0
            for cid_k, info in snapshot_items:
                where = str(info.get("where") or cid_k)
                if target_q and target_q not in where.lstrip("#").lower() and target_q != cid_k:
                    continue
                matched += 1
                prog_obj = info.get("progress")
                ph = info.get("proc_holder") or {}
                pid = ph.get("pid")
                if prog_obj is not None:
                    snap = prog_obj.snapshot()
                    em, es = divmod(snap["elapsed_sec"], 60)
                    im, isec = divmod(snap["idle_sec"], 60)
                    recent = " → ".join(snap["recent_tools"][-3:]) or "（なし）"
                    lines.append(
                        f"- **{where}** (`pid={pid or '?'}` / 経過 `{em}m{es:02d}s` / 無音 `{im}m{isec:02d}s` / `{snap['tools']} steps`)\n"
                        f"  現在: {snap['now']}\n"
                        f"  直近: {recent}"
                    )
                else:
                    mins = int((time.time() - float(info.get("since") or time.time())) // 60)
                    lines.append(f"- **{where}** (約 `{mins}分` 経過)")
            if not matched:
                return f"`{target_q}` に一致する稼働中セッションはありません。"
            return "\n".join(lines)

        if cmd == "!abort":
            if not args:
                return "使い方: `!abort <チャンネル名 | job_id>`（例: `!abort main` / `!abort bg-183901-a1b2`）"
            target = args[0].strip()
            if target.startswith("bg-"):
                _, msg = kill_job(target)
                return msg
            q = target.lstrip("#").lower()
            hit_proc = None
            hit_where = ""
            hit_holder = None
            with self.active_lock:
                for cid_k, info in self.active_rooms.items():
                    where = str(info.get("where") or cid_k)
                    if q in where.lstrip("#").lower() or q == cid_k:
                        hit_holder = info.get("proc_holder") or {}
                        hit_proc = hit_holder.get("proc")
                        hit_where = where
                        break
            if hit_proc is None:
                return f"`{target}` に一致する処理中セッションが見つかりません。`!peek` で確認してください。"
            try:
                if hit_holder is not None:
                    hit_holder["aborted"] = True
                hit_proc.terminate()
                return f"`{hit_where}` の処理中セッションへ中断シグナルを送信しました。"
            except Exception as exc:
                return f"`{hit_where}` の中断に失敗しました: `{exc}`"

        if cmd == "!status":
            st = self.load_state()
            head, dirty_text, svc, svc_state = self._git_and_service_summary(room)
            uptime_min = int((time.time() - self.started_at) // 60)
            conv = st["conversations"].get(room.cid) or "（新規）"
            usage_block = self._mode_line() + "\n" + format_usage_bars(get_usage_data(self.agy_exe, max_age_sec=900.0))
            self.refresh_dashboard(force=True)
            extra = f"\n`{head}` ({dirty_text})" if room.kind == "project" else ""
            if svc and room.kind == "project":
                extra += f"  ·  {svc} `{svc_state}`"
            return (
                f"**{socket.gethostname()}**  ·  up {uptime_min}m  ·  `{st.get('model')}`\n"
                f"Room `{room.name}`  ·  domain `{room_domain(room) or '-'}`  ·  `{room.cwd}`  ·  session `{conv}`"
                f"{extra}\n\n"
                f"{usage_block}"
            )

        if cmd == "!usage":
            res = check_usage(self.agy_exe)
            self.refresh_dashboard(force=True)
            return res

        if cmd == "!reset":
            def _reset(s, _c=room.cid):
                for key in ("conversations", "conv_meta", "engine", "claude_sessions"):
                    s.get(key, {}).pop(_c, None)
            self.update_state(_reset)
            return f"Session reset for `{room.name}`."

        if cmd == "!mode":
            st = self.load_state()
            model = st.get("model") or self.default_model
            mode, group, detail = self._neon_mode(model)
            denied = 0
            hook_log = STATE_DIR / "agy-hook.log"
            if hook_log.exists():
                today = datetime.now().strftime("%Y-%m-%d")
                denied = sum(
                    1
                    for ln in hook_log.read_text(encoding="utf-8", errors="replace").splitlines()
                    if today in ln and '"decision": "warn"' not in ln
                )
            return (
                f"**Neon モード: {MODE_LABEL.get(mode, mode)}**（`{model}` / {group}: {detail}）\n"
                f"- 省エネ（応答のみ）: 5h < {self.th.eco_5h:g}% または 1w < {self.th.eco_1w:g}%\n"
                f"- フォールバック（Claude CLI: Max→Pro）: 残り ≤ {self.th.exhausted:g}% または 429\n"
                f"- 会話の自動切り替え: 1回の読込 ≥ {self.th.rotate_tokens // 1000}k tokens / {self.th.rotate_turns} 往復 / モデル系統変更\n"
                f"- サブエージェント: 常に禁止（今日のフック拒否 {denied} 件）"
            )

        if cmd == "!model":
            if not args:
                st = self.load_state()
                return f"現在のモデル: `{st.get('model')}`\n変更例: `!model gemini-4-neon-high`"
            new_model = args[0].strip()
            known = self._list_agy_models()
            if known and new_model not in known:
                neon = ", ".join(f"`{m}`" for m in known if m.startswith("gemini-4-neon"))
                return f"`{new_model}` というモデルはありません。\nNeon: {neon}\n一覧はホストで `agy models`。"
            self.update_state(lambda s: s.__setitem__("model", new_model))
            self.refresh_dashboard(force=True)
            note = ""
            if model_family(new_model) != "gemini":
                note = (
                    "\n-# 注意: agy 内の Claude/GPT は third-party 枠で小さく、すぐ尽きます。"
                    "Neon の枠切れ時は自動で Claude CLI（Max/Pro）に切り替わるので、通常は Neon のままで大丈夫です。"
                )
            return f"Model → `{new_model}`{note}"

        if cmd == "!deploy":
            script = deploy_script(room)
            if script is None:
                return (
                    "デプロイスクリプトが見つかりません。`DEVBRIDGE_DEPLOY_SCRIPT` を設定するか、"
                    "作業ディレクトリに `scripts/deploy.sh` を置いてください。"
                )
            if script.suffix == ".ps1":
                argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
            else:
                argv = ["bash", str(script)]
            rc, out = _run_short(argv, timeout=180)
            status_txt = "OK" if rc == 0 else f"FAILED (exit={rc})"
            msg_txt = f"**Deploy {status_txt}**\n```\n{out[-1500:]}\n```"
            safe_log_event("deploy", channel_id=room.cid, domain=room_domain(room), actor="owner",
                           action="deploy", target=str(script), decision="ok" if rc == 0 else "fail")
            post_deploy_log(self.discord, self.layout, msg_txt)
            self.refresh_dashboard(force=True)
            return msg_txt

        if cmd == "!logs":
            target = args[0].lower() if args else "bridge"
            n = 30
            if len(args) >= 2 and args[1].isdigit():
                n = min(int(args[1]), 100)
            path = LOG_FILE if target == "bridge" else (STATE_DIR / "bot.log")
            if not path.exists():
                return f"ログファイルがまだありません: `{path.name}`"
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
            body = "\n".join(lines)[-1600:]
            return f"**{path.name} (末尾 {len(lines)} 行)**\n```\n{body}\n```"

        if cmd == "!restart":
            err = _verify_devbridge_syntax()
            if err:
                return f"❌ `devbridge/` に構文エラーがあるため再起動を中止しました:\n```\n{err[:1000]}\n```"
            with self.active_lock:
                already = self.restart_requested.is_set()
                if not already:
                    self.restart_requested.set()
            if not already:
                self._announce_reload(
                    room.cid,
                    text="-# Restarting devbridge...",
                    done_text="-# Reloaded devbridge.",
                )
                post_deploy_log(self.discord, self.layout, "Manual restart requested for `devbridge`.")
            return ""

        if cmd == "!stop":
            ensure_state_dir()
            STOP_FILE.write_text(f"stopped via Discord at {datetime.now().isoformat()}\n", encoding="utf-8")
            self.stop_requested.set()
            return "⏹ `.state/bridge.stop` を作成して停止します。再開するには `.state/bridge.stop` を削除してください。"

        return None

    # ------------------------------------------------------------ loops

    def _loop_opts(self, room: Room) -> dict[str, Any]:
        """Loop defaults from harness.toml `[loop]` / `[verification]` for `!loop new`."""
        cfg = load_config()
        dom = room_domain(room) or ""
        opts: dict[str, Any] = {
            "domain": dom,
            "default_max_retries": max(0, int(cfg.loop.max_retries)),
            "max_consecutive_failures": max(1, int(cfg.loop.circuit_breaker_failures)),
            "stall_timeout_sec": float(cfg.loop.stall_timeout_sec) if cfg.loop.stall_timeout_sec else None,
            "isolate_worktree": bool(cfg.loop.auto_worktree),
        }
        vcmd = verification_command(cfg, dom, room.project_name)
        if vcmd:
            opts["verify_cmd"] = vcmd
        return opts

    def _cmd_loop(self, room: Room, text: str) -> str:
        parsed = parse_loop_command(text)
        max_c = max(1, int(self.cfg.loop.max_concurrency))
        if parsed and not parsed.error:
            n = parsed.args.get("target") if parsed.action == "new" else parsed.args.get("n") if parsed.action == "target" else None
            if n is not None and n > max_c:
                return f"並列数は最大 {max_c} です（harness.toml `[loop].max_concurrency`）。"
        reply = handle_loop_command(
            text, channel_id=room.cid, cwd=str(room.cwd), engine=self.loops, **self._loop_opts(room)
        )
        if parsed and parsed.action not in ("help", "status") and not parsed.error:
            safe_log_event("loop", channel_id=room.cid, domain=room_domain(room), actor="owner",
                           action=parsed.action, target=parsed.loop_id or "", decision="ok",
                           meta={"to": parsed.action})
            self.last_loop_tick = 0.0  # reconcile promptly on the next poll
            self.wake_event.set()
        return reply or LOOP_FALLBACK_HELP

    def run_loop_tick(self) -> list[Any]:
        """One reconcile + dispatch pass over every loop (blocking; runs on `loop_pool`)."""
        if not self.loop_tick_lock.acquire(blocking=False):
            return []
        try:
            plans = self.loops.tick()
            if any(p.events for p in plans):
                self.wake_event.set()  # outbox may have new entries -> deliver promptly
            return plans
        except Exception as exc:
            log(f"loop tick failed: {exc!r}")
            return []
        finally:
            self.last_loop_tick = time.time()
            self.loop_tick_lock.release()

    def schedule_loop_tick(self, *, force: bool = False) -> bool:
        """Non-blocking: queue a loop tick on the dedicated worker when due and none is running."""
        if not force and time.time() - self.last_loop_tick < self.loop_tick_interval:
            return False
        if self.loop_tick_lock.locked():
            return False
        self.last_loop_tick = time.time()
        try:
            self.loop_pool.submit(self.run_loop_tick)
        except RuntimeError:  # pool shut down
            return False
        return True

    # ------------------------------------------------------------ approval gate

    def _notifier(self):
        def _send(channel_id: str, text: str) -> None:
            self.discord.send_message(channel_id, text)

        return _send

    @staticmethod
    def _actor(msg: dict[str, Any] | None) -> str:
        author = (msg or {}).get("author") or {}
        return f"discord:{author.get('id') or 'owner'}"

    def _cmd_approve(self, args: list[str], msg: dict[str, Any] | None) -> str:
        usage = "使い方: `!approve <REQ-ID> [ttl=30m] [uses=1]`"
        if not args:
            return usage
        req_id = args[0].strip().upper()
        if not re.fullmatch(r"REQ-\d{1,6}", req_id):
            return f"依頼 ID の形式が不正です: `{args[0]}`\n{usage}"
        ttl: int = APPROVAL_DEFAULT_TTL
        uses: int | None = None
        for raw in args[1:]:
            key, sep, val = raw.partition("=")
            key = key.lower() if sep else ("ttl" if raw[:1].isdigit() and not raw.isdigit() else "")
            val = val if sep else raw
            if key == "ttl":
                parsed = parse_duration(val)
                if parsed is None or not (APPROVAL_MIN_TTL <= parsed <= APPROVAL_MAX_TTL):
                    return (f"ttl が不正です: `{val}`（{APPROVAL_MIN_TTL}s〜{APPROVAL_MAX_TTL // 3600}h、"
                            "例: `ttl=30m`）")
                ttl = parsed
            elif key == "uses":
                if not val.isdigit() or not (1 <= int(val) <= 1000):
                    return f"uses が不正です: `{val}`（1〜1000）"
                uses = int(val)
            else:
                return f"不明な引数: `{raw}`\n{usage}"
        try:
            req, grant = approve_request(req_id, ttl, max_uses=uses, granted_by=self._actor(msg),
                                         notifier=self._notifier())
        except KeyError:
            return f"`{req_id}` は存在しません。`!req` で確認してください。"
        except (ApprovalError, RuntimeError, ValueError) as exc:
            return f"承認できません: {exc}"
        self.refresh_dashboard(force=True)
        mins = max(1, int(grant.expires_at - grant.created_at) // 60)
        uses_txt = f" · {grant.max_uses}回" if grant.max_uses is not None else ""
        return (
            f"**承認** `{req['id']}` → `{grant.grant_id}`\n"
            f"- `{grant.domain}` · {', '.join(grant.scope_actions)} · {mins}分{uses_txt}\n"
            f"-# 取消: `!revoke {grant.grant_id}`"
        )

    def _cmd_deny(self, args: list[str], msg: dict[str, Any] | None) -> str:
        if not args:
            return "使い方: `!deny <REQ-ID> [理由]`"
        req_id = args[0].strip().upper()
        if not re.fullmatch(r"REQ-\d{1,6}", req_id):
            return f"依頼 ID の形式が不正です: `{args[0]}`"
        reason = " ".join(args[1:]).strip() or "却下"
        try:
            closed = deny_request(req_id, reason, denied_by=self._actor(msg), notifier=self._notifier())
        except KeyError:
            return f"`{req_id}` は存在しません。`!req` で確認してください。"
        except (RuntimeError, ValueError) as exc:
            return f"却下できません: {exc}"
        self.refresh_dashboard(force=True)
        return f"**却下** `{closed['id']}`（{reason[:80]}）"

    def _cmd_revoke(self, args: list[str], msg: dict[str, Any] | None) -> str:
        if not args:
            return "使い方: `!revoke <AP-ID> [理由]`"
        gid = args[0].strip().upper()
        if not re.fullmatch(r"AP-\d{1,6}", gid):
            return f"承認 ID の形式が不正です: `{args[0]}`（例: `AP-001`）"
        reason = " ".join(args[1:]).strip() or "revoked via Discord"
        current = next((g for g in list_approvals(active_only=False) if g.grant_id == gid), None)
        if current is None:
            return f"`{gid}` は存在しません。`!approvals` で確認してください。"
        if current.status != "active":
            return f"`{gid}` は既に `{current.status}` です。"
        grant = revoke_approval(gid, reason=reason, revoked_by=self._actor(msg))
        if grant is None:
            return f"`{gid}` は存在しません。`!approvals` で確認してください。"
        self.refresh_dashboard(force=True)
        return f"**取消** `{gid}`（`{grant.domain}`）"

    def _pending_req_context(self, room: Room, *, fresh_session: bool) -> str:
        """Inject pending ops-req for this room's domain: full list when new, 1 line otherwise."""
        dom = room_domain(room)
        if not dom:
            return ""
        try:
            pending = list_requests(to=dom)
        except Exception as exc:
            log(f"ops-req read failed: {exc}")
            return ""
        ids = sorted(r["id"] for r in pending)
        seen = set(((self.load_state().get("req_seen") or {}).get(room.cid)) or [])
        if not ids:
            if seen:
                self.update_state(lambda s, _c=room.cid: s.setdefault("req_seen", {}).pop(_c, None))
            return ""
        if fresh_session or not set(ids) <= seen:
            self.update_state(lambda s, _c=room.cid, _i=ids: s.setdefault("req_seen", {}).__setitem__(_c, _i))
            return format_pending_for_prompt(dom)
        return f"[ops-req] `{dom}` 宛の未処理通達 {len(ids)} 件（{', '.join(ids[:5])}）。詳細は `ops-req list --to {dom}`。"

    def _format_user_messages(self, room: Room, msgs: list[dict[str, Any]]) -> str:
        blocks = []
        for m in msgs:
            body = (m.get("content") or "").strip()
            att_notes = []
            for att in m.get("attachments") or []:
                fname = re.sub(r"[^A-Za-z0-9._-]", "_", att.get("filename") or "file")
                dest = ATTACH_DIR / f"{m['id']}_{fname}"
                saved = self.discord.download_attachment(att.get("url", ""), dest)
                if saved:
                    att_notes.append(f"`{saved.resolve().as_posix()}`")
                else:
                    att_notes.append(att.get("url", ""))
            if att_notes:
                body += "\n（添付ファイル: " + ", ".join(att_notes) + "）"
            blocks.append(f"[Discord {room.name} / msg_id={m['id']}]\n{body}")
        return "\n\n".join(blocks)

    def _process_room(
        self,
        room: Room,
        msgs: list[dict[str, Any]],
        bg_finished: list[dict[str, Any]] | None = None,
        outbox: list[dict[str, Any]] | None = None,
    ) -> None:
        cid = room.cid
        bg_finished = list(bg_finished or [])
        outbox = list(outbox or [])
        is_bg_notify = bool((bg_finished or outbox) and not msgs)
        try:
            if not is_bg_notify and len(msgs) == 1:
                builtin_reply = self._handle_builtin(room, msgs[0].get("content") or "", msgs[0])
                if builtin_reply is not None:
                    if builtin_reply:
                        self.discord.send_message(cid, builtin_reply)
                    return

            st = self.load_state()
            base_model = st.get("model") or self.default_model
            conv_id = st["conversations"].get(cid)
            pending_merges = list((st.get("pending_merges") or {}).get(cid) or [])
            meta = (st.get("conv_meta") or {}).get(cid)
            if meta and meta.get("conv") != conv_id:
                meta = None
            last_engine = (st.get("engine") or {}).get(cid) or "agy"
            msg_ids = {str(m.get("id")) for m in msgs}

            mode, group, detail = self._neon_mode(base_model)
            model = downgrade_model(base_model) if mode == "eco" else base_model
            write_mode_file(mode, group, model)
            self._announce_mode(room, mode, detail)

            user_block = (
                self._notification_block(room, bg_finished, outbox)
                if is_bg_notify
                else self._format_user_messages(room, msgs)
            )
            ctx_sections: list[str] = []  # context shared by agy and the Claude fallback
            if pending_merges:
                ctx_sections.append(
                    "[最近このチャンネルへ合流（マージ）されたブランチの要約]\n"
                    + "\n".join(f"- {m}" for m in pending_merges)
                )
                self.update_state(lambda s, _c=cid: s.get("pending_merges", {}).pop(_c, None))
            # A notification run already carries its (leased, not yet acked) jobs in user_block;
            # consuming them here as well would mark them notified before delivery succeeded.
            bg_ctx = "" if is_bg_notify else consume_bg_context(cid)
            if bg_ctx:
                ctx_sections.append(bg_ctx)
            req_ctx = self._pending_req_context(room, fresh_session=not conv_id)
            if req_ctx:
                ctx_sections.append(req_ctx)

            # Rotate oversized / cross-family conversations: replaying a huge history every turn
            # is what drains the 5h quota (and switching model families invalidates the cache).
            rotate = rotation_reason(meta, model, self.th) if conv_id else None
            if rotate:
                log(f"rotate {room.name}: {rotate} (conv={conv_id})")
                self.discord.send_message(cid, f"-# 会話が大きくなったため新しいセッションに切り替えます（{rotate}）")
                conv_id = None

            prog = Progress(timeout_min=self.timeout_min)
            proc_holder: dict[str, Any] = {}
            with self.active_lock:
                self.active_rooms[cid] = {
                    "where": room.name,
                    "since": time.time(),
                    "progress": prog,
                    "proc_holder": proc_holder,
                }
            stop_typing = threading.Event()
            status_lock = threading.Lock()
            status_msg_id: list[str | None] = [None]

            def _clear_status_msg() -> None:
                with status_lock:
                    mid = status_msg_id[0]
                    status_msg_id[0] = None
                if mid:
                    self.discord.delete_message(cid, mid)

            def _on_intermediate(chunk_text: str) -> None:
                cleaned_i, files_i = extract_attachments(chunk_text, base_dir=room.cwd)
                cleaned_i = sanitize_discord_markdown(cleaned_i)
                if not cleaned_i and not files_i:
                    return
                _clear_status_msg()
                self.discord.send_message(cid, cleaned_i or "（ファイルを添付しました）", files=files_i)

            def _progress_worker() -> None:
                if stop_typing.wait(4.0):
                    return
                while not stop_typing.is_set():
                    self.discord.trigger_typing(cid)
                    if not is_bg_notify:
                        rendered = prog.render()
                        try:
                            with status_lock:
                                cur_mid = status_msg_id[0]
                            if cur_mid is None:
                                sent = self.discord.send_message(cid, rendered)
                                if sent:
                                    with status_lock:
                                        status_msg_id[0] = str(sent[0]["id"])
                            else:
                                self.discord.edit_message(cid, cur_mid, rendered)
                        except Exception as exc:
                            log(f"Progress update error: {exc}")
                    stop_typing.wait(8.0)

            def _fallback() -> tuple[str | None, str | None, str]:
                """Answer via Claude Code CLI (Max -> Pro). Returns (text, error, backend label)."""
                st_f = self.load_state()
                session = (st_f.get("claude_sessions") or {}).get(cid) if last_engine == "claude" else None

                def _fresh() -> str:
                    head = [build_fallback_preamble(room), self._build_handoff(room, "Neon の枠切れ", msg_ids)]
                    return "\n\n".join(head + ctx_sections) + "\n---\n\n" + user_block

                resume_prompt = (("\n\n".join(ctx_sections) + "\n---\n\n") if ctx_sections else "") + user_block

                def _on_backend(label: str) -> None:
                    prog.now = f"{label} で応答中（Neon 枠切れのため代行）"

                fres, cooldowns = run_claude_fallback(
                    resume_prompt,
                    room.cwd,
                    session=session,
                    cooldowns=st_f.get("claude_cooldowns") or {},
                    model=self.fallback_model,
                    timeout_min=self.timeout_min or 30,
                    on_tool=prog.on_tool,
                    on_backend=_on_backend,
                    proc_holder=proc_holder,
                    build_fresh_prompt=_fresh,
                )

                def _save(s, _f=fres, _cd=cooldowns):
                    s["claude_cooldowns"] = _cd
                    if _f.session_id and _f.backend:
                        s.setdefault("claude_sessions", {})[cid] = {"backend": _f.backend, "session_id": _f.session_id}
                    if _f.text:
                        s.setdefault("engine", {})[cid] = "claude"

                self.update_state(_save)
                if fres.text:
                    return f"-# via {fres.label}（Neon 枠切れのため代行）\n{fres.text}", None, fres.label
                return None, f"フォールバックも失敗しました: {fres.error}", fres.label

            t_prog = threading.Thread(target=_progress_worker, daemon=True)
            t_prog.start()
            started = time.time()
            engine_used = "agy"
            text_out: str | None = None
            err_out: str | None = None
            res = None
            try:
                if mode == "exhausted":
                    engine_used = "claude"
                    text_out, err_out, _ = _fallback()
                else:
                    sections: list[str] = []
                    if not conv_id:
                        sections.append(build_system_preamble(room))
                        if rotate or last_engine == "claude":
                            sections.append(self._build_handoff(room, rotate or "Claude 代行からの復帰", msg_ids))
                        elif room.is_thread and room.parent_id:
                            # Native thread ID in Discord equals starter message ID in parent channel
                            sections.append(self._build_parent_snapshot(room.parent_id, starter_msg_id=room.cid, cwd=room.cwd))
                    elif last_engine == "claude":
                        sections.append(self._build_handoff(room, "Claude 代行からの復帰", msg_ids))
                    sections.extend(ctx_sections)
                    sections.append(POLICY_ECO.format(detail=detail) if mode == "eco" else POLICY_NORMAL)
                    prompt = "\n\n".join(sections) + "\n---\n\n" + user_block

                    log(f"→ {room.name} (conv={conv_id or 'NEW'}, model={model}, mode={mode}): {user_block[:120]!r}")
                    res = run_agy(
                        prompt=prompt,
                        conversation_id=conv_id,
                        model=model,
                        cwd=room.cwd,
                        timeout_min=self.timeout_min,
                        agy_exe=self.agy_exe,
                        progress=prog,
                        extra_env=room_env(room),
                        on_intermediate=_on_intermediate,
                        proc_holder=proc_holder,
                    )
                    text_out, err_out = res.text, res.error

                    if res.quota_exhausted:
                        block_sec = res.resets_in_sec or 1800
                        self.update_state(
                            lambda s, _g=group, _t=time.time() + block_sec: s["quota_block"].__setitem__(_g, _t)
                        )
                        write_mode_file("exhausted", group, model)
                        self._announce_mode(room, "exhausted", f"429・解除まで約 {block_sec // 60} 分")
                        engine_used = "claude"
                        text_out, err_out, _ = _fallback()
            finally:
                stop_typing.set()
                t_prog.join(timeout=5)
                _clear_status_msg()

            if res is not None and engine_used == "agy":
                if res.session_expired:
                    self.update_state(lambda s: s["conversations"].pop(cid, None))
                elif res.conversation_id:
                    prev_meta = meta if (meta and meta.get("conv") == res.conversation_id) else None
                    delta = usage_delta(res.usage, (prev_meta or {}).get("last_usage")) if res.usage else {}

                    def _store(s, _conv=res.conversation_id, _pm=prev_meta, _d=delta, _u=res.usage):
                        s["conversations"][cid] = _conv
                        s["engine"][cid] = "agy"
                        s["conv_meta"][cid] = {
                            "conv": _conv,
                            "family": model_family(model),
                            "turns": int((_pm or {}).get("turns") or 0) + 1,
                            "last_usage": _u or (_pm or {}).get("last_usage") or {},
                            "last_call": _d or (_pm or {}).get("last_call") or {},
                        }

                    self.update_state(_store)

            if text_out:
                cleaned, files = extract_attachments(text_out, base_dir=room.cwd)
                cleaned = sanitize_discord_markdown(cleaned)
                self.discord.send_message(cid, cleaned or "（ファイルを添付しました）", files=files)
            if is_bg_notify:
                self._complete_delivery(cid, bg_finished, outbox, agent_ok=bool(text_out))
            if err_out and not is_bg_notify:
                self.discord.send_message(cid, f"Error: {err_out}")

            log(
                f"← {room.name}: engine={engine_used} len={len(text_out or '')} tools={prog.tools} "
                f"wall={time.time() - started:.1f}s err={err_out!r} conv={res.conversation_id if res else None}"
            )

            if _src_mtimes() != self.boot_mtimes:
                syntax_err = _verify_devbridge_syntax()
                if syntax_err:
                    self.discord.send_message(
                        cid,
                        f"⚠ `devbridge/` が更新されましたが構文エラーがあるため自動再起動を保留しました:\n```\n{syntax_err[:1000]}\n```",
                    )
                else:
                    with self.active_lock:
                        already = self.restart_requested.is_set()
                        if not already:
                            self.restart_requested.set()
                    if not already:
                        log("devbridge/ changed and syntax verified -> scheduling clean restart")
                        self._announce_reload(cid)
                        post_deploy_log(self.discord, self.layout, "devbridge reloaded after code change.")
        except Exception as exc:
            log(f"Error processing {room.name}: {exc!r}")
            try:
                if is_bg_notify:
                    # Nothing is acked unless this plain fallback actually reaches Discord;
                    # otherwise the batch stays pending and is re-delivered on a later poll.
                    self._complete_delivery(cid, bg_finished, outbox, agent_ok=False)
                else:
                    self.discord.send_message(cid, f"Error: `{exc}`")
            except Exception as exc2:
                log(f"notification fallback failed for {room.name}: {exc2!r} (kept pending)")
        finally:
            with self.active_lock:
                self.active_rooms.pop(cid, None)
            self.refresh_dashboard(force=True)

    # ------------------------------------------------------------ notification delivery
    #
    # Completed bg jobs (claim_unnotified_batch leases) and loop outbox actions (claim_outbox)
    # are first persisted to `bridge.json` -> pending_delivery[cid] and only removed after they
    # reached the channel agent (or, failing that, a plain Discord message). A crash / exit 42
    # between claim and delivery therefore re-delivers on the next poll of the new process.

    def _pending(self, cid: str) -> dict[str, Any]:
        p = (self.load_state().get("pending_delivery") or {}).get(cid) or {}
        return {"jobs": list(p.get("jobs") or []), "outbox": list(p.get("outbox") or []),
                "attempts": int(p.get("attempts") or 0)}

    def _add_pending(self, cid: str, jobs: list[dict[str, Any]], outbox: list[dict[str, Any]]) -> None:
        def _add(s: dict[str, Any]) -> None:
            p = s["pending_delivery"].setdefault(cid, {"jobs": [], "outbox": [], "attempts": 0})
            for j in jobs:
                if j.get("id") and j["id"] not in p["jobs"]:
                    p["jobs"].append(j["id"])
            known = {m.get("id") for m in p["outbox"]}
            for m in outbox:
                if m.get("id") not in known:
                    p["outbox"].append(m)

        self.update_state(_add)

    def _clear_pending(self, cid: str, job_ids: list[str] | set[str], outbox_ids: list[str] | set[str],
                       *, reset_attempts: bool = True) -> None:
        jset, oset = set(job_ids), set(outbox_ids)

        def _clr(s: dict[str, Any]) -> None:
            p = s["pending_delivery"].get(cid)
            if not p:
                return
            p["jobs"] = [i for i in p.get("jobs") or [] if i not in jset]
            p["outbox"] = [m for m in p.get("outbox") or [] if m.get("id") not in oset]
            if reset_attempts:
                p["attempts"] = 0
            if not p["jobs"] and not p["outbox"]:
                s["pending_delivery"].pop(cid, None)

        self.update_state(_clr)

    def _bump_attempts(self, cid: str) -> int:
        out = [0]

        def _bump(s: dict[str, Any]) -> None:
            p = s["pending_delivery"].get(cid)
            if p is not None:
                p["attempts"] = int(p.get("attempts") or 0) + 1
                out[0] = p["attempts"]

        self.update_state(_bump)
        return out[0]

    def _collect_notifications(self, room: Room) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Claim new completions / outbox actions for an idle room and return everything pending."""
        cid = room.cid
        try:
            batch = claim_unnotified_batch(cid).get(cid, [])
        except Exception as exc:
            log(f"bg claim failed for {room.name}: {exc!r}")
            batch = []
        try:
            new_out = self.loops.claim_outbox(cid)
        except Exception as exc:
            log(f"loop outbox claim failed for {room.name}: {exc!r}")
            new_out = []
        if batch or new_out:
            self._add_pending(cid, batch, new_out)
        pend = self._pending(cid)
        jobs: list[dict[str, Any]] = []
        if pend["jobs"]:
            try:
                recs = get_jobs(pend["jobs"], reconcile=False)
            except Exception as exc:
                log(f"bg lookup failed for {room.name}: {exc!r}")
                recs = None
            if recs is not None:
                jobs = [recs[i] for i in pend["jobs"] if i in recs and recs[i].get("notified") is False]
                gone = [i for i in pend["jobs"] if i not in {j["id"] for j in jobs}]
                if gone:  # delivered another way (e.g. injected into an owner turn) or trimmed
                    self._clear_pending(cid, gone, [], reset_attempts=False)
        return jobs, pend["outbox"]

    def _notification_block(self, room: Room, jobs: list[dict[str, Any]], outbox: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        if outbox:
            gate = self._loop_completion_gate(room, outbox)
            parts.append(
                format_outbox_prompt(outbox)
                + "\n-# エージェントからの操作は `ops-loop <サブコマンド>`（`!loop` と同じ構文。例: `ops-loop add <id> <指示>`）。"
                + (f"\n\n{gate}" if gate else "")
            )
        if jobs:
            parts.append(format_bg_completion_prompt(jobs))
        return "\n\n".join(parts)

    def _complete_delivery(self, cid: str, jobs: list[dict[str, Any]], outbox: list[dict[str, Any]],
                           *, agent_ok: bool) -> None:
        """Ack what reached the channel. Raises if the Discord fallback itself fails (-> kept pending)."""
        job_ids = [j["id"] for j in jobs if j.get("id")]
        if jobs and not agent_ok:
            self.discord.send_message(cid, "\n".join(format_plain_completion(j) for j in jobs))
        if job_ids:
            ack_notified(job_ids)
            self._audit_job_verification(cid, jobs)
        out_ids = [m.get("id") for m in outbox]
        if outbox and not agent_ok:
            attempts = self._bump_attempts(cid)
            if attempts < MAX_DELIVERY_ATTEMPTS:
                self._clear_pending(cid, job_ids, [], reset_attempts=False)
                log(f"loop outbox delivery to {cid} failed (attempt {attempts}/{MAX_DELIVERY_ATTEMPTS}); kept pending")
                return
            self.discord.send_message(
                cid,
                "-# エージェントへの自動投入に失敗したため、作業ループ通知を直接お知らせします\n"
                + format_outbox_prompt(outbox),
            )
        self._clear_pending(cid, job_ids, out_ids)

    def _audit_job_verification(self, cid: str, jobs: list[dict[str, Any]]) -> None:
        for j in jobs:
            vs = j.get("verification_status")
            if vs not in ("pass", "fail"):
                continue
            safe_log_event(
                "verification", channel_id=cid, actor="bg_jobs", action="verify", target=j.get("cwd"),
                decision=vs, reason=None if vs == "pass" else str(j.get("end_reason") or "verification failed"),
                meta={"job_id": j.get("id"), "loop_id": j.get("loop_id"), "task_id": j.get("task_id"),
                      "verify_cmd": j.get("verify_cmd")},
            )

    def _loop_completion_gate(self, room: Room, outbox: list[dict[str, Any]]) -> str:
        """harness.toml `[verification]`: a loop whose backlog finished is only reported as complete
        after its verification command passes on the loop's workspace. A failure re-opens the loop
        with a fix task (bounded by `[loop].max_retries`), then trips it for the owner."""
        notes: list[str] = []
        cfg = load_config()
        for m in outbox:
            if m.get("kind") != "completed" or m.get("gate"):
                continue
            try:
                lp = self.loops.get(str(m.get("loop_id")))
            except Exception:
                continue
            if not lp.verify_cmd:
                continue
            res = run_verification(lp.cwd or str(room.cwd), [lp.verify_cmd],
                                   timeout_sec=float(cfg.verification.default_timeout_sec))
            audit_verification(res, domain=lp.domain or room_domain(room), channel_id=room.cid,
                               meta={"loop_id": lp.loop_id, "stage": "loop_completed"})
            fb = format_verification_feedback(res)
            try:
                self.discord.send_message(room.cid, f"-# ループ `{lp.loop_id}` 最終検証\n{fb.discord_summary}")
            except Exception as exc:
                log(f"verification summary post failed: {exc!r}")
            if res.passed:
                note = f"[最終検証 PASS] ループ `{lp.loop_id}` は検証コマンドを通過しました。完了報告してください。"
            else:
                fixes = sum(1 for t in lp.backlog if t.task_id.startswith("vfix"))
                if fixes < max(1, int(cfg.loop.max_retries)):
                    tid = f"vfix{fixes + 1}"
                    self.loops.add_tasks(lp.loop_id, [{"task_id": tid, "title": "最終検証の修正", "prompt": fb.agent_prompt}])
                    self.schedule_loop_tick(force=True)
                    note = (f"[最終検証 FAIL] ループ `{lp.loop_id}` はまだ完了ではありません。"
                            f"修正タスク `{tid}` を自動投入して再開しました。\n{fb.agent_prompt}")
                else:
                    self.loops.set_status(lp.loop_id, "tripped", reason="final verification failed")
                    note = (f"[最終検証 FAIL] ループ `{lp.loop_id}` は修正上限に達したため停止しました。"
                            f"オーナーへ状況を報告してください。\n{fb.agent_prompt}")
            m["gate"] = {"passed": res.passed}
            m["gate_note"] = note
            self._mark_gate(room.cid, m)
        for m in outbox:
            if m.get("kind") == "completed" and m.get("gate_note"):
                notes.append(str(m["gate_note"]))
        return "\n\n".join(notes)

    def _mark_gate(self, cid: str, msg: dict[str, Any]) -> None:
        """Persist the gate verdict so a retried delivery never re-runs verification / re-adds fixes."""

        def _upd(s: dict[str, Any]) -> None:
            for m in (s["pending_delivery"].get(cid) or {}).get("outbox") or []:
                if m.get("id") == msg.get("id"):
                    m["gate"], m["gate_note"] = msg.get("gate"), msg.get("gate_note")

        self.update_state(_upd)

    def _dispatch_notifications(self, room: Room) -> bool:
        cid = room.cid
        jobs, outbox = self._collect_notifications(room)
        if not jobs and not outbox:
            return False
        with self.active_lock:
            if cid in self.active_rooms:
                return False
            self.active_rooms[cid] = {"where": room.name, "since": time.time()}
        self.pool.submit(self._process_room, room, [], jobs, outbox)
        return True

    def poll_once(self) -> int:
        self.schedule_loop_tick()  # non-blocking: runs on loop_pool, never delays Discord polling
        dispatched = 0
        rooms = self._collect_rooms()
        for room in rooms:
            cid = room.cid
            with self.active_lock:
                if cid in self.active_rooms or len(self.active_rooms) >= MAX_PARALLEL:
                    continue

            st = self.load_state()
            seen_id = st["seen"].get(cid)

            try:
                if seen_id is None:
                    if not room.is_thread:
                        recent = self.discord.get_messages(cid, limit=1)
                        cursor = str(recent[-1]["id"]) if recent else "0"
                        self.update_state(lambda s, _c=cid, _cur=cursor: s["seen"].__setitem__(_c, _cur))
                        continue
                    raw_msgs = self.discord.get_messages(cid, limit=25)
                else:
                    raw_msgs = self.discord.get_messages(cid, after=seen_id, limit=25)
            except Exception as exc:
                log(f"Poll failed for {room.name} ({cid}): {exc}")
                continue

            owner_msgs: list[dict[str, Any]] = []
            if raw_msgs:
                newest_id = str(raw_msgs[-1]["id"])
                self.update_state(lambda s, _c=cid, _nid=newest_id: s["seen"].__setitem__(_c, _nid))
                owner_msgs = [m for m in raw_msgs if self._is_owner(m)]

            if owner_msgs:
                with self.active_lock:
                    self.active_rooms[cid] = {"where": room.name, "since": time.time()}
                self.pool.submit(self._process_room, room, owner_msgs)
                dispatched += 1
                continue

            if self._dispatch_notifications(room):
                dispatched += 1
        return dispatched

    def _announce_reload(
        self,
        cid: str,
        text: str = "-# Reloading devbridge...",
        done_text: str = "-# Reloaded devbridge.",
    ) -> None:
        sent = self.discord.send_message(cid, text)
        mid = str((sent[0] or {}).get("id") or "") if sent else ""
        if mid:
            def _rec(s, _cid=cid, _mid=mid, _done=done_text):
                items = list(s.get("pending_reloads") or [])
                items.append({"channel_id": _cid, "message_id": _mid, "done_text": _done})
                s["pending_reloads"] = items[-10:]

            self.update_state(_rec)

    def _complete_pending_reloads(self) -> int:
        pending: list[dict[str, Any]] = []

        def _take(s):
            nonlocal pending
            pending = list(s.get("pending_reloads") or [])
            s["pending_reloads"] = []

        self.update_state(_take)
        edited = 0
        for item in pending:
            cid = str(item.get("channel_id") or "")
            mid = str(item.get("message_id") or "")
            done_text = str(item.get("done_text") or "-# Reloaded devbridge.")
            if not cid or not mid:
                continue
            try:
                self.discord.edit_message(cid, mid, done_text)
                edited += 1
            except Exception as exc:
                log(f"Reload message update failed ({cid}/{mid}): {exc}")
        return edited

    def ensure_layout(self) -> dict[str, Any]:
        self.layout = setup_guild_layout(self.discord, self.guild_id, self.dev_channel_id, cfg=self.cfg)
        self.refresh_dashboard(force=True)
        return self.layout

    def serve(self) -> int:
        ensure_state_dir()
        if STOP_FILE.exists():
            log(".state/bridge.stop exists -> exiting cleanly")
            return 0

        me = self.discord.get_me()
        try:
            self.ensure_layout()
        except Exception as exc:
            log(f"Layout setup skipped/failed: {exc}")

        log(
            f"DevBridge starting on {socket.gethostname()} as {me.get('username')} "
            f"(channel={self.dev_channel_id}, owner={self.owner_id}, model={self.default_model})"
        )
        post_deploy_log(
            self.discord,
            self.layout,
            f"`devbridge` online on `{socket.gethostname()}` (`{self.default_model}`)",
        )
        gw = GatewayWatcher(self.token, self.current_status, self.wake_event)
        gw.start()
        self._complete_pending_reloads()

        try:
            while not self.stop_requested.is_set():
                touch_alive()
                if STOP_FILE.exists():
                    log(".state/bridge.stop detected -> stopping")
                    break
                if self.restart_requested.is_set():
                    with self.active_lock:
                        busy = bool(self.active_rooms)
                    if not busy:
                        log("Clean restart triggered (exit 42)")
                        return EXIT_RESTART
                else:
                    self.poll_once()
                    self.refresh_dashboard(force=False)

                self.wake_event.wait(timeout=POLL_INTERVAL_SEC)
                self.wake_event.clear()
        except KeyboardInterrupt:
            log("Interrupted by user")
        finally:
            gw.stop()
            self.loop_pool.shutdown(wait=False)
            self.pool.shutdown(wait=True)
            self.discord.close()
        return 0


def cmd_check(env: dict[str, str]) -> int:
    print("=== Environment Check ===")
    required = ["DISCORD_BOT_TOKEN", "DISCORD_GUILD_ID", "DISCORD_DEV_CHANNEL_ID", "DISCORD_OWNER_ID"]
    ok = True
    for k in required:
        val = env.get(k, "").strip()
        status = "SET" if val else "MISSING"
        print(f"  {k}: {status}")
        if not val:
            ok = False

    exe = find_agy(env.get("AGY_EXE"))
    print(f"  agy CLI: {exe or 'MISSING'}")
    if not exe:
        ok = False
    else:
        rc, out = _run_short([exe, "--version"], timeout=30, env=agy_env())
        print(f"  agy --version (rc={rc}): {out.splitlines()[0] if out else ''}")
        rc_auth, out_auth = _run_short([exe, "login", "--status"], timeout=30, env=agy_env())
        print(f"  agy login --status (rc={rc_auth}): {out_auth.splitlines()[0] if out_auth else ''}")

    if env.get("DISCORD_BOT_TOKEN"):
        client = DiscordClient(env["DISCORD_BOT_TOKEN"])
        try:
            me = client.get_me()
            print(f"  Discord Bot: OK ({me.get('username')}#{me.get('discriminator')}, id={me.get('id')})")
            if env.get("DISCORD_DEV_CHANNEL_ID"):
                ch = client.get_channel(env["DISCORD_DEV_CHANNEL_ID"])
                print(f"  Dev Channel: OK (#{ch.get('name')}, id={ch.get('id')})")
        except Exception as exc:
            print(f"  Discord API: ERROR ({exc})")
            ok = False
        finally:
            client.close()

    return 0 if ok else 1


def _board_report(name: str, text: str) -> list[str]:
    widths = [display_width(ln) for ln in text.splitlines()] or [0]
    over = [i + 1 for i, w in enumerate(widths) if w > 48]
    ok = len(text) <= 1950 and not over
    return [
        f"=== {name} ===",
        text,
        f"--- {name}: {len(text)} chars (limit 1950) · max width {max(widths)} cols (limit 48)"
        f" · {len(widths)} lines · {'OK' if ok else 'NG lines=' + str(over)}",
        "",
    ]


def cmd_status_preview(env: dict[str, str], *, offline: bool = False) -> int:
    """Render both #status boards without posting anything to Discord."""
    stub = dict(env)
    for k, v in (("DISCORD_BOT_TOKEN", "preview"), ("DISCORD_GUILD_ID", "0"), ("DISCORD_DEV_CHANNEL_ID", "0"), ("DISCORD_OWNER_ID", "0")):
        stub.setdefault(k, v)
        if not stub[k]:
            stub[k] = v
    has_token = bool((env.get("DISCORD_BOT_TOKEN") or "").strip())
    bridge = DevBridge(stub)
    try:
        threads = None if (has_token and not offline) else []
        b1, b2 = bridge.build_status_boards(allow_network=not offline, threads=threads)
    finally:
        bridge.discord.close()
    out = _board_report("Board 1: SYSTEM STATUS", b1) + _board_report("Board 2: AI QUOTA & LINEAR PACE", b2)
    if threads == []:
        out.append("(threads: Discord 未接続のため 0 件表示)")
    print("\n".join(out))
    ok = all(len(b) <= 1950 and max(display_width(x) for x in b.splitlines()) <= 48 for b in (b1, b2))
    return 0 if ok else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Discord <-> agy smartphone dev bridge")
    parser.add_argument(
        "command",
        choices=["setup", "serve", "once", "check", "usage", "reset", "status-preview", "status-refresh"],
    )
    parser.add_argument("--offline", action="store_true", help="status-preview: skip network fetches (cache only)")
    args = parser.parse_args()

    env = load_env()
    if args.command == "status-preview":
        return cmd_status_preview(env, offline=args.offline)
    if args.command == "check":
        return cmd_check(env)
    if args.command == "usage":
        print(check_usage(env.get("AGY_EXE")))
        return 0
    if args.command == "reset":
        ensure_state_dir()
        st = read_json(STATE_FILE, {})
        st["conversations"] = {}
        atomic_json(STATE_FILE, st)
        print("Reset all stored agy conversation IDs.")
        return 0

    bridge = DevBridge(env)
    if args.command == "setup":
        layout = bridge.ensure_layout()
        print("Discord server layout ready:", layout.get("channels"))
        bridge.discord.close()
        return 0
    if args.command == "status-refresh":
        bridge.refresh_dashboard(force=True)
        print("status boards refreshed:", bridge.layout.get("dashboard_msg_id"), bridge.layout.get("quota_msg_id"))
        bridge.discord.close()
        return 0
    if args.command == "once":
        bridge.run_loop_tick()
        bridge.poll_once()
        bridge.loop_pool.shutdown(wait=True)
        bridge.pool.shutdown(wait=True)
        bridge.discord.close()
        return 0
    return bridge.serve()


if __name__ == "__main__":
    sys.exit(main())
