//! Hook-side port of `devbridge/approval.py`: read / match / atomically consume grants.

use crate::audit::Audit;
use crate::paths::{add_suffix, file_name, norm_path, parent_dir, path_within};
use crate::pyfmt::{
    collapse_ws, dumps, obj, py_float, py_int, py_int_or0, py_iter_str, py_num, py_str, py_strip, truthy, PyErr, PyResult,
};
use serde_json::{Map, Value};
use std::fs::OpenOptions;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;

/// `ApprovalGrant` as seen through `from_dict` (raw values kept where Python keeps them raw).
#[derive(Debug, Clone)]
pub struct Grant {
    pub grant_id: Value,
    pub domain: Value,
    pub scope_paths: Vec<String>,
    pub scope_actions: Vec<String>,
    pub scope_commands: Vec<String>,
    pub expires_at: Value,
    pub max_uses: Value,
    pub used_count: Value,
    pub status: Value,
}

impl Grant {
    /// `ApprovalGrant.from_dict` — Err on TypeError (missing required field / non-iterable scope).
    pub fn from_dict(d: &Map<String, Value>) -> PyResult<Self> {
        for req in ["grant_id", "domain", "granted_by", "created_at", "expires_at"] {
            if !d.contains_key(req) {
                return Err(PyErr::new(format!("missing {req}")));
            }
        }
        Ok(Grant {
            grant_id: d["grant_id"].clone(),
            domain: d["domain"].clone(),
            scope_paths: py_iter_str(d.get("scope_paths"))?,
            scope_actions: py_iter_str(d.get("scope_actions"))?,
            scope_commands: py_iter_str(d.get("scope_commands"))?,
            expires_at: d["expires_at"].clone(),
            max_uses: d.get("max_uses").cloned().unwrap_or(Value::Null),
            used_count: d.get("used_count").cloned().unwrap_or(Value::from(0)),
            status: d.get("status").cloned().unwrap_or(Value::String("active".into())),
        })
    }

    fn is_status_active(&self) -> bool {
        self.status == Value::String("active".into())
    }

    /// `effective_status(now)`
    pub fn effective_status(&self, now: f64) -> PyResult<Value> {
        if !self.is_status_active() {
            return Ok(self.status.clone());
        }
        if now >= py_float(&self.expires_at)? {
            return Ok(Value::String("expired".into()));
        }
        if !self.max_uses.is_null() && py_num(&self.used_count)? >= py_int(&self.max_uses)? as f64 {
            return Ok(Value::String("consumed".into()));
        }
        Ok(Value::String("active".into()))
    }

    pub fn is_active(&self, now: f64) -> PyResult<bool> {
        Ok(self.effective_status(now)? == Value::String("active".into()))
    }

    pub fn covers_action(&self, action: &str) -> bool {
        self.scope_actions.iter().any(|a| a == action || (a == "protected_write" && action == "write"))
    }

    pub fn covers_path(&self, path: Option<&str>, cwd: Option<&str>) -> PyResult<bool> {
        let Some(p) = path else { return Ok(false) };
        let target = norm_path(p, cwd)?;
        Ok(self.scope_paths.iter().any(|sp| path_within(&target, sp)))
    }

    pub fn covers_command(&self, command: Option<&str>) -> bool {
        if self.scope_commands.is_empty() {
            return true;
        }
        let cmd = collapse_ws(command.unwrap_or(""));
        self.scope_commands.iter().any(|c| cmd == *c || cmd.starts_with(&format!("{c} ")))
    }

    /// `matches(...)` (short-circuit order preserved: errors only surface where Python's would)
    pub fn matches(&self, domain: &str, path: Option<&str>, action: &str, command: Option<&str>, cwd: Option<&str>, now: f64) -> PyResult<bool> {
        Ok(!domain.is_empty()
            && self.domain == Value::String(domain.into())
            && self.is_active(now)?
            && self.covers_action(action)
            && self.covers_path(path, cwd)?
            && self.covers_command(command))
    }
}

