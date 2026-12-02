"""Unit tests for ApprovalEventRegistry session allowlists."""

import asyncio

import pytest

from agentos.syscall.approval_registry import (
    RememberScope,
    approval_registry,
)


@pytest.fixture(autouse=True)
def clean_registry():
    """Reset the process-global registry around each test."""
    approval_registry._pending.clear()
    approval_registry._session_allowlist.clear()
    yield
    approval_registry._pending.clear()
    approval_registry._session_allowlist.clear()


@pytest.mark.asyncio
async def test_auto_approve_matching_resolves_sibling_pending_approvals():
    """Approving one web_fetch with 'always allow' clears the other pending ones."""
    session_id = "sess-1"
    # Three parallel web_fetch calls parked in the same session.
    for i, url in enumerate(["https://a", "https://b", "https://c"]):
        approval_registry.register(
            f"ap-{i}",
            session_id=session_id,
            capability="web_fetch",
            args={"url": url},
        )
    # One pending approval in a different session must be untouched.
    approval_registry.register(
        "ap-other",
        session_id="sess-2",
        capability="web_fetch",
        args={"url": "https://other"},
    )

    # Operator approves ap-0 with capability scope (mediator resolves it,
    # then applies the remember and sweeps — ap-0 is already decided).
    approval_registry.resolve(
        "ap-0",
        "approved",
        "op-1",
        remember=True,
        remember_scope=RememberScope.CAPABILITY,
    )
    approval_registry.remember_approval(
        session_id,
        "web_fetch",
        {"url": "https://a"},
        scope=RememberScope.CAPABILITY,
    )
    resolved = approval_registry.auto_approve_matching(session_id, "op-1")

    assert set(resolved) == {"ap-1", "ap-2"}
    for aid in ("ap-1", "ap-2"):
        pa = approval_registry.get(aid)
        assert pa is not None
        assert pa.decision == "approved"
        assert pa.decided_by == "op-1"
        assert pa.event.is_set()
    # Different session's approval is still pending.
    pa_other = approval_registry.get("ap-other")
    assert pa_other is not None
    assert pa_other.decision is None
    assert not pa_other.event.is_set()


@pytest.mark.asyncio
async def test_auto_approve_matching_respects_exact_scope():
    """EXACT-scope remember only sweeps approvals with identical args."""
    session_id = "sess-1"
    approval_registry.register(
        "ap-same",
        session_id=session_id,
        capability="web_fetch",
        args={"url": "https://a"},
    )
    approval_registry.register(
        "ap-diff",
        session_id=session_id,
        capability="web_fetch",
        args={"url": "https://b"},
    )

    approval_registry.remember_approval(
        session_id,
        "web_fetch",
        {"url": "https://a"},
        scope=RememberScope.EXACT,
    )
    resolved = approval_registry.auto_approve_matching(session_id, "op-1")

    assert resolved == ["ap-same"]
    assert approval_registry.get("ap-diff").decision is None


@pytest.mark.asyncio
async def test_auto_approve_matching_skips_already_decided():
    session_id = "sess-1"
    approval_registry.register(
        "ap-1",
        session_id=session_id,
        capability="web_fetch",
        args={"url": "https://a"},
    )
    approval_registry.resolve("ap-1", "rejected", "op-2")

    approval_registry.remember_approval(
        session_id,
        "web_fetch",
        {"url": "https://a"},
        scope=RememberScope.CAPABILITY,
    )
    assert approval_registry.auto_approve_matching(session_id, "op-1") == []
    # Rejection stands — the sweep must not flip it.
    assert approval_registry.get("ap-1").decision == "rejected"


@pytest.mark.asyncio
async def test_awaiting_task_wakes_on_auto_approve():
    """A mediator-style waiter unblocks when the sweep resolves its approval."""
    session_id = "sess-1"
    pa = approval_registry.register(
        "ap-1",
        session_id=session_id,
        capability="web_fetch",
        args={"url": "https://a"},
    )

    async def waiter() -> str | None:
        await pa.event.wait()
        return pa.decision

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    approval_registry.remember_approval(
        session_id,
        "web_fetch",
        {"url": "https://a"},
        scope=RememberScope.CAPABILITY,
    )
    approval_registry.auto_approve_matching(session_id, "op-1")
    assert await asyncio.wait_for(task, timeout=1) == "approved"
