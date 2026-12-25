"""AI quota & linear-pace board (#status Board 2) — canonical home of quota logic.

- ISO-8601 parsing that accepts both `Z` and `+00:00` (fixes `resets_epoch=null`)
- Anthropic OAuth usage for `claude_oauth` providers (read-only, cached in
  `.state/usage-claude-*.json`; tokens are never printed or logged)
- Primary-adapter usage from `.state/usage-neon.json` (written by `agy_runner`)
- Linear consumption target `USED/TGT` against guard ceilings (5h 85% / 1w 95%)
- Next reset in JST, stale / expired-token warnings, ai-worker backend status & call counts
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import JST, STATE_DIR, atomic_json, display_width, ensure_state_dir, read_json
from .providers import enabled_providers, worker_state_dir

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CACHE_SCHEMA = 2
NEON_CACHE_NAME = "usage-neon.json"
AI_WORKER_DIR = worker_state_dir()


def _claude_oauth_accounts() -> dict[str, tuple[str, Path, str]]:
    """`claude_oauth` providers from harness.toml (or the generic defaults),
    keyed by their id's suffix (`claude-max` -> `max`) for board lookups."""
    out: dict[str, tuple[str, Path, str]] = {}
    for p in enabled_providers():
        if p.kind != "claude_oauth":
            continue
        key = p.id.split("-")[-1] if "-" in p.id else p.id
        cfg_dir = p.config_dir or (Path.home() / f".{p.id}")
        cache = p.usage_file or f"usage-{p.id}.json"
        out[key] = (p.label or key.capitalize(), cfg_dir, cache)
    return out


CLAUDE_ACCOUNTS: dict[str, tuple[str, Path, str]] = _claude_oauth_accounts()

WINDOW_SECONDS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
GUARD_USED_CEILING = {"five_hour": 85.0, "seven_day": 95.0}
STALE_SEC = 3600.0
MAX_BOARD_LEN = 1950
MAX_COLS = 48

_CLAUDE_CLI_VER: str | None = None


# ------------------------------------------------------------------ parsing

def parse_iso_epoch(iso: Any) -> float | None:
    """Parse ISO-8601 with `Z`, `+00:00` (or any offset) and optional fractions."""
    if not iso or not isinstance(iso, str):
        return None
    s = iso.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        # Python < 3.11 style fallbacks / >6 fractional digits
        try:
            head, _, tail = s.partition(".")
            frac = "".join(ch for ch in tail if ch.isdigit())[:6]
            off = tail[len("".join(ch for ch in tail if ch.isdigit())):]
            dt = datetime.fromisoformat(f"{head}.{frac}{off}" if frac else f"{head}{off}")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _claude_cli_version() -> str:
    global _CLAUDE_CLI_VER
    if _CLAUDE_CLI_VER:
        return _CLAUDE_CLI_VER
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=5).stdout
        _CLAUDE_CLI_VER = out.split()[0] if out.strip() else "2.1.353"
    except Exception:
        _CLAUDE_CLI_VER = "2.1.353"
    return _CLAUDE_CLI_VER


def extract_claude_windows(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("five_hour", "seven_day"):
        w = raw.get(key)
        if not isinstance(w, dict):
            continue
        pct = w.get("utilization", w.get("used_percentage"))
        if pct is None:
            continue
        resets_at = w.get("resets_at")
        ep = parse_iso_epoch(resets_at) if resets_at else w.get("resets_epoch")
        out[key] = {
            "used_percentage": float(pct),
            "remaining_percentage": max(0.0, min(100.0, 100.0 - float(pct))),
            "resets_at": resets_at,
            "resets_epoch": float(ep) if ep is not None else None,
        }
    return out


# ------------------------------------------------------------------ fetchers

def _read_oauth(cfg_dir: Path) -> tuple[str | None, float]:
    """Return (access token, expiry epoch). The token stays in memory only."""
    cred = cfg_dir / ".credentials.json"
    try:
        oauth = (json.loads(cred.read_text(encoding="utf-8")) or {}).get("claudeAiOauth") or {}
    except (OSError, ValueError):
        return None, 0.0
    exp_ms = oauth.get("expiresAt")
    return oauth.get("accessToken"), (float(exp_ms) / 1000.0 if exp_ms else 0.0)


def _http_get_usage(token: str) -> dict[str, Any]:
    req = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": f"claude-cli/{_claude_cli_version()} (external, cli)",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace") or "{}")


