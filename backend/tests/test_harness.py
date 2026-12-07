"""Test the harness loop with a scripted model double."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import litellm
import pytest

from agentos.config import settings
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.harness.context import assemble_system_prompt
from agentos.harness.litellm_adapter import LiteLLMAdapter
from agentos.harness.loop import ApprovalBatch, Harness
from agentos.harness.scripted_model import ScriptedModel, ScriptedResponse
from agentos.knowledge.ingest import ingest_document
from agentos.models.provider import Provider
from agentos.providers import ProviderRegistry
from agentos.providers.registry import LiteLLMProviderAdapter, OpenCodeZenProviderAdapter
from agentos.syscall.mediator import StubSyscallHandler
from agentos.syscall.protocol import SyscallResult


@pytest.mark.asyncio
async def test_streaming_model_idle_timeout_ends_stalled_stream(monkeypatch):
    async def stalled_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content="Checking the date",
                        content=None,
                        tool_calls=None,
                    )
                )
            ],
        )
        await asyncio.Event().wait()

    async def acompletion(**_kwargs):
        return stalled_stream()

    adapter = LiteLLMAdapter(db=None)

    async def load_provider(_provider_id):
        # Custom base_url keeps this on the chat-completions path —
        # api.openai.com providers default to the Responses API now.
        return {
            "api_key": "",
            "base_url": "http://localhost:9/compat",
            "org_id": None,
            "extra_params": {},
            "type": "openai",
        }

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.acompletion", acompletion)
    monkeypatch.setattr(settings, "model_stream_idle_timeout", 0.01)

    stream = adapter.complete_stream(
        agent_model=ModelConfig(provider_id="test", name="test-model"),
        messages=[{"role": "user", "content": "hello"}],
    )
    assert await anext(stream) == ("thinking", "Checking the date")
    with pytest.raises(TimeoutError, match="Model stream was idle"):
        await anext(stream)


@pytest.mark.asyncio
async def test_harness_reports_stream_timeout_to_the_user(db, workspace, monkeypatch):
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))

    class TimedOutModel:
        async def complete_stream(self, **_kwargs):
            raise TimeoutError("Model stream was idle for 30s")
            yield

    config = AgentConfig(
        id="timeout-test",
        name="Timeout Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    events = []

    async def emit(event_type, payload):
        events.append((event_type, payload))

    run_id = str(uuid.uuid4())
    result = await Harness(model=TimedOutModel()).run(
        agent_config=config,
        session=None,
        message="Who won?",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=run_id,
        event_emitter=emit,
    )

    assert result.status == "failed"
    assert "timed out" in result.final_answer
    # message_complete is no longer emitted by the loop — it's emitted by
    # runner.py after the pipeline finishes, with full context metadata.
    # The loop now just returns the result without emitting message_complete.


def _retry_test_config() -> AgentConfig:
    return AgentConfig(
        id="retry-test",
        name="Retry Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )


class _FlakyStreamModel(ScriptedModel):
    """Fails complete_stream a configurable number of times before delegating."""

    def __init__(self, failures: int, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failures = failures
        self.calls = 0

    async def complete_stream(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise ConnectionError("network unreachable")
            yield  # makes this an async generator
        async for event in super().complete_stream(**kwargs):
            yield event


@pytest.mark.asyncio
async def test_transient_stream_error_is_retried(db, workspace, monkeypatch):
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))
    events = []

    async def emit(event_type, payload):
        events.append((event_type, payload))

    model = _FlakyStreamModel(1, [ScriptedResponse(content="Recovered")])
    result = await Harness(model=model).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
        event_emitter=emit,
    )

    assert result.status == "completed"
    assert model.calls == 2
    assert result.final_answer == "Recovered"
    retry_events = [p for t, p in events if t == "model_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["attempt"] == 2
    assert retry_events[0]["max_attempts"] == 3


@pytest.mark.asyncio
async def test_transient_errors_exhaust_retries_then_fail(db, workspace, monkeypatch):
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))

    model = _FlakyStreamModel(10, [ScriptedResponse(content="never")])
    result = await Harness(model=model).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "failed"
    assert model.calls == 3  # bounded: initial + 2 retries


@pytest.mark.asyncio
async def test_litellm_timeout_is_retried_on_both_paths(db, workspace, monkeypatch):
    """litellm.Timeout carries status_code=408 and is not a builtin
    TimeoutError — the classifier must still treat it as transient."""
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))

    def litellm_timeout():
        return litellm.Timeout("timed out", model="m", llm_provider="openai")

    class FlakyStream(ScriptedModel):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.calls = 0

        async def complete_stream(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise litellm_timeout()
                yield
            async for event in super().complete_stream(**kwargs):
                yield event

    stream_model = FlakyStream([ScriptedResponse(content="stream ok")])
    result = await Harness(model=stream_model).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )
    assert result.status == "completed" and stream_model.calls == 2

    class FlakyComplete:
        def __init__(self):
            self.calls = 0

        async def complete(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise litellm_timeout()
            return ScriptedResponse(content="complete ok")

    complete_model = FlakyComplete()
    result = await Harness(model=complete_model).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )
    assert result.status == "completed" and complete_model.calls == 2


@pytest.mark.asyncio
async def test_non_transient_stream_error_is_not_retried(db, workspace, monkeypatch):
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))

    class AuthModel(ScriptedModel):
        calls = 0

        async def complete_stream(self, **kwargs):
            type(self).calls += 1
            exc = Exception("401 invalid api key")
            exc.status_code = 401
            raise exc
            yield

    result = await Harness(model=AuthModel([])).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "failed"
    assert AuthModel.calls == 1


@pytest.mark.asyncio
async def test_stream_error_after_output_is_not_retried(db, workspace, monkeypatch):
    """Once deltas have reached the UI, restarting would duplicate them —
    the run fails honestly instead."""
    monkeypatch.setattr("agentos.harness.loop._MODEL_RETRY_DELAYS_S", (0.0, 0.0))

    class MidStreamFailModel(ScriptedModel):
        calls = 0

        async def complete_stream(self, **kwargs):
            type(self).calls += 1
            yield "thinking", "partial reasoning"
            raise ConnectionError("connection reset mid-stream")

    result = await Harness(model=MidStreamFailModel([])).run(
        agent_config=_retry_test_config(),
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "failed"
    assert MidStreamFailModel.calls == 1


def test_base_system_prompt_present():
    """Every agent's system prompt starts with the base platform instructions."""
    config = AgentConfig(
        id="test",
        name="Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        soul="I am a test agent.",
        capabilities=[],
    )
    prompt = assemble_system_prompt(config)
    # Base prompt is always first
    assert "CaberOS Agent Operating Instructions" in prompt
    # Soul comes after the base prompt
    assert "I am a test agent." in prompt
    # Base prompt sections are present
    assert "Workspace" in prompt
    assert "Capabilities" in prompt
    assert "Output Rules" in prompt
    assert "agent_ask_user" in prompt


