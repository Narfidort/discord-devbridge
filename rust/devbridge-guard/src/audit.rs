//! Hook-side port of `devbridge/audit.py`: masked, flock'ed, rotated JSONL append.

use crate::approval::lock_exclusive;
use crate::paths::add_suffix;
use crate::pyfmt::{clip, dumps, fold_dotless_i, needs_i_fold, py_str, round3, truthy};
use regex::{Captures, Regex};
use serde_json::{Map, Value};
use std::fs::OpenOptions;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::sync::{LazyLock, OnceLock};

pub const MASK: &str = "***";
macro_rules! secret_key {
    () => {
        r"(?:[A-Za-z0-9_\-]*(?:token|secret|passw(?:or)?d|passwd|pwd|api[_\-]?key|apikey|auth|credential|private[_\-]?key|access[_\-]?key|session[_\-]?id|cookie)[A-Za-z0-9_\-]*)"
    };
}
const KEY_WORDS: &[&str] = &[
    "token", "secret", "passw", "pwd", "api", "auth", "credential", "private", "access", "session", "cookie",
];

enum Repl {
    Template(&'static str),
    /// PEM block: Python's `$` also matches before a final "\n" (kept unmasked)
    PrivateKey,
}

/// One `_SECRET_PATTERNS` entry. Regexes are compiled lazily and only when a cheap literal
/// pre-check (on the ASCII-lowercased text) says the pattern could match at all.
struct SecretPat {
    src: &'static str,
    /// `(?i)` pattern: also needs Python's dotless/dotted-i folding
    ci: bool,
    any_of: &'static [&'static str],
    also: Option<&'static str>,
    repl: Repl,
    re: OnceLock<Regex>,
}

