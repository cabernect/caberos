import { describe, expect, it } from "vitest";
import { applyRoomStreamEvent, createRoomStream } from "./stream";

describe("room stream reducer", () => {
  it("streams thinking then text in order", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "thinking", { content: "plan" });
    stream = applyRoomStreamEvent(stream, "token", { content: "Hello" });
    stream = applyRoomStreamEvent(stream, "token", { content: " world" });

    expect(stream.streaming.items[0]?.type).toBe("thinking");
    expect(stream.streaming.text).toBe("Hello world");
    expect(stream.streaming.thinking).toBe("");
  });

  it("upserts tool calls by id and keeps approval linkage", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "terminal",
      args: { command: "ls" },
      status: "pending_approval",
      approval_id: "ap-1",
    });
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "terminal",
      args: { command: "ls" },
      status: "complete",
      result: { ok: true },
    });

    const tool = stream.streaming.items.find((i) => i.type === "tool");
    expect(tool?.data).toMatchObject({
      id: "call-1",
      status: "complete",
      approval_id: "ap-1",
    });
    expect(stream.streaming.toolCalls.size).toBe(1);
  });

  it("captures elicitation and clears it on completion", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "agent_ask_user",
      args: { question: "Which env?" },
      status: "running",
    });
    stream = applyRoomStreamEvent(stream, "clarifying_question", {
      id: "el-1",
      tool_call_id: "call-1",
      question: "Which env?",
      options: ["dev", "prod"],
      multi_select: false,
    });
    expect(stream.elicitation?.id).toBe("el-1");
    expect(stream.streaming.toolCalls.get("call-1")?.status).toBe("pending_input");

    stream = applyRoomStreamEvent(stream, "message_complete", {
      run_id: "run-1",
      status: "completed",
    });
    expect(stream.elicitation).toBeNull();
    expect(stream.streaming.completed).toBe(true);
  });

  it("keeps recipient streams independent by invocation key", () => {
    const first = applyRoomStreamEvent(createRoomStream(), "token", { content: "A" });
    const second = applyRoomStreamEvent(createRoomStream(), "token", { content: "B" });
    expect(first.streaming.text).toBe("A");
    expect(second.streaming.text).toBe("B");
  });

  it("preserves narration text when a tool call starts", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "token", { content: "I will check." }, 1);
    stream = applyRoomStreamEvent(
      stream,
      "tool_call",
      {
        id: "call-1",
        capability: "terminal",
        args: { command: "ls" },
        status: "running",
      },
      2,
    );

    const textItem = stream.streaming.items.find((item) => item.type === "text");
    expect(textItem?.data).toEqual({ content: "I will check." });
    expect(stream.streaming.text).toBe("");
  });

  it("records turn costs and ignores duplicate event ids", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "token", { content: "Hello" }, 1);
    stream = applyRoomStreamEvent(
      stream,
      "turn_complete",
      { turn_number: 1, tokens_in: 10, tokens_out: 5, cost: 0.01 },
      2,
    );
    const before = stream.streaming.items.length;
    stream = applyRoomStreamEvent(stream, "token", { content: "Hello" }, 1);
    stream = applyRoomStreamEvent(stream, "token", { content: "Hello" }, 2);

    expect(stream.streaming.turnCosts).toEqual([
      { turnNumber: 1, tokensIn: 10, tokensOut: 5, cost: 0.01 },
    ]);
    expect(stream.streaming.items).toHaveLength(before);
  });

  it("routes sub-agent events into the nested stream", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(
      stream,
      "token",
      { content: "parent", subagent_id: "sub-1" },
      1,
    );
    stream = applyRoomStreamEvent(stream, "token", { content: "top" }, 2);

    const sub = stream.streaming.subagents.get("sub-1");
    expect(sub?.text).toBe("parent");
    expect(stream.streaming.text).toBe("top");
  });

  it("clears a replayed question when its tool completes", () => {
    let stream = applyRoomStreamEvent(createRoomStream(), "clarifying_question", {
      id: "el-1",
      tool_call_id: "call-1",
      question: "Which env?",
    }, 1);
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "agent_ask_user",
      status: "pending_input",
      elicitation_id: "el-1",
    }, 2);
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "agent_ask_user",
      status: "complete",
      result: { response: "dev" },
    }, 3);

    expect(stream.elicitation).toBeNull();
  });

  it("keeps parallel questions isolated including nested sub-agent questions", () => {
    let stream = applyRoomStreamEvent(createRoomStream(), "clarifying_question", {
      id: "q1", tool_call_id: "call-1", question: "First?",
    }, 1);
    stream = applyRoomStreamEvent(stream, "clarifying_question", {
      id: "q2", tool_call_id: "call-2", question: "Second?", subagent_id: "sub-1",
    }, 2);
    expect(stream.questions.map((question) => question.id)).toEqual(["q1", "q2"]);
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-2", status: "complete", subagent_id: "sub-1",
    }, 3);
    expect(stream.questions.map((question) => question.id)).toEqual(["q1"]);
  });
});

describe("decision lifecycle fields", () => {
  it("carries deadline_at through pending approval upserts", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "terminal",
      args: { command: "ls" },
      status: "pending_approval",
      approval_id: "ap-1",
      deadline_at: "2026-12-03T10:00:00+00:00",
    });
    expect(stream.streaming.toolCalls.get("call-1")?.deadline_at).toBe(
      "2026-12-03T10:00:00+00:00",
    );

    // A later event without deadline_at must not erase it.
    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "terminal",
      args: { command: "ls" },
      status: "pending_approval",
      approval_id: "ap-1",
    });
    expect(stream.streaming.toolCalls.get("call-1")?.deadline_at).toBe(
      "2026-12-03T10:00:00+00:00",
    );
  });

  it("carries deadlineAt on clarifying questions", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "clarifying_question", {
      id: "el-1",
      tool_call_id: "call-1",
      question: "Which env?",
      options: ["dev", "prod"],
      multi_select: false,
      deadline_at: "2026-12-03T10:00:00+00:00",
    });
    expect(stream.questions[0]?.deadlineAt).toBe("2026-12-03T10:00:00+00:00");
  });

  it("clears a pending question when its call expires", () => {
    let stream = createRoomStream();
    stream = applyRoomStreamEvent(stream, "clarifying_question", {
      id: "el-1",
      tool_call_id: "call-1",
      question: "Which env?",
      options: null,
      multi_select: false,
    });
    expect(stream.questions).toHaveLength(1);

    stream = applyRoomStreamEvent(stream, "tool_call", {
      id: "call-1",
      capability: "agent_ask_user",
      args: {},
      status: "expired",
      result: { expired: true },
      elicitation_id: "el-1",
    });
    expect(stream.questions).toHaveLength(0);
    expect(stream.elicitation).toBeNull();
  });
});
