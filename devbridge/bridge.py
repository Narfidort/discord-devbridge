"""Discord smartphone dev control plane (multi-project, branch-style conversations).

Commands:
  python -m devbridge.bridge setup   # Organize Discord server categories/channels & dashboard
  python -m devbridge.bridge serve   # Run persistent daemon (e.g. under systemd)
  python -m devbridge.bridge once    # Process pending messages once and exit
  python -m devbridge.bridge check   # Verify .env, Discord connectivity, and agy CLI
  python -m devbridge.bridge usage   # Show Antigravity quota
  python -m devbridge.bridge reset   # Reset stored agy conversation IDs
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
from .bg_jobs import (
    claim_unnotified_jobs,
    consume_bg_context,
    format_bg_completion_prompt,
    format_jobs_list,
    format_plain_completion,
    kill_job,
)
from .quota_guard import (
    CLAUDE_BACKENDS,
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
    env_path,
    export_env,
    load_env,
    log,
    read_json,
    touch_alive,
)
from .discord_api import DiscordClient
from .gateway import GatewayWatcher
from .layout import load_layout, post_deploy_log, setup_guild_layout, update_dashboard

STATE_FILE = STATE_DIR / "bridge.json"
PROJECTS_FILE = STATE_DIR / "projects.json"
STOP_FILE = STATE_DIR / "bridge.stop"
ATTACH_DIR = STATE_DIR / "attachments"

POLL_INTERVAL_SEC = 15.0
DASHBOARD_REFRESH_SEC = 180.0
MAX_PARALLEL = int(os.environ.get("DEVBRIDGE_MAX_PARALLEL", "100") or "100")
# Exit code used for self-reload after devbridge/ code changes. Run under a supervisor
# that restarts the process (e.g. systemd `Restart=always`, see deploy/devbridge.service.example).
EXIT_RESTART = 42
DEVBRIDGE_PKG_DIR = Path(__file__).resolve().parent

ATTACH_RE = re.compile(r"\[ATTACH:\s*([^\]]+?)\s*\]")
NON_WEB_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((?:file|ftp|ftps|sidecar)://[^)\s]+\)",
    re.IGNORECASE,
)

DEFAULT_SAFETY_RULES = (
    "オーナーの明示指示なく既存サービスの停止・再起動・ポート変更、"
    "`.env` や認証情報・顧客データの公開や外部送信を行わないこと。"
)
AGENT_DESC = "Antigravity CLI / agy"


@dataclass
class PromptConfig:
    """Environment-specific values injected into the system prompt templates."""

    server_label: str = "this server"
    safety_rules: str = DEFAULT_SAFETY_RULES
    deploy_hint: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "PromptConfig":
        e = env if env is not None else dict(os.environ)
        deploy_cmd = (e.get("DEVBRIDGE_DEPLOY_CMD") or "").strip()
        return cls(
            server_label=(e.get("DEVBRIDGE_SERVER_LABEL") or "").strip() or socket.gethostname() or "this server",
            safety_rules=(e.get("DEVBRIDGE_SAFETY_RULES") or "").strip() or DEFAULT_SAFETY_RULES,
            deploy_hint="（デプロイはオーナーの `!deploy` コマンドで実行される）" if deploy_cmd else "",
        )


@dataclass
class Room:
    cid: str
    name: str
    is_thread: bool
    parent_id: str | None = None
    cwd: Path = ROOT
    kind: str = "default"  # "default" (main project) | "global" | "project"
    project_name: str = "default"


BG_TASK_GUIDANCE = (
    "重い実装・調査・並列検証など数分以上かかる作業は、チャットを長時間ロックせず "
    "`bg-task run --title \"<タスク名>\" -- <コマンド>`（または `bg-task run --title \"<タスク名>\" --worker auto --prompt \"<指示>\"`）"
    "でバックグラウンドジョブとして起動し、すぐチャットに戻ること。"
    "裏ジョブの進行状況と完了結果は自動的にこの会話へ共有され、完了時には Discord にも通知される。"
)


POLICY_NORMAL = (
    "[devbridge 運用ルール] サブエージェント/スウォームは使用禁止（フックで拒否される）。"
    "数分以上かかる実装・調査・検証は自分で抱え込まず "
    "`bg-task run --title \"<名前>\" --worker auto --prompt \"<指示>\"` で裏ワーカー（他の AI CLI）に委任し、"
    "あなたは方針決め・指示・結果確認・要約に徹すること。会話履歴が長いほど毎回の消費が増えるので、返答は簡潔に。"
)
POLICY_ECO = (
    "[devbridge 省エネモード] メインエージェント（agy）の残量が少ない（{detail}）。今回は応答のみ："
    "手元の情報と読み取りで答えられる範囲で簡潔に答え、編集・実行が必要な作業は裏ワーカーに委任すること"
    "（それ以外のツールはフックで拒否される）。"
)


def build_fallback_preamble(room: Room, cfg: PromptConfig | None = None) -> str:
    """Preamble for Claude Code CLI acting on behalf of agy while agy quota is exhausted."""
    base = build_system_preamble(room, cfg).replace(AGENT_DESC, "Claude Code / agy の代行")
    return (
        base
        + "\n補足: 現在はメインエージェント（agy）の利用枠が尽きているため、あなたが一時的に代行している。"
        "Claude CLI の枠は裏ワーカーと共有の場合があるので、必要以上に長い作業は避けること。\n"
    )


_STYLE_RULE = (
    "返答はそのまま Discord に投稿される。日本語で要点から簡潔に書くこと（絵文字の多用や過剰な装飾は避け、"
    "余白のある落ち着いた構成にすること）。ファイルパスは `file://` リンクにせず `src/main.py` のようにバッククォートで書くこと。"
)


def build_system_preamble(room: Room, cfg: PromptConfig | None = None) -> str:
    """Return room-appropriate system preamble (default project vs global vs project)."""
    cfg = cfg or PromptConfig.from_env()
    host = cfg.server_label
    if room.kind == "default":
        return (
            f"あなたはプロジェクト `{room.project_name}` の開発・運用エージェント（{AGENT_DESC}）です。\n"
            f"稼働環境: `{host}` / 作業ディレクトリ: `{room.cwd}`\n"
            "オーナーはスマホの Discord 個人サーバーからあなたに指示を出しています。\n\n"
            "必須ルール:\n"
            f"1. まず作業ディレクトリの `AGENTS.md` があればそのルールを厳守すること。安全ルール: {cfg.safety_rules}\n"
            "2. あなたはリポジトリの編集・テスト実行・`git commit` まで最大権限で完結できる"
            f"（`git push` やデプロイの可否は `AGENTS.md` / オーナーの方針に従う）{cfg.deploy_hint}。\n"
            "3. ファイルを変更したら、必ずテストや構文確認を行い、自分が触ったファイルだけをコミットしてから返答すること。\n"
            "4. ブリッジ自身（`devbridge/` 配下）を編集した場合、この返答を返した直後にブリッジが構文チェックの上で自動再起動する。"
            "返答中に自分で devbridge を止めないこと。\n"
            f"5. {_STYLE_RULE}\n"
            "6. グラフや画像を Discord に添付したいときは、返答本文に `[ATTACH: 相対パス]`（例: `[ATTACH: out/chart.png]`）を含めること。\n"
            f"7. {BG_TASK_GUIDANCE}\n"
        )
    if room.kind == "global":
        return (
            f"あなたは `{host}` 上の汎用開発・運用エージェント（{AGENT_DESC}）です。\n"
            f"現在の作業ディレクトリ: `{room.cwd}`\n"
            "オーナーはスマホの Discord 個人サーバー（#global）からあなたに指示を出しています。\n\n"
            "必須ルール:\n"
            f"1. `{host}` では他のサービスも稼働している可能性がある。{cfg.safety_rules}\n"
            "2. 複数プロジェクトの調査・コード編集・スクリプト実行・サーバ確認など幅広く対応できる。\n"
            f"3. {_STYLE_RULE}\n"
            "4. 画像やグラフを添付したいときは、返答本文に `[ATTACH: パス]` を含めること。\n"
            f"5. {BG_TASK_GUIDANCE}\n"
        )
    return (
        f"あなたはプロジェクト `{room.project_name}` の開発・運用エージェント（{AGENT_DESC}）です。\n"
        f"稼働環境: `{host}` / 作業ディレクトリ: `{room.cwd}`\n"
        "オーナーはスマホの Discord 個人サーバーからあなたに指示を出しています。\n\n"
        "必須ルール:\n"
        f"1. 対象外サービスへの影響に注意すること。{cfg.safety_rules}\n"
        "2. 作業ディレクトリに `AGENTS.md` 等があればその方針にも従い、変更後はテストや構文確認を行うこと。\n"
        f"3. {_STYLE_RULE}\n"
        "4. 画像やグラフを添付したいときは、返答本文に `[ATTACH: 相対パス]` を含めること。\n"
        f"5. {BG_TASK_GUIDANCE}\n"
    )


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
    for p in sorted(DEVBRIDGE_PKG_DIR.glob("*.py")):
        try:
            out[p.name] = p.stat().st_mtime
        except OSError:
            pass
    return out


def _verify_devbridge_syntax() -> str | None:
    for p in sorted(DEVBRIDGE_PKG_DIR.glob("*.py")):
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as exc:
            return str(exc)
    return None


def sanitize_discord_markdown(text: str) -> str:
    """Replace file:// / ftp:// markdown links (unsupported by Discord) with inline code."""

    def _repl(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        if label.startswith("`") and label.endswith("`") and len(label) >= 2:
            return label
        return f"`{label}`"

    # Preserve fenced code blocks untouched
    parts = re.split(r"(```[\s\S]*?```)", text)
    for i in range(0, len(parts), 2):
        parts[i] = NON_WEB_MD_LINK_RE.sub(_repl, parts[i])
    return "".join(parts)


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


def _run_short(
    cmd: list[str],
    timeout: int = 30,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(cwd or ROOT),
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

        # Environment-specific settings (all optional, see .env.example)
        self.project_name = (env.get("DEVBRIDGE_DEFAULT_PROJECT") or "").strip() or "default"
        self.workspace_root = env_path(env, "DEVBRIDGE_WORKSPACE_ROOT", ROOT)
        self.global_root = env_path(env, "DEVBRIDGE_GLOBAL_ROOT", Path.home())
        self.projects_dir = env_path(env, "DEVBRIDGE_PROJECTS_DIR", Path.home() / "projects")
        self.service_name = (env.get("DEVBRIDGE_SERVICE_NAME") or "").strip()
        self.deploy_cmd = (env.get("DEVBRIDGE_DEPLOY_CMD") or "").strip()
        self.deploy_timeout = int(env.get("DEVBRIDGE_DEPLOY_TIMEOUT_SEC", "180") or "180")
        self.prompt_cfg = PromptConfig.from_env(env)

        if not all([self.token, self.guild_id, self.dev_channel_id, self.owner_id]):
            raise RuntimeError(
                "`.env` の必須設定が不足しています: "
                "DISCORD_BOT_TOKEN, DISCORD_GUILD_ID, DISCORD_DEV_CHANNEL_ID, DISCORD_OWNER_ID"
            )

        self.discord = DiscordClient(self.token)
        self.layout: dict[str, Any] = load_layout()
        self.started_at = time.time()
        self.boot_mtimes = _src_mtimes()
        self.state_lock = threading.RLock()
        self.active_lock = threading.Lock()
        self.active_rooms: dict[str, dict[str, Any]] = {}
        self.wake_event = threading.Event()
        self.restart_requested = threading.Event()
        self.stop_requested = threading.Event()
        self.last_dash_update = 0.0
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

    def _is_owner(self, msg: dict[str, Any]) -> bool:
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
        rooms = [
            Room(
                cid=self.dev_channel_id,
                name="#main",
                is_thread=False,
                cwd=self.workspace_root,
                kind="default",
                project_name=self.project_name,
            )
        ]
        sandbox_cid = channels.get("sandbox")
        if sandbox_cid and str(sandbox_cid) != self.dev_channel_id:
            rooms.append(
                Room(
                    cid=str(sandbox_cid),
                    name="#sandbox",
                    is_thread=False,
                    cwd=self.workspace_root,
                    kind="default",
                    project_name=self.project_name,
                )
            )
        global_cid = channels.get("global")
        if global_cid and str(global_cid) not in {r.cid for r in rooms}:
            rooms.append(
                Room(
                    cid=str(global_cid),
                    name="#global",
                    is_thread=False,
                    cwd=self.global_root,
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
            pcwd = Path(str(info.get("cwd") or Path.home())).expanduser()
            rooms.append(
                Room(
                    cid=cid_s,
                    name=f"#{pname}",
                    is_thread=False,
                    cwd=pcwd,
                    kind="project",
                    project_name=pname,
                )
            )
            seen_cids.add(cid_s)
        return rooms

    def _collect_rooms(self) -> list[Room]:
        base = self._base_channels()
        rooms = list(base)
        parent_map = {r.cid: r for r in base}
        try:
            threads = self.discord.get_active_threads(self.guild_id, set(parent_map.keys()))
            for t in threads:
                pid = str(t.get("parent_id") or self.dev_channel_id)
                parent = parent_map.get(pid)
                rooms.append(
                    Room(
                        cid=str(t["id"]),
                        name=str(t.get("name") or t["id"]),
                        is_thread=True,
                        parent_id=pid,
                        cwd=parent.cwd if parent else self.workspace_root,
                        kind=parent.kind if parent else "default",
                        project_name=parent.project_name if parent else self.project_name,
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
                return "使い方: `!p add <名前> [ディレクトリパス | git URL]`\n例: `!p add my-api ~/projects/my-api`"
            raw_name = args[1].strip().lower()
            safe_name = re.sub(r"[^a-z0-9_-]+", "-", raw_name).strip("-")
            if not safe_name:
                return "プロジェクト名は英数字・`-`・`_` で指定してください。"
            target_arg = args[2].strip() if len(args) >= 3 else ""
            if not target_arg:
                cwd = self.projects_dir / safe_name
                cwd.mkdir(parents=True, exist_ok=True)
            elif target_arg.startswith(("http://", "https://", "git@", "ssh://")):
                cwd = self.projects_dir / safe_name
                if not cwd.exists():
                    self.projects_dir.mkdir(parents=True, exist_ok=True)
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
            return f"Added `{safe_name}` → <#{cid}> (`{cwd}`)"

        if sub in ("rm", "remove", "del", "delete"):
            if len(args) < 2:
                return "使い方: `!p rm <名前>`"
            target = args[1].strip().lower()
            hit_cid = next((cid for cid, info in projects.items() if str(info.get("name", "")).lower() == target), None)
            if not hit_cid:
                return f"`{target}` は未登録です。`!p list` で確認してください。"
            removed = projects.pop(hit_cid)
            self.save_projects(projects)
            return f"Removed `{removed.get('name')}` (channel and `{removed.get('cwd')}` kept)."

        return "使い方: `!p list` / `!p add <名前> [パス | git URL]` / `!p rm <名前>`"

    def _git_and_bot_summary(self) -> tuple[str, str, str]:
        """Return (git HEAD, dirty summary, managed service state) for the main workspace."""
        cwd = self.workspace_root
        _, head = _run_short(["git", "log", "-1", "--oneline"], cwd=cwd)
        _, dirty = _run_short(["git", "status", "--short"], cwd=cwd)
        if "not a git repository" in head:
            head, dirty = "", ""
        dirty_text = f"未コミット {len(dirty.splitlines())} 件" if dirty else "clean"
        bot_state = "N/A"
        if self.service_name:
            if os.name == "nt":
                _, bot_state = _run_short(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        f"(Get-ScheduledTask -TaskName '{self.service_name}' -ErrorAction SilentlyContinue).State",
                    ]
                )
                bot_state = bot_state or "未登録"
            else:
                _, bot_state = _run_short(["systemctl", "is-active", self.service_name])
                bot_state = bot_state or "unknown"
        return head or "unknown", dirty_text, bot_state

    def refresh_dashboard(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_dash_update < DASHBOARD_REFRESH_SEC:
            return
        self.last_dash_update = now
        if not self.layout:
            return
        st = self.load_state()
        head, dirty_text, bot_state = self._git_and_bot_summary()
        parent_ids = {r.cid for r in self._base_channels()}
        try:
            threads = self.discord.get_active_threads(self.guild_id, parent_ids)
        except Exception:
            threads = []
        _, busy = self.current_status()
        usage_block = self._mode_line() + "\n" + format_usage_bars(get_usage_data(self.agy_exe, max_age_sec=900.0))
        update_dashboard(
            self.discord,
            self.layout,
            host=socket.gethostname(),
            model=st.get("model") or self.default_model,
            git_head=head,
            git_dirty=dirty_text,
            bot_state=bot_state,
            active_branches=[{"id": str(t["id"]), "name": t.get("name", "")} for t in threads],
            busy_summary=busy,
            usage_block=usage_block,
        )

    # ------------------------------------------------------------ quota guard

    def _agent_mode(self, model: str) -> tuple[str, str, str]:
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
        msg = f"-# agy モード: {MODE_LABEL.get(prev, prev)} → **{MODE_LABEL.get(mode, mode)}**（{detail}）"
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
            f"-# agy モード: {MODE_LABEL.get(mode, mode)}"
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
        _, git_recent = _run_short(["git", "log", "-3", "--oneline"], cwd=room.cwd)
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

    def _build_parent_snapshot(
        self, parent_cid: str, starter_msg_id: str | None = None, cwd: Path | None = None
    ) -> str:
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
        _, git_recent = _run_short(["git", "log", "-3", "--oneline"], cwd=cwd or self.workspace_root)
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
        mode, _, _ = self._agent_mode(model)
        if mode == "normal" and conv_id and (st.get("engine") or {}).get(room.cid) != "claude":
            res = run_agy(
                prompt=merge_prompt,
                conversation_id=conv_id,
                model=model,
                cwd=room.cwd,
                timeout_min=10,
                agy_exe=self.agy_exe,
                extra_env={"DEVBRIDGE_CHANNEL_ID": room.cid, "DEVBRIDGE_CHANNEL_NAME": room.name},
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

    def _handle_builtin(self, room: Room, text: str) -> str | None:
        stripped = text.strip()
        if not stripped.startswith("!"):
            return None
        parts = stripped.split()
        cmd = parts[0].lower()
        args = parts[1:]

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
            return (
                "**Commands**\n\n"
                "`!p list` / `!p add <name> [path|git]` / `!p rm <name>` — ワークスペース管理\n"
                "`!b <name> [prompt]` — スレッド分岐（並列実行）\n"
                "`!branches` — 開いているスレッド一覧\n"
                "`!merge [note]` / `!archive` — 親チャンネルへ要約合流・アーカイブ\n"
                "`!jobs [all]` — バックグラウンドジョブ一覧\n"
                "`!peek [room]` — 処理中セッションの詳細確認\n"
                "`!abort <room | job_id>` — 処理中セッション / 裏ジョブの停止\n\n"
                "`!status` · `!usage` · `!mode` · `!model [name]` · `!reset`\n"
                "`!deploy` · `!logs [bridge|<name>] [n]` · `!restart` · `!stop`"
            )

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
                return "使い方: `!abort <チャンネル名 | job_id>`（例: `!abort alpha-main` / `!abort bg-183901-a1b2`）"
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
            head, dirty_text, bot_state = self._git_and_bot_summary()
            uptime_min = int((time.time() - self.started_at) // 60)
            conv = st["conversations"].get(room.cid) or "（新規）"
            usage_block = self._mode_line() + "\n" + format_usage_bars(get_usage_data(self.agy_exe, max_age_sec=900.0))
            self.refresh_dashboard(force=True)
            extra = ""
            if room.kind == "default":
                svc = f"{self.service_name} `{bot_state}`  ·  " if self.service_name else ""
                extra = f"\n{svc}`{head}` ({dirty_text})"
            return (
                f"**{socket.gethostname()}**  ·  up {uptime_min}m  ·  `{st.get('model')}`\n"
                f"Room `{room.name}`  ·  `{room.cwd}`  ·  session `{conv}`"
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
            mode, group, detail = self._agent_mode(model)
            denied = 0
            hook_log = STATE_DIR / "agy-hook.log"
            if hook_log.exists():
                today = datetime.now().strftime("%Y-%m-%d")
                denied = sum(1 for ln in hook_log.read_text(encoding="utf-8", errors="replace").splitlines() if today in ln)
            return (
                f"**agy モード: {MODE_LABEL.get(mode, mode)}**（`{model}` / {group}: {detail}）\n"
                f"- 省エネ（応答のみ）: 5h < {self.th.eco_5h:g}% または 1w < {self.th.eco_1w:g}%\n"
                f"- フォールバック（Claude CLI: {' → '.join(b[1] for b in CLAUDE_BACKENDS)}）: 残り ≤ {self.th.exhausted:g}% または 429\n"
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
                sample = ", ".join(f"`{m}`" for m in known[:8])
                return f"`{new_model}` というモデルはありません。\n候補: {sample}\n一覧はブリッジ稼働マシンで `agy models`。"
            self.update_state(lambda s: s.__setitem__("model", new_model))
            self.refresh_dashboard(force=True)
            note = ""
            if model_family(new_model) != "gemini":
                note = (
                    "\n-# 注意: agy 内の Claude/GPT は third-party 枠で小さく、すぐ尽きます。"
                    "Gemini 系の枠切れ時は自動で Claude CLI に切り替わるので、通常は既定モデルのままで大丈夫です。"
                )
            return f"Model → `{new_model}`{note}"

        if cmd == "!deploy":
            if not self.deploy_cmd:
                return "`DEVBRIDGE_DEPLOY_CMD` が未設定のため `!deploy` は無効です（`.env` で設定してください）。"
            try:
                deploy_argv = shlex.split(self.deploy_cmd, posix=os.name != "nt")
            except ValueError as exc:
                return f"`DEVBRIDGE_DEPLOY_CMD` の解析に失敗しました: `{exc}`"
            rc, out = _run_short(deploy_argv, timeout=self.deploy_timeout, cwd=self.workspace_root)
            status_txt = "OK" if rc == 0 else f"FAILED (exit={rc})"
            msg = f"**Deploy {status_txt}**\n```\n{out[-1500:]}\n```"
            post_deploy_log(self.discord, self.layout, msg)
            self.refresh_dashboard(force=True)
            return msg

        if cmd == "!logs":
            target = args[0].lower() if args else "bridge"
            n = 30
            if len(args) >= 2 and args[1].isdigit():
                n = min(int(args[1]), 100)
            safe_target = re.sub(r"[^a-z0-9_-]+", "", target) or "bridge"
            path = LOG_FILE if safe_target == "bridge" else (STATE_DIR / f"{safe_target}.log")
            if not path.exists():
                return f"ログファイルがまだありません: `{path.name}`"
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
            body = "\n".join(lines)[-1600:]
            return f"**{path.name} (末尾 {len(lines)} 行)**\n```\n{body}\n```"

        if cmd == "!restart":
            err = _verify_devbridge_syntax()
            if err:
                return f"❌ `devbridge/` に構文エラーがあるため再起動を中止しました:\n```\n{err[:1000]}\n```"
            self.restart_requested.set()
            post_deploy_log(self.discord, self.layout, "Manual restart requested for `devbridge`.")
            return "-# Restarting devbridge..."

        if cmd == "!stop":
            ensure_state_dir()
            STOP_FILE.write_text(f"stopped via Discord at {datetime.now().isoformat()}\n", encoding="utf-8")
            self.stop_requested.set()
            return f"⏹ `{STOP_FILE}` を作成して停止します。再開するにはこのファイルを削除してください。"

        return None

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
    ) -> None:
        cid = room.cid
        is_bg_notify = bool(bg_finished and not msgs)
        try:
            if not is_bg_notify and len(msgs) == 1:
                builtin_reply = self._handle_builtin(room, msgs[0].get("content") or "")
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

            mode, group, detail = self._agent_mode(base_model)
            model = downgrade_model(base_model) if mode == "eco" else base_model
            write_mode_file(mode, group, model)
            self._announce_mode(room, mode, detail)

            user_block = (
                format_bg_completion_prompt(bg_finished or [])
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
            bg_ctx = consume_bg_context(cid)
            if bg_ctx:
                ctx_sections.append(bg_ctx)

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
                """Answer via Claude Code CLI backends (in order). Returns (text, error, backend label)."""
                st_f = self.load_state()
                session = (st_f.get("claude_sessions") or {}).get(cid) if last_engine == "claude" else None

                def _fresh() -> str:
                    head = [
                        build_fallback_preamble(room, self.prompt_cfg),
                        self._build_handoff(room, "agy の枠切れ", msg_ids),
                    ]
                    return "\n\n".join(head + ctx_sections) + "\n---\n\n" + user_block

                resume_prompt = (("\n\n".join(ctx_sections) + "\n---\n\n") if ctx_sections else "") + user_block

                def _on_backend(label: str) -> None:
                    prog.now = f"{label} で応答中（agy 枠切れのため代行）"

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
                    return f"-# via {fres.label}（agy 枠切れのため代行）\n{fres.text}", None, fres.label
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
                        sections.append(build_system_preamble(room, self.prompt_cfg))
                        if rotate or last_engine == "claude":
                            sections.append(self._build_handoff(room, rotate or "Claude 代行からの復帰", msg_ids))
                        elif room.is_thread and room.parent_id:
                            # Native thread ID in Discord equals starter message ID in parent channel
                            sections.append(
                                self._build_parent_snapshot(room.parent_id, starter_msg_id=room.cid, cwd=room.cwd)
                            )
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
                        extra_env={
                            "DEVBRIDGE_CHANNEL_ID": cid,
                            "DEVBRIDGE_CHANNEL_NAME": room.name,
                        },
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
            elif is_bg_notify and bg_finished:
                fallback_msg = "\n".join(format_plain_completion(j) for j in bg_finished)
                self.discord.send_message(cid, fallback_msg)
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
                    log("devbridge/ changed and syntax verified -> scheduling clean restart")
                    self.discord.send_message(cid, "-# Reloading devbridge...")
                    post_deploy_log(self.discord, self.layout, "devbridge reloaded after code change.")
                    self.restart_requested.set()
        except Exception as exc:
            log(f"Error processing {room.name}: {exc!r}")
            try:
                if is_bg_notify and bg_finished:
                    fallback_msg = "\n".join(format_plain_completion(j) for j in bg_finished)
                    self.discord.send_message(cid, fallback_msg)
                else:
                    self.discord.send_message(cid, f"Error: `{exc}`")
            except Exception:
                pass
        finally:
            with self.active_lock:
                self.active_rooms.pop(cid, None)
            self.refresh_dashboard(force=True)

    def poll_once(self) -> int:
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

            finished_jobs = claim_unnotified_jobs(cid)
            if finished_jobs:
                with self.active_lock:
                    self.active_rooms[cid] = {"where": room.name, "since": time.time()}
                self.pool.submit(self._process_room, room, [], finished_jobs)
                dispatched += 1
        return dispatched

    def ensure_layout(self) -> dict[str, Any]:
        self.layout = setup_guild_layout(
            self.discord,
            self.guild_id,
            self.dev_channel_id,
            project_name=self.project_name,
            global_root=str(self.global_root),
            server_label=self.prompt_cfg.server_label,
        )
        self.refresh_dashboard(force=True)
        return self.layout

    def serve(self) -> int:
        ensure_state_dir()
        if STOP_FILE.exists():
            log(f"{STOP_FILE} exists -> exiting cleanly")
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

        try:
            while not self.stop_requested.is_set():
                touch_alive()
                if STOP_FILE.exists():
                    log(f"{STOP_FILE} detected -> stopping")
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

    print(f"  DEVBRIDGE_WORKSPACE_ROOT: {env_path(env, 'DEVBRIDGE_WORKSPACE_ROOT', ROOT)}")
    print(f"  State dir: {STATE_DIR}")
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


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Discord <-> agy smartphone dev bridge")
    parser.add_argument("command", choices=["setup", "serve", "once", "check", "usage", "reset"])
    args = parser.parse_args()

    env = load_env()
    export_env(env)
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
    if args.command == "once":
        bridge.poll_once()
        bridge.pool.shutdown(wait=True)
        bridge.discord.close()
        return 0
    return bridge.serve()


if __name__ == "__main__":
    sys.exit(main())