def test_base_prompt_present_even_without_identity():
    """The base prompt is injected even if soul/persona/task are all empty."""
    config = AgentConfig(
        id="test",
        name="Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    prompt = assemble_system_prompt(config)
    assert "CaberOS Agent Operating Instructions" in prompt
    assert "Workspace" in prompt


def test_base_prompt_before_soul():
    """The base prompt comes before the soul in the assembled prompt."""
    config = AgentConfig(
        id="test",
        name="Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        soul="MY_UNIQUE_SOUL_MARKER",
        capabilities=[],
    )
    prompt = assemble_system_prompt(config)
    base_pos = prompt.index("CaberOS Agent Operating Instructions")
    soul_pos = prompt.index("MY_UNIQUE_SOUL_MARKER")
    assert base_pos < soul_pos, "Base prompt must come before soul"


def test_language_rule_covers_thinking():
    """The base prompt's language rule covers both output and thinking."""
    config = AgentConfig(
        id="test",
        name="Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    prompt = assemble_system_prompt(config)
    assert "Match the user's language" in prompt
    assert "thinking and replies" in prompt
    assert "Stay consistent" in prompt


def test_attachment_references_do_not_enter_model_context():
    """Attachments are metadata-only until the agent uses an existing tool."""
    from agentos.harness.context import build_message_history
    from agentos.pipeline import Attachment

    attachments = [
        Attachment(
            type="image",
            mime_type="image/png",
            data="iVBORw0KGgoAAAANSUhEUg==",
            filename="screenshot.png",
        ),
        Attachment(
            type="url",
            mime_type="text/uri-list",
            data="https://example.com",
            filename="",
        ),
        Attachment(
            type="file",
            mime_type="text/plain",
            data="Hello world from the file!",
            filename="notes.txt",
        ),
    ]
    history = build_message_history("system prompt", [], "Inspect these", attachments)

    user_msg = history[1]
    assert user_msg["role"] == "user"
    assert isinstance(user_msg["content"], str)
    assert "screenshot.png" in user_msg["content"]
    assert any(tok == "https://example.com" for tok in user_msg["content"].split())
    assert "notes.txt" in user_msg["content"]
    assert "iVBORw0KGgoAAAANSUhEUg==" not in user_msg["content"]
    assert "Hello world from the file!" not in user_msg["content"]


def test_workspace_attachment_references_are_used():
    """Prepared attachment records expose paths without exposing file contents."""
    from agentos.harness.context import build_message_history

    history = build_message_history(
        "sys",
        [],
        "Read this file",
        [
            {
                "id": "attachment_1",
                "type": "file",
                "mime_type": "text/plain",
                "filename": "notes.txt",
                "path": "attachments/notes.txt",
            }
        ],
    )
    content = history[1]["content"]
    assert "attachments/notes.txt" in content
    assert "Hello world" not in content


def test_no_attachments_plain_text():
    """Without attachments, the user message is a plain string (saves tokens)."""
    from agentos.harness.context import build_message_history

    history = build_message_history("sys", [], "Hello", None)
    user_msg = history[1]
    assert user_msg["role"] == "user"
    assert isinstance(user_msg["content"], str)
    assert user_msg["content"] == "Hello"


def test_multiple_attachments_produce_one_reference_message():
    """Multiple attachments are listed without inline content."""
    from agentos.harness.context import build_message_history
    from agentos.pipeline import Attachment

    attachments = [
        Attachment(type="image", mime_type="image/png", data="abc123==", filename="a.png"),
        Attachment(type="image", mime_type="image/jpeg", data="def456==", filename="b.jpg"),
        Attachment(type="url", mime_type="text/uri-list", data="https://x.com", filename=""),
    ]
    history = build_message_history("sys", [], "Compare these", attachments)
    content = history[1]["content"]
    assert isinstance(content, str)
    assert "a.png" in content
    assert "b.jpg" in content
    assert any(tok == "https://x.com" for tok in content.split())
    assert "abc123==" not in content
    assert "def456==" not in content


@pytest.mark.asyncio
async def test_harness_tool_call_then_answer(db, workspace):
    """Scripted model returns a tool call, then a final answer."""
    from agentos.sandbox import get_backend

    backend = get_backend()
    if not backend.is_available():
        pytest.skip("Sandbox backend not available")
    config = AgentConfig(
        id="harness-test-1",
        name="Harness Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        soul="Test soul.",
        capabilities=[CapabilityGrant(name="terminal", require_approval=False)],
    )

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {
                        "id": "call_1",
                        "name": "terminal",
                        "args": {"command": "echo hello"},
                    }
                ],
            ),
            ScriptedResponse(content="The command output: hello"),
        ]
    )

    harness = Harness(model=model)
    syscall = StubSyscallHandler(db=db, workspace_path=workspace)

    result = await harness.run(
        agent_config=config,
        session=None,
        message="Run echo hello",
        syscall_handler=syscall,
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "completed"
    assert result.total_turns == 2  # one for tool call, one for final answer
    assert len(result.tool_calls_made) == 1
    assert result.tool_calls_made[0]["name"] == "terminal"
    assert result.tool_calls_made[0]["allowed"] is True
    assert "hello" in result.tool_calls_made[0]["result"]["stdout"]
    assert result.final_answer == "The command output: hello"


def test_litellm_cached_token_usage_is_extracted():
    usage = SimpleNamespace(
        prompt_tokens_details=SimpleNamespace(cached_tokens=350),
    )
    assert LiteLLMAdapter._cached_tokens(usage) == 350

    anthropic_usage = SimpleNamespace(cache_read_input_tokens=275)
    assert LiteLLMAdapter._cached_tokens(anthropic_usage) == 275


def test_litellm_reasoning_tokens_extraction():
    """Object or dict usage; value, explicit 0, and missing-as-None."""
    # Chat completions shape (attr objects).
    assert (
        LiteLLMAdapter._reasoning_tokens(
            SimpleNamespace(completion_tokens_details=SimpleNamespace(reasoning_tokens=42))
        )
        == 42
    )
    # Responses API shape (dicts).
    assert LiteLLMAdapter._reasoning_tokens({"output_tokens_details": {"reasoning_tokens": 7}}) == 7
    # Top-level fallback.
    assert LiteLLMAdapter._reasoning_tokens(SimpleNamespace(reasoning_tokens=5)) == 5
    assert LiteLLMAdapter._reasoning_tokens({"reasoning_tokens": 3}) == 3
    # Explicit 0 is preserved, not collapsed to None.
    assert (
        LiteLLMAdapter._reasoning_tokens(
            SimpleNamespace(completion_tokens_details=SimpleNamespace(reasoning_tokens=0))
        )
        == 0
    )
    # Missing entirely → None.
    assert LiteLLMAdapter._reasoning_tokens(SimpleNamespace(prompt_tokens=3)) is None
    assert LiteLLMAdapter._reasoning_tokens({}) is None
    assert LiteLLMAdapter._reasoning_tokens(None) is None


class _FakeTransport:
    """Minimal LiteLLMTransport stand-in — returns canned responses/streams."""

    def __init__(self, completion=None, responses=None):
        self._completion = completion
        self._responses = responses

    async def completion(self, **_kwargs):
        result = self._completion() if callable(self._completion) else self._completion
        return result

    async def responses(self, **_kwargs):
        result = self._responses() if callable(self._responses) else self._responses
        return result


def _chat_response(reasoning):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="hi", tool_calls=None),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
        ),
        cost=0.0,
    )


def _chat_stream(reasoning):
    async def gen():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", tool_calls=None))],
            usage=None,
        )
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                completion_tokens_details={"reasoning_tokens": reasoning},
            ),
        )

    return gen()


