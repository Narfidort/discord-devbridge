#!/usr/bin/env bash
# ai-worker.example.sh - multi-backend AI CLI dispatcher (sample)
#
# Design:
#   * Several AI coding CLIs / APIs are registered as "backends".
#   * `--backend auto` tries them in priority order (AI_WORKER_ORDER).
#   * When a backend reports a rate / usage limit, it is put on cooldown
#     (AI_WORKER_COOLDOWN_SEC) and the next backend is tried automatically.
#   * State (calls / errors / cooldown_until) is kept in
#     $AI_WORKER_CONFIG_DIR/state.json, which devbridge reads for its dashboard.
#
# Interface expected by devbridge (`bg-task run --worker <backend> --prompt ...`):
#   ai-worker --backend <auto|name> --cwd <dir> [--model M] [--mode agent|ask] "<prompt>"
#   ai-worker --status
#
# Install (example):
#   cp scripts/ai-worker.example.sh ~/.local/bin/ai-worker && chmod +x ~/.local/bin/ai-worker
#   mkdir -p ~/.config/ai-worker && chmod 700 ~/.config/ai-worker
#   # optional secrets (chmod 600): ~/.config/ai-worker/secrets.env
#   #   ANTHROPIC_API_KEY=sk-ant-...
#
# Requirements: bash, python3 (for JSON state), and whichever CLIs you enable.
set -uo pipefail

CONFIG_DIR="${AI_WORKER_CONFIG_DIR:-$HOME/.config/ai-worker}"
STATE_FILE="$CONFIG_DIR/state.json"
SECRETS_FILE="$CONFIG_DIR/secrets.env"
COOLDOWN_SEC="${AI_WORKER_COOLDOWN_SEC:-1800}"
ORDER="${AI_WORKER_ORDER:-claude-primary claude-secondary claude-api custom}"

# Each Claude Code login lives in its own CLAUDE_CONFIG_DIR.
CLAUDE_PRIMARY_DIR="${AI_WORKER_CLAUDE_PRIMARY_DIR:-$HOME/.claude}"
CLAUDE_SECONDARY_DIR="${AI_WORKER_CLAUDE_SECONDARY_DIR:-$HOME/.claude-secondary}"
# Optional: any other CLI that reads the prompt from stdin and prints the answer.
CUSTOM_CMD="${AI_WORKER_CUSTOM_CMD:-}"

RATE_LIMIT_RE='rate.?limit|usage limit|hit your limit|quota|overloaded|too many requests|429'

if [ -f "$SECRETS_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$SECRETS_FILE"
  set +a
fi

# ----------------------------------------------------------------- state helpers
state_py() {
  mkdir -p "$CONFIG_DIR"
  python3 - "$STATE_FILE" "$@" <<'PY'
import json, sys, time
from pathlib import Path
path = Path(sys.argv[1]); op = sys.argv[2]; args = sys.argv[3:]
try:
    st = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    st = {"backends": {}}
b = st.setdefault("backends", {})
now = int(time.time())
if op == "cooldown":          # -> remaining seconds
    print(max(0, int(b.get(args[0], {}).get("cooldown_until", 0)) - now))
    sys.exit(0)
if op == "calls":
    print(int(b.get(args[0], {}).get("calls", 0)))
    sys.exit(0)
if op == "record":            # name ok|err rate_limited(0/1) cooldown_sec [error]
    name, res, rl, cd = args[0], args[1], args[2], int(args[3])
    info = b.setdefault(name, {"calls": 0, "errors": 0})
    info["calls"] = int(info.get("calls", 0)) + 1
    info["last_used"] = now
    if res == "ok":
        info["cooldown_until"] = 0
        info["last_error"] = ""
    else:
        info["errors"] = int(info.get("errors", 0)) + 1
        info["last_error"] = (args[4] if len(args) > 4 else "")[:300]
        if rl == "1":
            info["cooldown_until"] = now + cd
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
PY
}

# ----------------------------------------------------------------- backends
backend_ready() {
  case "$1" in
    claude-primary)   command -v claude >/dev/null && [ -d "$CLAUDE_PRIMARY_DIR" ] ;;
    claude-secondary) command -v claude >/dev/null && [ -d "$CLAUDE_SECONDARY_DIR" ] ;;
    claude-api)       command -v claude >/dev/null && [ -n "${ANTHROPIC_API_KEY:-}" ] ;;
    custom)           [ -n "$CUSTOM_CMD" ] ;;
    *) return 1 ;;
  esac
}

