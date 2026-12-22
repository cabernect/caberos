"""Syscall layer — the single boundary every capability call crosses (I2, I3, I4).

Protocol interface (D10 — the subject is never model-supplied).
"""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class ToolCall:
    """A tool call from the model."""

    id: str
    name: str
    args: dict[str, Any]
    # Set by the harness when a pre-dispatch gate (e.g. the run budget)
    # already decided this call must not execute. The mediator still
    # owns the terminal decision — it settles the approval barrier and
    # writes the audit denial — so the call is never silently dropped.
    budget_denial: str | None = None


@dataclass(frozen=True)
class ExecutionRestrictions:
    """Trusted per-run narrowing, never additional agent authority."""

    capability_names: frozenset[str]
    skill_edits: Any = None
    history_scope: dict[str, Any] | None = None
    max_concurrent_tool_calls: int = 4


@dataclass
class SyscallResult:
    """Result of a mediated syscall."""

    output: Any = None
    allowed: bool = True
    denied_reason: str | None = None
    cost: float = 0.0
    latency_ms: int = 0
    audit_id: str | None = None
    # Outcome classification (v0.2): "ok", "denied", "error", "timeout",
    # "interrupted". `allowed` is False whenever status != "ok" — the call
    # produced no result; `status` says why. A failed call is not the same
    # as a denied one.
    status: str = "ok"
    # Optional provider-native content to add to the next model request.
    # Normal tool output remains safe for the UI and audit log.
    model_content: Any = None


class SyscallHandler(Protocol):
    """Protocol for the syscall handler.

    Decision 1: harness depends on interface, not concrete impl.
    """

    async def mediate(
        self,
        call: ToolCall,
        session: Any,  # Session model
        agent_config: Any,  # AgentConfig
        run_id: str,
        is_sub_agent: bool = False,
        sub_agent_id: str | None = None,
        event_emitter: Any = None,
        capability_catalog: Any = None,
        approval_batch: Any = None,
    ) -> SyscallResult: ...
