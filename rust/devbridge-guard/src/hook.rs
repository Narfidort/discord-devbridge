//! Port of `devbridge/agy_hook.py` (decision logic + logging).

use crate::approval::{check_approval, use_approval, Grant};
use crate::audit::{Audit, EventFields};
use crate::ownership::{check_write_access, lock_conflict, lock_msg, Lock, Ownership, OWNER_ONLY};
use crate::paths::{norm_path, path_within};
use crate::pyfmt::{
    ci_skeleton, collapse_ws, dumps, first_truthy, fold_dotless_i, needs_i_fold, obj, py_str, py_strip, take_chars, truthy,
    PyResult,
};
use crate::settings::{env_opt, env_str, Settings};
use crate::shlex;
use regex::Regex;
use serde_json::{Map, Value};
use std::sync::LazyLock;

const READ_TOOLS: &[&str] = &[
    "view_file", "read_file", "list_dir", "grep_search", "find_by_name", "search_web", "read_url_content",
    "view_file_outline", "view_code_item",
];
pub const WRITE_TOOLS: &[&str] = &["write_file", "edit_file", "replace_file_content", "multi_replace_file_content"];
const PATH_ARG_KEYS: &[&str] = &["Path", "TargetFile", "path", "file_path", "AbsolutePath", "target_file"];
const PATH_LIST_KEYS: &[&str] = &["Paths", "paths", "TargetFiles"];
const DELEGATE_PREFIXES: &[&str] = &["bg-task ", "ai-worker ", "ops-loop "];
const READONLY_CMD_PREFIXES: &[&str] = &[
    "git status", "git log", "git diff", "git show", "ls", "cat ", "head ", "tail ", "wc ", "grep ", "rg ",
    "systemctl status", "systemctl is-active", "journalctl ", "bg-task list", "bg-task status", "ai-worker --status",
    "df ", "free", "uptime", "ops-req list", "ops-req show", "ops-lock list", "ops-loop status", "ops-audit ",
];
const GOVERNANCE_NAMES: &[&str] = &["approvals.json", "audit.jsonl"];

fn re(s: &str) -> Regex {
    Regex::new(s).expect("static regex")
}

static SHELL_META_RE: LazyLock<Regex> = LazyLock::new(|| re(r"[;&|><`$]"));

const SEG: &str = r#"(?:^|[;&|(`"']\s*|\$\(\s*|\b(?:then|do|else|exec|env|nohup|xargs|timeout\s+\S+)\s+)"#;
/// `PRIVILEGED_RE` minus the `crontab\s+(?!-l\b)` branch (no look-ahead in the `regex` crate;
/// see [`crontab_privileged`]).
static PRIVILEGED_RE: LazyLock<Regex> = LazyLock::new(|| {
    re(&format!(
        r"(?i){SEG}(?:sudo\b|doas\b|su\s+-|systemctl\s+(?:--\S+\s+)*(?:stop|restart|start|reload|disable|enable|mask|unmask|kill|daemon-reload|edit|link|isolate|reboot|poweroff)\b|service\s+\S+\s+(?:stop|restart|start|reload)\b|pkill\b|killall\b|kill\s+-(?:9|KILL|s)\b|reboot\b|shutdown\b|poweroff\b|halt\b|ufw\s|iptables\s|nft\s|apt(?:-get)?\s+(?:install|remove|purge|upgrade|dist-upgrade|autoremove)\b|docker\s+(?:stop|kill|rm|restart)\b)"
    ))
});
static CRONTAB_RE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)crontab"));
static SEG_END_RE: LazyLock<Regex> = LazyLock::new(|| re(&format!(r"(?i){SEG}\z")));
static CRONTAB_LIST_RE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)\A-l\b"));
static WRITE_OP_RE: LazyLock<Regex> = LazyLock::new(|| {
    re(r"(?:>{1,2}|\btee\b|\brm\b|\bmv\b|\bcp\b|\binstall\b|\bsed\s+(?:-\S*\s+)*-i|\bchmod\b|\bchown\b|\btruncate\b|\bln\b|\brsync\b|\bsqlite3\b|\bgit\s+(?:-C\s+\S+\s+)?(?:commit|reset|checkout|clean|push|pull|merge|rebase|stash)\b)")
});
static PATH_TOKEN_RE: LazyLock<Regex> = LazyLock::new(|| re(r"(?:~|/)[\w./@+~-]*"));
static APPROVAL_CLI_RE: LazyLock<Regex> = LazyLock::new(|| re(r"devbridge[./]approval(?:\.py)?\b|\bdevbridge-approval\b"));
static APPROVAL_MUTATE_RE: LazyLock<Regex> = LazyLock::new(|| re(r"\b(?:grant|revoke|approve|deny|consume)\b"));