def _responses_response(reasoning):
    return SimpleNamespace(
        output=[
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(type="output_text", text="hi")],
            )
        ],
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
        ),
        cost=0.0,
    )


def _responses_stream(reasoning):
    async def gen():
        yield SimpleNamespace(type="response.output_text.delta", delta="hi")
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                usage={
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "output_tokens_details": {"reasoning_tokens": reasoning},
                }
            ),
        )

    return gen()


_CHAT_PROVIDER = {
    "type": "openai",
    "base_url": "http://localhost:9/compat",
    "api_key": "k",
    "org_id": None,
    "extra_params": {},
}
_RESPONSES_PROVIDER = {
    "type": "openai",
    "base_url": None,
    "api_key": "k",
    "org_id": None,
    "extra_params": {},
}


@pytest.mark.asyncio
async def test_chat_complete_extracts_reasoning_tokens(monkeypatch):
    adapter = LiteLLMAdapter(db=None, transport=_FakeTransport(completion=_chat_response(17)))

    async def load_provider(_id):
        return _CHAT_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert result.thinking_tokens == 17


@pytest.mark.asyncio
async def test_chat_stream_extracts_reasoning_tokens(monkeypatch):
    adapter = LiteLLMAdapter(db=None, transport=_FakeTransport(completion=lambda: _chat_stream(0)))

    async def load_provider(_id):
        return _CHAT_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    final = None
    async for kind, payload in adapter.complete_stream(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    ):
        if kind == "done":
            final = payload
    assert final is not None
    # Explicit 0 from the usage chunk is preserved, not reported as missing.
    assert final.thinking_tokens == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("tool_name", ["write_file", "mcp.editor.write_file"])
async def test_tool_progress_arrives_before_arguments_are_generated(monkeypatch, api, tool_name):
    """A long file body must not hide the tool name until generation finishes."""
    args = {"path": "deck.html", "content": "private document content " * 500}
    encoded = json.dumps(args)
    wire_name = tool_name.replace(".", "_")
    produced = []

    async def events():
        produced.append("name")
        if api == "chat":
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call-1",
                                    function=SimpleNamespace(name=wire_name, arguments=""),
                                )
                            ],
                        )
                    )
                ],
            )
        else:
            yield SimpleNamespace(
                type="response.output_item.added",
                item=SimpleNamespace(
                    type="function_call", id="item-1", call_id="call-1", name=wire_name
                ),
            )
        for part in (encoded[:2000], encoded[2000:6500], encoded[6500:]):
            produced.append("arguments")
            if api == "chat":
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id=None,
                                        function=SimpleNamespace(name=None, arguments=part),
                                    )
                                ],
                            )
                        )
                    ],
                )
            else:
                yield SimpleNamespace(
                    type="response.function_call_arguments.delta", item_id="item-1", delta=part
                )
        if api == "responses":
            yield SimpleNamespace(type="response.completed", response=_responses_response(0))

    transport = _FakeTransport(completion=events, responses=events)
    adapter = LiteLLMAdapter(db=None, transport=transport)

    async def load_provider(_id):
        return _CHAT_PROVIDER if api == "chat" else _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    stream = adapter.complete_stream(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "Create a presentation"}],
        tools=[{"type": "function", "function": {"name": tool_name, "parameters": {}}}],
    )
    try:
        kind, progress = await anext(stream)
        assert kind == "tool_call_progress"
        assert produced == ["name"]
        assert progress["name"] == tool_name
        assert progress["args_chars"] == 0
        remaining = [event async for event in stream]
        updates = [payload for kind, payload in remaining if kind == "tool_call_progress"]
        assert updates
        assert updates[-1]["args_chars"] > 4096
        assert all(update["name"] == tool_name for update in updates)
        assert "private document content" not in repr(updates)
        final = next(payload for kind, payload in remaining if kind == "done")
        assert final.tool_calls == [{"id": "call-1", "name": tool_name, "args": args}]
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_harness_streams_preparation_without_executing_an_incomplete_call():
    release_arguments = asyncio.Event()
    preparing = asyncio.Event()
    calls = []
    args = {"path": "deck.html", "content": "<h1>Complete document</h1>"}

    class PreparingModel(ScriptedModel):
        async def complete_stream(self, **kwargs):
            if self._index == 0:
                yield "tool_call_progress", {"index": 0, "name": "write_file", "args_chars": 0}
                await release_arguments.wait()
            async for event in super().complete_stream(**kwargs):
                yield event

    class RecordingSyscall:
        async def mediate(self, call, **kwargs):
            calls.append(call)
            return SyscallResult(output={"success": True}, allowed=True)

    async def emit(event_type, payload):
        if event_type == "tool_call_progress":
            preparing.set()

    model = PreparingModel(
        [
            ScriptedResponse(tool_calls=[{"id": "call-1", "name": "write_file", "args": args}]),
            ScriptedResponse(content="done"),
        ]
    )
    task = asyncio.create_task(
        Harness(model=model).run(
            agent_config=AgentConfig(
                id="preparation-test",
                name="Preparation Test",
                model=ModelConfig(provider_id="test", name="scripted"),
                capabilities=[CapabilityGrant(name="write_file", require_approval=False)],
            ),
            session=None,
            message="Create a presentation",
            syscall_handler=RecordingSyscall(),
            run_id=str(uuid.uuid4()),
            event_emitter=emit,
        )
    )
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)
        assert not task.done()
        assert calls == []
        release_arguments.set()
        result = await asyncio.wait_for(task, timeout=5)
        assert result.status == "completed"
        assert len(calls) == 1
        assert calls[0].args == args
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_responses_complete_extracts_reasoning_tokens(monkeypatch):
    adapter = LiteLLMAdapter(db=None, transport=_FakeTransport(responses=_responses_response(9)))

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert result.thinking_tokens == 9


@pytest.mark.asyncio
async def test_responses_stream_extracts_reasoning_tokens(monkeypatch):
    adapter = LiteLLMAdapter(
        db=None, transport=_FakeTransport(responses=lambda: _responses_stream(23))
    )

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    final = None
    async for kind, payload in adapter.complete_stream(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    ):
        if kind == "done":
            final = payload
    assert final is not None
    assert final.thinking_tokens == 23


