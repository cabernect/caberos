import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { RunDetail } from "@/lib/types";
import { RunMessages } from "./RunMessages";

const run: RunDetail = {
  id: "run-1", agent_id: "a1", agent_name: "Caber", session_id: "s1",
  status: "completed", trigger: "user_message", is_test: false,
  tokens_in: 0, tokens_out: 0, cost: 0, latency_ms: 0,
  started_at: "2026-01-01T00:00:00Z", completed_at: "2026-01-01T00:00:01Z",
  error: null, context_tokens: 0, max_context_tokens: 0, compacted: false,
  context_breakdown: { system_prompt: 0, conversation: 0, tools: 0 },
  loaded_capabilities: [], manifest: null, audit_records: [], model_calls: [], timeline: [],
  messages: [
    {
      id: "answer", run_id: "run-1", role: "assistant", content: "The chat answer.",
      seq: 0, created_at: "2026-01-01T00:00:01Z", subagent_id: null,
    },
    {
      id: "post-run:receipt", run_id: "run-1", role: "post_run",
      content: "Session summary from the later close.", seq: 1,
      created_at: "2026-01-01T00:30:01Z", subagent_id: null,
    },
  ],
};

describe("RunMessages post-run output", () => {
  it("labels learning output separately and can filter to it", () => {
    render(<RunMessages run={run} tabs={<span>Messages</span>} />);
    expect(screen.getByText("Post-run · session learning")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Post-run 1$/ }));
    expect(screen.getByText("Session summary from the later close.")).toBeInTheDocument();
    expect(screen.queryByText("The chat answer.")).not.toBeInTheDocument();
  });

  it("does not count post-run output as an agent answer", () => {
    render(<RunMessages run={run} tabs={<span>Messages</span>} />);
    fireEvent.click(screen.getByRole("button", { name: /^Caber 1$/ }));
    expect(screen.getByText("The chat answer.")).toBeInTheDocument();
    expect(screen.queryByText("Session summary from the later close.")).not.toBeInTheDocument();
  });
});
