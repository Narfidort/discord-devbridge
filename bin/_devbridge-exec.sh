# shellcheck shell=bash
# Shared launcher for the bin/ wrappers (sourced, not executed).
#
# Runs `python -m <module> ...` against this repository checkout without
# installing the package, trying in order:
#   1. <repo>/.venv/bin/python  (created by `uv sync`)
#   2. `uv run` against the repository
#   3. system python3 with PYTHONPATH=<repo>
REPO_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

devbridge_exec() {
  local module="$1"
  shift
  if [ -x "$REPO_DIR/.venv/bin/python" ]; then
    exec env PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" "$REPO_DIR/.venv/bin/python" -m "$module" "$@"
  elif command -v uv >/dev/null 2>&1; then
    exec uv run --quiet --project "$REPO_DIR" python -m "$module" "$@"
  else
    exec env PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m "$module" "$@"
  fi
}