def fetch_claude_usage(
    account: str,
    *,
    now: float | None = None,
    max_age_sec: float = 600.0,
    force: bool = False,
    allow_network: bool = True,
    state_dir: Path | None = None,
    http_get=None,
) -> dict[str, Any]:
    """Claude Max / Pro OAuth usage (read-only) with cache. Never raises."""
    label, cfg_dir, cache_name = CLAUDE_ACCOUNTS[account]
    now_ts = time.time() if now is None else float(now)
    cache_path = (state_dir or STATE_DIR) / cache_name
    cached = read_json(cache_path, None)
    cached = cached if isinstance(cached, dict) else None
    if cached:
        # Upgrade legacy cache rows (resets_epoch=null written by the old parser)
        for key, win in extract_claude_windows(cached).items():
            cached[key] = win

    fresh_enough = (
        cached
        and not force
        and cached.get("schema") == CACHE_SCHEMA
        and (now_ts - float(cached.get("captured_at") or 0.0)) < max_age_sec
        and (cached.get("five_hour") or cached.get("seven_day"))
    )
    if fresh_enough:
        return dict(cached, account=account, label=label, source=cached.get("source") or "cache")

    token, exp = _read_oauth(cfg_dir)
    token_expired = bool(not token or (exp and exp < now_ts + 60.0))
    if allow_network and not token_expired:
        try:
            raw = (http_get or _http_get_usage)(token)
            windows = extract_claude_windows(raw if isinstance(raw, dict) else {})
            if windows:
                rec = {
                    "schema": CACHE_SCHEMA,
                    "account": account,
                    "label": label,
                    "source": "oauth_live",
                    "captured_at": now_ts,
                    "updated": datetime.fromtimestamp(now_ts, JST).strftime("%m/%d %H:%M"),
                    "token_expired": False,
                    **windows,
                }
                ensure_state_dir()
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(cache_path, rec)
                return rec
        except Exception:
            pass

    if cached:
        return dict(cached, account=account, label=label, token_expired=token_expired,
                    source=cached.get("source") or "cache")
    return {
        "account": account,
        "label": label,
        "source": "unavailable",
        "token_expired": token_expired,
        "captured_at": None,
        "updated": "--:--",
    }


def load_neon_usage(state_dir: Path | None = None) -> dict[str, Any]:
    raw = read_json((state_dir or STATE_DIR) / NEON_CACHE_NAME, {})
    if not isinstance(raw, dict) or not raw:
        return {"account": "neon", "label": "Neon", "source": "unavailable", "captured_at": None, "updated": "--:--"}
    out: dict[str, Any] = {
        "account": "neon",
        "label": "Neon",
        "source": "agy",
        "token_expired": False,
        "captured_at": raw.get("captured_at"),
        "updated": raw.get("updated") or "?",
    }
    for key in ("five_hour", "seven_day"):
        w = raw.get(key)
        if not isinstance(w, dict):
            continue
        rem, used = w.get("remaining_percentage"), w.get("used_percentage")
        if rem is None and used is not None:
            rem = 100.0 - float(used)
        elif used is None and rem is not None:
            used = 100.0 - float(rem)
        if used is None:
            continue
        resets_at = w.get("resets") or w.get("resets_at")
        ep = w.get("resets_epoch")
        if ep is None and resets_at:
            ep = parse_iso_epoch(resets_at)
        out[key] = {
            "used_percentage": float(used),
            "remaining_percentage": float(rem),
            "resets_at": resets_at,
            "resets_epoch": float(ep) if ep is not None else None,
        }
    return out


# ------------------------------------------------------------------ metrics