@pytest.mark.asyncio
async def test_responses_reasoning_request_asks_for_summary(monkeypatch):
    """Without reasoning.summary the Responses API reports reasoning tokens in
    usage but emits zero summary deltas — thinking never reaches the UI."""
    captured: dict = {}

    class _RecordingTransport:
        async def responses(self, **kwargs):
            captured.update(kwargs)
            return _responses_response(0)

    adapter = LiteLLMAdapter(db=None, transport=_RecordingTransport())

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    await adapter.complete(
        agent_model=ModelConfig(
            provider_id="p", name="m", thinking_enabled=True, thinking_effort="high"
        ),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert captured["reasoning"] == {"effort": "high", "summary": "auto"}


@pytest.mark.asyncio
async def test_responses_stream_reasoning_request_asks_for_summary(monkeypatch):
    captured: dict = {}

    class _RecordingTransport:
        async def responses(self, **kwargs):
            captured.update(kwargs)
            return _responses_stream(0)

    adapter = LiteLLMAdapter(db=None, transport=_RecordingTransport())

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    async for _kind, _payload in adapter.complete_stream(
        agent_model=ModelConfig(
            provider_id="p", name="m", thinking_enabled=True, thinking_effort="high"
        ),
        messages=[{"role": "user", "content": "hi"}],
    ):
        pass
    assert captured["reasoning"] == {"effort": "high", "summary": "auto"}


@pytest.mark.asyncio
async def test_responses_reasoning_disabled_omits_summary(monkeypatch):
    """effort=none produces no reasoning — a summary request would be noise."""
    captured: dict = {}

    class _RecordingTransport:
        async def responses(self, **kwargs):
            captured.update(kwargs)
            return _responses_response(0)

    adapter = LiteLLMAdapter(db=None, transport=_RecordingTransport())

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    await adapter.complete(
        agent_model=ModelConfig(provider_id="p", name="m", thinking_enabled=False),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert captured["reasoning"] == {"effort": "none"}


@pytest.mark.asyncio
async def test_missing_reasoning_tokens_stays_none(monkeypatch):
    adapter = LiteLLMAdapter(
        db=None,
        transport=_FakeTransport(
            completion=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                cost=0.0,
            )
        ),
    )

    async def load_provider(_id):
        return _CHAT_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    )
    assert result.thinking_tokens is None


@pytest.mark.asyncio
async def test_harness_preserves_cached_token_usage(db, workspace):
    config = AgentConfig(
        id="harness-cached-tokens",
        name="Cached Tokens Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    model = ScriptedModel([ScriptedResponse(content="Done", tokens_in=500, cached_tokens=350)])

    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="test",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )

    assert result.tokens_in == 500
    assert result.cached_tokens == 350


async def _make_run_rows(db, agent_id: str, run_id: str):
    from agentos.models.agent import Agent
    from agentos.models.contact import Contact
    from agentos.models.run import Run
    from agentos.models.session import Session

    agent = Agent(id=agent_id, name="Test Agent", enabled=True)
    contact = Contact(
        id=f"c-{run_id}", channel="dashboard_chat", bot_id=agent_id, external_user_id="e"
    )
    session = Session(id=f"s-{run_id}", contact_id=contact.id, agent_id=agent_id)
    run = Run(id=run_id, session_id=session.id, contact_id=contact.id, agent_id=agent_id)
    db.add_all([agent, contact, session, run])
    await db.commit()
    return session


@pytest.mark.asyncio
async def test_harness_records_each_model_call(db, workspace):
    """Every model request lands as a ModelCall row with turn, tokens, status."""
    from sqlalchemy import select

    from agentos.models.model_call import ModelCall
    from agentos.syscall.mediator import SyscallHandler

    await _make_run_rows(db, "a-mc", "r-mc")
    config = AgentConfig(
        id="a-mc",
        name="MC Agent",
        model=ModelConfig(provider_id="test-provider", name="test-model"),
        capabilities=[CapabilityGrant(name="datetime_now")],
    )
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "t1", "name": "datetime_now", "args": {}}],
                content="",
                tokens_in=10,
                tokens_out=5,
            ),
            ScriptedResponse(
                tool_calls=[], content="done", tokens_in=20, tokens_out=8, thinking_tokens=4
            ),
        ]
    )

    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="hi",
        syscall_handler=SyscallHandler(db=db, workspace_path=workspace),
        run_id="r-mc",
    )
    assert result.status == "completed"
    assert result.thinking_tokens == 4

    rows = (await db.execute(select(ModelCall).where(ModelCall.run_id == "r-mc"))).scalars().all()
    assert len(rows) == 2
    assert {r.turn for r in rows} == {1, 2}
    assert all(r.status == "ok" for r in rows)
    assert rows[0].tokens_in == 10
    assert rows[1].tokens_in == 20
    assert all(r.provider_id == "test-provider" for r in rows)
    assert all(r.kind == "chat" for r in rows)
    assert all(r.purpose == "reasoning" for r in rows)
    assert rows[0].thinking_tokens is None
    assert rows[1].thinking_tokens == 4


@pytest.mark.asyncio
async def test_harness_records_failed_model_call(db, workspace):
    """A provider exception still leaves a ModelCall row with status=error."""
    from sqlalchemy import select

    from agentos.models.model_call import ModelCall
    from agentos.syscall.mediator import SyscallHandler

    await _make_run_rows(db, "a-mf", "r-mf")
    config = AgentConfig(
        id="a-mf",
        name="MF Agent",
        model=ModelConfig(provider_id="test-provider", name="test-model"),
        capabilities=[],
    )

    class BrokenModel:
        async def complete(self, **_kwargs):
            raise RuntimeError("provider exploded")

    result = await Harness(model=BrokenModel()).run(
        agent_config=config,
        session=None,
        message="hi",
        syscall_handler=SyscallHandler(db=db, workspace_path=workspace),
        run_id="r-mf",
    )
    assert result.status == "failed"

    row = await db.scalar(select(ModelCall).where(ModelCall.run_id == "r-mf"))
    assert row is not None
    assert row.status == "error"
    assert "provider exploded" in row.error


@pytest.mark.asyncio
async def test_harness_turn_limit(db, workspace):
    """Harness stops when turn limit is hit."""
    config = AgentConfig(
        id="harness-test-2",
        name="Turn Limit Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[CapabilityGrant(name="terminal", require_approval=False)],
        limits=__import__("agentos.config_schema", fromlist=["Limits"]).Limits(max_turns_per_run=2),
    )

    # Model always returns tool calls, never a final answer
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "c1", "name": "terminal", "args": {"command": "echo 1"}}]
            ),
            ScriptedResponse(
                tool_calls=[{"id": "c2", "name": "terminal", "args": {"command": "echo 2"}}]
            ),
            ScriptedResponse(
                tool_calls=[{"id": "c3", "name": "terminal", "args": {"command": "echo 3"}}]
            ),
        ]
    )

    harness = Harness(model=model)
    syscall = StubSyscallHandler(db=db, workspace_path=workspace)

    result = await harness.run(
        agent_config=config,
        session=None,
        message="Keep running",
        syscall_handler=syscall,
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "limit_exceeded"
    assert result.total_turns == 2


@pytest.mark.asyncio
async def test_harness_event_emitter(db, workspace):
    """Harness emits SSE events."""
    config = AgentConfig(
        id="harness-test-3",
        name="Event Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[CapabilityGrant(name="terminal", require_approval=False)],
    )

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "c1", "name": "terminal", "args": {"command": "echo hi"}}]
            ),
            ScriptedResponse(content="Done!"),
        ]
    )

    events: list[tuple[str, dict]] = []

    async def emitter(event_type: str, payload: dict) -> None:
        events.append((event_type, payload))

    harness = Harness(model=model)
    syscall = StubSyscallHandler(db=db, workspace_path=workspace)

    await harness.run(
        agent_config=config,
        session=None,
        message="test",
        syscall_handler=syscall,
        run_id=str(uuid.uuid4()),
        event_emitter=emitter,
    )

    event_types = [e[0] for e in events]
    assert "typing" in event_types
    assert "tool_call" in event_types
    assert "turn_complete" in event_types
    # message_complete is now emitted by runner.py, not the loop
    assert "message_complete" not in event_types

    # Check tool_call events have the right statuses
    tool_call_events = [e for e in events if e[0] == "tool_call"]
    statuses = [e[1].get("status") for e in tool_call_events]
    assert "pending" in statuses
    assert "complete" in statuses


