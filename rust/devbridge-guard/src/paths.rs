//! Path helpers with `posixpath` semantics (`expanduser`, `realpath`, `normpath`, `join`, `split`).

use crate::pyfmt::{py_strip, PyErr, PyResult};
use std::collections::HashMap;
use std::os::unix::fs::FileTypeExt;

/// Look up `/etc/passwd` (no NSS: keeps the binary fully static).
fn passwd_home(name: Option<&str>, uid: Option<u32>) -> Option<String> {
    let text = std::fs::read_to_string("/etc/passwd").ok()?;
    for line in text.lines() {
        let f: Vec<&str> = line.split(':').collect();
        if f.len() < 7 {
            continue;
        }
        if let Some(n) = name {
            if f[0] == n {
                return Some(f[5].to_string());
            }
        }
        if let Some(u) = uid {
            if f[2].parse::<u32>().ok() == Some(u) {
                return Some(f[5].to_string());
            }
        }
    }
    None
}

/// `$HOME` (or the passwd entry of the current uid), as used by `Path.home()` / `~`.
pub fn home_dir() -> Option<String> {
    match std::env::var_os("HOME") {
        Some(h) => Some(h.to_string_lossy().into_owned()),
        None => passwd_home(None, Some(unsafe { libc::getuid() })),
    }
}

/// `os.path.expanduser`
pub fn expanduser(path: &str) -> String {
    if !path.starts_with('~') {
        return path.to_string();
    }
    let i = path[1..].find('/').map(|x| x + 1).unwrap_or(path.len());
    let userhome = if i == 1 {
        match home_dir() {
            Some(h) => h,
            None => return path.to_string(),
        }
    } else {
        match passwd_home(Some(&path[1..i]), None) {
            Some(h) => h,
            None => return path.to_string(),
        }
    };
    let uh = userhome.trim_end_matches('/');
    let out = format!("{}{}", uh, &path[i..]);
    if out.is_empty() {
        "/".into()
    } else {
        out
    }
}

/// `posixpath.join(a, b)`
pub fn join(a: &str, b: &str) -> String {
    if b.starts_with('/') {
        b.to_string()
    } else if a.is_empty() || a.ends_with('/') {
        format!("{a}{b}")
    } else {
        format!("{a}/{b}")
    }
}

/// `posixpath.split(p)`
pub fn split(p: &str) -> (String, String) {
    let i = p.rfind('/').map(|x| x + 1).unwrap_or(0);
    let (mut head, tail) = (p[..i].to_string(), p[i..].to_string());
    if !head.is_empty() && !head.chars().all(|c| c == '/') {
        head = head.trim_end_matches('/').to_string();
    }
    (head, tail)
}

/// `posixpath.normpath`
pub fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".into();
    }
    let mut initial = if path.starts_with('/') { 1 } else { 0 };
    if path.starts_with("//") && !path.starts_with("///") {
        initial = 2;
    }
    let mut comps: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        if comp.is_empty() || comp == "." {
            continue;
        }
        if comp != ".." || (initial == 0 && comps.is_empty()) || comps.last() == Some(&"..") {
            comps.push(comp);
        } else if !comps.is_empty() {
            comps.pop();
        }
    }
    let mut out = "/".repeat(initial);
    out.push_str(&comps.join("/"));
    if out.is_empty() {
        ".".into()
    } else {
        out
    }
}

pub fn getcwd() -> PyResult<String> {
    Ok(std::env::current_dir()?.to_string_lossy().into_owned())
}

fn is_symlink(p: &str) -> bool {
    match std::fs::symlink_metadata(p) {
        Ok(m) => m.file_type().is_symlink() && !m.file_type().is_fifo(),
        Err(_) => false,
    }
}

fn join_realpath(mut path: String, rest: &str, seen: &mut HashMap<String, Option<String>>) -> PyResult<(String, bool)> {
    let mut rest = rest.to_string();
    if rest.starts_with('/') {
        rest = rest[1..].to_string();
        path = "/".into();
    }
    while !rest.is_empty() {
        let (name, tail) = match rest.find('/') {
            Some(i) => (rest[..i].to_string(), rest[i + 1..].to_string()),
            None => (rest.clone(), String::new()),
        };
        rest = tail;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            if !path.is_empty() {
                let (h, n) = split(&path);
                path = h;
                if n == ".." {
                    path = join(&join(&path, ".."), "..");
                }
            } else {
                path = "..".into();
            }
            continue;
        }
        let newpath = join(&path, &name);
        if !is_symlink(&newpath) {
            path = newpath;
            continue;
        }
        if let Some(cached) = seen.get(&newpath) {
            match cached {
                Some(p) => {
                    path = p.clone();
                    continue;
                }
                None => return Ok((join(&newpath, &rest), false)),
            }
        }
        seen.insert(newpath.clone(), None);
        let target = std::fs::read_link(&newpath)?.to_string_lossy().into_owned();
        let (p, ok) = join_realpath(path, &target, seen)?;
        path = p;
        if !ok {
            return Ok((join(&path, &rest), false));
        }
        seen.insert(newpath, Some(path.clone()));
    }
    Ok((path, true))
}

