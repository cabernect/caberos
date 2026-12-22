import { describe, expect, it } from "vitest";
import {
  WORKSPACE_FILE_MIME,
  decodeWorkspaceFileDrag,
  encodeWorkspaceFileDrag,
  resolveDrop,
  workspaceDragMatches,
  type WorkspaceFileDragPayload,
} from "./workspaceDrag";

const payload: WorkspaceFileDragPayload = {
  v: 1,
  agent_id: "agent-1",
  workspace_path: "/ws/root",
  session_id: "sess-1",
  path: "reports/q4.md",
};

function dt(types: string[], data: Record<string, string> = {}) {
  return {
    types,
    files: [],
    getData: (t: string) => data[t] ?? "",
  } as unknown as DataTransfer;
}

describe("workspaceDrag payload", () => {
  it("round-trips encode/decode", () => {
    const decoded = decodeWorkspaceFileDrag(
      dt([WORKSPACE_FILE_MIME], {
        [WORKSPACE_FILE_MIME]: encodeWorkspaceFileDrag(payload),
      }),
    );
    expect(decoded).toEqual(payload);
  });

  it("returns null when the MIME type is absent", () => {
    expect(decodeWorkspaceFileDrag(dt(["Files"]))).toBeNull();
    expect(decodeWorkspaceFileDrag(dt([]))).toBeNull();
  });

  it.each([
    ["malformed JSON", "not-json{"],
    ["wrong version", JSON.stringify({ ...payload, v: 2 })],
    ["missing agent", JSON.stringify({ ...payload, agent_id: undefined })],
    ["empty path", JSON.stringify({ ...payload, path: "" })],
    ["absolute path", JSON.stringify({ ...payload, path: "/etc/passwd" })],
    ["dot-dot segment", JSON.stringify({ ...payload, path: "../secret" })],
    ["non-string workspace", JSON.stringify({ ...payload, workspace_path: 42 })],
  ])("rejects %s", (_label, raw) => {
    expect(
      decodeWorkspaceFileDrag(dt([WORKSPACE_FILE_MIME], { [WORKSPACE_FILE_MIME]: raw })),
    ).toBeNull();
  });

  it("allows '..' inside a filename but not as a segment", () => {
    const ok = decodeWorkspaceFileDrag(
      dt([WORKSPACE_FILE_MIME], {
        [WORKSPACE_FILE_MIME]: encodeWorkspaceFileDrag({
          ...payload,
          path: "notes/report..final.md",
        }),
      }),
    );
    expect(ok?.path).toBe("notes/report..final.md");
  });
});

describe("workspaceDragMatches", () => {
  const scope = { agentId: "agent-1", workspacePath: "/ws/root" };

  it("accepts same agent + same pinned workspace", () => {
    expect(workspaceDragMatches(payload, scope)).toBe(true);
  });

  it("accepts when both sides use the agent default (null) workspace", () => {
    expect(
      workspaceDragMatches(
        { ...payload, workspace_path: null },
        { agentId: "agent-1", workspacePath: null },
      ),
    ).toBe(true);
  });

  it("rejects a different agent", () => {
    expect(workspaceDragMatches(payload, { ...scope, agentId: "agent-2" })).toBe(false);
  });

  it("rejects a different pinned workspace", () => {
    expect(workspaceDragMatches(payload, { ...scope, workspacePath: "/other" })).toBe(false);
  });

  it("rejects pinned-vs-default mismatch", () => {
    expect(
      workspaceDragMatches(payload, { agentId: "agent-1", workspacePath: null }),
    ).toBe(false);
    expect(
      workspaceDragMatches(
        { ...payload, workspace_path: null },
        scope,
      ),
    ).toBe(false);
  });
});

describe("resolveDrop", () => {
  const scope = { agentId: "agent-1", workspacePath: "/ws/root" };
  const good = dt([WORKSPACE_FILE_MIME], {
    [WORKSPACE_FILE_MIME]: encodeWorkspaceFileDrag(payload),
  });

  it("returns the path for a valid workspace payload", () => {
    expect(resolveDrop(good, scope)).toEqual({
      kind: "workspace-path",
      path: "reports/q4.md",
    });
  });

  it("ignores a mismatched payload without falling back to files", () => {
    const foreign = dt([WORKSPACE_FILE_MIME], {
      [WORKSPACE_FILE_MIME]: encodeWorkspaceFileDrag({ ...payload, agent_id: "other" }),
    });
    expect(resolveDrop(foreign, scope)).toEqual({ kind: "ignore" });
  });

  it("ignores malformed payloads even when the MIME type is present", () => {
    const bad = dt([WORKSPACE_FILE_MIME], { [WORKSPACE_FILE_MIME]: "{oops" });
    expect(resolveDrop(bad, scope)).toEqual({ kind: "ignore" });
  });

  it("keeps OS file drops on the attachment path", () => {
    expect(resolveDrop(dt(["Files"]), scope)).toEqual({ kind: "files" });
  });

  it("ignores unrelated drags", () => {
    expect(resolveDrop(dt(["text/plain"]), scope)).toEqual({ kind: "ignore" });
  });
});
