import type { ToolCallData } from "@/components/ToolCallBlock";
import {
  createStreamingResponse,
  type ActiveElicitation,
  type StreamItem,
  type StreamingResponse,
  type SubAgentStream,
} from "@/pages/conversation/types";

export interface RoomStream {
  streaming: StreamingResponse;
  elicitation: ActiveElicitation | null;
  lastEventId: number;
  questions: (ActiveElicitation & { toolCallId?: string; subagentId?: string })[];
}

export function createRoomStream(): RoomStream {
  return {
    streaming: createStreamingResponse(),
    elicitation: null,
    lastEventId: 0,
    questions: [],
  };
}

export function resolveRoomQuestion(current: RoomStream, id: string): RoomStream {
  const questions = current.questions.filter((question) => question.id !== id);
  return { ...current, questions, elicitation: questions[0] ?? null };
}

function thinkingItem(
  content: string,
  items: StreamItem[],
  thinkingStartTime: number | null,
  idPrefix: string,
): StreamItem {
  const durationSec = thinkingStartTime
    ? Math.round((Date.now() - thinkingStartTime) / 1000)
    : null;
  return {
    type: "thinking",
    id: `${idPrefix}-${items.length}`,
    data: { content, durationSec },
  };
}

function flushThinking(stream: StreamingResponse): StreamingResponse {
  if (!stream.thinking) return stream;
  return {
    ...stream,
    items: [
      ...stream.items,
      thinkingItem(stream.thinking, stream.items, stream.thinkingStartTime, "thinking"),
    ],
    thinking: "",
  };
}

function flushText(stream: StreamingResponse): StreamingResponse {
  if (!stream.text) return stream;
  return {
    ...stream,
    items: [
      ...stream.items,
      {
        type: "text",
        id: `text-${stream.items.length}`,
        data: { content: stream.text },
      },
    ],
    text: "",
  };
}

function flushPending(stream: StreamingResponse): StreamingResponse {
  return flushText(flushThinking(stream));
}

function upsertTool(
  stream: StreamingResponse,
  data: Record<string, any>,
): StreamingResponse {
  const next = flushPending(stream);
  const toolCalls = new Map(next.toolCalls);
  const existing = toolCalls.get(data.id);
  const tool: ToolCallData = {
    id: data.id,
    capability: data.capability,
    args: data.args ?? {},
    status: data.status,
    result: data.result,
    approval_id: data.approval_id ?? existing?.approval_id,
    approval_batch_id: data.approval_batch_id ?? existing?.approval_batch_id,
    approval_batch_size: data.approval_batch_size ?? existing?.approval_batch_size,
    deadline_at: data.deadline_at ?? existing?.deadline_at ?? null,
    gate_reason: data.gate_reason ?? existing?.gate_reason ?? null,
    elicitation_id: data.elicitation_id ?? existing?.elicitation_id,
  };
  toolCalls.set(data.id, tool);
  const exists = next.items.some((i) => i.type === "tool" && i.id === data.id);
  const items: StreamItem[] = exists
    ? next.items.map((i) => (i.type === "tool" && i.id === data.id ? { ...i, data: tool } : i))
    : [...next.items, { type: "tool", id: data.id, data: tool }];
  return {
    ...next,
    items,
    toolCalls,
    awaitingModel: false,
    toolProgress: null,
  };
}

function createSubAgentStream(): SubAgentStream {
  return {
    thinking: "",
    items: [],
    text: "",
    toolCalls: new Map(),
    thinkingStartTime: Date.now(),
    completed: false,
  };
}

function flushSubThinking(sub: SubAgentStream): SubAgentStream {
  if (!sub.thinking) return sub;
  return {
    ...sub,
    items: [
      ...sub.items,
      thinkingItem(sub.thinking, sub.items, sub.thinkingStartTime, "sub-thinking"),
    ],
    thinking: "",
  };
}

function flushSubPending(sub: SubAgentStream): SubAgentStream {
  const withThinking = flushSubThinking(sub);
  if (!withThinking.text) return withThinking;
  return {
    ...withThinking,
    items: [
      ...withThinking.items,
      {
        type: "text",
        id: `sub-text-${withThinking.items.length}`,
        data: { content: withThinking.text },
      },
    ],
    text: "",
  };
}

function upsertSubTool(sub: SubAgentStream, data: Record<string, any>): SubAgentStream {
  const next = flushSubPending(sub);
  const toolCalls = new Map(next.toolCalls);
  const existing = toolCalls.get(data.id);
  const tool: ToolCallData = {
    id: data.id,
    capability: data.capability,
    args: data.args ?? {},
    status: data.status,
    result: data.result,
    approval_id: data.approval_id ?? existing?.approval_id,
    approval_batch_id: data.approval_batch_id ?? existing?.approval_batch_id,
    approval_batch_size: data.approval_batch_size ?? existing?.approval_batch_size,
    deadline_at: data.deadline_at ?? existing?.deadline_at ?? null,
    gate_reason: data.gate_reason ?? existing?.gate_reason ?? null,
    elicitation_id: data.elicitation_id ?? existing?.elicitation_id,
  };
  toolCalls.set(data.id, tool);
  const exists = next.items.some((i) => i.type === "tool" && i.id === data.id);
  const items: StreamItem[] = exists
    ? next.items.map((i) => (i.type === "tool" && i.id === data.id ? { ...i, data: tool } : i))
    : [...next.items, { type: "tool", id: data.id, data: tool }];
  return { ...next, items, toolCalls };
}