const DELEGATE_HINT: &str =
    "重い作業は `bg-task run --title \"<名前>\" --worker auto --prompt \"<指示>\"` で ai-worker に委任してください。";

fn priv_hint(ctl: &str) -> String {
    format!(
        "devbridge borrow-check: 高位権限コマンド（sudo / systemctl stop・restart・enable・disable / crontab / pkill / killall 等）は `{ctl}` ドメインのみ実行できます。必要なら `ops-req submit --to {ctl} --title \"<件名>\" --body \"<実行したいコマンドと理由>\"` で通達してください。"
    )
}

pub fn approval_hint(ctl: &str, action: &str, path: Option<&str>) -> String {
    let tgt = match path {
        Some(p) if !p.is_empty() => format!(" --path {p}"),
        _ => String::new(),
    };
    format!(
        "\nオーナー承認で一時的に許可できます: `ops-req submit --to {ctl} --title \"承認依頼: <件名>\" --body \"<理由>\"{tgt} --action {action}` → オーナーが Discord で `!approve <REQ-ID>`（却下は `!deny <REQ-ID> <理由>`）。承認後に同じ操作を再実行してください。"
    )
}

fn has_any(hay: &str, needles: &[&str]) -> bool {
    needles.iter().any(|n| hay.contains(n))
}

/// `SUBAGENT_RE = re.compile(r"subagent|swarm", re.IGNORECASE)` without a regex.
pub fn is_subagent(tool: &str) -> bool {
    has_any(&ci_skeleton(tool), &["subagent", "swarm"])
}

/// Literal pre-check: can `PRIVILEGED_RE` / the crontab branch match at all?
fn may_be_privileged(cmd: &str) -> bool {
    let sk = ci_skeleton(cmd);
    if has_any(&sk, &["sudo", "doas", "systemctl", "service", "kill", "reboot", "shutdown", "poweroff", "halt", "ufw",
        "iptables", "nft", "apt", "docker", "crontab"]) {
        return true;
    }
    // `su\s+-`
    sk.match_indices("su").any(|(i, _)| sk[i + 2..].chars().next().is_some_and(crate::pyfmt::is_py_space))
}

/// `crontab\s+(?!-l\b)` preceded by a command-position segment (exact re-implementation of the
/// negative look-ahead: `\s+` may backtrack, so only a *single* whitespace followed by `-l\b`
/// is a listing).
fn crontab_privileged(cmd: &str) -> bool {
    for m in CRONTAB_RE.find_iter(cmd) {
        if !SEG_END_RE.is_match(&cmd[..m.start()]) {
            continue;
        }
        let rest = &cmd[m.end()..];
        let ws: Vec<(usize, char)> = rest.char_indices().take_while(|(_, c)| crate::pyfmt::is_py_space(*c)).collect();
        match ws.len() {
            0 => continue,
            1 => {
                let after = &rest[ws[0].1.len_utf8()..];
                if !CRONTAB_LIST_RE.is_match(after) {
                    return true;
                }
            }
            _ => return true,
        }
    }
    false
}