/// `_read(p)`
fn read_store(p: &str) -> PyResult<Map<String, Value>> {
    let data: Value = std::fs::read_to_string(p)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_else(|| Value::Object(Map::new()));
    let mut data = match data {
        Value::Object(m) if matches!(m.get("grants"), Some(Value::Array(_))) => m,
        Value::Object(m) => {
            let seq = py_int_or0(m.get("seq"))?;
            let mut n = Map::new();
            n.insert("seq".into(), Value::from(seq));
            n.insert("grants".into(), Value::Array(vec![]));
            n
        }
        _ => {
            let mut n = Map::new();
            n.insert("seq".into(), Value::from(0));
            n.insert("grants".into(), Value::Array(vec![]));
            n
        }
    };
    if !data.contains_key("seq") {
        data.insert("seq".into(), Value::from(0));
    }
    if let Some(Value::Array(g)) = data.get_mut("grants") {
        g.retain(|x| matches!(x, Value::Object(m) if m.get("grant_id").map(truthy).unwrap_or(false)));
    }
    Ok(data)
}

fn load_grants(p: &str) -> PyResult<Vec<Grant>> {
    let data = read_store(p)?;
    let mut out = Vec::new();
    if let Some(Value::Array(gs)) = data.get("grants") {
        for g in gs {
            if let Value::Object(m) = g {
                if let Ok(gr) = Grant::from_dict(m) {
                    out.push(gr);
                }
            }
        }
    }
    Ok(out)
}

/// `_expire_stale(data, now)`
fn expire_stale(data: &mut Map<String, Value>, now: f64) -> PyResult<()> {
    if let Some(Value::Array(gs)) = data.get_mut("grants") {
        for g in gs.iter_mut() {
            let Value::Object(m) = g else { continue };
            let Ok(gr) = Grant::from_dict(m) else { continue };
            let eff = gr.effective_status(now)?;
            if gr.is_status_active() && eff != Value::String("active".into()) {
                m.insert("status".into(), eff);
                m.insert("closed_at".into(), Value::from(now));
            }
        }
    }
    Ok(())
}

struct FlockGuard(std::fs::File);

impl Drop for FlockGuard {
    fn drop(&mut self) {
        unsafe {
            libc::flock(self.0.as_raw_fd(), libc::LOCK_UN);
        }
    }
}

/// Open `<path>.lock` (`a+`) and take `flock(LOCK_EX)`.
pub fn lock_exclusive(path: &str) -> PyResult<impl Drop> {
    std::fs::create_dir_all(parent_dir(path))?;
    let fh = OpenOptions::new().read(true).append(true).create(true).open(add_suffix(path, ".lock"))?;
    let rc = unsafe { libc::flock(fh.as_raw_fd(), libc::LOCK_EX) };
    if rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(FlockGuard(fh))
}

/// `_locked(path)`: flock + read + mutate + atomic `0600` rewrite when changed.
fn with_locked<T>(p: &str, f: impl FnOnce(&mut Map<String, Value>) -> PyResult<T>) -> PyResult<T> {
    let _guard = lock_exclusive(p)?;
    let mut data = read_store(p)?;
    let before = data.clone();
    let out = f(&mut data)?;
    if data != before || !std::path::Path::new(p).exists() {
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
        let tmp = format!("{}/.{}.tmp.{}.{}", parent_dir(p), file_name(p), std::process::id(), nanos);
        let res = (|| -> std::io::Result<()> {
            let mut f = OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(&tmp)?;
            f.write_all((dumps(&Value::Object(data.clone()), Some(2)) + "\n").as_bytes())?;
            f.flush()?;
            f.sync_all()?;
            std::fs::rename(&tmp, p)
        })();
        if let Err(e) = res {
            let _ = std::fs::remove_file(&tmp);
            return Err(e.into());
        }
    }
    Ok(out)
}