function applySubAgentEvent(
  current: SubAgentStream,
  event: string,
  data: Record<string, any>,
): SubAgentStream {
  switch (event) {
    case "thinking":
      return { ...current, thinking: current.thinking + (data.content ?? "") };
    case "token": {
      const flushed = flushSubThinking(current);
      return { ...flushed, text: flushed.text + (data.content ?? "") };
    }
    case "tool_call":
      return upsertSubTool(current, data);
    case "turn_complete":
      return {
        ...flushSubPending(current),
        thinkingStartTime: Date.now(),
      };
    case "message_complete":
      return { ...flushSubPending(current), completed: true };
    default:
      return current;
  }
}

export function applyRoomStreamEvent(
  current: RoomStream,
  event: string,
  data: Record<string, any>,
  id = 0,
): RoomStream {
  let next = current;
  if (id > 0) {
    if (id <= next.lastEventId) return next;
    next = { ...next, lastEventId: id };
  }

  const subagentId = data?.subagent_id;
  if (event === "clarifying_question") {
    const question = {
      id: data.id, question: data.question, options: data.options ?? null,
      multiSelect: Boolean(data.multi_select), toolCallId: data.tool_call_id,
      subagentId, deadlineAt: data.deadline_at ?? null,
    };
    const questions = [...next.questions.filter((item) => item.id !== data.id), question];
    next = { ...next, questions, elicitation: questions[0] };
  } else if (event === "tool_call" &&
      ["complete", "denied", "failed", "timeout", "interrupted", "expired"].includes(data.status)) {
    for (const question of next.questions) {
      if (question.id === data.elicitation_id ||
          (question.toolCallId === data.id && question.subagentId === subagentId)) {
        next = resolveRoomQuestion(next, question.id);
      }
    }
  }
  if (subagentId) {
    const subagents = new Map(next.streaming.subagents);
    subagents.set(
      subagentId,
      applySubAgentEvent(
        subagents.get(subagentId) ?? createSubAgentStream(),
        event,
        data,
      ),
    );
    return {
      ...next,
      streaming: { ...next.streaming, subagents },
    };
  }

  const stream = next.streaming;
  switch (event) {
    case "typing":
      return {
        ...next,
        streaming: { ...stream, awaitingModel: true, retryNotice: null },
      };
    case "model_retry":
      return {
        ...next,
        streaming: {
          ...stream,
          retryNotice: `Connection lost — retrying (${data.attempt}/${data.max_attempts})…`,
        },
      };
    case "thinking":
      return {
        ...next,
        streaming: {
          ...stream,
          thinking: stream.thinking + (data.content ?? ""),
          awaitingModel: false,
        },
      };
    case "token": {
      const flushed = flushThinking(stream);
      return {
        ...next,
        streaming: {
          ...flushed,
          text: flushed.text + (data.content ?? ""),
          awaitingModel: false,
        },
      };
    }
    case "guardrail_correction":
      return {
        ...next,
        streaming: { ...stream, text: data.content ?? stream.text },
      };
    case "guardrail_warning":
      return {
        ...next,
        streaming: { ...stream, guardrailWarnings: data.warnings ?? [] },
      };
    case "tool_call_progress": {
      const flushed = flushPending(stream);
      return {
        ...next,
        streaming: {
          ...flushed,
          toolProgress: {
            name: data.name ?? data.capability ?? null,
            argsChars: data.args_chars ?? data.argsChars ?? 0,
          },
          awaitingModel: false,
        },
      };
    }
    case "tool_call": {
      let updated = upsertTool(stream, data);
      if (data.status === "pending_input" && data.elicitation_id) {
        const toolCalls = new Map(updated.toolCalls);
        const existing = toolCalls.get(data.id);
        if (existing) {
          toolCalls.set(data.id, {
            ...existing,
            status: "pending_input",
            elicitation_id: data.elicitation_id,
          });
          updated = { ...updated, toolCalls };
        }
      }
      return {
        ...next,
        streaming: updated,
      };
    }
    case "clarifying_question": {
      let nextStream = stream;
      if (data.tool_call_id) {
        const toolCalls = new Map(stream.toolCalls);
        const existing = toolCalls.get(data.tool_call_id);
        if (existing) {
          toolCalls.set(data.tool_call_id, {
            ...existing,
            status: "pending_input",
            elicitation_id: data.id,
          });
          nextStream = { ...stream, toolCalls, awaitingModel: false };
        }
      }
      return { ...next, streaming: nextStream };
    }
    case "turn_complete": {
      const flushed = flushPending(stream);
      return {
        ...next,
        streaming: {
          ...flushed,
          thinkingStartTime: Date.now(),
          awaitingModel: true,
          turnCosts: [
            ...flushed.turnCosts,
            {
              turnNumber: data.turn_number,
              tokensIn: data.tokens_in ?? 0,
              tokensOut: data.tokens_out ?? 0,
              cost: data.cost ?? 0,
            },
          ],
        },
      };
    }
    case "message_complete": {
      const flushed = flushPending(stream);
      return {
        ...next,
        streaming: {
          ...flushed,
          completed: true,
          awaitingModel: false,
          thinkingEndTime: flushed.thinkingEndTime ?? Date.now(),
        },
        elicitation: null,
        questions: [],
      };
    }
    default:
      return next;
  }
}
