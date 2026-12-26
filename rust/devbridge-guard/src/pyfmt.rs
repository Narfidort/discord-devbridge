//! Small helpers that reproduce Python semantics the hook relies on
//! (`str()`, truthiness, `float()` / `int()`, `str.split()`, `json.dumps`).

use serde_json::{Map, Value};

/// Raised where the Python implementation would raise (TypeError / ValueError / OSError ...).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PyErr(pub String);

impl PyErr {
    pub fn new(msg: impl Into<String>) -> Self {
        PyErr(msg.into())
    }
}

impl From<std::io::Error> for PyErr {
    fn from(e: std::io::Error) -> Self {
        PyErr(e.to_string())
    }
}

pub type PyResult<T> = Result<T, PyErr>;

/// `str.isspace()` for one char (Rust's White_Space + the ASCII separators \x1c-\x1f).
pub fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

/// `str.strip()`
pub fn py_strip(s: &str) -> &str {
    s.trim_matches(is_py_space)
}

/// `" ".join(s.split())`
pub fn collapse_ws(s: &str) -> String {
    s.split(is_py_space).filter(|t| !t.is_empty()).collect::<Vec<_>>().join(" ")
}

/// `s[:n]` (code points)
pub fn take_chars(s: &str, n: usize) -> String {
    match s.char_indices().nth(n) {
        Some((i, _)) => s[..i].to_string(),
        None => s.to_string(),
    }
}

/// `audit._clip`: `t if len(t) <= n else t[: n - 1] + "…"`
pub fn clip(s: &str, n: usize) -> String {
    if s.chars().count() <= n {
        s.to_string()
    } else {
        let mut out = take_chars(s, n.saturating_sub(1));
        out.push('…');
        out
    }
}

/// Python truthiness of a JSON value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `d.get(k) or <next>` chains: the first truthy value.
pub fn first_truthy<'a>(vals: &[Option<&'a Value>]) -> Option<&'a Value> {
    vals.iter().flatten().copied().find(|v| truthy(v))
}