@pytest.mark.asyncio
async def test_harness_runs_multiple_tool_calls_concurrently(db, workspace):
    config = AgentConfig(
        id="harness-serial-tools",
        name="Serialized Tools Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[CapabilityGrant(name="read_file")],
    )
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {"id": "read-1", "name": "read_file", "args": {"path": "one.txt"}},
                    {"id": "read-2", "name": "read_file", "args": {"path": "two.txt"}},
                    {"id": "read-3", "name": "read_file", "args": {"path": "three.txt"}},
                ]
            ),
            ScriptedResponse(content="Done"),
        ]
    )

    class RecordingSyscall:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.order: list[str] = []

        async def mediate(self, call, **kwargs):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.order.append(call.id)
            await asyncio.sleep(0)
            self.active -= 1
            return SyscallResult(output={"path": call.args["path"]}, allowed=True)

    syscall = RecordingSyscall()
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="Read three files",
        syscall_handler=syscall,
        run_id=str(uuid.uuid4()),
    )

    assert result.status == "completed"
    assert syscall.max_active == 3
    assert syscall.order == ["read-1", "read-2", "read-3"]


@pytest.mark.asyncio
async def test_approval_batch_waits_for_all_decisions():
    batch = ApprovalBatch(["a", "b", "c"])
    tasks = [
        asyncio.create_task(batch.arrive("a", True)),
        asyncio.create_task(batch.arrive("b", False)),
    ]

    await asyncio.sleep(0)
    assert not any(task.done() for task in tasks)
    tasks.append(asyncio.create_task(batch.arrive("c", True)))
    assert await asyncio.gather(*tasks) == [True, False, True]


@pytest.mark.asyncio
async def test_harness_denied_capability(db, workspace):
    """Harness handles denied tool calls."""
    config = AgentConfig(
        id="harness-test-4",
        name="Denied Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],  # no capabilities granted
    )

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "c1", "name": "terminal", "args": {"command": "echo hi"}}]
            ),
            ScriptedResponse(content="Okay, I couldn't run that."),
        ]
    )

    harness = Harness(model=model)
    syscall = StubSyscallHandler(db=db, workspace_path=workspace)

    result = await harness.run(
        agent_config=config,
        session=None,
        message="test",
        syscall_handler=syscall,
        run_id=str(uuid.uuid4()),
    )

    assert len(result.tool_calls_made) == 1
    assert result.tool_calls_made[0]["allowed"] is False


@pytest.mark.asyncio
async def test_provider_registry_selects_litellm_adapter(db):
    db.add(
        Provider(
            id="provider-openai",
            name="OpenAI",
            type="openai",
            base_url="https://api.openai.com/v1",
        )
    )
    db.add(
        Provider(
            id="provider-zen",
            name="OpenCode Zen",
            type="openai",
            base_url="https://opencode.ai/zen/v1",
        )
    )
    await db.commit()

    registry = ProviderRegistry(db)
    assert isinstance(await registry.for_provider("provider-openai"), LiteLLMProviderAdapter)
    assert isinstance(await registry.for_provider("provider-zen"), OpenCodeZenProviderAdapter)


def test_opencode_zen_routes_by_model_family():
    provider = {"type": "openai", "base_url": "https://opencode.ai/zen/v1"}

    assert OpenCodeZenProviderAdapter._model_family(provider, "gpt-5.2") == "responses"
    assert OpenCodeZenProviderAdapter._model_family(provider, "grok-4.5") == "responses"
    assert (
        OpenCodeZenProviderAdapter._model_family(provider, "claude-opus-4-8")
        == "anthropic_messages"
    )
    assert OpenCodeZenProviderAdapter._model_family(provider, "qwen3.7-max") == "anthropic_messages"
    assert OpenCodeZenProviderAdapter._model_family(provider, "gemini-3.5-flash") == "gemini"
    assert OpenCodeZenProviderAdapter._model_family(provider, "big-pickle") == "chat_completions"

    assert OpenCodeZenProviderAdapter._route_model(provider, "claude-opus-4-8")[0] == (
        "anthropic/claude-opus-4-8"
    )
    assert OpenCodeZenProviderAdapter._route_model(provider, "gpt-5.2")[0] == "openai/gpt-5.2"
    assert OpenCodeZenProviderAdapter._route_model(provider, "big-pickle")[0] == "openai/big-pickle"


@pytest.mark.asyncio
async def test_opencode_gpt_uses_responses_reasoning(monkeypatch):
    adapter = OpenCodeZenProviderAdapter(db=None)
    provider = {
        "type": "openai",
        "base_url": "https://opencode.ai/zen/v1",
        "api_key": "zen-key",
        "org_id": None,
        "extra_params": {},
    }

    async def load_provider(_provider_id):
        return provider

    captured = {}

    async def fake_aresponses(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="done")],
                )
            ],
            usage=SimpleNamespace(input_tokens=4, output_tokens=1),
            cost=0.0,
        )

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.aresponses", fake_aresponses)

    result = await adapter.complete(
        agent_model=ModelConfig(
            provider_id="zen",
            name="gpt-5.2",
            thinking_enabled=True,
            thinking_effort="high",
        ),
        messages=[{"role": "user", "content": "Review this"}],
    )

    assert result.content == "done"
    assert captured["model"] == "openai/gpt-5.2"
    assert captured["api_base"] == "https://opencode.ai/zen/v1"
    assert captured["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "reasoning_effort" not in captured


@pytest.mark.asyncio
async def test_plain_openai_defaults_to_responses_api(monkeypatch):
    """api.openai.com providers route through /v1/responses — reasoning models
    only accept tools there, and every catalog model works on it."""
    adapter = LiteLLMAdapter(db=None)
    provider = {
        "type": "openai",
        "base_url": None,
        "api_key": "sk-test",
        "org_id": None,
        "extra_params": {},
    }

    async def load_provider(_provider_id):
        return provider

    captured = {}

    async def fake_aresponses(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="hi")],
                )
            ],
            usage=SimpleNamespace(input_tokens=3, output_tokens=1),
            cost=0.0,
        )

    async def acompletion_should_not_run(**_kwargs):
        raise AssertionError("chat completions must not be used for api.openai.com")

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.aresponses", fake_aresponses)
    monkeypatch.setattr(
        "agentos.harness.litellm_adapter.litellm.acompletion", acompletion_should_not_run
    )

    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="openai", name="gpt-6-luna"),
        messages=[{"role": "user", "content": "hi"}],
        tools=[
            {
                "type": "function",
                "function": {"name": "t", "parameters": {"type": "object", "properties": {}}},
            }
        ],
    )

    assert result.content == "hi"
    assert captured["model"] == "openai/gpt-6-luna"
    assert captured["api_base"] is None
    assert captured["tools"] == [
        {
            "type": "function",
            "name": "t",
            "description": "",
            "parameters": {"type": "object", "properties": {}},
        }
    ]


