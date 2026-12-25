/* Workspace file drag-to-chat (W6).

 * File rows in the Workspace panel drag a dedicated MIME payload carrying
 * the workspace-relative path plus provenance (agent + pinned workspace).
 * A MIME label alone is not trusted — the drop target re-validates the
 * payload against its own current agent/workspace before inserting text.
 * OS-file drops carry "Files" instead and keep the attachment path. */

export const WORKSPACE_FILE_MIME = "application/x-caberos-workspace-file";

export interface WorkspaceFileDragPayload {
  v: 1;
  agent_id: string;
  /** Canonical workspace root the source panel was pinned to (null = agent
      default). Must equal the destination's pinned root. */
  workspace_path: string | null;
  session_id: string | null;
  /** Workspace-relative path — the only thing inserted into the composer. */
  path: string;
}

export interface WorkspaceDropScope {
  agentId: string;
  workspacePath?: string | null;
}

export type DropResolution =
  | { kind: "workspace-path"; path: string }
  | { kind: "files" }
  | { kind: "ignore" };

export function encodeWorkspaceFileDrag(payload: WorkspaceFileDragPayload): string {
  return JSON.stringify(payload);
}

/** Parse + shape-check the payload. Returns null for absent, malformed or
    mismatched-version data — callers treat null as "not ours". */
export function decodeWorkspaceFileDrag(
  dataTransfer: Pick<DataTransfer, "types" | "getData">,
): WorkspaceFileDragPayload | null {
  if (!dataTransfer.types.includes(WORKSPACE_FILE_MIME)) return null;
  let raw: unknown;
  try {
    raw = JSON.parse(dataTransfer.getData(WORKSPACE_FILE_MIME));
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null) return null;
  const p = raw as Record<string, unknown>;
  if (
    p.v !== 1 ||
    typeof p.agent_id !== "string" ||
    typeof p.path !== "string" ||
    !p.path ||
    p.path.split("/").includes("..") ||
    p.path.startsWith("/") ||
    (p.workspace_path !== null && typeof p.workspace_path !== "string") ||
    (p.session_id !== null && typeof p.session_id !== "string")
  ) {
    return null;
  }
  return {
    v: 1,
    agent_id: p.agent_id,
    workspace_path: (p.workspace_path as string | null) ?? null,
    session_id: (p.session_id as string | null) ?? null,
    path: p.path,
  };
}

/** The payload is only honoured when it provably belongs to the
    destination's current agent and pinned workspace. Cross-agent or
    cross-workspace drops are rejected — inserting a relative path that
    resolves to a different root would be a misleading reference. */
export function workspaceDragMatches(
  payload: WorkspaceFileDragPayload,
  scope: WorkspaceDropScope,
): boolean {
  if (payload.agent_id !== scope.agentId) return false;
  return (payload.workspace_path ?? null) === (scope.workspacePath ?? null);
}

/** Single decision point shared by the composer and the view-level drop:
    a valid workspace payload inserts a path, OS files stay attachments,
    everything else is ignored. Malformed payloads decode to null and fall
    through to the Files check — they are never interpreted as paths. */
export function resolveDrop(
  dataTransfer: Pick<DataTransfer, "types" | "getData">,
  scope: WorkspaceDropScope,
): DropResolution {
  const payload = decodeWorkspaceFileDrag(dataTransfer);
  if (payload) {
    return workspaceDragMatches(payload, scope)
      ? { kind: "workspace-path", path: payload.path }
      : { kind: "ignore" };
  }
  if (dataTransfer.types.includes("Files")) return { kind: "files" };
  return { kind: "ignore" };
}
