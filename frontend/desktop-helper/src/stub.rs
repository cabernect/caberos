//! Non-macOS stub — every method reports unavailable (D10 platform matrix).

use serde_json::{json, Value};

use crate::{HelperError, Result};

fn unavailable() -> HelperError {
    HelperError::new(
        "unavailable",
        "computer use is only supported on macOS in this release",
    )
}

pub fn dispatch(_method: &str, _params: &Value) -> Result<Value> {
    Err(unavailable())
}

/// No input is ever held on unsupported platforms.
pub fn release_held_input_now() {}
