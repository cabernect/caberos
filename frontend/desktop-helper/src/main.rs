//! caberos-desktop-helper — native desktop adapter for CaberOS computer use.
//!
//! Speaks JSON-RPC 2.0 over stdio (one JSON object per line), spawned by the
//! Python backend. All desktop semantics — ownership, observation scopes,
//! mediation — live in the backend; this process only performs the OS calls
//! and enforces protected surfaces (CaberOS's own windows are untouchable
//! across element, coordinate and keyboard paths).

#[cfg(target_os = "macos")]
mod macos;
#[cfg(not(target_os = "macos"))]
mod stub;

#[cfg(target_os = "macos")]
use macos as imp;
#[cfg(not(target_os = "macos"))]
use stub as imp;

use serde_json::{json, Value};
use std::io::{BufRead, Write};

pub struct HelperError {
    pub code: &'static str,
    pub message: String,
}

impl HelperError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

pub type Result<T> = std::result::Result<T, HelperError>;

fn handle(line: &str) -> String {
    let req: Value = match serde_json::from_str(line) {
        Ok(v) => v,
        Err(e) => {
            return json!({
                "jsonrpc": "2.0", "id": Value::Null,
                "error": {"code": "parse_error", "message": e.to_string()}
            })
            .to_string();
        }
    };
    let id = req.get("id").cloned().unwrap_or(Value::Null);
    let method = req.get("method").and_then(Value::as_str).unwrap_or("");
    let params = req.get("params").cloned().unwrap_or_else(|| json!({}));
    match imp::dispatch(method, &params) {
        Ok(result) => json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string(),
        Err(e) => json!({
            "jsonrpc": "2.0", "id": id,
            "error": {"code": e.code, "message": e.message}
        })
        .to_string(),
    }
}

fn main() {
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => break,
        };
        if line.trim().is_empty() {
            continue;
        }
        let response = handle(line.trim());
        if writeln!(stdout, "{}", response).is_err() || stdout.flush().is_err() {
            break; // parent gone — exit quietly
        }
    }
}