run_claude() { # <config_dir> <use_api_key 0/1>
  local cfg="$1" use_key="$2"
  local -a cmd=(claude -p --output-format text --permission-mode bypassPermissions)
  [ -n "$MODEL" ] && cmd+=(--model "$MODEL")
  if [ "$use_key" = 1 ]; then
    (cd "$CWD" && env -u ANTHROPIC_BASE_URL CLAUDE_CONFIG_DIR="$cfg" "${cmd[@]}" <<<"$PROMPT")
  else
    (cd "$CWD" && env -u ANTHROPIC_API_KEY -u ANTHROPIC_BASE_URL CLAUDE_CONFIG_DIR="$cfg" "${cmd[@]}" <<<"$PROMPT")
  fi
}

run_backend() {
  case "$1" in
    claude-primary)   run_claude "$CLAUDE_PRIMARY_DIR" 0 ;;
    claude-secondary) run_claude "$CLAUDE_SECONDARY_DIR" 0 ;;
    claude-api)       run_claude "${AI_WORKER_CLAUDE_API_DIR:-$CONFIG_DIR/claude-api}" 1 ;;
    custom)           (cd "$CWD" && bash -c "$CUSTOM_CMD" <<<"$PROMPT") ;;
    *) echo "unknown backend: $1" >&2; return 2 ;;
  esac
}

show_status() {
  printf '%-17s %-9s %-6s %s\n' Backend Status Calls Cooldown
  printf '%s\n' "------------------------------------------------"
  for b in $ORDER; do
    local cd calls status
    cd="$(state_py cooldown "$b")"; calls="$(state_py calls "$b")"
    if ! backend_ready "$b"; then status=UNCONFIG
    elif [ "$cd" -gt 0 ]; then status=COOLDOWN
    else status=READY; fi
    printf '%-17s %-9s %-6s %s\n' "$b" "$status" "$calls" "$([ "$cd" -gt 0 ] && echo "$((cd / 60))m" || echo -)"
  done
}

usage() {
  sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

# ----------------------------------------------------------------- args
BACKEND=auto; CWD="."; MODEL=""; MODE=agent; PROMPT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --backend) BACKEND="$2"; shift 2 ;;
    --cwd)     CWD="$2"; shift 2 ;;
    --model)   MODEL="$2"; shift 2 ;;
    --mode)    MODE="$2"; shift 2 ;;   # "ask" is accepted for compatibility; all sample backends run as agents
    --status)  show_status; exit 0 ;;
    -h|--help) usage 0 ;;
    --) shift; PROMPT="$*"; break ;;
    *)  PROMPT="${PROMPT:+$PROMPT }$1"; shift ;;
  esac
done
: "$MODE"
if [ -z "$PROMPT" ] && [ ! -t 0 ]; then PROMPT="$(cat)"; fi
[ -z "$PROMPT" ] && { echo "Error: prompt is required" >&2; usage 2; }
CWD="$(cd "$CWD" && pwd)" || { echo "Error: bad --cwd" >&2; exit 2; }

if [ "$BACKEND" = auto ]; then
  candidates=()
  for b in $ORDER; do
    backend_ready "$b" || continue
    [ "$(state_py cooldown "$b")" -gt 0 ] && continue
    candidates+=("$b")
  done
  if [ ${#candidates[@]} -eq 0 ]; then
    echo "Error: no ready backend (all unconfigured or cooling down). See: ai-worker --status" >&2
    exit 2
  fi
else
  candidates=("$BACKEND")
fi

last_err=""
for b in "${candidates[@]}"; do
  echo "[ai-worker] backend=$b cwd=$CWD" >&2
  errf="$(mktemp)"
  out="$(run_backend "$b" 2>"$errf")"; rc=$?
  err="$(cat "$errf")"; rm -f "$errf"
  if [ $rc -eq 0 ] && [ -n "$out" ]; then
    state_py record "$b" ok 0 "$COOLDOWN_SEC"
    printf '%s\n' "$out"
    exit 0
  fi
  rl=0
  if printf '%s\n%s' "$err" "$out" | grep -Eiq "$RATE_LIMIT_RE"; then rl=1; fi
  state_py record "$b" err "$rl" "$COOLDOWN_SEC" "${err:-$out}"
  last_err="[$b] rc=$rc: $(printf '%s' "${err:-$out}" | tail -c 300)"
  echo "[ai-worker] $b failed (rate_limited=$rl), trying next..." >&2
  [ "$BACKEND" != auto ] && break
done

echo "Error: all candidate backends failed. Last error: $last_err" >&2
exit 1
