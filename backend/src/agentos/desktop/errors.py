"""Desktop error type — carries a stable machine-readable code.

Tools translate these into honest ``{"ok": False, "error": ..., "code": ...}``
results; the mediator audits the call like any other denial-free failure.
"""


class DesktopError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


UNAVAILABLE = "unavailable"
PERMISSION_DENIED = "permission_denied"
OWNERSHIP_CONFLICT = "ownership_conflict"
STALE_REFERENCE = "stale_reference"
PROTECTED_TARGET = "protected_target"
INVALID_TARGET = "invalid_target"
HELPER_ERROR = "helper_error"
TIMEOUT = "timeout"