def compute_window_metrics(window: dict[str, Any] | None, window_key: str, *, now: float, stale: bool = False) -> dict[str, Any]:
    """Remaining %, used %, linear target used % and JST reset label for one window."""
    if not window:
        return {"left_pct": None, "used_pct": None, "target_used_pct": None, "reset_label": "-", "pace_tag": "-"}
    used, left = window.get("used_percentage"), window.get("remaining_percentage")
    if used is None and left is not None:
        used = 100.0 - float(left)
    elif left is None and used is not None:
        left = 100.0 - float(used)
    used_f = max(0.0, min(100.0, float(used))) if used is not None else 0.0
    left_f = max(0.0, min(100.0, float(left))) if left is not None else 100.0
    ep = window.get("resets_epoch")
    ceiling = GUARD_USED_CEILING[window_key]

    if ep is None:
        return {"left_pct": left_f, "used_pct": used_f, "target_used_pct": None,
                "reset_label": "stale" if stale else "待機", "pace_tag": "stale" if stale else "idle"}
    if ep <= now:
        return {"left_pct": 100.0, "used_pct": 0.0, "target_used_pct": 0.0, "reset_label": "↻済", "pace_tag": "reset"}

    rem_sec = ep - now
    elapsed = max(0.0, min(1.0, 1.0 - rem_sec / WINDOW_SECONDS[window_key]))
    target = elapsed * ceiling
    dt = datetime.fromtimestamp(ep, JST)
    reset_label = f"↻{dt:%H:%M}" if (window_key == "five_hour" or rem_sec < 24 * 3600) else f"↻{dt:%m/%d %H:%M}"
    diff = used_f - target
    if used_f >= ceiling:
        pace = "GUARD"
    elif abs(diff) <= 10.0:
        pace = "線形OK"
    elif diff < -10.0:
        pace = "余剰"
    else:
        pace = "先行"
    return {"left_pct": left_f, "used_pct": used_f, "target_used_pct": target, "reset_label": reset_label, "pace_tag": pace}


def _reset_cell(label: str, stale: bool, updated: str) -> str:
    hhmm = updated[-5:] if len(updated) >= 5 else updated
    if stale and label in ("-", "stale", "待機"):
        return f"期限切({hhmm})"
    return f"{label}*" if stale else label


def worker_status(now: float | None = None, cfg_dir: Path | None = None) -> list[dict[str, Any]]:
    """ai-worker backends: readiness (key presence only — values never read out), cooldown, calls."""
    now = time.time() if now is None else now
    base = cfg_dir or AI_WORKER_DIR
    st = (read_json(base / "state.json", {}) or {}).get("backends") or {}
    keys: set[str] = set()
    secrets = base / "secrets.env"
    if secrets.exists():
        for line in secrets.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                if v.strip().strip("\"'"):
                    keys.add(k.strip())
    rows = []
    for p in enabled_providers():
        if p.kind == "agy":
            continue  # the primary adapter, not an ai-worker delegate backend
        if p.kind == "claude_oauth":
            cfg = p.config_dir or (Path.home() / f".{p.id}")
            ready = (cfg / ".credentials.json").exists()
        elif p.env_key:
            ready = p.env_key in keys
        else:
            ready = False
        info = st.get(p.id) or {}
        cd = max(0, int(float(info.get("cooldown_until") or 0) - now))
        state = f"cool {cd // 60}m" if cd > 0 else ("ready" if ready else "未設定")
        rows.append({
            "name": p.id,
            "state": state,
            "calls": int(info.get("calls") or 0),
            "errors": int(info.get("errors") or 0),
            "last_used": info.get("last_used"),
        })
    return rows


# ------------------------------------------------------------------ board

def clip_board(text: str, limit: int = MAX_BOARD_LEN) -> str:
    """Hard 1,950-char guard that never leaves a code fence open."""
    if len(text) <= limit:
        return text
    tail = "\n-# …(省略)"
    out: list[str] = []
    size = 0
    in_fence = False
    for line in text.splitlines():
        extra = len(line) + 1
        reserve = len(tail) + (4 if (in_fence or line.startswith("```")) else 0)
        if size + extra + reserve > limit:
            break
        out.append(line)
        size += extra
        if line.startswith("```"):
            in_fence = not in_fence
    if in_fence:
        out.append("```")
    return "\n".join(out) + tail


def fit_cols(line: str, cols: int = MAX_COLS) -> str:
    if display_width(line) <= cols:
        return line
    out = ""
    for ch in line:
        if display_width(out + ch) > cols - 1:
            break
        out += ch
    return out + "…"