/// `os.path.realpath(p)` (non-strict, Python 3.12).
pub fn realpath(p: &str) -> PyResult<String> {
    if p.contains('\0') {
        return Err(PyErr::new("embedded null byte"));
    }
    let (path, _) = join_realpath(String::new(), p, &mut HashMap::new())?;
    // abspath
    let abs = if path.starts_with('/') { path } else { join(&getcwd()?, &path) };
    Ok(normpath(&abs))
}

/// `ownership.norm_path`: absolute, `~`-expanded, symlink-resolved (works for missing files).
pub fn norm_path(raw: &str, cwd: Option<&str>) -> PyResult<String> {
    let mut s = expanduser(py_strip(raw));
    if !s.starts_with('/') {
        let base = match cwd {
            Some(c) if !c.is_empty() => c.to_string(),
            _ => getcwd()?,
        };
        s = join(&base, &s);
    }
    realpath(&s)
}

/// `ownership.path_within`
pub fn path_within(child: &str, parent: &str) -> bool {
    if child == parent {
        return true;
    }
    let p = parent.trim_end_matches('/');
    let p = if p.is_empty() { "/" } else { p };
    if p == "/" {
        return true;
    }
    child.starts_with(&format!("{p}/"))
}

pub fn paths_overlap(a: &str, b: &str) -> bool {
    path_within(a, b) || path_within(b, a)
}

/// `str(pathlib.PurePosixPath(s))`
pub fn pathlib_str(s: &str) -> String {
    if s.is_empty() {
        return ".".into();
    }
    let lead = if s.starts_with("//") && !s.starts_with("///") {
        "//"
    } else if s.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = s.split('/').filter(|c| !c.is_empty() && *c != ".").collect();
    let out = format!("{lead}{}", parts.join("/"));
    if out.is_empty() {
        ".".into()
    } else {
        out
    }
}

/// `p.with_name(p.name + suffix)`
pub fn add_suffix(p: &str, suffix: &str) -> String {
    format!("{p}{suffix}")
}

pub fn parent_dir(p: &str) -> String {
    let (h, _) = split(p);
    if h.is_empty() {
        ".".into()
    } else {
        h
    }
}

pub fn file_name(p: &str) -> String {
    split(p).1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normpath_and_split() {
        assert_eq!(normpath("/a/b/../c/./d/"), "/a/c/d");
        assert_eq!(normpath("//a"), "//a");
        assert_eq!(normpath("///a/.."), "/");
        assert_eq!(split("/a/b"), ("/a".into(), "b".into()));
        assert_eq!(split("/a"), ("/".into(), "a".into()));
        assert_eq!(join("/a", "b"), "/a/b");
        assert_eq!(join("/a/", "/b"), "/b");
    }

    #[test]
    fn path_within_semantics() {
        assert!(path_within("/srv/a/b", "/srv/a"));
        assert!(path_within("/srv/a/x", "/srv/a/"));
        assert!(!path_within("/srv/a", "/srv/a/")); // python: parent.rstrip("/") + "/" prefix only
        assert!(!path_within("/srv/ab", "/srv/a"));
        assert!(path_within("/anything", "/"));
    }

    #[test]
    fn realpath_resolves_symlinks_and_missing_tails() {
        let base = std::env::temp_dir().join(format!("dbg-rp-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(base.join("real/sub")).unwrap();
        std::os::unix::fs::symlink(base.join("real"), base.join("link")).unwrap();
        std::os::unix::fs::symlink("loop2", base.join("loop1")).unwrap();
        std::os::unix::fs::symlink("loop1", base.join("loop2")).unwrap();
        let b = std::fs::canonicalize(&base).unwrap().to_string_lossy().into_owned();
        assert_eq!(norm_path(&format!("{b}/link/sub/missing/x.py"), None).unwrap(), format!("{b}/real/sub/missing/x.py"));
        assert_eq!(norm_path(&format!("{b}/link/../real"), None).unwrap(), format!("{b}/real"));
        assert_eq!(norm_path("x/../y", Some(&b)).unwrap(), format!("{b}/y"));
        // symlink loop: python returns the unresolved remainder
        assert_eq!(norm_path(&format!("{b}/loop1/z"), None).unwrap(), format!("{b}/loop1/z"));
        assert!(norm_path("/a\0b", None).is_err());
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn pathlib_normalization() {
        assert_eq!(pathlib_str("/a//b/./c/"), "/a/b/c");
        assert_eq!(pathlib_str("rel/./x"), "rel/x");
    }
}
