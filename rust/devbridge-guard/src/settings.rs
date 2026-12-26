//! Environment / file locations (mirrors the module-level constants of the Python hook).

use crate::paths::pathlib_str;
use std::path::Path;

#[derive(Debug, Clone)]
pub struct Settings {
    pub root: String,
    pub ownership_file: String,
    pub state_dir: String,
    pub locks_file: String,
    pub approvals_file: String,
    pub audit_file: String,
    pub audit_max_bytes: i64,
    pub mode_file: String,
    pub hook_log: String,
    /// `devbridge.approval` / `devbridge.audit` importable (Python fails the import on a
    /// malformed `DEVBRIDGE_AUDIT_MAX_BYTES` / `DEVBRIDGE_TZ_OFFSET_HOURS`; the hook then runs
    /// without approvals and without the structured audit log).
    pub layers_ok: bool,
}

/// `os.environ.get(name)` treating "" as unset (`env or default`).
pub fn env_nonempty(name: &str) -> Option<String> {
    std::env::var_os(name).map(|v| v.to_string_lossy().into_owned()).filter(|v| !v.is_empty())
}

/// `os.environ.get(name, "")`
pub fn env_str(name: &str) -> String {
    std::env::var_os(name).map(|v| v.to_string_lossy().into_owned()).unwrap_or_default()
}

/// `os.environ.get(name)` -> None when unset
pub fn env_opt(name: &str) -> Option<String> {
    std::env::var_os(name).map(|v| v.to_string_lossy().into_owned())
}

fn py_int_env(v: &str) -> Option<i64> {
    crate::pyfmt::py_int(&serde_json::Value::String(v.to_string())).ok()
}

fn is_root_marker(dir: &Path) -> bool {
    dir.join("devbridge").join("agy_hook.py").is_file() || dir.join("ownership.json").is_file() || dir.join(".state").is_dir()
}

/// `DEVBRIDGE_ROOT`, else the nearest ancestor of the executable that looks like a
/// devbridge checkout (`devbridge/agy_hook.py`, `ownership.json` or `.state/`), else cwd.
pub fn resolve_root() -> String {
    if let Some(r) = env_nonempty("DEVBRIDGE_ROOT") {
        return pathlib_str(&r);
    }
    if let Ok(exe) = std::env::current_exe() {
        let exe = std::fs::canonicalize(&exe).unwrap_or(exe);
        let mut cur = exe.parent();
        while let Some(d) = cur {
            if is_root_marker(d) {
                return d.to_string_lossy().into_owned();
            }
            cur = d.parent();
        }
    }
    std::env::current_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| ".".into())
}

fn under(dir: &str, name: &str) -> String {
    if dir.ends_with('/') {
        format!("{dir}{name}")
    } else {
        format!("{dir}/{name}")
    }
}

impl Settings {
    pub fn from_env() -> Self {
        let root = resolve_root();
        let path_env = |name: &str, default: String| env_nonempty(name).map(|v| pathlib_str(&v)).unwrap_or(default);
        let state_dir = path_env("DEVBRIDGE_STATE_DIR", under(&root, ".state"));
        let ownership_file = path_env("DEVBRIDGE_OWNERSHIP_FILE", under(&root, "ownership.json"));
        let locks_file = path_env("DEVBRIDGE_LOCKS_FILE", under(&state_dir, "locks.json"));
        let approvals_file = path_env("DEVBRIDGE_APPROVALS_FILE", under(&state_dir, "approvals.json"));
        let audit_file = path_env("DEVBRIDGE_AUDIT_FILE", under(&state_dir, "audit.jsonl"));
        let mut layers_ok = true;
        let audit_max_bytes = match env_nonempty("DEVBRIDGE_AUDIT_MAX_BYTES") {
            None => 5 * 1024 * 1024,
            Some(v) => py_int_env(&v).unwrap_or_else(|| {
                layers_ok = false;
                0
            }),
        };
        if let Some(tz) = env_nonempty("DEVBRIDGE_TZ_OFFSET_HOURS") {
            match py_int_env(&tz) {
                Some(h) if (-23..=23).contains(&h) => {}
                _ => layers_ok = false,
            }
        }
        Settings {
            mode_file: under(&state_dir, "neon-mode.json"),
            hook_log: under(&state_dir, "agy-hook.log"),
            root,
            ownership_file,
            state_dir,
            locks_file,
            approvals_file,
            audit_file,
            audit_max_bytes,
            layers_ok,
        }
    }
}