def build_quota_board(
    *,
    now: float | None = None,
    allow_network: bool = True,
    thresholds: Any = None,
    neon_mode: str | None = None,
    state_dir: Path | None = None,
    worker_cfg_dir: Path | None = None,
    http_get=None,
) -> str:
    """Board 2: `AI QUOTA & LINEAR PACE` (<=1,950 chars, <=48 cols)."""
    now_ts = time.time() if now is None else float(now)
    sd = state_dir or STATE_DIR
    recs = [
        load_neon_usage(sd),
        fetch_claude_usage("max", now=now_ts, allow_network=allow_network, state_dir=sd, http_get=http_get),
        fetch_claude_usage("pro", now=now_ts, allow_network=allow_network, state_dir=sd, http_get=http_get),
    ]
    table = ["ACCT    LEFT  USED/TGT  RESET(JST)", "------  ----  --------  ------------"]
    notes: list[str] = []
    for rec in recs:
        label = rec.get("label") or rec.get("account")
        cap = rec.get("captured_at")
        age = (now_ts - float(cap)) if cap else 1e9
        stale = bool(rec.get("token_expired") or age > STALE_SEC)
        upd = str(rec.get("updated") or "--:--")
        if rec.get("source") == "unavailable":
            notes.append(f"- {label}: 取得不可")
        elif rec.get("token_expired") and label != "Neon":
            notes.append(f"- {label}: OAuth 期限切（最終 `{upd}`）")
        elif age > STALE_SEC and cap:
            notes.append(f"- {label}: キャッシュ古め（最終 `{upd}`）")
        for wkey, wshort in (("five_hour", "5h"), ("seven_day", "1w")):
            m = compute_window_metrics(rec.get(wkey), wkey, now=now_ts, stale=stale)
            tag = f"{label}{wshort}" if len(label) >= 4 else f"{label} {wshort}"
            if m["left_pct"] is None:
                table.append(f"{tag:<6}     -      -/-    {_reset_cell('-', stale, upd)}")
                continue
            tgt = f"{m['target_used_pct']:>2.0f}%" if m["target_used_pct"] is not None else " - "
            table.append(
                f"{tag:<6}  {m['left_pct']:>3.0f}%  {m['used_pct']:>3.0f}%/{tgt:<4} {_reset_cell(m['reset_label'], stale, upd)}"
            )
            if m["target_used_pct"] is not None and (
                m["pace_tag"] == "GUARD"
                or (m["pace_tag"] == "先行" and (wkey == "seven_day" or m["used_pct"] >= 60.0))
            ):
                notes.append(
                    f"- {label} {wshort}: **{m['pace_tag']}** {m['used_pct']:.0f}%消化（目安 {m['target_used_pct']:.0f}%）"
                )

    wrows = ["BACKEND      STATE     CALLS  LAST"]
    for w in worker_status(now_ts, worker_cfg_dir):
        lu = datetime.fromtimestamp(float(w["last_used"]), JST).strftime("%m/%d %H:%M") if w.get("last_used") else "-"
        wrows.append(f"{w['name']:<12} {w['state']:<8} {w['calls']:>6}  {lu}")

    guard = "5h≤85% · 1w≤95% 消化"
    if thresholds is not None:
        eco = f"省エネ 5h<{thresholds.eco_5h:g}% / 1w<{thresholds.eco_1w:g}% · 代行 ≤{thresholds.exhausted:g}%"
    else:
        eco = ""
    stamp = datetime.fromtimestamp(now_ts, JST).strftime("%m/%d %H:%M JST")
    lines = [
        "## AI QUOTA & LINEAR PACE",
        f"-# {stamp} · `USED/TGT`=実消化/線形目安",
        "```text",
        *table,
        "```",
        "**ai-worker**",
        "```text",
        *wrows,
        "```",
        "**Guard**",
        f"- 上限: {guard}",
    ]
    if neon_mode:
        lines.append(f"- Neon: **{neon_mode}**")
    if eco:
        lines.append(f"- {eco}")
    lines.extend(notes)
    return clip_board("\n".join(fit_cols(ln) for ln in lines))
