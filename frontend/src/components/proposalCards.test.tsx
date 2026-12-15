import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ApprovalProposalBody } from "./proposalCards";

const scheduleProposal = {
  op: "update",
  schedule_id: "sched-1",
  expected_revision: 2,
  name: "Daily check-in",
  enabled: false,
  revision_unverified: true,
  config: {
    trigger: { kind: "cron", cron: "0 9 * * 1-5", timezone: "Asia/Saigon" },
    task_prompt: "Check in with the user",
    policies: {
      missed: "catch_up",
      overlap: "skip",
      failure: { mode: "no_retry", max_attempts: 0, backoff_seconds: 60 },
    },
    auto_approve: ["browser_open"],
    limits: { max_cost: null },
  },
  preview: ["2026-12-04T02:00:00+00:00", "2026-12-05T02:00:00+00:00"],
  missed_window: { missed_count: 3, policy: "catch_up", will_materialize: 3 },
  readiness: { agent_enabled: true, model_provider_configured: true },
};

describe("ApprovalProposalBody", () => {
  it("renders the normalized schedule proposal for gated mutations", () => {
    render(
      <ApprovalProposalBody
        capability="schedule_update"
        args={{ proposal: scheduleProposal, idempotency_key: "k1" }}
        detail="unused"
      />,
    );
    expect(screen.getByText("Daily check-in")).toBeInTheDocument();
    expect(screen.getByText("paused")).toBeInTheDocument();
    expect(screen.getByText(/Weekdays at 09:00/)).toBeInTheDocument();
    expect(screen.getByText("Check in with the user")).toBeInTheDocument();
    expect(screen.getByText("browser_open")).toBeInTheDocument();
    expect(screen.getByText(/missed: catch_up/)).toBeInTheDocument();
    expect(screen.getByText(/3 occurrences were missed/)).toBeInTheDocument();
    expect(screen.getByText(/policy will run 3 on resume/)).toBeInTheDocument();
    expect(screen.getByText(/Revision pinned from the agent's last read/)).toBeInTheDocument();
    expect(screen.getByText("rev 2")).toBeInTheDocument();
  });

  it("renders the normalized agent config for creation review", () => {
    render(
      <ApprovalProposalBody
        capability="agent_create"
        args={{
          proposal: {
            config: {
              id: "researcher",
              name: "Researcher",
              model: { provider_id: "prov-1", name: "gpt-test" },
              task: "Research things thoroughly",
              workspace: "",
              sandbox_mode: "strict",
              capabilities: [
                { name: "read_file", require_approval: false },
                { name: "terminal", require_approval: true },
              ],
              limits: { max_turns_per_run: 200, max_cost_per_run: 1.0 },
            },
            skills: ["agent-creation"],
            warnings: ["Standard mode, strict sandbox and explicit grants are fixed."],
          },
          idempotency_key: "k1",
        }}
      />,
    );
    expect(screen.getByText("Researcher")).toBeInTheDocument();
    expect(screen.getByText("researcher")).toBeInTheDocument();
    expect(screen.getByText("gpt-test")).toBeInTheDocument();
    expect(screen.getByText("read_file")).toBeInTheDocument();
    expect(screen.getByText("terminal")).toBeInTheDocument();
    expect(screen.getByText(/1 need approval per call/)).toBeInTheDocument();
    expect(screen.getByText("agent-creation")).toBeInTheDocument();
    expect(screen.getByText(/strict sandbox and explicit grants/)).toBeInTheDocument();
    expect(screen.getByText("managed workspace")).toBeInTheDocument();
  });

  it("falls back to the raw detail for capabilities without a proposal body", () => {
    render(
      <ApprovalProposalBody capability="terminal" args={{ command: "ls" }} detail="ls -la" />,
    );
    expect(screen.getByText("ls -la")).toBeInTheDocument();
  });

  it("falls back when a schedule mutation arrives without a proposal object", () => {
    render(
      <ApprovalProposalBody
        capability="schedule_create"
        args={{ idempotency_key: "k" }}
        detail="raw-detail"
      />,
    );
    expect(screen.getByText("raw-detail")).toBeInTheDocument();
  });
});