@pytest.mark.asyncio
async def test_chat_completions_retries_on_responses_hint(monkeypatch):
    """Custom-base_url providers stay on chat completions, but a server error
    pointing at /v1/responses triggers one transparent retry."""
    adapter = LiteLLMAdapter(db=None)
    provider = {
        "type": "openai",
        "base_url": "https://compat.example/v1",
        "api_key": "k",
        "org_id": None,
        "extra_params": {},
    }

    async def load_provider(_provider_id):
        return provider

    async def acompletion(**_kwargs):
        raise litellm.BadRequestError(
            message=(
                "Function tools with reasoning_effort are not supported for "
                "new-model in /v1/chat/completions. To use function tools, use "
                "/v1/responses or set reasoning_effort to 'none'."
            ),
            model="openai/new-model",
            llm_provider="openai",
        )

    async def fake_aresponses(**kwargs):
        return SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="via responses")],
                )
            ],
            usage=SimpleNamespace(input_tokens=2, output_tokens=1),
            cost=0.0,
        )

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.acompletion", acompletion)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.aresponses", fake_aresponses)

    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="compat", name="new-model"),
        messages=[{"role": "user", "content": "hi"}],
    )

    assert result.content == "via responses"


@pytest.mark.asyncio
async def test_chat_completions_error_without_responses_hint_propagates(monkeypatch):
    """Unrelated API errors surface honestly — no silent retry."""
    adapter = LiteLLMAdapter(db=None)

    async def load_provider(_provider_id):
        return {
            "type": "openai",
            "base_url": "https://compat.example/v1",
            "api_key": "k",
            "org_id": None,
            "extra_params": {},
        }

    async def acompletion(**_kwargs):
        raise litellm.BadRequestError(
            message="Unsupported parameter: 'max_tokens'",
            model="openai/x",
            llm_provider="openai",
        )

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    monkeypatch.setattr("agentos.harness.litellm_adapter.litellm.acompletion", acompletion)

    with pytest.raises(litellm.BadRequestError, match="max_tokens"):
        await adapter.complete(
            agent_model=ModelConfig(provider_id="compat", name="x"),
            messages=[{"role": "user", "content": "hi"}],
        )


def test_opencode_zen_reasoning_fields_match_endpoint():
    provider = {"type": "openai", "base_url": "https://opencode.ai/zen/v1"}

    kwargs: dict = {}
    OpenCodeZenProviderAdapter._apply_thinking_kwargs(
        kwargs,
        ModelConfig(provider_id="p", name="gpt-5.2", thinking_enabled=True, thinking_effort="high"),
        provider,
        "responses",
    )
    assert kwargs == {}

    kwargs = {}
    OpenCodeZenProviderAdapter._apply_thinking_kwargs(
        kwargs,
        ModelConfig(
            provider_id="p",
            name="claude-opus-4-8",
            thinking_enabled=True,
            thinking_effort="high",
        ),
        provider,
        "anthropic_messages",
    )
    assert kwargs == {"thinking": {"type": "enabled", "budget_tokens": 16384}}

    kwargs = {}
    OpenCodeZenProviderAdapter._apply_thinking_kwargs(
        kwargs,
        ModelConfig(
            provider_id="p",
            name="gemini-3.5-flash",
            thinking_enabled=True,
            thinking_effort="medium",
        ),
        provider,
        "gemini",
    )
    assert kwargs == {
        "extra_body": {"generationConfig": {"thinkingConfig": {"thinkingBudget": 8192}}}
    }

    kwargs = {}
    OpenCodeZenProviderAdapter._apply_thinking_kwargs(
        kwargs,
        ModelConfig(
            provider_id="p",
            name="big-pickle",
            thinking_enabled=True,
            thinking_effort="high",
        ),
        provider,
        "chat_completions",
    )
    assert kwargs == {"extra_body": {"reasoning_effort": "high"}}


def test_responses_input_converts_tool_turns():
    result = OpenCodeZenProviderAdapter._responses_input(
        [
            {"role": "user", "content": "Use the tool"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "result"},
        ]
    )
    assert result[1] == {
        "type": "function_call",
        "call_id": "call-1",
        "name": "lookup",
        "arguments": '{"q":"x"}',
    }
    assert result[2] == {
        "type": "function_call_output",
        "call_id": "call-1",
        "output": "result",
    }


@pytest.mark.asyncio
async def test_agent_answers_question_using_doc_search(db, workspace, tmp_path):
    root = tmp_path / "knowledge"
    root.mkdir()
    path = root / "guide.md"
    path.write_text("The deployment requires a signed release tag.", encoding="utf-8")
    await ingest_document(db, path, root)
    await db.commit()

    config = AgentConfig(
        id="knowledge-agent",
        name="Knowledge Agent",
        model=ModelConfig(provider_id="test", name="scripted"),
        soul="Test soul.",
        capabilities=[CapabilityGrant(name="doc_search", require_approval=False)],
    )
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {"id": "call-doc", "name": "doc_search", "args": {"query": "release tag"}}
                ]
            ),
            ScriptedResponse(content="The deployment requires a signed release tag."),
        ]
    )

    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="What does deployment require?",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )

    assert result.final_answer == "The deployment requires a signed release tag."
    assert result.tool_calls_made[0]["name"] == "doc_search"
    assert result.tool_calls_made[0]["allowed"] is True
    assert result.tool_calls_made[0]["result"]["count"] == 1


@pytest.mark.asyncio
async def test_tool_result_hard_cap(db, workspace):
    """A single tool result can never exceed TOOL_RESULT_MAX_CHARS in history."""
    from agentos.harness.loop import TOOL_RESULT_MAX_CHARS
    from agentos.syscall.protocol import SyscallResult

    class RecordingModel(ScriptedModel):
        def __init__(self, responses):
            super().__init__(responses)
            self.seen: list[list[dict]] = []

        async def complete_stream(self, agent_model=None, messages=None, tools=None, **kw):
            self.seen.append(messages)
            async for item in super().complete_stream(
                agent_model=agent_model, messages=messages, tools=tools
            ):
                yield item

    class GiantSyscall:
        async def mediate(self, call, **kwargs):
            return SyscallResult(output={"content": "x" * 60_000}, allowed=True)

    config = AgentConfig(
        id="cap-test",
        name="Cap Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[CapabilityGrant(name="read_file")],
    )
    model = RecordingModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "r1", "name": "read_file", "args": {"path": "big.txt"}}]
            ),
            ScriptedResponse(content="done"),
        ]
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="read big.txt",
        syscall_handler=GiantSyscall(),
        run_id=str(uuid.uuid4()),
    )
    assert result.status == "completed"
    tool_msg = next(m for m in model.seen[1] if m["role"] == "tool")
    assert len(tool_msg["content"]) < 60_000
    assert "[truncated" in tool_msg["content"]
    assert str(TOOL_RESULT_MAX_CHARS) in tool_msg["content"]