/// `PRIVILEGED_RE.search(cmd)` (Python `re.IGNORECASE` semantics).
pub fn is_privileged(cmd: &str) -> bool {
    if !may_be_privileged(cmd) {
        return false;
    }
    let folded;
    let cmd = if needs_i_fold(cmd) {
        folded = fold_dotless_i(cmd).0;
        folded.as_str()
    } else {
        cmd
    };
    PRIVILEGED_RE.is_match(cmd) || crontab_privileged(cmd)
}

/// `WRITE_OP_RE.search(cmd)`
fn has_write_op(cmd: &str) -> bool {
    has_any(cmd, &[">", "tee", "rm", "mv", "cp", "install", "sed", "chmod", "chown", "truncate", "ln", "rsync", "sqlite3", "git"])
        && WRITE_OP_RE.is_match(cmd)
}

/// `APPROVAL_CLI_RE.search(cmd) and APPROVAL_MUTATE_RE.search(cmd)`
fn is_approval_mutation(cmd: &str) -> bool {
    cmd.contains("devbridge") && APPROVAL_CLI_RE.is_match(cmd) && APPROVAL_MUTATE_RE.is_match(cmd)
}

pub struct HookContext<'a> {
    pub settings: &'a Settings,
    pub audit: Audit,
    pub channel_id: String,
    pub parent_channel_id: String,
    pub channel_name: String,
    pub domain_hint: String,
    pub cwd: String,
    pub ownership: Ownership,
    pub locks: Vec<Lock>,
    pub warnings: Vec<String>,
    pub approvals: Vec<Value>,
    pub use_approvals: bool,
}

impl<'a> HookContext<'a> {
    /// `HookContext.from_env()` — Err where Python raises (bad lock expiry, missing cwd).
    pub fn from_env(settings: &'a Settings, audit: Audit) -> PyResult<Self> {
        let cwd = crate::paths::getcwd()?;
        Ok(HookContext {
            settings,
            audit,
            channel_id: env_str("DEVBRIDGE_CHANNEL_ID"),
            parent_channel_id: env_str("DEVBRIDGE_PARENT_CHANNEL_ID"),
            channel_name: env_str("DEVBRIDGE_CHANNEL_NAME"),
            domain_hint: env_str("DEVBRIDGE_DOMAIN"),
            cwd,
            ownership: Ownership::load(&settings.ownership_file),
            locks: crate::ownership::load_active_locks(&settings.locks_file, crate::now())?,
            warnings: vec![],
            approvals: vec![],
            use_approvals: true,
        })
    }

    pub fn domain(&self) -> Option<String> {
        self.ownership.resolve_domain(&self.channel_id, &self.parent_channel_id, &self.domain_hint)
    }

    fn cwd_opt(&self) -> Option<&str> {
        if self.cwd.is_empty() { None } else { Some(&self.cwd) }
    }
}

/// `_cmd_of(args)`
pub fn cmd_of(args: &Map<String, Value>) -> String {
    let v = first_truthy(&[args.get("CommandLine"), args.get("command"), args.get("Command")]);
    collapse_ws(&v.map(py_str).unwrap_or_default())
}

/// `target_paths(args)`
pub fn target_paths(args: &Map<String, Value>) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for k in PATH_ARG_KEYS {
        if let Some(Value::String(s)) = args.get(*k) {
            let t = py_strip(s);
            if !t.is_empty() {
                out.push(t.to_string());
            }
        }
    }
    for k in PATH_LIST_KEYS {
        if let Some(Value::Array(a)) = args.get(*k) {
            out.extend(a.iter().map(py_str).filter(|s| !py_strip(s).is_empty()));
        }
    }
    let mut seen = std::collections::HashSet::new();
    out.retain(|p| seen.insert(p.clone()));
    out
}

/// `_command_path_tokens(cmd)`
pub fn command_path_tokens(cmd: &str) -> Vec<String> {
    let toks = shlex::split(cmd).unwrap_or_else(|_| cmd.split(crate::pyfmt::is_py_space).filter(|t| !t.is_empty()).map(String::from).collect());
    let mut found = Vec::new();
    for t in &toks {
        if !t.contains(['~', '/']) {
            continue;
        }
        for m in PATH_TOKEN_RE.find_iter(t) {
            if m.as_str().chars().count() > 1 {
                found.push(m.as_str().to_string());
            }
        }
    }
    found
}

