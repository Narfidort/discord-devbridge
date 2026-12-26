//! `devbridge-guard`: optional Rust implementation of the devbridge agy PreToolUse hook.
//!
//! Behaviour is kept in lock-step with `devbridge/agy_hook.py` (+ the hook-facing parts of
//! `ownership.py`, `approval.py` and `audit.py`); `tests/test_guard_parity.py` runs both
//! implementations side by side.

pub mod approval;
pub mod audit;
pub mod hook;
pub mod ownership;
pub mod paths;
pub mod pyfmt;
pub mod settings;
pub mod shlex;

/// `time.time()`
pub fn now() -> f64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// `time.strftime("%Y-%m-%d %H:%M:%S")` (local time, honours `TZ`).
pub fn local_time_str() -> String {
    unsafe {
        let t: libc::time_t = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::tzset();
        if libc::localtime_r(&t, &mut tm).is_null() {
            return String::new();
        }
        format!(
            "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
            tm.tm_year + 1900,
            tm.tm_mon + 1,
            tm.tm_mday,
            tm.tm_hour,
            tm.tm_min,
            tm.tm_sec
        )
    }
}
