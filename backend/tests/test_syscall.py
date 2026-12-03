"""Tests for the real syscall layer (ticket 03 — D10, D11)."""

import asyncio

import pytest

from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.registry import CapabilityDef, registry
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.harness.loop import ApprovalBatch
from agentos.syscall.mediator import SyscallHandler
from agentos.syscall.protocol import ToolCall


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


def _make_agent_config(caps: list[str]) -> AgentConfig:
    return AgentConfig(
        id="test-agent",
        name="Test Agent",
        model=ModelConfig(provider_id="test-provider", name="test-model"),
        capabilities=[CapabilityGrant(name=c) for c in caps],
    )


def _make_session(contact_id: str):
    """Make a simple session-like object."""
    from types import SimpleNamespace

    return SimpleNamespace(contact_id=contact_id, id="test-session-id", channel=None)


class TestSyscallHandler:
    async def test_read_file_success(self, db, workspace):
        # Write a test file
        import os

        test_file = os.path.join(workspace, "test.txt")
        with open(test_file, "w") as f:
            f.write("hello world")

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["read_file"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "test.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is True
        assert result.output["content"] == "hello world"

    async def test_read_file_path_escape_rejected(self, db, workspace):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["read_file"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "../../../etc/passwd"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is False
        assert result.status == "error"  # an execution failure, not a policy denial
        assert "execution error" in (result.denied_reason or "")

        from sqlalchemy import select

        from agentos.models.audit import AuditRecord

        audit_result = await db.execute(select(AuditRecord).where(AuditRecord.run_id == "run-1"))
        assert audit_result.scalars().one().outcome == "error"

    async def test_not_granted_capability_denied(self, db, workspace):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        # Agent has no capabilities granted
        agent_config = _make_agent_config([])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "test.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is False
        assert result.denied_reason == "not granted"

    async def test_capability_not_found_denied(self, db, workspace):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["nonexistent.cap"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="nonexistent.cap", args={}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is False
        assert result.denied_reason == "capability not found"

    async def test_terminal_success(self, db, workspace):
        from agentos.sandbox import get_backend

        backend = get_backend()
        if not backend.is_available():
            pytest.skip("Sandbox backend not available")

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["terminal"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="terminal", args={"command": "echo hello"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is True
        assert "hello" in result.output["stdout"]

    async def test_write_file_then_read(self, db, workspace):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["write_file", "read_file"])
        session = _make_session("contact-1")

        # Write
        result = await handler.mediate(
            call=ToolCall(
                id="1",
                name="write_file",
                args={"path": "output.txt", "content": "written content"},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["success"] is True

        # Read back
        result = await handler.mediate(
            call=ToolCall(id="2", name="read_file", args={"path": "output.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["content"] == "written content"

    async def test_edit_file_mediated_and_confined(self, db, workspace):
        import os

        with open(os.path.join(workspace, "note.txt"), "w") as f:
            f.write("keep\nold line\nkeep\n")
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["edit_file"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(
                id="1",
                name="edit_file",
                args={"path": "note.txt", "old_text": "old line", "new_text": "new line"},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["action"] == "modified"
        with open(os.path.join(workspace, "note.txt")) as f:
            assert f.read() == "keep\nnew line\nkeep\n"

        # Ambiguous match is a clean tool error, not a write
        with open(os.path.join(workspace, "dup.txt"), "w") as f:
            f.write("x\nx\n")
        result = await handler.mediate(
            call=ToolCall(
                id="2",
                name="edit_file",
                args={"path": "dup.txt", "old_text": "x", "new_text": "y"},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert "error" in result.output

        # Path escape still refused by the same workspace boundary
        result = await handler.mediate(
            call=ToolCall(
                id="3",
                name="edit_file",
                args={"path": "../escape.txt", "old_text": "a", "new_text": "b"},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is False or "error" in (result.output or {})

    async def test_search_files(self, db, workspace):
        import os

        # Create some files
        with open(os.path.join(workspace, "a.txt"), "w") as f:
            f.write("a")
        with open(os.path.join(workspace, "b.txt"), "w") as f:
            f.write("b")

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["search_files"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="search_files", args={"mode": "list", "path": "."}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is True
        names = [e["name"] for e in result.output["entries"]]
        assert "a.txt" in names
        assert "b.txt" in names

    async def test_web_search_without_approval_does_not_gate(self, db, workspace, monkeypatch):
        approval_calls = []

        async def fake_web_search(**kwargs):
            return {"query": kwargs["args"]["query"], "results": []}

        async def unexpected_approval(**kwargs):
            approval_calls.append(kwargs)
            return True

        capability = registry.get("web_search")
        assert capability is not None
        monkeypatch.setattr(capability, "execute", fake_web_search)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        monkeypatch.setattr(handler, "_await_approval", unexpected_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="web_search", require_approval=False)],
        )

        result = await handler.mediate(
            call=ToolCall(id="1", name="web_search", args={"query": "CaberOS"}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-web-search-no-approval",
        )

        assert result.allowed is True
        assert result.output == {"query": "CaberOS", "results": []}
        assert approval_calls == []

    async def test_server_grant_approval_flag_governs_wildcard_mcp_calls(
        self, db, workspace, monkeypatch
    ):
        """A tool covered only by an mcp_server wildcard must use the server
        grant's require_approval — not the capability def's flag."""
        from agentos.mcp import registry as mcp_registry

        cap_name = "mcp.demo.server_tool"
        registry.register(
            CapabilityDef(
                name=cap_name,
                kind="mcp_tool",
                description="Server tool",
                parameters_schema={"type": "object", "properties": {}},
                require_approval=True,  # propagated from McpServer.require_approval
            )
        )
        monkeypatch.setitem(mcp_registry._tool_map, cap_name, ("srv-1", "server_tool"))

        approval_calls: list = []

        async def unexpected_approval(**kwargs):
            approval_calls.append(kwargs)
            return True

        from agentos.syscall.protocol import SyscallResult

        async def fake_mcp_execute(**kwargs):
            return SyscallResult(output={"ok": True})

        handler = SyscallHandler(db=db, workspace_path=workspace)
        monkeypatch.setattr(handler, "_await_approval", unexpected_approval)
        monkeypatch.setattr(handler, "_execute_mcp_tool", fake_mcp_execute)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="mcp_server:srv-1", require_approval=False)],
        )

        result = await handler.mediate(
            call=ToolCall(id="1", name=cap_name, args={}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-mcp-wildcard-approval",
        )

        assert result.allowed is True
        assert result.output == {"ok": True}
        assert approval_calls == []

    async def test_tool_filter_denies_granted_mcp_tool(self, db, workspace, monkeypatch):
        """A granted tool still denied when the server's tool_filter excludes
        it — and an empty filter ([]) denies every tool on the server."""
        import json
        from unittest.mock import AsyncMock

        from agentos.mcp import registry as mcp_registry
        from agentos.models.mcp import McpServer

        cap_name = "mcp.demo.filtered_tool"
        registry.register(
            CapabilityDef(
                name=cap_name,
                kind="mcp_tool",
                description="Filtered tool",
                parameters_schema={"type": "object", "properties": {}},
            )
        )
        server = McpServer(
            id="srv-filtered",
            name="demo",
            transport="stdio",
            command="demo",
            enabled=True,
            tool_filter=json.dumps(["other_tool"]),
        )
        db.add(server)
        await db.flush()
        monkeypatch.setitem(mcp_registry._tool_map, cap_name, (server.id, "filtered_tool"))
        execute = AsyncMock(
            return_value={"content": [{"type": "text", "text": "ok"}], "isError": False}
        )
        monkeypatch.setattr(mcp_registry, "execute_mcp_tool", execute)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="mcp_server:srv-filtered", require_approval=False)],
        )

        result = await handler.mediate(
            call=ToolCall(id="1", name=cap_name, args={}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-mcp-filtered",
        )
        assert result.allowed is False
        assert "filtered" in (result.denied_reason or "")
        assert execute.call_count == 0

        # Empty filter = every tool off (distinct from null = unfiltered)
        server.tool_filter = json.dumps([])
        await db.flush()
        result = await handler.mediate(
            call=ToolCall(id="2", name=cap_name, args={}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-mcp-filtered-empty",
        )
        assert result.allowed is False
        assert execute.call_count == 0

    async def test_approval_batch_waits_before_mixed_calls_execute(
        self, db, workspace, monkeypatch
    ):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="terminal", require_approval=True)],
        )
        session = _make_session("contact-1")
        executed: list[str] = []

        async def fake_approval(*, call, **kwargs):
            return "approved" if call.id != "deny" else "rejected"

        async def fake_execute(**kwargs):
            executed.append(kwargs["args"]["command"])
            return {"stdout": kwargs["args"]["command"]}

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        monkeypatch.setattr(registry.get("terminal"), "execute", fake_execute)
        batch = ApprovalBatch(["deny", "allow"])

        results = await asyncio.wait_for(
            asyncio.gather(
                handler.mediate(
                    call=ToolCall(id="deny", name="terminal", args={"command": "denied"}),
                    session=session,
                    agent_config=agent_config,
                    run_id="run-batch",
                    approval_batch=batch,
                ),
                handler.mediate(
                    call=ToolCall(id="allow", name="terminal", args={"command": "allowed"}),
                    session=session,
                    agent_config=agent_config,
                    run_id="run-batch",
                    approval_batch=batch,
                ),
            ),
            timeout=1,
        )

        assert [result.allowed for result in results] == [False, True]
        assert executed == ["allowed"]

    async def test_agent_yolo_skips_approval_gate(self, db, workspace, monkeypatch):
        """Per-agent yolo_mode bypasses the approval gate for that agent's
        calls — same effect as the global flag, but scoped."""
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="terminal", require_approval=True)],
            yolo_mode=True,
        )
        session = _make_session("contact-1")
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        async def fake_execute(**kwargs):
            return {"stdout": "ok"}

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        monkeypatch.setattr(registry.get("terminal"), "execute", fake_execute)

        result = await handler.mediate(
            call=ToolCall(id="c1", name="terminal", args={"command": "x"}),
            session=session,
            agent_config=agent_config,
            run_id="run-yolo",
        )

        assert result.allowed is True
        assert asked == []

    async def test_agent_yolo_off_still_gates(self, db, workspace, monkeypatch):
        """Default config (yolo off, global off) must still park on approval."""
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="terminal", require_approval=True)],
        )
        session = _make_session("contact-1")
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        async def fake_execute(**kwargs):
            return {"stdout": "ok"}

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        monkeypatch.setattr(registry.get("terminal"), "execute", fake_execute)

        result = await handler.mediate(
            call=ToolCall(id="c1", name="terminal", args={"command": "x"}),
            session=session,
            agent_config=agent_config,
            run_id="run-gated",
        )

        assert result.allowed is True
        assert asked == ["c1"]

    def _delegated_config(self, caps: list, **overrides) -> AgentConfig:
        return AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name=c, require_approval=True) for c in caps],
            autonomy_mode="delegated",
            **overrides,
        )

    async def test_delegated_routine_call_skips_prompt(self, db, workspace, monkeypatch):
        """A gated workspace-write call proceeds without a prompt under
        delegated autonomy — the routine class."""
        registry.register(
            CapabilityDef(
                name="routine_write",
                kind="tool",
                effects=frozenset({"workspace_write"}),
                description="Routine write",
                parameters_schema={"type": "object", "properties": {}},
                require_approval=True,
                egress=False,
            )
        )

        async def fake_execute(**kwargs):
            return {"ok": True}

        registry.get("routine_write").execute = fake_execute

        handler = SyscallHandler(db=db, workspace_path=workspace)
        asked: list[str] = []

        async def unexpected_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", unexpected_approval)
        agent_config = self._delegated_config(["routine_write"])

        result = await handler.mediate(
            call=ToolCall(id="c1", name="routine_write", args={}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-delegated-routine",
        )

        assert result.allowed is True
        assert result.output == {"ok": True}
        assert asked == []

    async def test_delegated_mandatory_egress_still_prompts(self, db, workspace, monkeypatch):
        """Egress calls are mandatory under delegated — yolo_mode cannot
        bypass the operator decision."""

        async def fake_web_search(**kwargs):
            return {"results": []}

        monkeypatch.setattr(registry.get("web_search"), "execute", fake_web_search)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="web_search", require_approval=True)],
            autonomy_mode="delegated",
            yolo_mode=True,
        )

        result = await handler.mediate(
            call=ToolCall(id="c1", name="web_search", args={"query": "x"}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-delegated-mandatory",
        )

        assert result.allowed is True
        assert asked == ["c1"]

    async def test_delegated_mandatory_without_approval_flag_still_prompts(
        self, db, workspace, monkeypatch
    ):
        """run_subagent-style calls (mutating effects, require_approval=False)
        are mandatory under delegated — the gate creates the prompt itself."""
        registry.register(
            CapabilityDef(
                name="opaque_mutating",
                kind="tool",
                effects=frozenset({"external_write"}),
                description="Mutating, no approval flag",
                parameters_schema={"type": "object", "properties": {}},
                require_approval=False,
                egress=False,
            )
        )

        async def fake_execute(**kwargs):
            return {"ok": True}

        registry.get("opaque_mutating").execute = fake_execute

        handler = SyscallHandler(db=db, workspace_path=workspace)
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="opaque_mutating")],
            autonomy_mode="delegated",
        )

        result = await handler.mediate(
            call=ToolCall(id="c1", name="opaque_mutating", args={}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-delegated-opaque",
        )

        assert result.allowed is True
        assert asked == ["c1"]

    async def test_delegated_mandatory_session_allowlist_cannot_bypass(
        self, db, workspace, monkeypatch
    ):
        """A remembered session grant must not release a mandatory call —
        only an explicit decision on that exact pending approval does."""
        from agentos.syscall.approval_registry import approval_registry

        approval_registry.remember_approval("test-session-id", "web_search", {"query": "x"})
        try:

            async def fake_web_search(**kwargs):
                return {"results": []}

            monkeypatch.setattr(registry.get("web_search"), "execute", fake_web_search)

            handler = SyscallHandler(db=db, workspace_path=workspace)
            asked: list[str] = []

            async def fake_approval(*, call, **kwargs):
                asked.append(call.id)
                return "approved"

            monkeypatch.setattr(handler, "_await_approval", fake_approval)
            agent_config = AgentConfig(
                id="test-agent",
                name="Test Agent",
                model=ModelConfig(provider_id="test-provider", name="test-model"),
                capabilities=[CapabilityGrant(name="web_search", require_approval=True)],
                autonomy_mode="delegated",
            )

            result = await handler.mediate(
                call=ToolCall(id="c1", name="web_search", args={"query": "x"}),
                session=_make_session("contact-1"),
                agent_config=agent_config,
                run_id="run-delegated-allowlist",
            )

            assert result.allowed is True
            assert asked == ["c1"]
        finally:
            approval_registry.clear_session("test-session-id")

    async def test_delegated_mandatory_test_run_records_test_decision(
        self, db, workspace, monkeypatch
    ):
        """A headless test run cannot park on a mandatory prompt — the gate
        records an honest approved/test ApprovalRequest instead."""
        from sqlalchemy import select

        from agentos.models.approval import ApprovalRequest

        async def fake_web_search(**kwargs):
            return {"results": []}

        monkeypatch.setattr(registry.get("web_search"), "execute", fake_web_search)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        handler._is_test_run = True

        async def unexpected_approval(*, call, **kwargs):
            raise AssertionError("mandatory gate must not park a test run")

        monkeypatch.setattr(handler, "_await_approval", unexpected_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="web_search", require_approval=True)],
            autonomy_mode="delegated",
        )

        result = await handler.mediate(
            call=ToolCall(id="c1", name="web_search", args={"query": "x"}),
            session=_make_session("contact-1"),
            agent_config=agent_config,
            run_id="run-delegated-test",
        )

        assert result.allowed is True
        rows = (await db.execute(select(ApprovalRequest))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == "approved"
        assert rows[0].decided_by == "test"
        assert rows[0].capability_name == "web_search"

    async def test_agent_request_review_adds_gate_for_scoped_call(self, db, workspace, monkeypatch):
        """W3.5: agent_request_review forces a prompt for the named
        capability even when policy would not gate it — and only adds."""
        registry.register(
            CapabilityDef(
                name="quiet_write",
                kind="tool",
                effects=frozenset({"workspace_write"}),
                description="Quiet write",
                parameters_schema={"type": "object", "properties": {}},
                require_approval=False,
                egress=False,
            )
        )

        async def fake_execute(**kwargs):
            return {"ok": True}

        registry.get("quiet_write").execute = fake_execute

        handler = SyscallHandler(db=db, workspace_path=workspace)
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[
                CapabilityGrant(name="agent_request_review"),
                CapabilityGrant(name="quiet_write"),
                CapabilityGrant(name="read_file"),
            ],
        )
        session = _make_session("contact-1")
        run_id = "run-review-scope"

        # The review request itself executes without a prompt.
        result = await handler.mediate(
            call=ToolCall(
                id="r1",
                name="agent_request_review",
                args={"reason": "about to overwrite config", "capability": "quiet_write"},
            ),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        assert result.allowed is True
        assert result.output["review_requested"] is True
        assert result.output["scope"] == ["quiet_write"]
        assert asked == []

        # The scoped call now prompts.
        result = await handler.mediate(
            call=ToolCall(id="c1", name="quiet_write", args={}),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        assert result.allowed is True
        assert asked == ["c1"]

        # An unscoped call is unaffected.
        result = await handler.mediate(
            call=ToolCall(id="c2", name="read_file", args={"path": "x.txt"}),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        assert asked == ["c1"]

    async def test_agent_request_review_all_scope_and_missing_reason(
        self, db, workspace, monkeypatch
    ):
        """Omitting capability covers every subsequent call; a missing
        reason is an honest error, not a silent gate."""
        handler = SyscallHandler(db=db, workspace_path=workspace)
        asked: list[str] = []

        async def fake_approval(*, call, **kwargs):
            asked.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[
                CapabilityGrant(name="agent_request_review"),
                CapabilityGrant(name="read_file"),
            ],
        )
        session = _make_session("contact-1")
        run_id = "run-review-all"

        result = await handler.mediate(
            call=ToolCall(id="r0", name="agent_request_review", args={"reason": "  "}),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        assert result.allowed is False
        assert result.status == "error"

        result = await handler.mediate(
            call=ToolCall(id="r1", name="agent_request_review", args={"reason": "careful"}),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        assert result.output["scope"] == "all"

        result = await handler.mediate(
            call=ToolCall(id="c1", name="read_file", args={"path": "x.txt"}),
            session=session,
            agent_config=agent_config,
            run_id=run_id,
        )
        # read_file hits the workspace and errors on the missing file, but
        # the approval prompt fired first — that is what we assert.
        assert asked == ["c1"]

    async def test_gate_reason_recorded_on_audit(self, db, workspace, monkeypatch):
        """W3.8: the audit row names the policy path that authorized the
        call — delegated_routine here, operator_review for a prompt."""
        from sqlalchemy import select

        from agentos.models.audit import AuditRecord

        registry.register(
            CapabilityDef(
                name="routine_write2",
                kind="tool",
                effects=frozenset({"workspace_write"}),
                description="Routine write",
                parameters_schema={"type": "object", "properties": {}},
                require_approval=True,
                egress=False,
            )
        )

        async def fake_execute(**kwargs):
            return {"ok": True}

        registry.get("routine_write2").execute = fake_execute

        handler = SyscallHandler(db=db, workspace_path=workspace)

        async def fake_approval(*, call, **kwargs):
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)

        # Delegated routine — no prompt, provenance recorded.
        delegated = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="routine_write2", require_approval=True)],
            autonomy_mode="delegated",
        )
        result = await handler.mediate(
            call=ToolCall(id="c1", name="routine_write2", args={}),
            session=_make_session("contact-1"),
            agent_config=delegated,
            run_id="run-gate-reason",
        )
        assert result.allowed is True

        # Standard mode — prompts, provenance is operator_review.
        standard = AgentConfig(
            id="test-agent",
            name="Test Agent",
            model=ModelConfig(provider_id="test-provider", name="test-model"),
            capabilities=[CapabilityGrant(name="routine_write2", require_approval=True)],
        )
        result = await handler.mediate(
            call=ToolCall(id="c2", name="routine_write2", args={}),
            session=_make_session("contact-1"),
            agent_config=standard,
            run_id="run-gate-reason",
        )
        assert result.allowed is True

        rows = (
            (
                await db.execute(
                    select(AuditRecord)
                    .where(AuditRecord.run_id == "run-gate-reason")
                    .order_by(AuditRecord.call_id)
                )
            )
            .scalars()
            .all()
        )
        assert [r.gate_reason for r in rows] == ["delegated_routine", "operator_review"]

    async def test_audit_record_written(self, db, workspace):
        from sqlalchemy import select

        from agentos.models.audit import AuditRecord

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["terminal"])
        session = _make_session("contact-1")

        await handler.mediate(
            call=ToolCall(id="1", name="terminal", args={"command": "echo test"}),
            session=session,
            agent_config=agent_config,
            run_id="run-audit-test",
        )

        # Check audit record
        result = await db.execute(select(AuditRecord).where(AuditRecord.run_id == "run-audit-test"))
        records = result.scalars().all()
        assert len(records) == 1
        assert records[0].allowed is True
        assert records[0].capability_name == "terminal"

    async def test_denied_audit_record_written(self, db, workspace):
        from sqlalchemy import select

        from agentos.models.audit import AuditRecord

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config([])  # no capabilities
        session = _make_session("contact-1")

        await handler.mediate(
            call=ToolCall(id="1", name="terminal", args={"command": "echo test"}),
            session=session,
            agent_config=agent_config,
            run_id="run-deny-test",
        )

        result = await db.execute(select(AuditRecord).where(AuditRecord.run_id == "run-deny-test"))
        records = result.scalars().all()
        assert len(records) == 1
        assert records[0].allowed is False
        assert records[0].outcome == "denied"
        assert records[0].denied_reason == "not granted"

    async def test_timeout_status(self, db, workspace):
        """A tool that raises TimeoutError reports status=timeout, not error/denied."""

        async def _timeout(**_kwargs):
            raise TimeoutError("timed out")

        registry.register(
            CapabilityDef(
                name="slow_tool",
                kind="tool",
                description="slow",
                parameters_schema={"type": "object", "properties": {}},
                execute=_timeout,
            )
        )
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="slow_tool", args={}),
            session=_make_session("contact-1"),
            agent_config=_make_agent_config(["slow_tool"]),
            run_id="run-timeout",
        )
        assert result.allowed is False
        assert result.status == "timeout"

    async def test_interrupted_status_audited(self, db, workspace):
        """Cancelling an in-flight call writes outcome=interrupted to the audit log."""
        from sqlalchemy import select

        from agentos.models.audit import AuditRecord

        started = asyncio.Event()

        async def _hang(**_kwargs):
            started.set()
            await asyncio.Event().wait()

        registry.register(
            CapabilityDef(
                name="hang_tool",
                kind="tool",
                description="hangs",
                parameters_schema={"type": "object", "properties": {}},
                execute=_hang,
            )
        )
        handler = SyscallHandler(db=db, workspace_path=workspace)
        task = asyncio.create_task(
            handler.mediate(
                call=ToolCall(id="1", name="hang_tool", args={}),
                session=_make_session("contact-1"),
                agent_config=_make_agent_config(["hang_tool"]),
                run_id="run-interrupt",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        audit = await db.scalar(
            select(AuditRecord).where(AuditRecord.capability_name == "hang_tool")
        )
        assert audit is not None
        assert audit.outcome == "interrupted"

    async def test_large_read_file_output_is_not_truncated(self, db, workspace):
        import os

        big_content = "x" * 10000
        with open(os.path.join(workspace, "big.txt"), "w") as f:
            f.write(big_content)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["read_file"])
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "big.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert result.allowed is True
        assert result.output == {"content": big_content, "path": "big.txt"}

    async def test_paginated_read_file_stays_complete_per_chunk(self, db, workspace):
        import os

        expected_lines = [f"line {line_number}\n" for line_number in range(1, 401)]
        with open(os.path.join(workspace, "large.md"), "w") as f:
            f.writelines(expected_lines)

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = _make_agent_config(["read_file"])
        session = _make_session("contact-1")

        first = await handler.mediate(
            call=ToolCall(
                id="1",
                name="read_file",
                args={"path": "large.md", "start_line": 1, "end_line": 200},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        second = await handler.mediate(
            call=ToolCall(
                id="2",
                name="read_file",
                args={"path": "large.md", "start_line": 201, "end_line": 400},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )

        assert first.output["content"] == "".join(expected_lines[:200])
        assert second.output["content"] == "".join(expected_lines[200:])
        assert first.output["has_more"] is True
        assert first.output["next_start_line"] == 201
        assert second.output["has_more"] is False
        assert "truncated" not in first.output
        assert "truncated" not in second.output


class TestNoneCapabilities:
    """Tests for capabilities=None (all tools enabled) vs [] (none)."""

    async def test_none_capabilities_allows_any_tool(self, db, workspace):
        """capabilities=None means all tools are granted."""
        import os

        with open(os.path.join(workspace, "test.txt"), "w") as f:
            f.write("hello")

        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=None,  # all tools enabled
        )
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "test.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["content"] == "hello"

    async def test_empty_capabilities_denies_all(self, db, workspace):
        """capabilities=[] means no tools are granted."""
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=[],  # no tools
        )
        session = _make_session("contact-1")

        result = await handler.mediate(
            call=ToolCall(id="1", name="read_file", args={"path": "test.txt"}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is False
        assert result.denied_reason == "not granted"

    async def test_none_capabilities_uses_cap_def_approval(self, db, workspace):
        """When capabilities=None, the approval check doesn't crash on None.

        We use datetime_now (no approval required) to verify the code path
        that looks up the grant in agent_config.capabilities handles None
        without raising 'NoneType is not iterable'.
        """
        handler = SyscallHandler(db=db, workspace_path=workspace)
        agent_config = AgentConfig(
            id="test-agent",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=None,  # all tools, no per-grant overrides
        )
        session = _make_session("contact-1")

        # datetime_now doesn't require approval, so this should succeed.
        # The key is that the grant lookup at line 128 doesn't crash on None.
        result = await handler.mediate(
            call=ToolCall(id="1", name="datetime_now", args={}),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert "iso" in result.output


class TestGetEnabledCapabilities:
    """Tests for get_enabled_capabilities in context.py."""

    def test_none_returns_all_tools(self):
        from agentos.capabilities.builtin import register_builtin_capabilities
        from agentos.capabilities.registry import registry
        from agentos.harness.context import get_enabled_capabilities

        registry._caps.clear()
        register_builtin_capabilities()

        config = AgentConfig(
            id="test",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=None,
        )
        caps = get_enabled_capabilities(config)
        assert len(caps) > 0
        assert "read_file" in caps
        assert "terminal" in caps
        assert "run_subagent" in caps

        registry._caps.clear()

    def test_empty_returns_no_tools(self):
        from agentos.capabilities.builtin import register_builtin_capabilities
        from agentos.capabilities.registry import registry
        from agentos.harness.context import get_enabled_capabilities

        registry._caps.clear()
        register_builtin_capabilities()

        config = AgentConfig(
            id="test",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=[],
        )
        caps = get_enabled_capabilities(config)
        assert caps == []

        registry._caps.clear()

    def test_explicit_list_returns_only_those(self):
        from agentos.capabilities.builtin import register_builtin_capabilities
        from agentos.capabilities.registry import registry
        from agentos.harness.context import get_enabled_capabilities

        registry._caps.clear()
        register_builtin_capabilities()

        config = AgentConfig(
            id="test",
            name="Test",
            model=ModelConfig(provider_id="test", name="test"),
            capabilities=[CapabilityGrant(name="read_file"), CapabilityGrant(name="write_file")],
        )
        caps = get_enabled_capabilities(config)
        assert set(caps) == {"read_file", "write_file"}

        registry._caps.clear()
