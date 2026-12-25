"""Shared utilities: paths, .env loading, atomic state writes, logging."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state"))
LOG_FILE = STATE_DIR / "bridge.log"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

JST = timezone(timedelta(hours=9))
# Default project workspace (see `devbridge/config.py` InstanceConfig.default_workspace
# for the harness.toml-driven equivalent; this module stays dependency-free, so it reads
# the documented env var directly instead of importing config.py).
DEFAULT_WORKSPACE_ROOT = Path(os.environ.get("DEVBRIDGE_WORKSPACE_ROOT") or ROOT)

_LOG_LOCK = threading.Lock()


def ensure_state_dir() -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR


def load_env(path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from .env (non-destructive: os.environ takes precedence)."""
    env_path = path or (ROOT / ".env")
    values: dict[str, str] = {}
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    # Merge os.environ on top (allowing explicit env overrides)
    merged = dict(values)
    for k, v in os.environ.items():
        if k in merged or k.startswith(("DISCORD_", "AGY_", "DEVBRIDGE_")):
            if v:
                merged[k] = v
    return merged


def display_width(text: str) -> int:
    """Monospace display width (CJK / fullwidth = 2 columns) for smartphone layout checks."""
    import unicodedata

    w = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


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
