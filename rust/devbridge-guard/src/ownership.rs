//! Port of the read-only parts of `devbridge/ownership.py` used by the hook.

use crate::paths::{home_dir, norm_path, path_within, paths_overlap};
use crate::pyfmt::{py_float_or0, py_str, py_str_opt, py_strip, truthy, PyResult};
use crate::settings::env_str;
use serde_json::{Map, Value};

pub const GLOBAL: &str = "global";
pub const OWNER_ONLY: &str = "owner_only";

pub type Lock = Map<String, Value>;

#[derive(Debug, Clone, Default)]
pub struct Domain {
    pub name: String,
    pub channels: Vec<String>,
    pub owned_paths: Vec<String>,
    pub can_borrow_mut: bool,
}

#[derive(Debug, Clone, Default)]
pub struct Ownership {
    pub control_domain_raw: Option<Value>,
    pub domains: Vec<Domain>,
    pub protected_paths: Vec<String>,
    pub scratch_paths: Option<Vec<Value>>,
}

fn str_list(v: Option<&Value>) -> Vec<String> {
    match v {
        Some(Value::Array(a)) => a.iter().map(py_str).filter(|s| !py_strip(s).is_empty()).collect(),
        _ => vec![],
    }
}

impl Ownership {
    /// `minimal_ownership()`
    pub fn minimal() -> Self {
        let chans = env_str("DEVBRIDGE_GLOBAL_CHANNEL_ID")
            .split(',')
            .map(|c| py_strip(c).to_string())
            .filter(|c| !c.is_empty())
            .collect();
        Ownership {
            control_domain_raw: Some(Value::String(GLOBAL.into())),
            domains: vec![Domain { name: GLOBAL.into(), channels: chans, owned_paths: vec![], can_borrow_mut: false }],
            protected_paths: vec![],
            scratch_paths: None,
        }
    }

    /// `_sanitize(data)`
    pub fn from_value(data: &Map<String, Value>) -> Self {
        let mut domains = Vec::new();
        if let Some(Value::Object(doms)) = data.get("domains") {
            for (name, dom) in doms {
                let Value::Object(d) = dom else { continue };
                if py_strip(name).is_empty() {
                    continue;
                }
                domains.push(Domain {
                    name: name.clone(),
                    channels: str_list(d.get("channels")),
                    owned_paths: str_list(d.get("owned_paths")),
                    can_borrow_mut: d.get("can_borrow_mut").map(truthy).unwrap_or(false),
                });
            }
        }
        let protected_paths = match data.get(OWNER_ONLY) {
            Some(Value::Object(oo)) => str_list(oo.get("protected_paths")),
            _ => vec![],
        };
        let scratch_paths = match data.get("scratch_paths") {
            Some(Value::Array(a)) => Some(a.clone()),
            _ => None,
        };
        Ownership { control_domain_raw: data.get("control_domain").cloned(), domains, protected_paths, scratch_paths }
    }

    /// `load_ownership(path)`
    pub fn load(path: &str) -> Self {
        let Ok(text) = std::fs::read_to_string(path) else { return Self::minimal() };
        match serde_json::from_str::<Value>(&text) {
            Ok(Value::Object(m)) => Self::from_value(&m),
            _ => Self::minimal(),
        }
    }

    pub fn domain(&self, name: &str) -> Option<&Domain> {
        self.domains.iter().find(|d| d.name == name)
    }

    pub fn has_domain(&self, name: &str) -> bool {
        self.domain(name).is_some()
    }

    /// `control_domain(data)`
    pub fn control_domain(&self) -> String {
        match &self.control_domain_raw {
            Some(Value::String(s)) if !py_strip(s).is_empty() => s.clone(),
            _ => GLOBAL.into(),
        }
    }

    /// `is_control_domain(domain, data)`
    pub fn is_control_domain(&self, domain: Option<&str>) -> bool {
        match domain {
            Some(d) if !d.is_empty() => d == self.control_domain() && self.has_domain(d),
            _ => false,
        }
    }

    /// `domain_for_channel`
    pub fn domain_for_channel(&self, channel_id: &str) -> Option<String> {
        if channel_id.is_empty() {
            return None;
        }
        self.domains.iter().find(|d| d.channels.iter().any(|c| c == channel_id)).map(|d| d.name.clone())
    }

    /// `resolve_domain` (threads inherit the parent channel's domain)
    pub fn resolve_domain(&self, channel_id: &str, parent: &str, fallback: &str) -> Option<String> {
        self.domain_for_channel(channel_id)
            .or_else(|| self.domain_for_channel(parent))
            .or_else(|| if self.has_domain(fallback) { Some(fallback.to_string()) } else { None })
    }

