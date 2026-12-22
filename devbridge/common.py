"""Shared utilities: paths, .env loading, atomic state writes, logging."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _bootstrap_env() -> None:
    """Expose DEVBRIDGE_* keys from .env to os.environ before module-level settings are read.

    Real environment variables always win (setdefault). Only DEVBRIDGE_* keys are exported, so
    secrets such as DISCORD_BOT_TOKEN never leak into child processes via this path.
    """
    env_file = Path(os.environ.get("DEVBRIDGE_ENV_FILE") or (ROOT / ".env")).expanduser()
    try:
        lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (x.strip() for x in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key.startswith("DEVBRIDGE_") and val:
            os.environ.setdefault(key, val)


_bootstrap_env()
# Runtime state (sessions, logs, caches). Override with DEVBRIDGE_STATE_DIR.
STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state")).expanduser()
LOG_FILE = STATE_DIR / "bridge.log"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Keys from os.environ that are merged on top of .env values.
ENV_PREFIXES = ("DISCORD_", "AGY_", "DEVBRIDGE_", "FALLBACK_")

_LOG_LOCK = threading.Lock()


def ensure_state_dir() -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR


def load_env(path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from .env (os.environ takes precedence for known prefixes)."""
    env_file = path or Path(os.environ.get("DEVBRIDGE_ENV_FILE") or (ROOT / ".env")).expanduser()
    values: dict[str, str] = {}
    if env_file.exists():
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    merged = dict(values)
    for k, v in os.environ.items():
        if k in merged or k.startswith(ENV_PREFIXES):
            if v:
                merged[k] = v
    return merged


def export_env(env: dict[str, str]) -> None:
    """Expose DEVBRIDGE_* settings to child processes (agy, hooks, bg-task)."""
    for k, v in env.items():
        if k.startswith("DEVBRIDGE_") and v and k not in os.environ:
            os.environ[k] = v


def env_path(env: dict[str, str], key: str, default: Path) -> Path:
    raw = (env.get(key) or "").strip()
    return Path(raw).expanduser() if raw else default


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def atomic_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    with _LOG_LOCK:
        try:
            ensure_state_dir()
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        try:
            print(line, flush=True)
        except Exception:
            pass


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=NO_WINDOW,
            )
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def touch_alive(path: Path | None = None) -> None:
    target = path or (STATE_DIR / "bridge.alive")
    try:
        atomic_write(target, f"{os.getpid()} {int(time.time())}\n")
    except OSError:
        pass