@pytest.mark.asyncio
async def test_context_overflow_forces_compaction_and_retries(db, workspace, monkeypatch):
    """A mid-run context-window error triggers one forced compaction + retry."""
    from types import SimpleNamespace

    from agentos.harness import compaction as compaction_mod

    async def fake_summary(
        middle, previous_summary, model_str, api_key=None, base_url=None, use_responses=False, **_kw
    ):
        return "condensed earlier conversation"

    monkeypatch.setattr(compaction_mod, "generate_summary", fake_summary)

    class OverflowOnceModel(ScriptedModel):
        def __init__(self, responses):
            super().__init__(responses)
            self.overflows = 0
            self.seen: list[list[dict]] = []

        async def complete_stream(self, agent_model=None, messages=None, tools=None, **kw):
            if self.overflows == 0:
                self.overflows += 1
                raise Exception(
                    "Error code: 400 — this model's maximum context length is 8192 tokens"
                )
            self.seen.append(messages)
            async for item in super().complete_stream(
                agent_model=agent_model, messages=messages, tools=tools
            ):
                yield item

    # Prior messages fat enough that the token-budget tail walk stops before
    # reaching the head — leaving a middle section for compaction to summarize
    # (tail budget ≈ 18k tokens; ~4k chars ≈ ~1k tokens per message).
    recent = [
        SimpleNamespace(
            role="user" if i % 2 == 0 else "assistant", content=f"msg {i} " + "y" * 4000
        )
        for i in range(26)
    ]
    config = AgentConfig(
        id="overflow-test",
        name="Overflow Test",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    model = OverflowOnceModel([ScriptedResponse(content="recovered")])
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="continue",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
        recent_messages=recent,
    )
    assert result.status == "completed"
    assert result.final_answer == "recovered"
    assert result.compacted is True
    assert model.overflows == 1
    # The retry saw a compacted history — the summary stub replaced the middle.
    retry_text = str(model.seen[0])
    assert "condensed earlier conversation" in retry_text
    assert "msg 25" in retry_text  # tail survived


@pytest.mark.asyncio
async def test_context_overflow_fails_clearly_when_unrecoverable(db, workspace):
    """If compaction cannot shrink the context, the run fails with a clear message."""

    class AlwaysOverflowModel:
        async def complete_stream(self, **_kwargs):
            raise Exception("request too large for model context window")
            yield

    config = AgentConfig(
        id="overflow-fail",
        name="Overflow Fail",
        model=ModelConfig(provider_id="test", name="scripted"),
        capabilities=[],
    )
    result = await Harness(model=AlwaysOverflowModel()).run(
        agent_config=config,
        session=None,
        message="hi",
        syscall_handler=StubSyscallHandler(db=db, workspace_path=workspace),
        run_id=str(uuid.uuid4()),
    )
    assert result.status == "failed"
    assert "context" in result.final_answer.lower()


def test_is_context_overflow_patterns():
    from agentos.harness.loop import _is_context_overflow

    assert _is_context_overflow(Exception("maximum context length is 8192"))
    assert _is_context_overflow(Exception("Request too large for model"))
    assert _is_context_overflow(Exception("reduce the length of the messages"))

    class ContextWindowExceededError(Exception):
        pass

    assert _is_context_overflow(ContextWindowExceededError("litellm style"))
    assert not _is_context_overflow(Exception("rate limit exceeded"))
    assert not _is_context_overflow(TimeoutError("idle"))


@pytest.mark.asyncio
async def test_responses_cost_recipe_nonstream(monkeypatch):
    """litellm.completion_cost fixed 0.25 → litellm source; reported usage
    zeros are honored (no char-estimate fallback), reasoning preserved."""
    adapter = LiteLLMAdapter(
        db=None,
        transport=_FakeTransport(
            responses=SimpleNamespace(
                output=[
                    SimpleNamespace(
                        type="message",
                        content=[SimpleNamespace(type="output_text", text="hi")],
                    )
                ],
                usage=SimpleNamespace(
                    input_tokens=0,
                    output_tokens=0,
                    output_tokens_details=SimpleNamespace(reasoning_tokens=0),
                ),
                cost=None,
                _hidden_params={},
            )
        ),
    )

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    import litellm as _litellm

    monkeypatch.setattr(
        _litellm,
        "completion_cost",
        lambda **_: (_ for _ in ()).throw(AssertionError("SDK cost hit")),
        raising=False,
    )
    result = await adapter.complete(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    )
    # W11: without a captured rate snapshot the SDK recipe is never billing.
    assert result.cost == 0.0
    assert result.cost_source == "unknown"
    assert result.tokens_in == 0 and result.tokens_out == 0
    assert result.thinking_tokens == 0


@pytest.mark.asyncio
async def test_responses_cost_recipe_stream_and_provider_precedence(monkeypatch):
    """Stream path: cost comes from the final completed response object;
    provider-reported cost (explicit 0) beats the litellm recipe."""

    async def gen():
        yield SimpleNamespace(type="response.output_text.delta", delta="hi")
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                usage={"input_tokens": 0, "output_tokens": 0},
                cost=0.0,
            ),
        )

    adapter = LiteLLMAdapter(db=None, transport=_FakeTransport(responses=lambda: gen()))

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)

    # W11: an explicit provider-reported 0 wins — assessed against the
    # frozen pre-call snapshot, never the SDK recipe.
    class _A:
        amount = 0
        source = "provider"
        usage = None

    class _Snap:
        def assess(self, raw, *, family):
            return _A()

        def receipt(self, a):
            return {"cost_assessment": {"amount": "0", "source": a.source}}

    from unittest.mock import AsyncMock as _AM

    monkeypatch.setattr(
        "agentos.harness.litellm_adapter.capture_call_rates",
        _AM(return_value=_Snap()),
    )
    final = None
    async for kind, payload in adapter.complete_stream(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    ):
        if kind == "done":
            final = payload
    assert final.cost == 0.0
    assert final.cost_source == "provider"  # explicit provider 0 wins
    assert final.tokens_out == 0
    assert final.thinking_tokens is None


@pytest.mark.asyncio
async def test_responses_stream_no_completed_event_unknown_cost(monkeypatch):
    async def gen():
        yield SimpleNamespace(type="response.output_text.delta", delta="hi")
        # stream ends without response.completed

    adapter = LiteLLMAdapter(db=None, transport=_FakeTransport(responses=lambda: gen()))

    async def load_provider(_id):
        return _RESPONSES_PROVIDER

    monkeypatch.setattr(adapter, "_load_provider", load_provider)
    final = None
    async for kind, payload in adapter.complete_stream(
        agent_model=ModelConfig(provider_id="p", name="m"),
        messages=[{"role": "user", "content": "hi"}],
    ):
        if kind == "done":
            final = payload
    assert final.cost == 0.0
    assert final.cost_source == "unknown"


def test_response_cost_rejects_nonfinite(monkeypatch):
    """NaN/inf/negative are not costs — they fall through to unknown."""
    import litellm as _litellm

    from agentos.services.model_ledger import response_cost

    monkeypatch.setattr(
        _litellm, "completion_cost", lambda **_: (_ for _ in ()).throw(Exception("no price"))
    )
    for bad in (float("nan"), float("inf"), -0.5, "garbage"):
        cost, source = response_cost({"cost": bad}, "m")
        assert cost == 0.0 and source == "unknown"
    # explicit 0 is a real cost
    assert response_cost({"cost": 0.0}, "m") == (0.0, "provider")
    # completion_cost returning None → unknown, not litellm-0
    monkeypatch.setattr(_litellm, "completion_cost", lambda **_: None)
    assert response_cost({}, "m") == (0.0, "unknown")