fn governance_files(ctx: &HookContext) -> PyResult<Vec<String>> {
    let s = ctx.settings;
    let mut files: Vec<String> = Vec::new();
    if s.layers_ok {
        files.push(s.approvals_file.clone());
        files.push(s.audit_file.clone());
    }
    for n in GOVERNANCE_NAMES {
        files.push(crate::paths::pathlib_str(&format!("{}/{}", s.state_dir, n)));
    }
    let mut seen = std::collections::HashSet::new();
    let mut out = Vec::new();
    for f in files.into_iter().filter(|f| seen.insert(f.clone())) {
        let n = norm_path(&f, None)?;
        out.push(format!("{n}.lock"));
        out.push(format!("{n}.1"));
        out.push(n);
    }
    Ok(out)
}

pub fn is_governance_path(path: &str, ctx: &HookContext) -> PyResult<bool> {
    Ok(governance_files(ctx)?.iter().any(|g| path == g || path_within(path, g)))
}

fn find_grant(ctx: &HookContext, path: Option<&str>, action: &str, command: Option<&str>) -> Option<Grant> {
    let domain = ctx.domain()?;
    if !ctx.use_approvals || !ctx.settings.layers_ok {
        return None;
    }
    check_approval(&domain, path, action, command, ctx.cwd_opt(), &ctx.settings.approvals_file, crate::now()).ok().flatten()
}

