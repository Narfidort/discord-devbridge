//! `devbridge-guard` — drop-in replacement for `python3 devbridge/agy_hook.py`.
//!
//! Reads `{"toolCall": {"name": ..., "args": {...}}}` on stdin and prints `{}` (allow) or
//! `{"decision": "deny", "reason": "..."}`. Always exits 0.

use std::io::{Read, Write};

fn main() {
    let mut buf = Vec::new();
    // interactive sessions (no DEVBRIDGE_CHANNEL_ID) never look at stdin
    if std::env::var_os("DEVBRIDGE_CHANNEL_ID").is_some_and(|v| !v.is_empty()) {
        let _ = std::io::stdin().read_to_end(&mut buf);
    }
    let out = devbridge_guard::hook::run(&buf);
    let mut so = std::io::stdout().lock();
    let _ = so.write_all(out.as_bytes());
    let _ = so.write_all(b"\n");
    let _ = so.flush();
}