@pytest.mark.asyncio
async def test_restricted_tool_calls_bounded_concurrency_not_failed(db, tmp_path):
    """A restricted turn with >4 tool calls drains through bounded
    concurrency (<=4 in flight) — it is not a fatal per-turn limit."""
    from agentos.syscall.protocol import ExecutionRestrictions

    config = AgentConfig(id="a1", name="A1", model=ModelConfig(provider_id="p", name="m"))

    class BoundedRecording:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls: list[str] = []
            self.restrictions = ExecutionRestrictions(capability_names=frozenset({"read_file"}))
            self.db = db

        async def mediate(self, call, **kwargs):
            self.calls.append(call.id)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.01)
                return SyscallResult(output={"ok": call.id}, allowed=True)
            finally:
                self.active -= 1

    ids = [f"r-{i}" for i in range(7)]
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": i, "name": "read_file", "args": {"path": "x"}} for i in ids]
            ),
            ScriptedResponse(content="done"),
        ]
    )
    handler = BoundedRecording()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "completed"
    assert len(handler.calls) == 7
    assert sorted(handler.calls) == sorted(ids)
    assert 1 < handler.max_active <= 4
    # Results land in original call order regardless of completion order.
    assert [c["id"] for c in result.tool_calls_made] == ids


@pytest.mark.asyncio
async def test_unrestricted_tool_calls_unbounded_still_works(db, tmp_path):
    """Without restrictions the batch still runs concurrently with no cap."""
    config = AgentConfig(id="a2", name="A2", model=ModelConfig(provider_id="p", name="m"))

    class Unbounded:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.db = db

        async def mediate(self, call, **kwargs):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.01)
                return SyscallResult(output={"ok": True}, allowed=True)
            finally:
                self.active -= 1

    ids = [f"u-{i}" for i in range(6)]
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": i, "name": "read_file", "args": {"path": "x"}} for i in ids]
            ),
            ScriptedResponse(content="done"),
        ]
    )
    handler = Unbounded()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "completed"
    assert handler.max_active == 6


@pytest.mark.asyncio
async def test_restricted_max_turns_one_stops_after_batch_drains(db):
    """Restricted run with max_turns=1: an oversized batch drains through
    bounded concurrency, then the loop stops before any second dispatch."""
    from agentos.config_schema import Limits
    from agentos.syscall.protocol import ExecutionRestrictions

    config = AgentConfig(
        id="rl1",
        name="RL1",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_turns_per_run=1),
    )

    class Bounded:
        def __init__(self):
            self.calls: list[str] = []
            self.restrictions = ExecutionRestrictions(capability_names=frozenset({"read_file"}))
            self.db = db

        async def mediate(self, call, **kwargs):
            self.calls.append(call.id)
            await asyncio.sleep(0)
            return SyscallResult(output={"ok": True}, allowed=True)

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {"id": f"t-{i}", "name": "read_file", "args": {"path": "x"}} for i in range(6)
                ]
            ),
            ScriptedResponse(content="never reached"),
        ]
    )
    handler = Bounded()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "limit_exceeded"
    assert len(handler.calls) == 6  # batch drained, then turn limit hit
    assert len(model.seen_calls) == 1  # no second model dispatch


@pytest.mark.asyncio
async def test_restricted_cost_budget_denies_next_dispatch(db):
    """Restricted run: once observed cost exceeds max_cost_per_run, the next
    reasoning step is not dispatched — no extra model call."""
    from agentos.config_schema import Limits
    from agentos.syscall.protocol import ExecutionRestrictions

    config = AgentConfig(
        id="rl2",
        name="RL2",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=0.01),
    )

    class Bounded:
        def __init__(self):
            self.calls: list[str] = []
            self.restrictions = ExecutionRestrictions(capability_names=frozenset({"read_file"}))
            self.db = db

        async def mediate(self, call, **kwargs):
            self.calls.append(call.id)
            await asyncio.sleep(0)
            return SyscallResult(output={"ok": True}, allowed=True)

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {"id": f"t-{i}", "name": "read_file", "args": {"path": "x"}} for i in range(6)
                ],
                cost=0.5,
                cost_source="provider",
            ),
            ScriptedResponse(content="never reached"),
        ]
    )
    handler = Bounded()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "limit_exceeded"
    assert len(handler.calls) == 6
    assert len(model.seen_calls) == 1  # cost cap blocked the second dispatch


@pytest.mark.asyncio
async def test_expired_approval_lets_run_continue(db):
    """An expired approval feeds the model an honest 'Expired' denial and
    the run continues — expiry is 'nobody decided', not a stop order."""
    config = AgentConfig(id="a1", name="A1", model=ModelConfig(provider_id="p", name="m"))

    class ExpiringHandler:
        def __init__(self):
            self.db = db
            self.calls: list[str] = []

        async def mediate(self, call, **kwargs):
            self.calls.append(call.id)
            return SyscallResult(
                output=None,
                allowed=False,
                status="expired",
                denied_reason="approval expired — no decision before the deadline",
            )

    model = ScriptedModel(
        [
            ScriptedResponse(tool_calls=[{"id": "c1", "name": "terminal", "args": {"cmd": "ls"}}]),
            ScriptedResponse(content="approval lapsed — skipping that step"),
        ]
    )
    handler = ExpiringHandler()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "completed"
    assert result.final_answer == "approval lapsed — skipping that step"
    assert handler.calls == ["c1"]
    assert len(model.seen_calls) == 2  # model saw the expiry and replied
    tool_row = result.tool_calls_made[0]
    assert tool_row["status"] == "expired"


@pytest.mark.asyncio
async def test_expired_elicitation_lets_run_continue(db):
    """Elicitations report expiry as an allowed {"expired": True} output —
    the model sees it and continues naturally."""
    config = AgentConfig(id="a1", name="A1", model=ModelConfig(provider_id="p", name="m"))

    class ExpiringQuestion:
        def __init__(self):
            self.db = db
            self.calls: list[str] = []

        async def mediate(self, call, **kwargs):
            self.calls.append(call.id)
            return SyscallResult(
                output={"response": None, "expired": True, "expired_reason": "timeout"},
                allowed=True,
            )

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "q1", "name": "agent_ask_user", "args": {"question": "?"}}]
            ),
            ScriptedResponse(content="no answer in time — proceeding with defaults"),
        ]
    )
    handler = ExpiringQuestion()
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=handler,
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "completed"
    assert result.final_answer == "no answer in time — proceeding with defaults"
    assert len(model.seen_calls) == 2


@pytest.mark.asyncio
async def test_rejected_tool_call_does_not_stop_run(db):
    """An operator's 'no' is a decision — the run continues and the model
    sees the denial. Only *expiry* (nobody decided) halts the run."""
    config = AgentConfig(id="a1", name="A1", model=ModelConfig(provider_id="p", name="m"))

    class DenyingHandler:
        def __init__(self):
            self.db = db

        async def mediate(self, call, **kwargs):
            return SyscallResult(
                output=None,
                allowed=False,
                status="denied",
                denied_reason="operator rejected the call",
            )

    model = ScriptedModel(
        [
            ScriptedResponse(tool_calls=[{"id": "c1", "name": "terminal", "args": {"cmd": "ls"}}]),
            ScriptedResponse(content="understood, skipping that"),
        ]
    )
    result = await asyncio.wait_for(
        Harness(model=model).run(
            agent_config=config,
            session=None,
            message="go",
            syscall_handler=DenyingHandler(),
            run_id=str(uuid.uuid4()),
        ),
        timeout=10,
    )
    assert result.status == "completed"
    assert result.final_answer == "understood, skipping that"