type Needed = (Option<String>, &'static str, Option<String>);

/// `_consume`: one use per (path, action, command); false if any grant vanished meanwhile.
fn consume(ctx: &mut HookContext, needed: &[Needed]) -> bool {
    if !ctx.settings.layers_ok {
        return false;
    }
    let domain = ctx.domain().unwrap_or_default();
    for (path, action, command) in needed {
        let g = use_approval(
            &domain,
            path.as_deref(),
            action,
            command.as_deref(),
            ctx.cwd_opt(),
            &ctx.settings.approvals_file,
            &ctx.audit,
        )
        .ok()
        .flatten();
        let Some(g) = g else { return false };
        ctx.approvals.push(obj(vec![
            ("grant_id", g.grant_id.clone()),
            ("path", path.clone().map(Value::String).unwrap_or(Value::Null)),
            ("action", Value::String((*action).into())),
            ("used", g.used_count.clone()),
            ("max_uses", g.max_uses.clone()),
        ]));
    }
    true
}

pub type Decision = (&'static str, String);

fn allow() -> Decision {
    ("allow", String::new())
}

fn expired_msg(ctl: &str, needed: &[Needed]) -> String {
    format!(
        "devbridge approval: 承認トークンが直前に失効/使い切りになりました。{}",
        approval_hint(ctl, needed[0].1, needed[0].0.as_deref())
    )
}

/// `check_ownership`: borrow check for write tools and privileged / protected shell commands.
pub fn check_ownership(tool: &str, args: &Map<String, Value>, ctx: &mut HookContext) -> PyResult<Decision> {
    let ctl = ctx.ownership.control_domain();
    let now = crate::now();
    if WRITE_TOOLS.contains(&tool) {
        let mut needed: Vec<Needed> = Vec::new();
        for p in target_paths(args) {
            let npath = norm_path(&p, ctx.cwd_opt())?;
            if is_governance_path(&npath, ctx)? {
                return Ok((
                    "deny",
                    format!("devbridge governance: `{npath}` は承認/監査の状態ファイルです。エージェントからは編集できません（承認はオーナーの `!approve` のみ）。"),
                ));
            }
            let d = check_write_access(
                &ctx.channel_id,
                &ctx.parent_channel_id,
                &p,
                &ctx.locks,
                &ctx.ownership,
                &ctx.domain_hint,
                ctx.cwd_opt(),
                now,
            )?;
            if !d.allowed {
                // approvals never override a live ops-lock
                let lk = match &d.lock {
                    Some(l) if !l.is_empty() => Some(l.clone()),
                    _ => lock_conflict(&npath, &ctx.locks, &ctx.channel_id, crate::now())?,
                };
                if let Some(lk) = lk {
                    let has_own = matches!(&d.lock, Some(l) if !l.is_empty());
                    return Ok(("deny", if has_own { d.reason } else { format!("{}\n{}", d.reason, lock_msg(&lk)) }));
                }
                let action = if d.owner.as_deref() == Some(OWNER_ONLY) { "protected_write" } else { "write" };
                if find_grant(ctx, Some(&npath), action, None).is_none() {
                    return Ok(("deny", d.reason + &approval_hint(&ctl, action, Some(&npath))));
                }
                needed.push((Some(npath), action, None));
                continue;
            }
            if !d.warning.is_empty() {
                ctx.warnings.push(format!("{} path={}", d.warning, npath));
            }
        }
        if !needed.is_empty() && !consume(ctx, &needed) {
            return Ok(("deny", expired_msg(&ctl, &needed)));
        }
        return Ok(allow());
    }

    if tool == "run_command" {
        let cmd = cmd_of(args);
        if cmd.is_empty() {
            return Ok(allow());
        }
        if is_approval_mutation(&cmd) {
            return Ok((
                "deny",
                "devbridge governance: 承認トークンの発行・取消はオーナー専用です（Discord の `!approve` / `!deny`）。".into(),
            ));
        }
        let writes = has_write_op(&cmd);
        let tokens = if writes { command_path_tokens(&cmd) } else { vec![] };
        if writes {
            for tok in &tokens {
                if is_governance_path(&norm_path(tok, ctx.cwd_opt())?, ctx)? {
                    return Ok(("deny", "devbridge governance: 承認/監査の状態ファイルはエージェントから変更できません。".into()));
                }
            }
        }
        let domain = ctx.domain();
        let is_ctl = ctx.ownership.is_control_domain(domain.as_deref());
        let mut needed: Vec<Needed> = Vec::new();
        if is_privileged(&cmd) {
            if !is_ctl {
                let cwd = ctx.cwd_opt().map(String::from);
                if find_grant(ctx, cwd.as_deref(), "exec", Some(&cmd)).is_none() {
                    return Ok(("deny", priv_hint(&ctl) + &approval_hint(&ctl, "exec", cwd.as_deref())));
                }
                needed.push((cwd, "exec", Some(cmd.clone())));
            } else {
                ctx.warnings.push(format!("privileged command by {ctl}: {}", take_chars(&cmd, 160)));
            }
        }
        if !is_ctl && writes {
            for tok in &tokens {
                let npath = norm_path(tok, ctx.cwd_opt())?;
                if let Some(prot) = ctx.ownership.protected_match(&npath)? {
                    if let Some(lk) = lock_conflict(&npath, &ctx.locks, &ctx.channel_id, crate::now())? {
                        return Ok(("deny", format!("devbridge borrow-check: {}", lock_msg(&lk))));
                    }
                    if find_grant(ctx, Some(&npath), "protected_write", None).is_none() {
                        let who = domain.clone().unwrap_or_else(|| "未登録".into());
                        return Ok((
                            "deny",
                            format!(
                                "devbridge borrow-check: `{prot}` はオーナー専用の本番領域です。`{who}` からの変更系コマンドは拒否されました。必要なら `ops-req submit --to {ctl} ...` で通達してください。"
                            ) + &approval_hint(&ctl, "protected_write", Some(&npath)),
                        ));
                    }
                    needed.push((Some(npath), "protected_write", None));
                }
            }
        }
        if !needed.is_empty() && !consume(ctx, &needed) {
            return Ok(("deny", expired_msg(&ctl, &needed)));
        }
    }
    Ok(allow())
}

fn is_eco(mode: &Value) -> bool {
    matches!(mode, Value::String(s) if s == "eco" || s == "exhausted")
}

/// `eco_decision`
pub fn eco_decision(tool: &str, args: &Map<String, Value>, mode: &Value) -> Decision {
    if !is_eco(mode) || READ_TOOLS.contains(&tool) {
        return allow();
    }
    if tool == "run_command" {
        let cmd = cmd_of(args);
        if DELEGATE_PREFIXES.iter().any(|p| cmd.starts_with(p)) {
            return allow();
        }
        if READONLY_CMD_PREFIXES.iter().any(|p| cmd.starts_with(p)) && !SHELL_META_RE.is_match(&cmd) {
            return allow();
        }
    }
    (
        "deny",
        format!("devbridge: Neon の残量が少ないため省エネ（応答のみ）モードです。読み取りと委任以外のツールは使えません。{DELEGATE_HINT}"),
    )
}

/// `decide(tool, args, mode, ctx)`
pub fn decide(tool: &str, args: &Map<String, Value>, mode: &Value, ctx: Option<&mut HookContext>) -> PyResult<Decision> {
    if is_subagent(tool) {
        return Ok((
            "deny",
            format!("devbridge: サブエージェント/スウォームは Neon の枠を大量に消費するため禁止です。{DELEGATE_HINT}"),
        ));
    }
    let eco = eco_decision(tool, args, mode);
    if eco.0 == "deny" {
        return Ok(eco);
    }
    if let Some(c) = ctx {
        let d = check_ownership(tool, args, c)?;
        if d.0 == "deny" {
            return Ok(d);
        }
    }
    Ok(allow())
}

/// `_safe_args_summary`: never log file contents, only paths / command line.
pub fn safe_args_summary(tool: &str, args: &Map<String, Value>) -> String {
    if tool == "run_command" {
        return take_chars(&cmd_of(args), 200);
    }
    let paths = target_paths(args);
    if !paths.is_empty() {
        return take_chars(&paths.join(", "), 200);
    }
    let mut keys: Vec<&String> = args.keys().collect();
    keys.sort();
    take_chars(&keys.iter().map(|k| k.as_str()).collect::<Vec<_>>().join(","), 200)
}

fn opt_str(v: Option<String>) -> Value {
    v.map(Value::String).unwrap_or(Value::Null)
}

/// `audit_decision`: structured audit (never fails). Allowed read-only tools are not logged.
pub fn audit_decision(tool: &str, args: &Map<String, Value>, ctx: Option<&HookContext>, audit: &Audit, decision: &str, reason: &str, mode: &Value) {
    if !audit.enabled {
        return;
    }
    let has_approvals = ctx.map(|c| !c.approvals.is_empty()).unwrap_or(false);
    if decision == "allow" && !WRITE_TOOLS.contains(&tool) && tool != "run_command" && !has_approvals {
        return;
    }
    let env_ch = env_str("DEVBRIDGE_CHANNEL_ID");
    let channel_id = if !env_ch.is_empty() {
        Value::String(env_ch)
    } else {
        ctx.map(|c| Value::String(c.channel_id.clone())).unwrap_or(Value::Null)
    };
    let actor = env_opt("DEVBRIDGE_CHANNEL_NAME").filter(|s| !s.is_empty()).unwrap_or_else(|| "agy".into());
    let base = EventFields {
        domain: opt_str(ctx.and_then(|c| c.domain())),
        channel_id,
        actor: Value::String(actor),
        action: Value::String(tool.into()),
        target: Value::String(safe_args_summary(tool, args)),
        ..Default::default()
    };
    let mut meta = Map::new();
    meta.insert("mode".into(), mode.clone());
    meta.insert("parent_channel_id".into(), ctx.map(|c| Value::String(c.parent_channel_id.clone())).unwrap_or(Value::Null));
    if has_approvals {
        meta.insert("approvals".into(), Value::Array(ctx.unwrap().approvals.clone()));
    }
    let reason_v = if !reason.is_empty() {
        Value::String(reason.into())
    } else if has_approvals {
        Value::String("approval".into())
    } else {
        Value::Null
    };
    audit.safe_log_event(
        "access",
        EventFields { decision: Value::String(decision.into()), reason: reason_v, meta: Value::Object(meta), ..base.clone() },
        crate::now(),
    );
    if decision == "allow" {
        if let Some(c) = ctx {
            for w in &c.warnings {
                audit.safe_log_event(
                    "access",
                    EventFields {
                        decision: Value::String("warn".into()),
                        reason: Value::String(w.clone()),
                        meta: obj(vec![("mode", mode.clone())]),
                        ..base.clone()
                    },
                    crate::now(),
                );
            }
        }
    }
}

/// `write_log`: append one JSON line to agy-hook.log (errors swallowed).
pub fn write_log(settings: &Settings, entry: &Value) {
    use std::io::Write;
    let _ = (|| -> std::io::Result<()> {
        std::fs::create_dir_all(crate::paths::parent_dir(&settings.hook_log))?;
        let mut f = std::fs::OpenOptions::new().append(true).create(true).open(&settings.hook_log)?;
        f.write_all((dumps(entry, None) + "\n").as_bytes())
    })();
}

/// Read the eco-mode file: `json.loads(MODE_FILE).get("mode", "normal")`.
pub fn read_mode(settings: &Settings) -> Value {
    let normal = Value::String("normal".into());
    let Ok(text) = std::fs::read_to_string(&settings.mode_file) else { return normal };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(m)) => m.get("mode").cloned().unwrap_or(normal),
        _ => normal,
    }
}