/// `check_approval` (read-only): narrowest scope first, then soonest expiry.
pub fn check_approval(
    domain: &str,
    target: Option<&str>,
    action: &str,
    command: Option<&str>,
    cwd: Option<&str>,
    file: &str,
    now: f64,
) -> PyResult<Option<Grant>> {
    if domain.is_empty() || action.is_empty() {
        return Ok(None);
    }
    let mut best: Option<(i64, f64, Grant)> = None;
    for g in load_grants(file)? {
        if !g.matches(domain, target, action, command, cwd, now)? {
            continue;
        }
        let width = -(g.scope_paths.iter().map(|p| p.chars().count()).max().unwrap_or(0) as i64);
        let exp = py_float(&g.expires_at)?;
        let better = match &best {
            None => true,
            Some((w, e, _)) => (width, exp) < (*w, *e),
        };
        if better {
            best = Some((width, exp, g));
        }
    }
    Ok(best.map(|(_, _, g)| g))
}

/// `consume_approval`: increment `used_count` of an active grant (+ audit `consume`).
pub fn consume_approval(grant_id: &Value, file: &str, now: f64, audit_meta: Vec<(&str, Value)>, audit: &Audit) -> PyResult<Option<Grant>> {
    let gid = py_strip(&py_str(grant_id)).to_uppercase();
    let gid_v = Value::String(gid.clone());
    let res = with_locked(file, |data| {
        expire_stale(data, now)?;
        let Some(Value::Array(gs)) = data.get_mut("grants") else { return Ok(None) };
        let Some(Value::Object(hit)) = gs.iter_mut().find(|g| g.get("grant_id") == Some(&gid_v)) else { return Ok(None) };
        if !Grant::from_dict(hit)?.is_active(now)? {
            return Ok(None);
        }
        let used = py_int_or0(hit.get("used_count"))? + 1;
        hit.insert("used_count".into(), Value::from(used));
        hit.insert("last_used_at".into(), Value::from(now));
        let mut gr = Grant::from_dict(hit)?;
        if !gr.max_uses.is_null() && py_num(&gr.used_count)? >= py_num(&gr.max_uses)? {
            hit.insert("status".into(), Value::String("consumed".into()));
            hit.insert("closed_at".into(), Value::from(now));
            gr = Grant::from_dict(hit)?;
        }
        Ok(Some(gr))
    })?;
    let Some(gr) = res else { return Ok(None) };
    let mut meta = vec![
        ("grant_id", Value::String(gid.clone())),
        ("used", gr.used_count.clone()),
        ("max_uses", gr.max_uses.clone()),
    ];
    meta.extend(audit_meta);
    audit.safe_log_event(
        "approval",
        crate::audit::EventFields {
            domain: gr.domain.clone(),
            actor: Value::String("agent".into()),
            action: Value::String("consume".into()),
            target: Value::String(gid),
            decision: Value::String("consume".into()),
            meta: obj(meta),
            ..Default::default()
        },
        now,
    );
    Ok(Some(gr))
}

/// `use_approval`: find + consume atomically (retries if a concurrent consumer won).
pub fn use_approval(
    domain: &str,
    target: Option<&str>,
    action: &str,
    command: Option<&str>,
    cwd: Option<&str>,
    file: &str,
    audit: &Audit,
) -> PyResult<Option<Grant>> {
    if domain.is_empty() || action.is_empty() {
        return Ok(None);
    }
    let now = crate::now();
    for _ in 0..3 {
        let Some(g) = check_approval(domain, target, action, command, cwd, file, now)? else { return Ok(None) };
        let meta = vec![
            ("target", target.map(|t| Value::String(t.into())).unwrap_or(Value::Null)),
            ("action", Value::String(action.into())),
        ];
        if let Some(used) = consume_approval(&g.grant_id, file, now, meta, audit)? {
            return Ok(Some(used));
        }
    }
    Ok(None)
}