const fn pat(src: &'static str, any_of: &'static [&'static str], also: Option<&'static str>, repl: Repl) -> SecretPat {
    let b = src.as_bytes();
    let ci = b.len() > 4 && b[0] == b'(' && b[1] == b'?' && b[2] == b'i' && b[3] == b')';
    SecretPat { src, ci, any_of, also, repl, re: OnceLock::new() }
}

static SECRET_PATTERNS: [SecretPat; 14] = [
    pat(
        r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\n\z|\z)",
        &["-----begin "],
        None,
        Repl::PrivateKey,
    ),
    pat(
        r#"(?i)(authorization["']?\s*[:=]\s*["']?(?:bot|basic|bearer)\s+)[^\s"',;]+"#,
        &["authorization"],
        None,
        Repl::Template("${1}***"),
    ),
    pat(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}", &["bearer"], None, Repl::Template("${1} ***")),
    pat(
        concat!(r"(?i)(\b", secret_key!(), r#"\b["']?\s*[:=]\s*["']?)([^\s"',;&]+)"#),
        KEY_WORDS,
        None,
        Repl::Template("${1}***"),
    ),
    pat(concat!(r"(?i)(--", secret_key!(), r#"(?:=|\s+))([^\s"']+)"#), KEY_WORDS, Some("--"), Repl::Template("${1}***")),
    pat(r"(?i)\b([a-z][a-z0-9+.\-]*://[^/\s:@]+:)([^@\s/]+)(@)", &["://"], None, Repl::Template("${1}***${3}")),
    pat(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}", &["sk-"], None, Repl::Template("sk-***")),
    pat(r"\bgh[pousr]_[A-Za-z0-9]{20,}", &["gh"], None, Repl::Template("gh_***")),
    pat(r"\bgithub_pat_[A-Za-z0-9_]{20,}", &["github_pat_"], None, Repl::Template("github_pat_***")),
    pat(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}", &["xox"], None, Repl::Template("xox-***")),
    pat(r"\bAKIA[0-9A-Z]{16}\b", &["akia"], None, Repl::Template("AKIA***")),
    pat(r"\bAIza[0-9A-Za-z_\-]{30,}", &["aiza"], None, Repl::Template("AIza***")),
    pat(
        r"\b[MNO][A-Za-z0-9_\-]{23,27}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,40}\b",
        &["."],
        None,
        Repl::Template("discord-token-***"),
    ),
    pat(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}", &["eyj"], None, Repl::Template("jwt-***")),
];

// `re.match(r"(?i)^KEY$", k)`: Python's `$` also matches before one trailing newline.
static SECRET_KEY_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(concat!(r"(?i)\A", secret_key!(), r"\n?\z")).unwrap());

const FOLD_CHARS: [char; 4] = ['\u{212A}', '\u{17F}', '\u{131}', '\u{130}'];

/// `_SECRET_KEY_RE.match(k)` (cheap literal pre-check first).
fn is_secret_key(k: &str) -> bool {
    if !KEY_WORDS.iter().any(|w| k.to_ascii_lowercase().contains(w)) && !k.contains(FOLD_CHARS) {
        return false;
    }
    if needs_i_fold(k) {
        return SECRET_KEY_RE.is_match(&fold_dotless_i(k).0);
    }
    SECRET_KEY_RE.is_match(k)
}

/// Expand a `${n}` replacement template against capture spans of the *original* text.
fn expand(tpl: &str, spans: &[Option<(usize, usize)>], orig: &str, out: &mut String) {
    let mut rest = tpl;
    while let Some(i) = rest.find("${") {
        out.push_str(&rest[..i]);
        let j = rest[i..].find('}').map(|j| i + j).unwrap_or(rest.len() - 1);
        if let Ok(n) = rest[i + 2..j].parse::<usize>() {
            if let Some(Some((a, b))) = spans.get(n) {
                out.push_str(&orig[*a..*b]);
            }
        }
        rest = &rest[j + 1..];
    }
    out.push_str(rest);
}

/// `pat.sub(repl, text)` with Python's IGNORECASE `i` folding: match on the folded text,
/// copy everything from the original.
fn replace_folded(re: &Regex, text: &str, repl: &Repl) -> String {
    let (folded, map) = fold_dotless_i(text);
    let mut out = String::with_capacity(text.len());
    let mut last = 0usize;
    for c in re.captures_iter(&folded) {
        let m = c.get(0).expect("group 0");
        let (ms, me) = (map[m.start()], map[m.end()]);
        out.push_str(&text[last..ms]);
        match repl {
            Repl::Template(t) => {
                let spans: Vec<Option<(usize, usize)>> = (0..c.len()).map(|g| c.get(g).map(|x| (map[x.start()], map[x.end()]))).collect();
                expand(t, &spans, text, &mut out);
            }
            Repl::PrivateKey => out.push_str(&private_key_repl(&text[ms..me])),
        }
        last = me;
    }
    out.push_str(&text[last..]);
    out
}

fn private_key_repl(m: &str) -> String {
    let tail = if m.ends_with('\n') { "\n" } else { "" };
    format!("-----PRIVATE KEY {MASK}-----{tail}")
}

fn mask_str(s: &str) -> String {
    let mut out = s.to_string();
    for p in SECRET_PATTERNS.iter() {
        // (?i) also folds KELVIN SIGN / LONG S / dotless & dotted I onto ASCII: no shortcut then
        if !out.contains(FOLD_CHARS) {
            let low = out.to_ascii_lowercase();
            if !p.any_of.iter().any(|n| low.contains(n)) || p.also.is_some_and(|a| !low.contains(a)) {
                continue;
            }
        }
        let re = p.re.get_or_init(|| Regex::new(p.src).expect("secret pattern"));
        if p.ci && needs_i_fold(&out) {
            if re.is_match(&fold_dotless_i(&out).0) {
                out = replace_folded(re, &out, &p.repl);
            }
            continue;
        }
        if !re.is_match(&out) {
            continue;
        }
        out = match p.repl {
            Repl::Template(t) => re.replace_all(&out, t).into_owned(),
            Repl::PrivateKey => re.replace_all(&out, |c: &Captures| private_key_repl(c.get(0).map(|m| m.as_str()).unwrap_or(""))).into_owned(),
        };
    }
    out
}

/// `mask_secrets(value)`
pub fn mask_secrets(v: &Value) -> Value {
    match v {
        Value::String(s) => Value::String(mask_str(s)),
        Value::Object(m) => {
            let mut res = Map::new();
            for (k, x) in m {
                let empty = match x {
                    Value::Null | Value::Bool(_) | Value::Number(_) => true,
                    Value::String(s) => s.is_empty(),
                    Value::Array(a) => a.is_empty(),
                    Value::Object(o) => o.is_empty(),
                };
                if !empty && is_secret_key(k) {
                    res.insert(k.clone(), Value::String(MASK.into()));
                } else {
                    res.insert(k.clone(), mask_secrets(x));
                }
            }
            Value::Object(res)
        }
        Value::Array(a) => Value::Array(a.iter().map(mask_secrets).collect()),
        other => other.clone(),
    }
}

/// Keyword arguments of `build_event` (Null = not given).
#[derive(Debug, Clone, Default)]
pub struct EventFields {
    pub domain: Value,
    pub channel_id: Value,
    pub actor: Value,
    pub action: Value,
    pub target: Value,
    pub decision: Value,
    pub reason: Value,
    pub meta: Value,
}

fn clip_if(v: &Value, n: usize) -> Value {
    if truthy(v) {
        Value::String(clip(&py_str(v), n))
    } else {
        Value::Null
    }
}

/// `build_event(...)`
pub fn build_event(event_type: &str, f: &EventFields, now: f64) -> Value {
    let mut ev = Map::new();
    ev.insert("ts".into(), Value::from(round3(now)));
    ev.insert("event_type".into(), Value::String(clip(event_type, 40)));
    ev.insert("domain".into(), if truthy(&f.domain) { f.domain.clone() } else { Value::Null });
    ev.insert("channel_id".into(), if truthy(&f.channel_id) { Value::String(py_str(&f.channel_id)) } else { Value::Null });
    ev.insert("actor".into(), clip_if(&f.actor, 80));
    ev.insert("action".into(), clip_if(&f.action, 80));
    ev.insert("target".into(), clip_if(&f.target, 500));
    ev.insert("decision".into(), clip_if(&f.decision, 40));
    ev.insert("reason".into(), clip_if(&f.reason, 500));
    ev.insert("meta".into(), if f.meta.is_object() { f.meta.clone() } else { Value::Object(Map::new()) });
    mask_secrets(&Value::Object(ev))
}

#[derive(Debug, Clone)]
pub struct Audit {
    pub enabled: bool,
    pub file: String,
    pub max_bytes: i64,
}

impl Audit {
    /// `log_event`
    pub fn log_event(&self, event_type: &str, f: &EventFields, now: f64) -> std::io::Result<Value> {
        let ev = build_event(event_type, f, now);
        let line = dumps(&ev, None) + "\n";
        let _g = lock_exclusive(&self.file).map_err(|e| std::io::Error::other(e.0))?;
        if self.max_bytes > 0 {
            if let Ok(md) = std::fs::metadata(&self.file) {
                if md.len() as i64 >= self.max_bytes {
                    let _ = std::fs::rename(&self.file, add_suffix(&self.file, ".1"));
                }
            }
        }
        let mut fh = OpenOptions::new().append(true).create(true).mode(0o600).open(&self.file)?;
        fh.write_all(line.as_bytes())?;
        Ok(ev)
    }

    /// `safe_log_event`: never fails.
    pub fn safe_log_event(&self, event_type: &str, f: EventFields, now: f64) {
        if self.enabled {
            let _ = self.log_event(event_type, &f, now);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn masks_like_python() {
        assert_eq!(mask_str("API_KEY=sk-ant-abcdefghijklmnopqrstuvwx"), "API_KEY=***");
        assert_eq!(mask_str("curl -H 'Authorization: Bearer abcdefghijk'"), "curl -H 'Authorization: *** ***'" /* python output: both patterns apply */);
        assert_eq!(mask_str("--password hunter2 ok"), "--password *** ok");
        assert_eq!(mask_str("https://user:pw@example.com/x"), "https://user:***@example.com/x");
        assert_eq!(mask_str("x ghp_abcdefghijklmnopqrstuvwxyz"), "x gh_***");
        assert_eq!(
            mask_str("a -----BEGIN RSA PRIVATE KEY-----\nAAA\n"),
            "a -----PRIVATE KEY ***-----\n"
        );
        assert_eq!(mask_str("plain text"), "plain text");
        // python IGNORECASE: `ı` matches `i` -> masked, original characters preserved elsewhere
        assert_eq!(mask_str("日本 ap\u{131}_key=abc ı"), "日本 ap\u{131}_key=*** ı");
        assert_eq!(mask_str("\u{17F}ecret: zzz"), "\u{17F}ecret: ***");
        let m = mask_secrets(&json!({"token": "abc", "auth": 5, "x": ["SECRET=1"], "cookie": ""}));
        assert_eq!(m, json!({"token": "***", "auth": 5, "x": ["SECRET=***"], "cookie": ""}));
    }

    #[test]
    fn build_event_clips_and_masks() {
        let ev = build_event(
            "access",
            &EventFields { target: json!("x".repeat(600)), reason: json!("password=1"), ..Default::default() },
            1.23456,
        );
        assert_eq!(ev["ts"], json!(1.235));
        assert_eq!(ev["target"].as_str().unwrap().chars().count(), 500);
        assert_eq!(ev["reason"], json!("password=***"));
        assert_eq!(ev["domain"], Value::Null);
        assert_eq!(ev["meta"], json!({}));
    }
}