/// Entry point used by `main`: returns the stdout line.
pub fn run(stdin: &[u8]) -> String {
    if env_str("DEVBRIDGE_CHANNEL_ID").is_empty() {
        return "{}".into();
    }
    let payload: Value = if stdin.is_empty() {
        Value::Object(Map::new())
    } else {
        match std::str::from_utf8(stdin).ok().and_then(|s| serde_json::from_str(s).ok()) {
            Some(v) => v,
            None => return "{}".into(),
        }
    };
    // fail-safe: a non-object payload / toolCall is treated like an empty call
    let empty = Map::new();
    let call = match &payload {
        Value::Object(p) => match p.get("toolCall") {
            Some(Value::Object(c)) => c,
            Some(v) if truthy(v) => return "{}".into(),
            _ => &empty,
        },
        _ => return "{}".into(),
    };
    let tool = call.get("name").filter(|v| truthy(v)).map(py_str).unwrap_or_default();
    let args = match call.get("args") {
        Some(Value::Object(a)) => a.clone(),
        _ => Map::new(),
    };

    let settings = Settings::from_env();
    let audit = Audit { enabled: settings.layers_ok, file: settings.audit_file.clone(), max_bytes: settings.audit_max_bytes };
    let mode = read_mode(&settings);
    let mut ctx = HookContext::from_env(&settings, audit.clone()).ok();

    let (decision, reason) = match decide(&tool, &args, &mode, ctx.as_mut()) {
        Ok(d) => d,
        // Python would crash here (e.g. NUL byte in a path); a guard must fail closed.
        Err(e) => ("deny", format!("devbridge guard: 判定中にエラーが発生したため安全側で拒否しました（{}）。", e.0)),
    };
    let domain = ctx.as_ref().and_then(|c| c.domain());
    let mut base = Map::new();
    base.insert("at".into(), Value::String(crate::local_time_str()));
    base.insert("mode".into(), mode.clone());
    base.insert("tool".into(), Value::String(tool.clone()));
    base.insert("channel".into(), opt_str(env_opt("DEVBRIDGE_CHANNEL_NAME")));
    base.insert("channel_id".into(), opt_str(env_opt("DEVBRIDGE_CHANNEL_ID")));
    base.insert("domain".into(), opt_str(domain));
    base.insert("args".into(), Value::String(safe_args_summary(&tool, &args)));

    audit_decision(&tool, &args, ctx.as_ref(), &audit, decision, &reason, &mode);
    let entry = |d: &str, r: String| {
        let mut e = base.clone();
        e.insert("decision".into(), Value::String(d.into()));
        e.insert("reason".into(), Value::String(r));
        Value::Object(e)
    };
    if decision == "deny" {
        write_log(&settings, &entry("deny", take_chars(&reason, 300)));
        return dumps(&obj(vec![("decision", Value::String("deny".into())), ("reason", Value::String(reason))]), None);
    }
    if let Some(c) = &ctx {
        for w in &c.warnings {
            write_log(&settings, &entry("warn", take_chars(w, 300)));
        }
        for ap in &c.approvals {
            let gid = ap.get("grant_id").map(py_str).unwrap_or_else(|| "None".into());
            let act = ap.get("action").map(py_str).unwrap_or_else(|| "None".into());
            write_log(&settings, &entry("allow-approved", format!("grant {gid} {act}")));
        }
    }
    "{}".into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn crontab_lookahead_is_reproduced() {
        for c in ["crontab -e", "crontab /tmp/x", "crontab -ls", "CRONTAB -E", "x; crontab -r", "env crontab -r", "crontab  -l"] {
            assert!(is_privileged(c), "{c}");
        }
        for c in ["crontab -l", "crontab -L", "crontab -l;", "crontab -l | grep x", "crontab", "echo crontab -e", "mycrontab -e"] {
            assert!(!is_privileged(c), "{c}");
        }
    }

    #[test]
    fn privileged_segments() {
        for c in ["sudo x", "ls; pkill agy", "bash -c \"sudo reboot\"", "echo $(sudo cat /etc/shadow)", "timeout 5 reboot",
                  "systemctl --now disable prod-db", "kill -9 1", "apt-get install x"] {
            assert!(is_privileged(c), "{c}");
        }
        for c in ["systemctl status x", "kill 1", "grep -r pkill_helper src/", "git commit -m 'no sudo'", "mysudo"] {
            assert!(!is_privileged(c), "{c}");
        }
        // python re.IGNORECASE folds dotless/dotted i, long s and the kelvin sign onto ASCII
        for c in ["k\u{131}llall x", "\u{17F}udo x", "pk\u{130}ll x", "\u{212A}ill -9 1", "su -", "x; SU  - root"] {
            assert!(is_privileged(c), "{c}");
        }
        assert!(is_subagent("Invoke_SUBAGENT") && is_subagent("\u{17F}warm") && !is_subagent("run_command"));
    }

    #[test]
    fn args_helpers() {
        let a = json!({"TargetFile": "/a", "Path": " /b ", "path": "/a", "Paths": ["/c", 1, null, " "]});
        let m = a.as_object().unwrap();
        assert_eq!(target_paths(m), vec!["/b", "/a", "/c", "1", "None"]);
        assert_eq!(cmd_of(json!({"CommandLine": "", "command": "  a \t b "}).as_object().unwrap()), "a b");
        assert_eq!(command_path_tokens("cp 'a b' /srv/x ~/y > /tmp/z"), vec!["/srv/x", "~/y", "/tmp/z"]);
        assert_eq!(command_path_tokens("echo 'oops /srv/x"), vec!["/srv/x"]); // shlex error -> str.split()
        assert_eq!(safe_args_summary("view_file", json!({"b": 1, "a": 2}).as_object().unwrap()), "a,b");
    }

    #[test]
    fn eco_rules() {
        let eco = json!("eco");
        let args = |c: &str| json!({"CommandLine": c}).as_object().unwrap().clone();
        assert_eq!(eco_decision("view_file", &Map::new(), &eco).0, "allow");
        assert_eq!(eco_decision("run_command", &args("bg-task run x"), &eco).0, "allow");
        assert_eq!(eco_decision("run_command", &args("ls; rm x"), &eco).0, "deny");
        assert_eq!(eco_decision("edit_file", &Map::new(), &json!("normal")).0, "allow");
    }
}
