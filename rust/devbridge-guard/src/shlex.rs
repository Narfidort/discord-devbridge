//! `shlex.split(s, posix=True)` (comments disabled), ported from CPython's `shlex.read_token`.

#[derive(Debug, PartialEq, Eq)]
pub struct ShlexError;

#[derive(Clone, Copy, PartialEq, Eq)]
enum St {
    Ws,
    Word,
    Quote(char),
    Escape(char),
    Eof,
}

const WHITESPACE: &[char] = &[' ', '\t', '\r', '\n'];

fn is_quote(c: char) -> bool {
    c == '\'' || c == '"'
}

pub fn split(s: &str) -> Result<Vec<String>, ShlexError> {
    let chars: Vec<char> = s.chars().collect();
    let mut pos = 0usize;
    let mut state = St::Ws;
    let mut out = Vec::new();
    loop {
        // read_token
        let mut token = String::new();
        let mut quoted = false;
        let mut escapedstate = St::Ws;
        loop {
            let next = chars.get(pos).copied();
            if next.is_some() {
                pos += 1;
            }
            match state {
                St::Eof => {
                    token.clear();
                    break;
                }
                St::Ws => match next {
                    None => {
                        state = St::Eof;
                        break;
                    }
                    Some(c) if WHITESPACE.contains(&c) => {
                        if !token.is_empty() || quoted {
                            break;
                        }
                    }
                    Some('\\') => {
                        escapedstate = St::Word;
                        state = St::Escape('\\');
                    }
                    Some(c) if is_quote(c) => state = St::Quote(c),
                    Some(c) => {
                        token.push(c);
                        state = St::Word;
                    }
                },
                St::Quote(q) => {
                    quoted = true;
                    match next {
                        None => return Err(ShlexError),
                        Some(c) if c == q => state = St::Word,
                        Some('\\') if q == '"' => {
                            escapedstate = state;
                            state = St::Escape('\\');
                        }
                        Some(c) => token.push(c),
                    }
                }
                St::Escape(e) => {
                    let c = match next {
                        None => return Err(ShlexError),
                        Some(c) => c,
                    };
                    if let St::Quote(q) = escapedstate {
                        if c != e && c != q {
                            token.push(e);
                        }
                    }
                    token.push(c);
                    state = escapedstate;
                }
                St::Word => match next {
                    None => {
                        state = St::Eof;
                        break;
                    }
                    Some(c) if WHITESPACE.contains(&c) => {
                        state = St::Ws;
                        if !token.is_empty() || quoted {
                            break;
                        }
                    }
                    Some(c) if is_quote(c) => state = St::Quote(c),
                    Some('\\') => {
                        escapedstate = St::Word;
                        state = St::Escape('\\');
                    }
                    Some(c) => token.push(c),
                },
            }
        }
        if !quoted && token.is_empty() {
            return Ok(out); // EOF token
        }
        out.push(token);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sp(s: &str) -> Vec<String> {
        split(s).unwrap()
    }

    #[test]
    fn posix_split() {
        assert_eq!(sp("a b  c"), vec!["a", "b", "c"]);
        assert_eq!(sp("echo 'a b' \"c d\""), vec!["echo", "a b", "c d"]);
        assert_eq!(sp("x''y ''"), vec!["xy", ""]);
        assert_eq!(sp(r#"a\ b "q\"x" 'n\o'"#), vec!["a b", "q\"x", r"n\o"]);
        assert_eq!(sp(r#""a\b""#), vec![r"a\b"]);
        assert_eq!(sp("a>b;c"), vec!["a>b;c"]);
        assert_eq!(sp(""), Vec::<String>::new());
        assert!(split("echo 'oops").is_err());
        assert!(split("echo \\").is_err());
    }
}
