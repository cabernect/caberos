//! caberos-desktop-helper — native desktop adapter for CaberOS computer use.
//!
//! Speaks JSON-RPC 2.0 over stdio (one JSON object per line), spawned by the
//! Python backend. All desktop semantics — ownership, observation scopes,
//! mediation — live in the backend; this process only performs the OS calls
//! and enforces protected surfaces (CaberOS's own windows are untouchable
//! across element, coordinate and keyboard paths).
//!
//! Threading: the main thread reads stdin. Ordinary requests execute
//! sequentially on one worker thread, stamped with the input generation at
//! the moment they arrive. `release_input`/`shutdown` are control messages:
//! they are handled on the main thread IMMEDIATELY — never queued behind
//! in-flight input — because interrupting that input is their entire job.
//! Input loops check their stamp against the live generation and abort.

#[cfg(target_os = "macos")]
mod macos;
#[cfg(not(target_os = "macos"))]
mod stub;

#[cfg(target_os = "macos")]
use macos as imp;
#[cfg(not(target_os = "macos"))]
use stub as imp;

use serde_json::{json, Value};
use std::cell::Cell;
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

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

// ------------------------------------------------------ input interruption ---

/// Bumped by every control message. Input is valid only while the generation
/// matches the stamp its request carried in from the reader thread — a
/// request read BEFORE the interrupt must never deliver input after it.
static INPUT_GENERATION: AtomicU64 = AtomicU64::new(0);

thread_local! {
    static DISPATCH_GENERATION: Cell<u64> = Cell::new(0);
}

/// Worker-thread entry point: stamp the request generation captured when the
/// reader thread received it.
pub fn set_dispatch_generation(generation: u64) {
    DISPATCH_GENERATION.with(|c| c.set(generation));
}

/// True once a control message has moved the generation past this thread's
/// dispatch stamp. Input loops check this between steps.
pub fn input_interrupted() -> bool {
    INPUT_GENERATION.load(Ordering::SeqCst) != DISPATCH_GENERATION.with(|c| c.get())
}

/// Stop semantics: invalidate in-flight and queued input, then release
/// anything held. Runs on the reader thread while input executes on the
/// worker — promptness is the point.
fn interrupt_input() {
    INPUT_GENERATION.fetch_add(1, Ordering::SeqCst);
    imp::release_held_input_now();
}

fn current_generation() -> u64 {
    INPUT_GENERATION.load(Ordering::SeqCst)
}

// ------------------------------------------------------------------ protocol ---

struct WorkItem {
    id: Value,
    method: String,
    params: Value,
    generation: u64,
}

fn dispatch_response(id: Value, method: &str, params: &Value) -> String {
    match imp::dispatch(method, params) {
        Ok(result) => json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string(),
        Err(e) => json!({
            "jsonrpc": "2.0", "id": id,
            "error": {"code": e.code, "message": e.message}
        })
        .to_string(),
    }
}

fn write_response(response: &str, write_lock: &Mutex<()>) -> std::io::Result<()> {
    let _guard = write_lock.lock().unwrap();
    let mut stdout = std::io::stdout().lock();
    writeln!(stdout, "{response}")?;
    stdout.flush()
}

fn main() {
    let (tx, rx) = mpsc::channel::<WorkItem>();
    let write_lock = Arc::new(Mutex::new(()));
    let worker_lock = Arc::clone(&write_lock);
    std::thread::spawn(move || {
        while let Ok(item) = rx.recv() {
            set_dispatch_generation(item.generation);
            // Stale work never dispatches: anything read before the last
            // release belongs to dead ownership — including queued
            // activate/launch mutations and wasted observations.
            if item.generation != current_generation() {
                let response = json!({
                    "jsonrpc": "2.0", "id": item.id,
                    "error": {"code": "cancelled", "message": "input cancelled — desktop ownership was released"}
                })
                .to_string();
                if write_response(&response, &worker_lock).is_err() {
                    return;
                }
                continue;
            }
            // A panic must not kill the worker silently — before threading,
            // a panic crashed the process and surfaced as helper death;
            // a dead worker would hang every later request until timeout.
            let method = item.method.clone();
            let response = match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                dispatch_response(item.id.clone(), &item.method, &item.params)
            })) {
                Ok(r) => r,
                Err(_) => json!({
                    "jsonrpc": "2.0", "id": item.id,
                    "error": {"code": "helper_error", "message": format!("helper panicked on {method}")}
                })
                .to_string(),
            };
            if write_response(&response, &worker_lock).is_err() {
                return; // parent gone — exit quietly
            }
        }
    });

    let stdin = std::io::stdin();
    for line in stdin.lock().lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => break,
        };
        if line.trim().is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(line.trim()) {
            Ok(v) => v,
            Err(e) => {
                let response = json!({
                    "jsonrpc": "2.0", "id": Value::Null,
                    "error": {"code": "parse_error", "message": e.to_string()}
                })
                .to_string();
                if write_response(&response, &write_lock).is_err() {
                    break;
                }
                continue;
            }
        };
        let id = req.get("id").cloned().unwrap_or(Value::Null);
        let method = req.get("method").and_then(Value::as_str).unwrap_or("");
        let params = req.get("params").cloned().unwrap_or_else(|| json!({}));
        // Control messages never join the work queue: they interrupt input,
        // they do not wait for it.
        if method == "release_input" || method == "shutdown" {
            interrupt_input();
            let response = json!({"jsonrpc": "2.0", "id": id, "result": {"ok": true}}).to_string();
            if write_response(&response, &write_lock).is_err() {
                break;
            }
            continue;
        }
        let item = WorkItem {
            id,
            method: method.to_string(),
            params,
            generation: current_generation(),
        };
        if tx.send(item).is_err() {
            break;
        }
    }
    // Parent disconnect — EOF, read error or a broken pipe — is a release
    // event whether or not one was ever sent: invalidate in-flight input
    // and post any held mouse-up NOW, because process exit alone does not
    // retract events already delivered to the window server. A drag in
    // progress must never survive its owner.
    interrupt_input();
}