/// `repr(float)`
pub fn float_repr(f: f64) -> String {
    if f.is_nan() {
        return "nan".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "inf".into() } else { "-inf".into() };
    }
    let s = format!("{:e}", f);
    let (mant, exp) = s.split_once('e').unwrap_or((&s, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let neg = mant.starts_with('-');
    let digits: String = mant.chars().filter(|c| c.is_ascii_digit()).collect();
    let mut out = String::new();
    if neg {
        out.push('-');
    }
    if (-4..16).contains(&exp) {
        let decpt = exp + 1;
        if decpt <= 0 {
            out.push_str("0.");
            out.push_str(&"0".repeat((-decpt) as usize));
            out.push_str(&digits);
        } else if decpt as usize >= digits.len() {
            out.push_str(&digits);
            out.push_str(&"0".repeat(decpt as usize - digits.len()));
            out.push_str(".0");
        } else {
            out.push_str(&digits[..decpt as usize]);
            out.push('.');
            out.push_str(&digits[decpt as usize..]);
        }
    } else {
        out.push_str(&digits[..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        out.push('e');
        out.push(if exp < 0 { '-' } else { '+' });
        out.push_str(&format!("{:02}", exp.abs()));
    }
    out
}

fn number_str(n: &serde_json::Number) -> String {
    if n.is_f64() {
        float_repr(n.as_f64().unwrap_or(0.0))
    } else {
        n.to_string()
    }
}

/// `repr(str)` (approximation good enough for log/message text).
fn str_repr(s: &str) -> String {
    let q = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::new();
    out.push(q);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == q => {
                out.push('\\');
                out.push(c)
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => out.push_str(&format!("\\x{:02x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push(q);
    out
}

/// `repr(value)` for JSON-derived Python objects.
pub fn py_repr(v: &Value) -> String {
    match v {
        Value::String(s) => str_repr(s),
        Value::Array(a) => format!("[{}]", a.iter().map(py_repr).collect::<Vec<_>>().join(", ")),
        Value::Object(o) => format!(
            "{{{}}}",
            o.iter().map(|(k, v)| format!("{}: {}", str_repr(k), py_repr(v))).collect::<Vec<_>>().join(", ")
        ),
        other => py_str(other),
    }
}

/// `str(value)` for JSON-derived Python objects.
pub fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => number_str(n),
        Value::String(s) => s.clone(),
        other => py_repr(other),
    }
}

/// `str(x)` for an optional dict lookup (`None` when missing).
pub fn py_str_opt(v: Option<&Value>) -> String {
    v.map(py_str).unwrap_or_else(|| "None".into())
}

fn parse_py_float_str(s: &str) -> Option<f64> {
    let t = py_strip(s);
    if t.is_empty() {
        return None;
    }
    // underscores only between digits
    let b = t.as_bytes();
    for (i, &c) in b.iter().enumerate() {
        if c == b'_' && !(i > 0 && i + 1 < b.len() && b[i - 1].is_ascii_digit() && b[i + 1].is_ascii_digit()) {
            return None;
        }
    }
    let cleaned: String = t.chars().filter(|&c| c != '_').collect();
    let lower = cleaned.to_ascii_lowercase();
    let body = lower.trim_start_matches(['+', '-']);
    if body == "inf" || body == "infinity" || body == "nan" {
        return cleaned.parse::<f64>().ok().or(Some(if lower.starts_with('-') {
            f64::NEG_INFINITY
        } else {
            f64::INFINITY
        }));
    }
    if !body.chars().all(|c| c.is_ascii_digit() || c == '.' || c == 'e' || c == '+' || c == '-') {
        return None;
    }
    cleaned.parse::<f64>().ok()
}

/// `float(value)`
pub fn py_float(v: &Value) -> PyResult<f64> {
    match v {
        Value::Bool(b) => Ok(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => Ok(n.as_f64().unwrap_or(0.0)),
        Value::String(s) => parse_py_float_str(s).ok_or_else(|| PyErr::new(format!("could not convert string to float: {s:?}"))),
        _ => Err(PyErr::new("float() argument must be a string or a real number")),
    }
}

/// `float(d.get(k) or 0)`
pub fn py_float_or0(v: Option<&Value>) -> PyResult<f64> {
    match v {
        Some(x) if truthy(x) => py_float(x),
        _ => Ok(0.0),
    }
}

fn parse_py_int_str(s: &str) -> Option<i64> {
    let t = py_strip(s);
    let (neg, body) = match t.as_bytes().first() {
        Some(b'-') => (true, &t[1..]),
        Some(b'+') => (false, &t[1..]),
        _ => (false, t),
    };
    if body.is_empty() || body.starts_with('_') || body.ends_with('_') || body.contains("__") {
        return None;
    }
    if !body.chars().all(|c| c.is_ascii_digit() || c == '_') {
        return None;
    }
    let digits: String = body.chars().filter(|&c| c != '_').collect();
    let n: i64 = digits.parse().ok()?;
    Some(if neg { -n } else { n })
}

/// `int(value)`
pub fn py_int(v: &Value) -> PyResult<i64> {
    match v {
        Value::Bool(b) => Ok(*b as i64),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(i)
            } else if let Some(u) = n.as_u64() {
                Ok(u.min(i64::MAX as u64) as i64)
            } else {
                let f = n.as_f64().unwrap_or(0.0);
                if f.is_finite() {
                    Ok(f.trunc() as i64)
                } else {
                    Err(PyErr::new("cannot convert float to integer"))
                }
            }
        }
        Value::String(s) => parse_py_int_str(s).ok_or_else(|| PyErr::new(format!("invalid literal for int(): {s:?}"))),
        _ => Err(PyErr::new("int() argument must be a string or a real number")),
    }
}

/// `int(d.get(k) or 0)`
pub fn py_int_or0(v: Option<&Value>) -> PyResult<i64> {
    match v {
        Some(x) if truthy(x) => py_int(x),
        _ => Ok(0),
    }
}

/// Number-like operand of a Python comparison (`a >= b` raises TypeError for str/None/...).
pub fn py_num(v: &Value) -> PyResult<f64> {
    match v {
        Value::Bool(b) => Ok(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => Ok(n.as_f64().unwrap_or(0.0)),
        _ => Err(PyErr::new("'>=' not supported")),
    }
}

/// Iterate like Python's `[str(x) for x in (v or [])]` (str -> chars, dict -> keys).
pub fn py_iter_str(v: Option<&Value>) -> PyResult<Vec<String>> {
    match v {
        None => Ok(vec![]),
        Some(x) if !truthy(x) => Ok(vec![]),
        Some(Value::Array(a)) => Ok(a.iter().map(py_str).collect()),
        Some(Value::String(s)) => Ok(s.chars().map(|c| c.to_string()).collect()),
        Some(Value::Object(o)) => Ok(o.keys().cloned().collect()),
        Some(_) => Err(PyErr::new("object is not iterable")),
    }
}

// ------------------------------------------------------------------ json.dumps

fn dump_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn dump_num(n: &serde_json::Number) -> String {
    if n.is_f64() {
        let f = n.as_f64().unwrap_or(0.0);
        if f.is_nan() {
            "NaN".into()
        } else if f.is_infinite() {
            if f > 0.0 { "Infinity".into() } else { "-Infinity".into() }
        } else {
            float_repr(f)
        }
    } else {
        n.to_string()
    }
}

fn dump(v: &Value, indent: Option<usize>, level: usize, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&dump_num(n)),
        Value::String(s) => dump_str(s, out),
        Value::Array(a) => {
            if a.is_empty() {
                out.push_str("[]");
                return;
            }
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(if indent.is_some() { "," } else { ", " });
                }
                if let Some(n) = indent {
                    out.push('\n');
                    out.push_str(&" ".repeat(n * (level + 1)));
                }
                dump(x, indent, level + 1, out);
            }
            if let Some(n) = indent {
                out.push('\n');
                out.push_str(&" ".repeat(n * level));
            }
            out.push(']');
        }
        Value::Object(o) => {
            if o.is_empty() {
                out.push_str("{}");
                return;
            }
            out.push('{');
            for (i, (k, x)) in o.iter().enumerate() {
                if i > 0 {
                    out.push_str(if indent.is_some() { "," } else { ", " });
                }
                if let Some(n) = indent {
                    out.push('\n');
                    out.push_str(&" ".repeat(n * (level + 1)));
                }
                dump_str(k, out);
                out.push_str(": ");
                dump(x, indent, level + 1, out);
            }
            if let Some(n) = indent {
                out.push('\n');
                out.push_str(&" ".repeat(n * level));
            }
            out.push('}');
        }
    }
}