    /// `scratch_prefixes(data)`
    pub fn scratch_prefixes(&self) -> PyResult<Vec<String>> {
        match &self.scratch_paths {
            Some(list) => {
                let mut out = Vec::new();
                for p in list {
                    let s = py_str(p);
                    if !py_strip(&s).is_empty() && norm_path(&s, None)? != "/" {
                        out.push(s);
                    }
                }
                Ok(out)
            }
            None => {
                let home = home_dir().unwrap_or_default();
                let brain = crate::paths::pathlib_str(&format!("{home}/.gemini/antigravity-cli/brain"));
                Ok(vec!["/tmp".into(), brain])
            }
        }
    }

    pub fn is_scratch(&self, path: &str) -> PyResult<bool> {
        for p in self.scratch_prefixes()? {
            if path_within(path, &norm_path(&p, None)?) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// `owner_of_path` (longest owned path wins; first one on ties)
    pub fn owner_of_path(&self, path: &str) -> PyResult<Option<String>> {
        let mut best: Option<String> = None;
        let mut best_len: i64 = -1;
        for d in &self.domains {
            for op in &d.owned_paths {
                let n = norm_path(op, None)?;
                let len = n.chars().count() as i64;
                if path_within(path, &n) && len > best_len {
                    best = Some(d.name.clone());
                    best_len = len;
                }
            }
        }
        Ok(best)
    }

    /// `protected_match`
    pub fn protected_match(&self, path: &str) -> PyResult<Option<String>> {
        for pp in &self.protected_paths {
            let n = norm_path(pp, None)?;
            if path_within(path, &n) {
                return Ok(Some(n));
            }
        }
        Ok(None)
    }

    pub fn writable_paths(&self, domain: Option<&str>) -> Vec<String> {
        domain.and_then(|d| self.domain(d)).map(|d| d.owned_paths.clone()).unwrap_or_default()
    }
}

/// `load_active_locks` — Err where Python's `float(expires_at)` would raise.
pub fn load_active_locks(path: &str, now: f64) -> PyResult<Vec<Lock>> {
    let Ok(text) = std::fs::read_to_string(path) else { return Ok(vec![]) };
    let Ok(Value::Object(data)) = serde_json::from_str::<Value>(&text) else { return Ok(vec![]) };
    let Some(Value::Array(locks)) = data.get("locks") else { return Ok(vec![]) };
    let mut out = Vec::new();
    for lk in locks {
        if let Value::Object(m) = lk {
            if py_float_or0(m.get("expires_at"))? > now {
                out.push(m.clone());
            }
        }
    }
    Ok(out)
}

pub fn is_path_like(resource: &str) -> bool {
    let r = py_strip(resource);
    r.starts_with('/') || r.starts_with('~') || r.starts_with("./") || r.starts_with("../")
}

/// `lock_conflict`: a live lock held by *another* channel overlapping `path`.
pub fn lock_conflict(path: &str, locks: &[Lock], channel_id: &str, now: f64) -> PyResult<Option<Lock>> {
    for lk in locks {
        if py_float_or0(lk.get("expires_at"))? <= now {
            continue;
        }
        let holder = match lk.get("channel_id") {
            Some(v) if truthy(v) => py_str(v),
            _ => String::new(),
        };
        if !channel_id.is_empty() && holder == channel_id {
            continue;
        }
        let res = match lk.get("resource") {
            Some(v) if truthy(v) => py_str(v),
            _ => String::new(),
        };
        if !is_path_like(&res) {
            continue;
        }
        if paths_overlap(path, &norm_path(&res, None)?) {
            return Ok(Some(lk.clone()));
        }
    }
    Ok(None)
}

fn or_default(v: Option<&Value>, d: &str) -> String {
    match v {
        Some(x) if truthy(x) => py_str(x),
        _ => d.to_string(),
    }
}

/// `_lock_msg`
pub fn lock_msg(lk: &Lock) -> String {
    let who = crate::pyfmt::first_truthy(&[lk.get("channel_name"), lk.get("channel_id")])
        .map(py_str)
        .unwrap_or_else(|| "owner shell".into());
    let exp = py_float_or0(lk.get("expires_at")).unwrap_or(0.0);
    let left = ((exp - crate::now()).trunc() as i64).max(0);
    format!(
        "`{}` は {}（domain `{}`）が ops-lock `{}` で排他中です（残り {}分 / 理由: {}）。解放を待つか、所有者に `ops-req` で依頼してください。",
        py_str_opt(lk.get("resource")),
        who,
        or_default(lk.get("domain"), "?"),
        py_str_opt(lk.get("id")),
        left / 60,
        or_default(lk.get("reason"), "-"),
    )
}

pub fn req_hint(owner: &str) -> String {
    format!("変更が必要なら所有ドメインへ通達してください: `ops-req submit --to {owner} --title \"<件名>\" --body \"<詳細>\"`")
}

#[derive(Debug, Clone)]
pub struct AccessDecision {
    pub allowed: bool,
    pub reason: String,
    pub owner: Option<String>,
    pub warning: String,
    pub lock: Option<Lock>,
}

impl AccessDecision {
    fn new(allowed: bool, reason: String, owner: Option<String>) -> Self {
        AccessDecision { allowed, reason, owner, warning: String::new(), lock: None }
    }
}

/// `check_write_access` (borrow checker)
#[allow(clippy::too_many_arguments)] // mirrors the Python signature
pub fn check_write_access(
    channel_id: &str,
    parent: &str,
    target: &str,
    locks: &[Lock],
    data: &Ownership,
    domain_hint: &str,
    cwd: Option<&str>,
    now: f64,
) -> PyResult<AccessDecision> {
    let path = norm_path(target, cwd)?;
    let domain = data.resolve_domain(channel_id, parent, domain_hint);
    let can_borrow = domain.as_deref().and_then(|d| data.domain(d)).map(|d| d.can_borrow_mut).unwrap_or(false);
    let label = domain.clone().unwrap_or_else(|| "未登録チャンネル".into());
    let ctl = data.control_domain();

    if data.is_scratch(&path)? {
        return Ok(AccessDecision::new(true, "scratch".into(), None));
    }
    let conflict = lock_conflict(&path, locks, channel_id, now)?;
    let lock_deny = |lk: &Lock, owner: Option<String>| AccessDecision {
        allowed: false,
        reason: format!("devbridge borrow-check: {}", lock_msg(lk)),
        owner,
        warning: String::new(),
        lock: Some(lk.clone()),
    };
    if let Some(protected) = data.protected_match(&path)? {
        if !data.is_control_domain(domain.as_deref()) {
            return Ok(AccessDecision::new(
                false,
                format!(
                    "devbridge borrow-check: `{path}` はオーナー専用の本番領域（`{protected}`）です。`{label}` からは書き込めません。{}",
                    req_hint(&ctl)
                ),
                Some(OWNER_ONLY.into()),
            ));
        }
        if let Some(lk) = &conflict {
            return Ok(lock_deny(lk, Some(OWNER_ONLY.into())));
        }
        let mut d = AccessDecision::new(true, "owner_only (global)".into(), Some(OWNER_ONLY.into()));
        d.warning = format!("WARNING: `{protected}` はオーナー専用の本番領域です（global 権限で許可・記録済み）。");
        return Ok(d);
    }

    let owner = data.owner_of_path(&path)?;
    if let Some(o) = &owner {
        if Some(o) == domain.as_ref() {
            if let Some(lk) = &conflict {
                return Ok(lock_deny(lk, owner.clone()));
            }
            return Ok(AccessDecision::new(true, "owned".into(), owner.clone()));
        }
        if can_borrow {
            if let Some(lk) = &conflict {
                return Ok(lock_deny(lk, owner.clone()));
            }
            return Ok(AccessDecision::new(true, format!("borrow_mut from {o}"), owner.clone()));
        }
        return Ok(AccessDecision::new(
            false,
            format!("devbridge borrow-check: `{path}` はドメイン `{o}` の所有物です（`{label}` は借用不可）。{}", req_hint(o)),
            owner.clone(),
        ));
    }

    if can_borrow {
        if let Some(lk) = &conflict {
            return Ok(lock_deny(lk, None));
        }
        return Ok(AccessDecision::new(true, "unowned (borrow_mut)".into(), None));
    }
    let own: Vec<String> = data.writable_paths(domain.as_deref()).iter().map(|p| format!("`{p}`")).collect();
    let own = if own.is_empty() { "なし".to_string() } else { own.join(", ") };
    Ok(AccessDecision::new(
        false,
        format!(
            "devbridge borrow-check: `{path}` はどのドメインにも属さない領域で、`{label}` からは書き込めません（書き込み可: {own} と `/tmp/`）。{}",
            req_hint(&ctl)
        ),
        None,
    ))
}