/// `json.dumps(v, ensure_ascii=False[, indent=n])` (byte-identical for JSON-derived data).
pub fn dumps(v: &Value, indent: Option<usize>) -> String {
    let mut out = String::new();
    dump(v, indent, 0, &mut out);
    out
}

/// Build an ordered JSON object from (key, value) pairs.
pub fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert(k.to_string(), v);
    }
    Value::Object(m)
}

/// `round(x, 3)` (correctly rounded like CPython).
pub fn round3(x: f64) -> f64 {
    format!("{:.3}", x).parse().unwrap_or(x)
}

// ------------------------------------------------------------------ re.IGNORECASE quirks

/// Python's `re.IGNORECASE` also equates `ı` (U+0131) and `İ` (U+0130) with `i`; the `regex`
/// crate (simple case folding) does not. Both are word characters like `i`, so replacing them
/// keeps `\b` / `\w` / `\s` semantics intact for boolean matching.
pub fn needs_i_fold(s: &str) -> bool {
    s.contains(['\u{131}', '\u{130}'])
}

/// `s` with `ı`/`İ` replaced by `i`, plus a byte-offset map (folded -> original, len+1 entries).
pub fn fold_dotless_i(s: &str) -> (String, Vec<usize>) {
    let mut out = String::with_capacity(s.len());
    let mut map = Vec::with_capacity(s.len() + 1);
    for (i, c) in s.char_indices() {
        let r = if c == '\u{131}' || c == '\u{130}' { 'i' } else { c };
        for _ in 0..r.len_utf8() {
            map.push(i);
        }
        out.push(r);
    }
    map.push(s.len());
    (out, map)
}

/// Lower-cased "case-insensitive skeleton" for literal pre-checks of `(?i)` patterns:
/// ASCII lower-case plus the non-ASCII characters Python/`regex` fold onto ASCII letters.
pub fn ci_skeleton(s: &str) -> String {
    s.chars()
        .map(|c| match c {
            '\u{17F}' => 's',
            '\u{212A}' => 'k',
            '\u{131}' | '\u{130}' => 'i',
            c => c.to_ascii_lowercase(),
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn float_repr_matches_python() {
        assert_eq!(float_repr(1.0), "1.0");
        assert_eq!(float_repr(0.0), "0.0");
        assert_eq!(float_repr(-0.0), "-0.0");
        assert_eq!(float_repr(1767000000.123), "1767000000.123");
        assert_eq!(float_repr(1e16), "1e+16");
        assert_eq!(float_repr(1e15), "1000000000000000.0");
        assert_eq!(float_repr(0.0001), "0.0001");
        assert_eq!(float_repr(0.00001), "1e-05");
        assert_eq!(float_repr(1.5e-7), "1.5e-07");
        assert_eq!(float_repr(123.456), "123.456");
    }

    #[test]
    fn dumps_matches_python_layout() {
        let v = json!({"a": 1, "b": [1, 2.5], "c": {}, "d": [], "e": "x\"\n\u{1}"});
        assert_eq!(dumps(&v, None), r#"{"a": 1, "b": [1, 2.5], "c": {}, "d": [], "e": "x\"\n\u0001"}"#);
        assert_eq!(
            dumps(&json!({"seq": 1, "grants": [{"x": null}]}), Some(2)),
            "{\n  \"seq\": 1,\n  \"grants\": [\n    {\n      \"x\": null\n    }\n  ]\n}"
        );
        assert_eq!(dumps(&json!("日本語"), None), "\"日本語\"");
    }

    #[test]
    fn py_conversions() {
        assert_eq!(py_str(&json!(null)), "None");
        assert_eq!(py_str(&json!(true)), "True");
        assert_eq!(py_str(&json!(5)), "5");
        assert_eq!(py_str(&json!(5.0)), "5.0");
        assert_eq!(py_str(&json!(["a", 1])), "['a', 1]");
        assert_eq!(py_float(&json!(" 12.5 ")).unwrap(), 12.5);
        assert!(py_float(&json!("abc")).is_err());
        assert!(py_float(&json!([1])).is_err());
        assert_eq!(py_int(&json!("1_000")).unwrap(), 1000);
        assert_eq!(py_int(&json!(2.9)).unwrap(), 2);
        assert!(py_int(&json!("2.5")).is_err());
        assert!(!truthy(&json!(0)) && truthy(&json!("0")) && !truthy(&json!({})));
        assert_eq!(collapse_ws("  a \t b\x1c c\n"), "a b c");
        assert_eq!(clip("abcdef", 4), "abc…");
        assert_eq!(take_chars("日本語abc", 2), "日本");
        assert_eq!(round3(1767000000.12345), 1767000000.123);
    }
}
