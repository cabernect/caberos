// API client — the only way the frontend talks to the backend (D33)

import { invoke } from "@tauri-apps/api/core";
import type {
  Agent,
  AgentVersion,
  Approval,
  PendingElicitation,
  ArtifactRevisionInfo,
  AuditOut,
  PlatformSpendSummary,
  CapabilityGrant,
  CapabilityInfo,
  ChannelInfo,
  ChannelChat,
  ChannelLifecycleEvent,
  DashboardStats,
  HealthStatus,
  HeartbeatConfig,
  HeartbeatStatus,
  CompactionConfig,
  Limits,
  McpCatalogEntry,
  McpServerInfo,
  McpToolInfo,
  MemoryEntry,
  Message,
  ProviderModelsResponse,
  Notification,
  NotificationPrefs,
  NotificationPrefsPatch,
  Operator,
  OperatorAuditOut,
  PreviewPayload,
  Provider,
  Room,
  RoomFile,
  RoomMessage,
  RoomMessagesPage,
  RunDetail,
  RuntimeDependency,
  RunFilters,
  RunSummary,
  Schedule,
  ScheduleOccurrence,
  SchedulePayload,
  ScheduleTrigger,
  SchedulerAlert,
  SessionActivityEvent,
  SessionInfo,
  SessionLearning,
  Skill,
  SkillDetail,
  SkillImportResult,
  SkillInfo,
  EffectiveSkill,
  SpendSummary,
  KnowledgeChunksPage,
  KnowledgeDocument,
  KnowledgeEmbeddingResource,
  KnowledgeGeneration,
  KnowledgeIndexOverview,
  KnowledgeResult,
  KnowledgeRowsPage,
  KnowledgeScope,
  KnowledgeSheet,
  ToolBindingInfo,
  WorkspaceEntry,
  InstallJob,
  InstallPlan,
  LifecycleSpend,
} from "./types";

// Preview source selector shared by the workspace/preview|raw|pdf-page
// family — {path} for live files, {artifactId, revisionId} for managed
// revision bytes.
export interface PreviewSource {
  path?: string;
  artifactId?: string;
  revisionId?: string;
  /** Skill revision number (skill preview endpoints only). */
  revision?: number;
  /** Session pin — the workspace root this file lives under. */
  sessionId?: string;
}

/** Operator's IANA zone — endpoints that bucket by calendar day want local days. */
const _operatorTz = () =>
  Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

function sourceQuery(opts: PreviewSource): string {
  const params = new URLSearchParams();
  if (opts.path) params.set("path", opts.path);
  if (opts.artifactId) params.set("artifact_id", opts.artifactId);
  if (opts.revisionId) params.set("revision_id", opts.revisionId);
  if (opts.revision != null) params.set("revision", String(opts.revision));
  if (opts.sessionId) params.set("session_id", opts.sessionId);
  return params.toString();
}

/**
 * The three reads every preview surface needs. Workspace and skill
 * resources each get an implementation so the same renderers serve
 * chat, Workspace, and Skills Studio.
 */
export interface PreviewBackend {
  preview(source: PreviewSource): Promise<import("./types").PreviewPayload>;
  /** Object URL for the source bytes — caller revokes. */
  blob(source: PreviewSource): Promise<string>;
  /** Object URL of a rendered PDF page PNG. */
  pdfPage(page: number, source: PreviewSource): Promise<string>;
  /** Native editable PPTX rendered from the .deck.json spec — pinned to
   *  the exact previewed source hash. Absent → the surface can't export. */
  exportDeckPptx?(source: PreviewSource, filename: string, sha256: string): Promise<boolean>;
  deckExportPlan?(source: PreviewSource, sha: string): Promise<{plan_hash: string; image_fallbacks: {slide: number; reason: string}[]; declared_motion?: boolean}>;
  exportDeckWithFallback?(source: PreviewSource, filename: string, sha: string, planHash: string): Promise<boolean>;
  exportDeckPdf?(source: PreviewSource, filename: string, sha: string): Promise<boolean>;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly detail?: unknown;
  constructor(status: number, message: string, code?: string, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

/**
 * Read a failed response and produce a clean error message — extracts
 * FastAPI `detail` (string, {message, errors}, {code, message}, or the
 * 422 validation array) instead of surfacing raw JSON to the UI.
 */
async function apiError(resp: Response): Promise<ApiError> {
  const text = await resp.text().catch(() => "");
  let code: string | undefined;
  let rawDetail: unknown;
  let message = `${resp.status}: ${text || resp.statusText}`;
  try {
    const detail = JSON.parse(text)?.detail;
    rawDetail = detail;
    if (typeof detail === "string") {
      message = detail;
    } else if (Array.isArray(detail)) {
      message = detail
        .map((d) => (typeof d?.msg === "string" ? d.msg : JSON.stringify(d)))
        .join("; ");
    } else if (detail && typeof detail === "object") {
      if (typeof detail.code === "string") code = detail.code;
      const parts: string[] = [];
      if (typeof detail.message === "string") parts.push(detail.message);
      if (Array.isArray(detail.errors))
        parts.push(...detail.errors.map(String));
      if (parts.length) message = parts.join(": ");
    }
  } catch {
    /* non-JSON error body — keep raw */
  }
  return new ApiError(resp.status, message, code, rawDetail);
}

async function fetchBlob(path: string): Promise<string> {
  const base = await baseReady;
  const resp = await fetch(`${base}${path}`, {
    credentials: "include",
    headers: authHeaders(),
  });
  if (!resp.ok) throw await apiError(resp);
  return URL.createObjectURL(await resp.blob());
}

const isDesktopShell =
  typeof window !== "undefined" &&
  (window.location.protocol === "tauri:" ||
    window.location.hostname === "tauri.localhost");
const configuredBase = import.meta.env.VITE_API_BASE_URL?.replace(/\/$/, "");
let resolvedBase =
  configuredBase || (isDesktopShell ? "http://127.0.0.1:51718" : "");

const baseReady =
  configuredBase || !isDesktopShell
    ? Promise.resolve(resolvedBase)
    : invoke<string>("gateway_url")
        .then((url) => {
          resolvedBase = url.replace(/\/$/, "");
          return resolvedBase;
        })
        .catch(async () => {
          // The shell command failing already means trouble, but the
          // correct guess still depends on identity: the dev build binds
          // its own gateway port (51918) so the two shells never compete.
          try {
            const { getIdentifier } = await import("@tauri-apps/api/app");
            const port = (await getIdentifier()) === "com.caberos.dev" ? 51918 : 51718;
            resolvedBase = `http://127.0.0.1:${port}`;
          } catch {
            /* keep the compile-time fallback */
          }
          return resolvedBase;
        });

const SESSION_TOKEN_KEY = "agentos_session_token";

function getSessionToken(): string | null {
  try {
    return localStorage.getItem(SESSION_TOKEN_KEY);
  } catch {
    return null;
  }
}

function setSessionToken(token: string | null) {
  try {
    if (token) localStorage.setItem(SESSION_TOKEN_KEY, token);
    else localStorage.removeItem(SESSION_TOKEN_KEY);
  } catch {
    // localStorage may be unavailable in some contexts
  }
}

function authHeaders(): Record<string, string> {
  const token = getSessionToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const base = await baseReady;
  const { headers: optionHeaders, ...rest } = options;
  const resp = await fetch(`${base}${path}`, {
    credentials: "include",
    ...rest,
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
      ...optionHeaders,
    },
  });
  if (!resp.ok) throw await apiError(resp);
  if (resp.status === 204) return undefined as T;
  return resp.json() as Promise<T>;
}

export interface DownloadProgress {
  written: number;
  total: number | null;
}

/** Download a backend file. Returns false when the user cancelled the
 * desktop save dialog — callers should stay quiet rather than toast
 * success for a download that never happened. onProgress fires once per
 * chunk in both shells; total is null when the server sends no length. */
async function downloadFile(
  path: string,
  filename: string,
  onProgress?: (p: DownloadProgress) => void,
): Promise<boolean> {
  const base = await baseReady;
  if (isDesktopShell) {
    // WKWebView has no download manager — blob-anchor clicks silently
    // no-op, and large archives don't belong in webview memory anyway.
    // The native save dialog picks the destination; the shell streams
    // bytes backend → disk itself. Cancelled dialog = no-op, not an error.
    const { save } = await import("@tauri-apps/plugin-dialog");
    const destination = await save({ defaultPath: filename });
    if (!destination) return false;
    let unlisten: (() => void) | undefined;
    if (onProgress) {
      const { listen } = await import("@tauri-apps/api/event");
      unlisten = await listen<{ path: string; written: number; total: number | null }>(
        "download-progress",
        (event) => {
          if (event.payload.path === destination) {
            onProgress({ written: event.payload.written, total: event.payload.total });
          }
        },
      );
    }
    try {
      await invoke("download_to_file", {
        url: `${base}${path}`,
        path: destination,
        token: getSessionToken(),
      });
    } finally {
      unlisten?.();
    }
    return true;
  }
  // Chromium's File System Access API streams bytes straight to disk —
  // the only bounded-memory download path a browser offers. The writable
  // itself stages into a swap file, so a failed download never leaves a
  // partial file behind. Firefox/Safari lack the API and keep the Blob
  // fallback below.
  const picker = (
    window as unknown as {
      showSaveFilePicker?: (opts: { suggestedName: string }) => Promise<{
        createWritable: () => Promise<{
          write: (chunk: Uint8Array) => Promise<void>;
          close: () => Promise<void>;
          abort: () => Promise<void>;
        }>;
      }>;
    }
  ).showSaveFilePicker;
  if (picker) {
    let handle;
    try {
      handle = await picker({ suggestedName: filename });
    } catch (err) {
      if ((err as Error).name === "AbortError") return false; // user cancelled
      throw err;
    }
    const resp = await fetch(`${base}${path}`, {
      credentials: "include",
      headers: authHeaders(),
    });
    if (!resp.ok) throw await apiError(resp);
    const total = Number(resp.headers.get("content-length")) || null;
    const writable = await handle.createWritable();
    try {
      if (!resp.body) throw new Error("response has no body stream");
      const reader = resp.body.getReader();
      let written = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        await writable.write(value);
        written += value.byteLength;
        onProgress?.({ written, total });
      }
      await writable.close();
    } catch (err) {
      await writable.abort().catch(() => {});
      throw err;
    }
    return true;
  }
  const resp = await fetch(`${base}${path}`, {
    credentials: "include",
    headers: authHeaders(),
  });
  if (!resp.ok) throw await apiError(resp);
  const total = Number(resp.headers.get("content-length")) || null;
  let blob: Blob;
  if (onProgress && resp.body) {
    // Stream with byte counting — resp.blob() is one silent black hole
    // for minutes on large archives. Memory note: the chunks accumulate
    // here because a Blob must be whole before the anchor click; this is
    // the fallback path for browsers without the File System Access API.
    const reader = resp.body.getReader();
    const parts: BlobPart[] = [];
    let written = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parts.push(value);
      written += value.byteLength;
      onProgress({ written, total });
    }
    blob = new Blob(parts);
  } else {
    blob = await resp.blob();
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
  return true;
}

// Multipart upload → JSON. No Content-Type header: the browser must set the
// multipart boundary itself.
async function uploadJson<T>(path: string, form: FormData): Promise<T> {
  const base = await baseReady;
  const resp = await fetch(`${base}${path}`, {
    method: "POST",
    credentials: "include",
    headers: authHeaders(),
    body: form,
  });
  if (!resp.ok) throw await apiError(resp);
  return resp.json() as Promise<T>;
}

async function requestBlob(path: string, options: RequestInit = {}): Promise<Blob> {
  const base = await baseReady;
  const { headers: optionHeaders, ...rest } = options;
  const resp = await fetch(`${base}${path}`, {
    credentials: "include",
    ...rest,
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
      ...optionHeaders,
    },
  });
  if (!resp.ok) throw await apiError(resp);
  return resp.blob();
}

function _runsQs(params?: RunFilters): URLSearchParams {
  const qs = new URLSearchParams();
  const keys: (keyof RunFilters)[] = [
    "agent_id",
    "session_id",
    "status",
    "trigger",
    "provider_id",
    "model",
    "purpose",
    "kind",
    "schedule_id",
    "channel",
    "capability",
    "tool_status",
    "browser_profile",
    "artifact_format",
    "retrieval_mode",
    "effect",
    "since",
    "until",
  ];
  for (const key of keys) {
    const v = params?.[key];
    if (v !== undefined && v !== "") qs.set(key, String(v));
  }
  if (params?.is_test !== undefined) qs.set("is_test", String(params.is_test));
  if (params?.retrieval_degraded !== undefined)
    qs.set("retrieval_degraded", String(params.retrieval_degraded));
  if (params?.limit !== undefined) qs.set("limit", String(params.limit));
  if (params?.offset !== undefined) qs.set("offset", String(params.offset));
  return qs;
}

export interface DesktopStatus {
  supported: boolean;
  owner: {
    run_id: string;
    agent_id: string;
    session_id: string | null;
    acquired_at: number;
  } | null;
}

export interface BrowserRuntimeInfo {
  status: string;
  binary?: string;
  managed?: boolean;
  managed_binary?: string | null;
  source?: "override" | "system" | "managed";
  version?: string;
  installable?: boolean;
  detail?: string;
  install_progress?: {
    phase: string;
    downloaded: number;
    total: number | null;
  } | null;
}

// Shared SSE frame parser — yields each parsed `data:` JSON payload;
// keepalive comments and malformed frames are skipped. Callers (not the
// parser) invoke their handlers so a throwing handler can't be swallowed
// as bad JSON.
async function* streamSseFrames(
  path: string,
  signal?: AbortSignal,
): AsyncGenerator<any> {
  const base = await baseReady;
  const resp = await fetch(`${base}${path}`, {
    credentials: "include",
    headers: authHeaders(),
    signal,
  });
  if (!resp.ok) throw await apiError(resp);
  if (!resp.body) return;
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let match: RegExpMatchArray | null;
      // Frames are blank-line separated; tolerate CRLF as well as LF.
      while ((match = buffer.match(/\r?\n\r?\n/)) !== null) {
        const raw = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index! + match[0].length);
        let data = "";
        for (const line of raw.split(/\r?\n/)) {
          if (line.startsWith("data: ")) data += line.slice(6);
        }
        if (!data) continue; // keepalive / comments — ignore
        let payload: any;
        try {
          payload = JSON.parse(data);
        } catch {
          continue; // malformed frame — skip
        }
        yield payload;
      }
    }
  } finally {
    // Always release the socket — aborts and EOF must not leak it.
    Promise.resolve(reader.cancel() ?? undefined).catch(() => {});
    reader.releaseLock();
  }
}

// -- Today home aggregate (W13) ----------------------------------------------

export interface HomeAgent {
  id: string;
  name: string;
  status: "running" | "idle" | "paused" | "needs_setup";
  last_run_at: string | null;
}

export interface NeedsYouItem {
  notification_id: string;
  kind: string;
  title: string;
  detail: string;
  action_path: string | null;
  agent_id: string | null;
  agent_name: string | null;
  created_at: string;
}

export interface HappenedGroup {
  agent_id: string;
  agent_name: string;
  outcome: "completed" | "failed" | "stopped";
  count: number;
  window_start: string;
  window_end: string;
}

export interface HomeData {
  counts: {
    agents_running: number;
    agents_total: number;
    mcps_connected: number;
    mcps_total: number;
    skills_published: number;
    channels_active: number;
    channels_total: number;
    vault_documents: number;
  };
  agents: HomeAgent[];
  needs_you: NeedsYouItem[];
  happened: HappenedGroup[];
  egress: {
    providers: { id: string; name: string; type: string }[];
    mcps: { id: string; name: string }[];
    channels: {
      platform: string;
      agent_id: string;
      agent_name: string;
      connected: boolean;
    }[];
  };
}

export interface AgentActivity {
  sessions: number;
  sessions_7d: number[];
  running: number;
  last_activity_at: string | null;
}

export interface AgentActivityData {
  agents: Record<string, AgentActivity>;
  sessions_this_week: number;
  sessions_prev_week: number;
  running_now: number;
  running_names: string[];
}

export const api = {
  downloadDataExport: (onProgress?: (p: DownloadProgress) => void) =>
    downloadFile(
      "/api/data/export",
      `caberos-backup-${new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19)}.zip`,
      onProgress,
    ),

  get baseURL() {
    return resolvedBase;
  },
  authHeaders,

  gatewayHealth: () => request<{ status: string }>("/health"),
  gatewayLogPath: () => invoke<string>("gateway_log_path"),
  gatewayError: () =>
    isDesktopShell
      ? invoke<string | null>("gateway_error").catch(() => null)
      : Promise.resolve(null),
  retryGateway: () =>
    isDesktopShell
      ? invoke<void>("retry_gateway").catch(() => undefined)
      : Promise.resolve(),

  // Auth
  login: (username: string, password: string) =>
    request<{
      operator: Operator;
      must_change_password: boolean;
      session_token: string;
    }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }).then((resp) => {
      if (resp.session_token) setSessionToken(resp.session_token);
      return resp;
    }),
  logout: () =>
    request<{ status: string }>("/api/auth/logout", { method: "POST" }).then(
      (resp) => {
        setSessionToken(null);
        return resp;
      },
    ),
  me: () => request<Operator>("/api/auth/me"),
  setupCredentials: (data: { username?: string; new_password: string }) =>
    request<Operator>("/api/auth/setup-credentials", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  changePassword: (data: { old_password: string; new_password: string }) =>
    request<{ status: string }>("/api/auth/change-password", {
      method: "POST",
      body: JSON.stringify(data),
    }),

  // Today home aggregate — one payload for the landing page + sidebar badges
  getHome: (signal?: AbortSignal) =>
    request<HomeData>(`/api/home?tz=${encodeURIComponent(_operatorTz())}`, { signal }),

  // Agents
  listAgents: () => request<Agent[]>("/api/agents"),
  getAgentActivity: (signal?: AbortSignal) =>
    request<AgentActivityData>(
      `/api/agents/activity?tz=${encodeURIComponent(_operatorTz())}`,
      { signal },
    ),
  getAgent: (id: string) => request<Agent>(`/api/agents/${id}`),
  getTemplateUpdate: (id: string) =>
    request<{
      available: boolean;
      missing_capabilities: string[];
      instructions_stale: boolean;
      legacy_all_tools: boolean;
      template_revision: string;
    }>(`/api/agents/${id}/template-update`),
  applyTemplateUpdate: (id: string, refreshInstructions: boolean) =>
    request<{ id: string; changed: boolean; version?: number }>(`/api/agents/${id}/template-update`, {
      method: "POST",
      body: JSON.stringify({ refresh_instructions: refreshInstructions }),
    }),
  listCapabilities: () => request<CapabilityInfo[]>("/api/agents/capabilities"),
  createAgent: (data: {
    name: string;
    provider_id?: string;
    model_name?: string;
    soul?: string;
    persona?: string;
    task?: string;
    workspace?: string;
  }) =>
    request<{ id: string; name: string; enabled: boolean }>("/api/agents", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  updateAgent: (
    id: string,
    data: {
      name?: string;
      provider_id?: string;
      model_name?: string;
      thinking_enabled?: boolean | null;
      thinking_effort?: string | null;
      soul?: string;
      persona?: string;
      task?: string;
      sandbox_mode?: "strict" | "open";
      yolo_mode?: boolean;
      workspace?: string;
      capabilities?: CapabilityGrant[] | null;
      limits?: Limits;
      heartbeat?: HeartbeatConfig;
      compaction?: Partial<CompactionConfig>;
    },
  ) =>
    request<{ id: string; version: number; version_id: string }>(
      `/api/agents/${id}`,
      {
        method: "PUT",
        body: JSON.stringify(data),
      },
    ),
  disableAgent: (id: string) =>
    request<{ id: string; enabled: boolean }>(`/api/agents/${id}/disable`, {
      method: "POST",
    }),
  enableAgent: (id: string) =>
    request<{ id: string; enabled: boolean }>(`/api/agents/${id}/enable`, {
      method: "POST",
    }),
  duplicateAgent: (id: string, newId: string, newName: string) =>
    request<{ id: string; name: string; enabled: boolean }>(
      `/api/agents/${id}/duplicate`,
      {
        method: "POST",
        body: JSON.stringify({ new_id: newId, new_name: newName }),
      },
    ),
  exportAgent: (id: string) =>
    request<{ yaml: string }>(`/api/agents/${id}/export`),
  importAgent: (yaml: string) =>
    request<{ id: string; name: string; enabled: boolean }>(
      "/api/agents/import",
      {
        method: "POST",
        body: JSON.stringify({ yaml }),
      },
    ),
  listVersions: (id: string) =>
    request<AgentVersion[]>(`/api/agents/${id}/versions`),
  getVersion: (id: string, versionId: string) =>
    request<{
      id: string;
      version_number: number;
      is_active: boolean;
      config: Record<string, unknown>;
    }>(`/api/agents/${id}/versions/${versionId}`),
  rollbackAgent: (id: string, versionId: string) =>
    request<{ id: string; version_number: number; is_active: boolean }>(
      `/api/agents/${id}/rollback/${versionId}`,
      { method: "POST" },
    ),

  // Agent files — MEMORY.md, skills, workspace
  getMemory: (id: string) =>
    request<{
      content: string;
      exists: boolean;
      curated_content?: string;
      managed_content?: string | null;
      hash?: string | null;
      token_count?: number;
      max_tokens?: number | null;
      revision_id?: string | null;
    }>(`/api/agents/${id}/memory`),
  updateMemory: (id: string, content: string, expectedHash?: string) =>
    request<{
      ok: boolean;
      revision_id?: string;
      token_count?: number;
      hash?: string;
      detail?: { conflict?: string; current_hash?: string };
    }>(`/api/agents/${id}/memory`, {
      method: "PUT",
      body: JSON.stringify(
        expectedHash ? { content, expected_hash: expectedHash } : { content }
      ),
    }),
  getModelCallContext: (callId: string) =>
    request<{
      call_id: string;
      state: string;
      surface?: string | null;
      redacted: boolean;
      truncated: boolean;
      reason?: string | null;
      metadata?: Record<string, unknown>;
      payload?: {
        rendered_context?: { messages?: unknown[]; tools?: unknown[] };
        dispatch_input?: Record<string, unknown>;
      } | null;
      label?: string;
    }>(`/api/model-calls/${callId}/context`),
  getContextCapturePolicy: () =>
    request<{
      retention_days: number;
      max_bytes: number;
      max_payload_bytes: number;
      pinned: Record<string, boolean>;
    }>(`/api/context-capture-policy`),
  updateContextCapturePolicy: (policy: {
    retention_days: number;
    max_bytes: number;
    max_payload_bytes: number;
  }) =>
    request(`/api/context-capture-policy`, { method: "PUT", body: JSON.stringify(policy) }),
  cleanupMemory: (id: string) =>
    request<{ ok: boolean; revision_id?: string; token_count?: number }>(
      `/api/agents/${id}/memory/cleanup`,
      { method: "POST" }
    ),
  listMemoryEntries: (
    id: string,
    opts?: { status?: string; contact_id?: string; limit?: number; offset?: number }
  ) => {
    const params = new URLSearchParams();
    if (opts?.status) params.set("status", opts.status);
    if (opts?.contact_id) params.set("contact_id", opts.contact_id);
    if (opts?.limit != null) params.set("limit", String(opts.limit));
    if (opts?.offset != null) params.set("offset", String(opts.offset));
    const qs = params.toString();
    return request<MemoryEntry[]>(
      `/api/agents/${id}/memory/entries${qs ? `?${qs}` : ""}`
    );
  },
  correctMemoryEntry: (id: string, entryId: string, value: string, expectedRevision: number) =>
    request<MemoryEntry>(`/api/agents/${id}/memory/entries/${entryId}`, {
      method: "PATCH",
      body: JSON.stringify({ value, expected_revision: expectedRevision }),
    }),
  undoMemoryEntry: (id: string, entryId: string) =>
    request<{ ok: boolean; id: string; revoked_at: string }>(
      `/api/agents/${id}/memory/entries/${entryId}/undo`,
      { method: "POST" }
    ),
  listAgentSkills: (id: string) => request<Skill[]>(`/api/agents/${id}/skills`),
  listAvailableSkills: (id: string) =>
    request<SkillInfo[]>(`/api/agents/${id}/available-skills`),
  createAgentSkill: (id: string, name: string, content?: string) =>
    request<{ name: string; path: string }>(`/api/agents/${id}/skills`, {
      method: "POST",
      body: JSON.stringify({ name, content: content || "" }),
    }),
  deleteAgentSkill: (id: string, skillName: string) =>
    request<{ ok: boolean }>(`/api/agents/${id}/skills/${skillName}`, {
      method: "DELETE",
    }),
  listWorkspace: (id: string, path?: string, sessionId?: string) =>
    request<{
      type: "dir" | "file";
      path: string;
      entries?: WorkspaceEntry[];
      content?: string;
      size?: number;
    }>(
      `/api/agents/${id}/workspace?${sourceQuery({ path, sessionId })}`,
    ),
  deleteWorkspaceEntry: (id: string, path: string, sessionId?: string) =>
    request<{ deleted: boolean; path: string }>(
      `/api/agents/${id}/workspace?${sourceQuery({ path, sessionId })}`,
      { method: "DELETE" },
    ),

  // File previews (W3) — one param object shared by the whole family:
  // {path} for live files, {artifactId, revisionId} for managed bytes.
  previewFile: (id: string, opts: PreviewSource = {}) =>
    request<PreviewPayload>(
      `/api/agents/${id}/workspace/preview?${sourceQuery(opts)}`,
    ),

  // Binary content can't ride <img src>/<video src> — Bearer auth has no
  // cookie fallback in the desktop shell. Fetch the blob, hand the caller
  // an object URL, and let them revoke it on unmount.
  fetchFileBlob: (id: string, opts: PreviewSource = {}): Promise<string> =>
    fetchBlob(`/api/agents/${id}/workspace/raw?${sourceQuery(opts)}`),

  fetchPdfPage: (
    id: string,
    page: number,
    opts: PreviewSource = {},
  ): Promise<string> =>
    fetchBlob(
      `/api/agents/${id}/workspace/pdf-page?page=${page}&${sourceQuery(opts)}`,
    ),

  // Native PPTX export for a .deck.json presentation source — the backend
  // renders the spec directly (never reverse-parses HTML) and refuses
  // slides the native template can't express until image fallback lands.
  exportDeckPptx: (id: string, opts: PreviewSource, filename: string, sha256: string) =>
    downloadFile(
      `/api/agents/${id}/workspace/deck-export.pptx?${sourceQuery(opts)}&expected_sha256=${encodeURIComponent(sha256)}`,
      filename,
    ),

  listArtifactRevisions: (id: string, artifactId: string) =>
    request<{ revisions: ArtifactRevisionInfo[] }>(
      `/api/agents/${id}/artifacts/${artifactId}/revisions`,
    ),
  restoreArtifactRevision: (
    id: string,
    artifactId: string,
    revisionId: string,
    baseRevisionId?: string,
  ) =>
    request<{ revision_id: string; revision_number: number }>(
      `/api/agents/${id}/artifacts/${artifactId}/restore`,
      { method: "POST", body: JSON.stringify({ revision_id: revisionId, base_revision_id: baseRevisionId }) },
    ),
  compareArtifactRevisions: (
    id: string,
    artifactId: string,
    fromRevision: string,
    toRevision?: string,
  ) => {
    const qs = new URLSearchParams({ from_revision: fromRevision });
    if (toRevision) qs.set("to_revision", toRevision);
    return request<{
      comparable: boolean;
      reason?: string;
      diff?: string;
      from_revision_number: number | null;
      to_revision_number: number | null;
      from_bytes: number;
      to_bytes: number;
      identical: boolean;
    }>(`/api/agents/${id}/artifacts/${artifactId}/compare?${qs.toString()}`);
  },
  adoptWorkspaceFile: (id: string, path: string, sessionId?: string) =>
    request<{ artifact_id: string; revision_id: string; path: string }>(
      `/api/agents/${id}/artifacts/adopt${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`,
      {
        method: "POST",
        body: JSON.stringify({ path, session_id: sessionId }),
      },
    ),
  // Composer attachment previews (W3c) — ephemeral, nothing persisted.
  previewAttachment: async (
    id: string,
    file: File,
  ): Promise<PreviewPayload> => {
    const formData = new FormData();
    formData.append("file", file);
    return uploadJson<PreviewPayload>(
      `/api/agents/${id}/attachments/preview`,
      formData,
    );
  },
  previewUrl: (id: string, url: string) =>
    request<{ url: string; domain: string; title: string | null }>(
      `/api/agents/${id}/attachments/url-preview?url=${encodeURIComponent(url)}`,
    ),

  // Knowledge Vault
  listKnowledgeOverview: () =>
    request<{ scopes: KnowledgeScope[] }>("/api/knowledge/overview"),
  listKnowledgeDocuments: () =>
    request<{ documents: KnowledgeDocument[] }>("/api/knowledge/documents"),
  uploadKnowledgeDocument: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return uploadJson<KnowledgeDocument>(
      "/api/knowledge/documents/upload",
      form,
    );
  },
  searchKnowledge: (query: string, limit = 5) =>
    request<{ results: KnowledgeResult[] }>("/api/knowledge/search", {
      method: "POST",
      body: JSON.stringify({ query, limit }),
    }),
  deleteKnowledgeDocument: (documentId: string) =>
    request<void>(`/api/knowledge/documents/${documentId}`, {
      method: "DELETE",
    }),
  listKnowledgeScope: (scope: string) =>
    request<{ documents: KnowledgeDocument[] }>(
      `/api/knowledge/scopes/${scope}/documents`,
    ),
  uploadKnowledgeScope: (scope: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return uploadJson<KnowledgeDocument>(
      `/api/knowledge/scopes/${scope}/documents/upload`,
      form,
    );
  },
  searchKnowledgeScope: (scope: string, query: string, limit = 5) =>
    request<{ results: KnowledgeResult[] }>(
      `/api/knowledge/scopes/${scope}/search`,
      {
        method: "POST",
        body: JSON.stringify({ query, limit }),
      },
    ),
  reindexKnowledgeDocument: (scope: string, documentId: string) =>
    request<KnowledgeDocument>(
      `/api/knowledge/scopes/${scope}/documents/${documentId}/reindex`,
      {
        method: "POST",
      },
    ),
  deleteKnowledgeScope: (scope: string, documentId: string) =>
    request<void>(`/api/knowledge/scopes/${scope}/documents/${documentId}`, {
      method: "DELETE",
    }),
  listDocumentChunks: (
    scope: string,
    documentId: string,
    opts: { parentId?: string; cursor?: string; limit?: number } = {},
  ) => {
    const params = new URLSearchParams();
    if (opts.parentId) params.set("parent_id", opts.parentId);
    if (opts.cursor) params.set("cursor", opts.cursor);
    if (opts.limit) params.set("limit", String(opts.limit));
    const suffix = params.size ? `?${params}` : "";
    return request<KnowledgeChunksPage>(
      `/api/knowledge/scopes/${scope}/documents/${documentId}/chunks${suffix}`,
    );
  },
  listDocumentSheets: (scope: string, documentId: string) =>
    request<{ corpus_version: string; sheets: KnowledgeSheet[] }>(
      `/api/knowledge/scopes/${scope}/documents/${documentId}/sheets`,
    ),
  listDocumentRows: (
    scope: string,
    documentId: string,
    opts: { sheet?: string; cursor?: string; limit?: number } = {},
  ) => {
    const params = new URLSearchParams();
    if (opts.sheet) params.set("sheet", opts.sheet);
    if (opts.cursor) params.set("cursor", opts.cursor);
    if (opts.limit) params.set("limit", String(opts.limit));
    const suffix = params.size ? `?${params}` : "";
    return request<KnowledgeRowsPage>(
      `/api/knowledge/scopes/${scope}/documents/${documentId}/rows${suffix}`,
    );
  },

  // Local filesystem browsing for folder pickers (directory names only)
  listDirectories: (path?: string, hidden = false) => {
    const params = new URLSearchParams();
    if (path) params.set("path", path);
    if (hidden) params.set("hidden", "true");
    return request<{
      path: string;
      parent: string | null;
      directories: { name: string; path: string }[];
      truncated: boolean;
    }>(`/api/fs/directories${params.size ? `?${params}` : ""}`);
  },
  pickDirectory: () =>
    request<{ path: string | null }>("/api/fs/pick-directory", {
      method: "POST",
    }),

  // Knowledge index (RAG v2 — semantic index lifecycle)
  getKnowledgeIndex: () =>
    request<KnowledgeIndexOverview>("/api/knowledge/index"),
  listKnowledgeGenerations: () =>
    request<{ generations: KnowledgeGeneration[] }>(
      "/api/knowledge/index/generations",
    ),
  rebuildKnowledgeIndex: () =>
    request<KnowledgeGeneration>("/api/knowledge/index/rebuild", {
      method: "POST",
    }),
  repairKnowledgeIndex: () =>
    request<{ fixed: number; still_pending: number; reasons: string[] }>(
      "/api/knowledge/index/repair",
      { method: "POST" },
    ),
  activateKnowledgeGeneration: (generationId: string) =>
    request<KnowledgeGeneration>(
      `/api/knowledge/index/generations/${generationId}/activate`,
      { method: "POST" },
    ),
  deleteKnowledgeGeneration: (generationId: string) =>
    request<void>(`/api/knowledge/index/generations/${generationId}`, {
      method: "DELETE",
    }),
  putEmbeddingResource: (data: {
    provider_id: string;
    model_name: string;
    egress_allowed: boolean;
  }) =>
    request<KnowledgeEmbeddingResource>("/api/knowledge/embedding-resource", {
      method: "PUT",
      body: JSON.stringify(data),
    }),
  validateEmbeddingResource: () =>
    request<KnowledgeEmbeddingResource>(
      "/api/knowledge/embedding-resource/validate",
      {
        method: "POST",
      },
    ),
  putRetrievalProfile: (config: Record<string, unknown>) =>
    request<{ id: string; revision: number; config: Record<string, unknown> }>(
      "/api/knowledge/retrieval-profile",
      { method: "PUT", body: JSON.stringify(config) },
    ),

  // Chat — POST /message starts a run, returns {run_id, session_id}
  sendMessage: (
    agentId: string,
    text: string,
    isTest = false,
    modelOverride?: {
      provider_id: string;
      name: string;
      thinking_enabled?: boolean | null;
      thinking_effort?: string | null;
    },
    sessionId?: string,
    attachments?: {
      type: string;
      mime_type: string;
      data: string;
      filename: string;
    }[],
    newSession = false,
    skill?: string,
  ) =>
    request<{ run_id: string; session_id: string; status: string }>(
      `/api/chat/${agentId}/message`,
      {
        method: "POST",
        body: JSON.stringify({
          text,
          is_test: isTest,
          model_override: modelOverride,
          session_id: sessionId,
          new_session: newSession,
          attachments: attachments || [],
          skill,
        }),
      },
    ),

  // Stream run events via SSE (reconnectable with Last-Event-ID)
  streamRunEvents: async function* (
    agentId: string,
    runId: string,
    lastEventId = 0,
    signal?: AbortSignal,
  ): AsyncGenerator<{ event: string; data: any; id: number }> {
    const base = await baseReady;
    const resp = await fetch(
      `${base}/api/chat/${agentId}/runs/${runId}/events`,
      {
        credentials: "include",
        headers: {
          ...authHeaders(),
          ...(lastEventId > 0 ? { "Last-Event-ID": String(lastEventId) } : {}),
        },
        signal,
      },
    );
    if (!resp.ok) throw await apiError(resp);
    if (!resp.body) return;

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // Parse SSE events (separated by \n\n)
      let idx;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);

        let event = "message";
        let data = "";
        let eventId = 0;
        for (const line of raw.split("\n")) {
          if (line.startsWith("id: "))
            eventId = parseInt(line.slice(4), 10) || 0;
          else if (line.startsWith("event: ")) event = line.slice(7);
          else if (line.startsWith("data: ")) data += line.slice(6);
        }
        if (data) {
          try {
            yield { event, data: JSON.parse(data), id: eventId };
          } catch {
            yield { event, data, id: eventId };
          }
        }
      }
    }
  },

  // Run management
  getRunStatus: (agentId: string, runId: string) =>
    request<{
      run_id: string;
      session_id: string;
      agent_id: string;
      status: string;
      event_count: number;
    }>(`/api/chat/${agentId}/runs/${runId}`),
  stopRun: (agentId: string, runId: string) =>
    request<{ status: string }>(`/api/chat/${agentId}/runs/${runId}/stop`, {
      method: "POST",
    }),
  getHistory: (agentId: string, limit = 50) =>
    request<Message[]>(`/api/chat/${agentId}/history?limit=${limit}`),

  // Agent rooms (v0.2.6 W1)
  listRooms: () => request<Room[]>("/api/rooms"),
  createRoom: (name: string) =>
    request<Room>("/api/rooms", { method: "POST", body: JSON.stringify({ name }) }),
  getRoom: (roomId: string) => request<Room>(`/api/rooms/${roomId}`),
  getRoomMessage: (roomId: string, messageId: string) =>
    request<RoomMessage>(`/api/rooms/${roomId}/messages/${messageId}`),
  getRoomRunMessage: (roomId: string, runId: string) =>
    request<RoomMessagesPage>(`/api/rooms/${roomId}/messages?run_id=${encodeURIComponent(runId)}`),
  updateRoom: (roomId: string, details: { name?: string; description?: string }) =>
    request<Room>(`/api/rooms/${roomId}`, {
      method: "PATCH",
      body: JSON.stringify(details),
    }),
  uploadRoomAvatar: (roomId: string, file: Blob) =>
    request<Room>(`/api/rooms/${roomId}/avatar`, {
      method: "PUT",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    }),
  deleteRoomAvatar: (roomId: string) =>
    request<Room>(`/api/rooms/${roomId}/avatar`, { method: "DELETE" }),
  fetchRoomAvatar: (roomId: string, version?: string) =>
    fetchBlob(`/api/rooms/${roomId}/avatar${version ? `?v=${encodeURIComponent(version)}` : ""}`),
  archiveRoom: (roomId: string) =>
    request<Room>(`/api/rooms/${roomId}/archive`, { method: "POST" }),
  addRoomMember: (roomId: string, agentId: string) =>
    request<Room>(`/api/rooms/${roomId}/members`, {
      method: "POST",
      body: JSON.stringify({ agent_id: agentId }),
    }),
  removeRoomMember: (roomId: string, agentId: string) =>
    request<Room>(`/api/rooms/${roomId}/members/${agentId}`, { method: "DELETE" }),
  listRoomMessages: (roomId: string, limit = 50, beforeId?: string) =>
    request<RoomMessagesPage>(
      `/api/rooms/${roomId}/messages?limit=${limit}` +
        (beforeId ? `&before_id=${encodeURIComponent(beforeId)}` : ""),
    ),
  retryRoomInvocation: (roomId: string, invocationId: string, clientMessageId?: string) =>
    request<RoomMessage>(`/api/rooms/${roomId}/invocations/${invocationId}/retry`, {
      method: "POST",
      body: JSON.stringify({ client_message_id: clientMessageId }),
    }),
  postRoomMessage: (
    roomId: string,
    content: string,
    recipientIds: string[] = [],
    clientMessageId?: string,
    replyToMessageId?: string,
    fileIds?: string[],
  ) =>
    request<RoomMessage>(`/api/rooms/${roomId}/messages`, {
      method: "POST",
      body: JSON.stringify({
        content,
        recipient_ids: recipientIds,
        client_message_id: clientMessageId,
        reply_to_message_id: replyToMessageId ?? null,
        ...(fileIds?.length ? { file_ids: fileIds } : {}),
      }),
    }),
  listRoomFiles: (roomId: string) =>
    request<RoomFile[]>(`/api/rooms/${roomId}/files`),
  uploadRoomFile: (roomId: string, file: File) =>
    request<RoomFile>(`/api/rooms/${roomId}/files/upload?filename=${encodeURIComponent(file.name)}`, {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
    }),
  shareRoomOutput: (roomId: string, source: {
    invocation_id: string; path?: string; artifact_id?: string;
    revision_id?: string; expected_sha256?: string;
  }) => request<RoomFile>(`/api/rooms/${roomId}/files/from-output`, {
    method: "POST", body: JSON.stringify(source),
  }),
  downloadRoomFile: (roomId: string, file: RoomFile) =>
    downloadFile(`/api/rooms/${roomId}/files/${file.id}/raw`, file.name),

  // Sessions
  listSessions: (agentId: string) =>
    request<SessionInfo[]>(`/api/chat/${agentId}/sessions`),
  getSessionLearning: (agentId: string, sessionId: string) =>
    request<SessionLearning>(`/api/chat/${agentId}/sessions/${sessionId}/learning`),
  retrySessionClose: (agentId: string, sessionId: string) =>
    request<{ status: string }>(
      `/api/chat/${agentId}/sessions/${sessionId}/retry-close`,
      { method: "POST" },
    ),
  createSession: (agentId: string, title?: string) =>
    request<{ id: string; title: string; status: string; workspace_path?: string | null }>(
      `/api/chat/${agentId}/sessions`,
      { method: "POST", body: JSON.stringify({ title }) },
    ),
  getSessionMessages: (
    agentId: string,
    sessionId: string,
    limit = 100,
    beforeId?: string,
  ) =>
    request<{ messages: Message[]; has_more: boolean }>(
      `/api/chat/${agentId}/sessions/${sessionId}/messages?limit=${limit}` +
        (beforeId ? `&before_id=${encodeURIComponent(beforeId)}` : ""),
    ),
  deleteSession: (agentId: string, sessionId: string) =>
    request<{ deleted: boolean }>(
      `/api/chat/${agentId}/sessions/${sessionId}`,
      { method: "DELETE" },
    ),
  compactSession: (agentId: string, sessionId: string) =>
    request<{
      compacted: boolean;
      original_tokens: number;
      compacted_tokens: number;
      max_context_tokens: number;
      head_count: number;
      middle_count: number;
      tail_count: number;
      summary: string | null;
      error: string | null;
      context_breakdown?: {
        system_prompt: number;
        conversation: number;
        tools: number;
      } | null;
    }>(`/api/chat/${agentId}/compact`, {
      method: "POST",
      body: JSON.stringify({ session_id: sessionId }),
    }),
  // Latest measured context usage — the last completed run's snapshot.
  getSessionContext: (agentId: string, sessionId: string) =>
    request<{
      context: {
        run_id: string;
        context_tokens: number;
        max_context_tokens: number;
        compacted: boolean;
        breakdown: { system_prompt?: number; conversation?: number; tools?: number };
        as_of: string;
      } | null;
    }>(`/api/chat/${agentId}/sessions/${sessionId}/context`),

  // Notifications
  listNotifications: (unreadOnly = false, signal?: AbortSignal) =>
    request<Notification[]>(
      `/api/notifications${unreadOnly ? "?unread_only=true" : ""}`,
      { signal },
    ),
  // Cursor-paginated history: pass the oldest loaded item's created_at + id.
  listNotificationsPage: (
    opts: { before?: string; beforeId?: string; limit?: number; unreadOnly?: boolean } = {},
    signal?: AbortSignal,
  ) => {
    const params = new URLSearchParams();
    if (opts.unreadOnly) params.set("unread_only", "true");
    if (opts.before) params.set("before", opts.before);
    if (opts.beforeId) params.set("before_id", opts.beforeId);
    if (opts.limit != null) params.set("limit", String(opts.limit));
    const qs = params.toString();
    return request<Notification[]>(`/api/notifications${qs ? `?${qs}` : ""}`, { signal });
  },
  markNotificationRead: (id: string) =>
    request<{ updated: boolean }>(`/api/notifications/${id}/read`, {
      method: "POST",
    }),
  markAllNotificationsRead: () =>
    request<{ updated: boolean }>("/api/notifications/read-all", {
      method: "POST",
    }),
  // W9 — delivery state, prefs, frontend-driven emits
  reportDelivery: (
    notificationId: string,
    adapter: string,
    state: string,
    error?: string,
  ) =>
    request<{ recorded: boolean }>(
      `/api/notifications/${notificationId}/delivery`,
      {
        method: "POST",
        body: JSON.stringify({ adapter, state, error: error ?? null }),
      },
    ),
  failedDeliveries: () =>
    request<
      { notification: Notification; adapter: string; attempts: number }[]
    >("/api/notifications/deliveries/failed"),
  getNotificationPrefs: () =>
    request<NotificationPrefs>("/api/notifications/prefs"),
  putNotificationPrefs: (prefs: NotificationPrefsPatch) =>
    request<NotificationPrefs>("/api/notifications/prefs", {
      method: "PUT",
      body: JSON.stringify(prefs),
    }),
  emitNotification: (data: {
    notification_type: string;
    title: string;
    message: string;
    severity?: string;
    action_path?: string | null;
    entity_id?: string | null;
    entity_type?: string | null;
    event_id?: string | null;
  }) =>
    request<Notification>("/api/notifications/emit", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  // W9 — SSE fan-out; one event per committed notification row.
  // `onConnected` fires once the hello frame arrives (stream is truly
  // healthy — not merely the fetch starting); `onInboxChanged` fires for
  // server-side invalidation markers (read-state changes).
  streamNotifications: async function* (
    signal?: AbortSignal,
    onConnected?: () => void,
    onInboxChanged?: () => void,
  ): AsyncGenerator<Notification> {
    let helloSeen = false; // hello fires once per stream attempt
    for await (const payload of streamSseFrames("/api/notifications/stream", signal)) {
      // Callbacks outside the parser's JSON catch — a throwing handler must
      // not be swallowed as a bad frame.
      if (payload?.type === "hello") {
        if (!helloSeen) {
          helloSeen = true;
          onConnected?.();
        }
      } else if (payload?.type === "inbox_changed") {
        onInboxChanged?.();
      } else if (payload?.type === "notification" && payload.notification) {
        yield payload.notification as Notification;
      }
    }
  },

  // Transient session-activity frames for one agent (close-time learning).
  streamSessionActivity: async function* (
    agentId: string,
    signal?: AbortSignal,
  ): AsyncGenerator<SessionActivityEvent> {
    for await (const payload of streamSseFrames(
      `/api/chat/${agentId}/session-activity/stream`,
      signal,
    )) {
      if (payload?.type === "session_activity") {
        yield payload as SessionActivityEvent;
      }
    }
  },

  // Data migration
  importBackup: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    form.append("mode", "merge");
    return uploadJson<{ status: string }>("/api/data/import", form);
  },
  deleteAllData: () =>
    request<{ status: string; requires_relogin: boolean }>(
      "/api/data/delete-all",
      {
        method: "POST",
        body: JSON.stringify({ confirmation: "DELETE ALL DATA" }),
      },
    ),

  // Providers
  listProviders: (scope?: "model" | "search" | "speech" | "all") =>
    request<Provider[]>(`/api/providers${scope ? `?scope=${scope}` : ""}`),
  createProvider: (
    data: Partial<Provider> & {
      api_key?: string;
      credentials?: Record<string, string>;
    },
  ) =>
    request<Provider>("/api/providers", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  updateProvider: (
    id: string,
    data: Partial<Provider> & {
      api_key?: string;
      remove_api_key?: boolean;
      credentials?: Record<string, string>;
    },
  ) =>
    request<Provider>(`/api/providers/${id}`, {
      method: "PUT",
      body: JSON.stringify(data),
    }),
  deleteProvider: (id: string) =>
    request<{ status: string }>(`/api/providers/${id}`, { method: "DELETE" }),
  testSearchProvider: (id: string) =>
    request<{ ok: boolean; error: string | null }>(`/api/providers/${id}/test-search`, {
      method: "POST",
      body: JSON.stringify({ consent: true }),
    }),
  /** Real 1-token probe against the provider (D40) — validates the
   * credential + model routing; every probe lands on the model-call ledger. */
  validateProviderModel: (id: string, modelName?: string) =>
    request<{ valid: boolean; error?: string; probed_model?: string }>(
      `/api/providers/${id}/validate`,
      {
        method: "POST",
        body: JSON.stringify(modelName ? { model_name: modelName } : {}),
      },
    ),
  listModels: (id: string) =>
    request<ProviderModelsResponse>(`/api/providers/${id}/models`),
  refreshProviderModels: (id: string) =>
    request<{ scheduled: boolean }>(`/api/providers/${id}/models/refresh`, {
      method: "POST",
    }),
  addCustomModel: (id: string, modelName: string) =>
    request<{ custom_models: string[] }>(`/api/providers/${id}/models`, {
      method: "POST",
      body: JSON.stringify({ model_name: modelName }),
    }),
  removeCustomModel: (id: string, modelName: string) =>
    request<{ custom_models: string[] }>(
      `/api/providers/${id}/models/${encodeURIComponent(modelName)}`,
      {
        method: "DELETE",
      },
    ),
  listCatalogModels: (id: string, catalogProvider?: string) =>
    request<{
      catalog_provider_id: string | null;
      providers: { id: string; name: string; models: number }[];
      models: {
        id: string;
        name: string;
        context_window_tokens: number | null;
        supports_thinking?: boolean | null;
        supports_vision?: boolean | null;
        output_modalities?: string[] | null;
      }[];
    }>(
      `/api/providers/${id}/catalog-models${catalogProvider ? `?catalog_provider=${encodeURIComponent(catalogProvider)}` : ""}`,
    ),
  setModelMetadata: (
    id: string,
    modelName: string,
    body: {
      fields?: Record<string, unknown>;
      catalog_provider_id?: string;
      catalog_model_id?: string;
      clear_catalog_mapping?: boolean;
    },
  ) =>
    request<{ resolved: Record<string, unknown>; revision: number }>(
      `/api/providers/${id}/models/${encodeURIComponent(modelName)}/metadata`,
      { method: "PUT", body: JSON.stringify(body) },
    ),

  // Approvals
  listApprovals: (status = "pending") =>
    request<Approval[]>(`/api/approvals?status=${status}`),
  getApproval: (id: string) =>
    request<Approval>(`/api/approvals/${id}`),
  approveCall: (
    id: string,
    remember = false,
    rememberScope: "exact" | "same_verb" | "pattern" | "capability" = "exact",
    rememberPattern?: string,
  ) =>
    request<{ status: string }>(`/api/approvals/${id}/approve`, {
      method: "POST",
      body: JSON.stringify({
        remember,
        remember_scope: rememberScope,
        remember_pattern: rememberPattern,
      }),
    }),
  rejectCall: (id: string) =>
    request<{ status: string }>(`/api/approvals/${id}/reject`, {
      method: "POST",
    }),

  // Elicitation
  listElicitations: () =>
    request<PendingElicitation[]>("/api/elicitation"),
  respondToElicitation: (id: string, response: string) =>
    request<{ status: string }>(`/api/elicitation/${id}/respond`, {
      method: "POST",
      body: JSON.stringify({ response }),
    }),

  // Skills Studio (W6) — scoped, revisioned, DB-backed library.
  listSkills: (view = "all", agentId?: string, q?: string) => {
    const params = new URLSearchParams({ view });
    if (agentId) params.set("agent_id", agentId);
    if (q) params.set("q", q);
    return request<{ skills: SkillInfo[]; count: number }>(
      `/api/skills?${params.toString()}`,
    );
  },
  effectiveSkills: (agentId: string) =>
    request<{ agent_id: string; skills: EffectiveSkill[] }>(
      `/api/skills/effective?agent_id=${agentId}`,
    ),
  skillDetail: (id: string) => request<SkillDetail>(`/api/skills/${id}`),
  skillFiles: (id: string, revision?: number) =>
    request<{ files: { path: string; size: number; mime: string }[] }>(
      `/api/skills/${id}/files${revision != null ? `?revision=${revision}` : ""}`,
    ),
  validateSkill: (id: string) =>
    request<{
      errors: string[];
      warnings: string[];
      stats: Record<string, number>;
    }>(`/api/skills/${id}/validate`),
  createSkillDraft: (body: {
    name: string;
    agent_id?: string;
    launch_session?: boolean;
  }) =>
    request<{
      id: string;
      name: string;
      status: string;
      session_id: string | null;
    }>("/api/skills/drafts", { method: "POST", body: JSON.stringify(body) }),
  deleteSkill: (id: string) =>
    request<{ deleted: boolean; id: string }>(`/api/skills/${id}`, {
      method: "DELETE",
    }),
  publishSkill: (
    id: string,
    body: {
      scope: "global" | "agent-local";
      owner_agent_id?: string;
      availability?: "all" | "selected";
      agent_ids?: string[];
      change_summary?: string;
    },
  ) =>
    request<{ published: boolean; revision: number; id: string }>(
      `/api/skills/${id}/publish`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  promoteSkill: (
    id: string,
    body: {
      availability?: "all" | "selected";
      agent_ids?: string[];
      change_summary?: string;
    } = {},
  ) =>
    request<{ promoted: boolean; revision: number }>(
      `/api/skills/${id}/promote`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  duplicateSkill: (
    id: string,
    body: { owner_agent_id?: string; new_name?: string },
  ) =>
    request<{ id: string; name: string; status: string }>(
      `/api/skills/${id}/duplicate`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  restoreSkill: (id: string, revision_number: number) =>
    request<{ restored: boolean; revision: number }>(
      `/api/skills/${id}/restore`,
      { method: "POST", body: JSON.stringify({ revision_number }) },
    ),
  setSkillStatus: (id: string, status: "published" | "disabled" | "archived") =>
    request<{ id: string; status: string }>(`/api/skills/${id}/status`, {
      method: "POST",
      body: JSON.stringify({ status }),
    }),
  exportSkill: (id: string, revision?: number): Promise<string> =>
    fetchBlob(
      `/api/skills/${id}/export${revision != null ? `?revision=${revision}` : ""}`,
    ),
  importSkillZip: (
    file: File,
    opts: { owner_agent_id?: string; paths?: string[] } = {},
  ): Promise<SkillImportResult> => {
    const formData = new FormData();
    formData.append("file", file);
    if (opts.owner_agent_id)
      formData.append("owner_agent_id", opts.owner_agent_id);
    if (opts.paths) formData.append("paths", JSON.stringify(opts.paths));
    return uploadJson<SkillImportResult>("/api/skills/import", formData);
  },
  importSkillUrl: (body: {
    url: string;
    owner_agent_id?: string;
    paths?: string[];
  }) =>
    request<SkillImportResult>("/api/skills/import-url", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // Skill resource previews — same payload shape as workspace previews,
  // rooted at the skill's revision/draft/live dir. `revision` selects a
  // specific SkillRevision's bytes.
  previewSkillResource: (id: string, opts: PreviewSource = {}) =>
    request<PreviewPayload>(`/api/skills/${id}/preview?${sourceQuery(opts)}`),
  fetchSkillBlob: (id: string, opts: PreviewSource = {}): Promise<string> =>
    fetchBlob(`/api/skills/${id}/raw?${sourceQuery(opts)}`),
  fetchSkillPdfPage: (
    id: string,
    page: number,
    opts: PreviewSource = {},
  ): Promise<string> =>
    fetchBlob(`/api/skills/${id}/pdf-page?page=${page}&${sourceQuery(opts)}`),

  // Scheduler — heartbeat
  listHeartbeats: () => request<HeartbeatStatus[]>("/api/scheduler/heartbeat"),
  updateHeartbeat: (agentId: string, data: Partial<HeartbeatConfig>) =>
    request<{ agent_id: string; version: number; heartbeat: HeartbeatConfig }>(
      `/api/scheduler/heartbeat/${agentId}`,
      { method: "PUT", body: JSON.stringify(data) },
    ),
  fireHeartbeat: (agentId: string) =>
    request<{
      run_id: string;
      session_id: string;
      status: string;
      cost: number;
      error: string | null;
    }>(`/api/scheduler/heartbeat/${agentId}/fire`, { method: "POST" }),
  listSchedulerAlerts: () => request<SchedulerAlert[]>("/api/scheduler/alerts"),
  clearSchedulerAlert: (agentId: string) =>
    request<{ agent_id: string; cleared: boolean }>(
      `/api/scheduler/alerts/${agentId}/clear`,
      { method: "POST" },
    ),

  // Schedules (v0.2 W8)
  listSchedules: (archived = false) =>
    request<Schedule[]>(`/api/schedules${archived ? "?archived=true" : ""}`),
  getSchedule: (id: string) => request<Schedule>(`/api/schedules/${id}`),
  createSchedule: (data: SchedulePayload) =>
    request<Schedule>("/api/schedules", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  updateSchedule: (id: string, data: SchedulePayload) =>
    request<Schedule>(`/api/schedules/${id}`, {
      method: "PUT",
      body: JSON.stringify(data),
    }),
  pauseSchedule: (id: string) =>
    request<{ id: string; enabled: boolean }>(`/api/schedules/${id}/pause`, {
      method: "POST",
    }),
  resumeSchedule: (id: string) =>
    request<Schedule>(`/api/schedules/${id}/resume`, { method: "POST" }),
  duplicateSchedule: (id: string) =>
    request<Schedule>(`/api/schedules/${id}/duplicate`, { method: "POST" }),
  deleteSchedule: (id: string, hard = false) =>
    request<{ id: string; archived?: boolean; deleted?: boolean }>(
      `/api/schedules/${id}${hard ? "?hard=true" : ""}`,
      { method: "DELETE" },
    ),
  unarchiveSchedule: (id: string) =>
    request<Schedule>(`/api/schedules/${id}/unarchive`, { method: "POST" }),
  runScheduleNow: (id: string) =>
    request<{ run_id: string | null; status: string; error: string | null }>(
      `/api/schedules/${id}/run-now`,
      { method: "POST" },
    ),
  previewSchedule: (trigger: ScheduleTrigger, count = 5) =>
    request<{ timezone: string; occurrences: string[] }>(
      "/api/schedules/preview",
      { method: "POST", body: JSON.stringify({ trigger, count }) },
    ),
  listScheduleOccurrences: (id: string, limit = 50, offset = 0) =>
    request<{ occurrences: ScheduleOccurrence[]; total: number }>(
      `/api/schedules/${id}/occurrences?limit=${limit}&offset=${offset}`,
    ),
  redeliverScheduleOccurrence: (occurrenceId: string) =>
    request<ScheduleOccurrence>(
      `/api/schedules/occurrences/${occurrenceId}/redeliver`,
      { method: "POST" },
    ),

  // MCP servers
  listMcpServers: () => request<McpServerInfo[]>("/api/mcp/servers"),
  createMcpServer: (data: {
    name: string;
    transport: string;
    command?: string;
    args?: string[];
    url?: string;
    headers?: Record<string, string>;
    env_template?: Record<string, string>;
    tool_filter?: string[];
    enabled?: boolean;
    auth?: "none" | "api_key" | "oauth";
  }) =>
    request<{ id: string; name: string; connected: boolean }>(
      "/api/mcp/servers",
      {
        method: "POST",
        body: JSON.stringify(data),
      },
    ),
  deleteMcpServer: (id: string) =>
    request<{ id: string; deleted: boolean }>(`/api/mcp/servers/${id}`, {
      method: "DELETE",
    }),
  updateMcpTool: (serverId: string, toolId: string, body: { require_approval: boolean }) =>
    request<{ id: string; capability_name: string; require_approval: boolean }>(
      `/api/mcp/servers/${serverId}/tools/${toolId}`,
      { method: "PATCH", body: JSON.stringify(body) },
    ),
  listMcpServerTools: (id: string) =>
    request<McpToolInfo[]>(`/api/mcp/servers/${id}/tools`),
  getMcpServerBlastRadius: (id: string) =>
    request<{ agent_id: string; agent_name: string; capabilities: string[] }[]>(
      `/api/mcp/servers/${id}/agents`,
    ),
  connectMcpServer: (id: string) =>
    request<{ id: string; connected: boolean }>(
      `/api/mcp/servers/${id}/connect`,
      {
        method: "POST",
      },
    ),
  updateMcpServer: (
    id: string,
    data: {
      require_approval?: boolean;
      enabled?: boolean;
      tool_filter?: string[] | null;
      auth?: "none" | "api_key" | "oauth";
      url?: string;
      args?: string[];
    },
  ) =>
    request<{
      id: string;
      require_approval: boolean;
      enabled: boolean;
      tool_filter: string[] | null;
      connected: boolean;
    }>(`/api/mcp/servers/${id}`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),
  storeMcpCredential: (
    serverId: string,
    data: {
      credential_type: string;
      value: string | Record<string, unknown>;
      label?: string;
    },
  ) =>
    request<{
      id: string;
      credential_type: string;
      label: string | null;
      connected: boolean;
    }>(`/api/mcp/servers/${serverId}/credentials`, {
      method: "POST",
      body: JSON.stringify(data),
    }),
  listMcpCredentials: (serverId: string) =>
    request<
      {
        id: string;
        credential_type: string;
        label: string | null;
        created_at: string;
      }[]
    >(`/api/mcp/servers/${serverId}/credentials`),
  deleteMcpCredential: (serverId: string, credentialId: string) =>
    request<{ deleted: boolean }>(
      `/api/mcp/servers/${serverId}/credentials/${credentialId}`,
      { method: "DELETE" },
    ),
  startMcpOAuth: (serverId: string) =>
    request<{ authorize_url: string }>(
      `/api/mcp/servers/${serverId}/oauth/start`,
      { method: "POST" },
    ),
  getMcpOAuthStatus: (serverId: string) =>
    request<{ status: string; authorize_url?: string; error?: string }>(
      `/api/mcp/servers/${serverId}/oauth/status`,
    ),

  // MCP catalog (marketplace)
  listMcpCatalog: (category?: string, q?: string) => {
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (q) params.set("q", q);
    const qs = params.toString();
    return request<McpCatalogEntry[]>(`/api/mcp/catalog${qs ? "?" + qs : ""}`);
  },
  listMcpCatalogCategories: () =>
    request<{ name: string; count: number }[]>("/api/mcp/catalog/categories"),
  installFromCatalog: (name: string, options?: { api_key?: string }) =>
    request<{
      id: string;
      name: string;
      connected: boolean;
      auth_type: string;
      message: string | null;
    }>("/api/mcp/catalog/install", {
      method: "POST",
      body: JSON.stringify({ name, enabled: true, ...options }),
    }),

  // Channels (external messaging — Telegram, Discord, Zalo, ...)
  listChannels: () => request<ChannelInfo[]>("/api/channels"),
  // Transient lifecycle frames — connection state fan-out; GET /api/channels
  // stays the authoritative projection. `hello` marks each (re)subscription so
  // callers can resync the snapshot without missing the gap.
  streamChannelLifecycle: async function* (
    signal?: AbortSignal,
  ): AsyncGenerator<ChannelLifecycleEvent | { type: "hello" }> {
    for await (const payload of streamSseFrames("/api/channels/stream", signal)) {
      if (payload?.type === "channel_lifecycle" || payload?.type === "hello") {
        yield payload as ChannelLifecycleEvent | { type: "hello" };
      }
    }
  },
  createChannel: (data: {
    platform: string;
    agent_id: string;
    bot_token: string;
    app_token?: string;
    webhook_secret?: string;
    mode?: string;
    allowed_chat_ids?: string[] | null;
  }) =>
    request<ChannelInfo>("/api/channels", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  updateChannel: (
    id: string,
    data: {
      bot_token?: string;
      app_token?: string;
      remove_bot_token?: boolean;
      remove_app_token?: boolean;
      webhook_secret?: string;
      remove_webhook_secret?: boolean;
      enabled?: boolean;
      mode?: string;
      agent_id?: string;
      allowed_chat_ids?: string[] | null;
      approval_policy?: string;
    },
  ) =>
    request<ChannelInfo>(`/api/channels/${id}`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),
  deleteChannel: (id: string) =>
    request<{ status: string }>(`/api/channels/${id}`, { method: "DELETE" }),
  listChannelChats: (id: string) =>
    request<{ chats: ChannelChat[] }>(`/api/channels/${id}/chats`),
  testChannel: (id: string, chat_id: string) =>
    request<{ success: boolean; error: string | null }>(
      `/api/channels/${id}/test`,
      {
        method: "POST",
        body: JSON.stringify({ chat_id }),
      },
    ),

  // Observability (Ticket 09)
  listRuns: (params?: RunFilters) => {
    const q = _runsQs(params).toString();
    return request<RunSummary[]>(`/api/runs${q ? `?${q}` : ""}`);
  },
  exportRunsXlsx: (params?: RunFilters) => {
    const q = _runsQs(params).toString();
    return downloadFile(
      `/api/runs/export.xlsx${q ? `?${q}` : ""}`,
      "caberos-traces.xlsx",
    );
  },
  getRunDetail: (runId: string) => request<RunDetail>(`/api/runs/${runId}`),
  getLifecycleSpend: (params?: { agent_id?: string; since?: string; until?: string }) => {
    const qs = new URLSearchParams();
    for (const key of ["agent_id", "since", "until"] as const) {
      const v = params?.[key];
      if (v) qs.set(key, v);
    }
    const q = qs.toString();
    return request<LifecycleSpend>(`/api/runs/lifecycle-spend${q ? `?${q}` : ""}`);
  },
  listAudit: (params?: {
    agent_id?: string;
    capability_name?: string;
    allowed?: boolean;
    run_id?: string;
    outcome?: string;
    call_id?: string;
    sub_agent_id?: string;
    since?: string;
    until?: string;
    limit?: number;
    offset?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params?.agent_id) qs.set("agent_id", params.agent_id);
    if (params?.capability_name)
      qs.set("capability_name", params.capability_name);
    if (params?.allowed !== undefined)
      qs.set("allowed", String(params.allowed));
    if (params?.run_id) qs.set("run_id", params.run_id);
    if (params?.outcome) qs.set("outcome", params.outcome);
    if (params?.call_id) qs.set("call_id", params.call_id);
    if (params?.sub_agent_id) qs.set("sub_agent_id", params.sub_agent_id);
    if (params?.since) qs.set("since", params.since);
    if (params?.until) qs.set("until", params.until);
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.offset) qs.set("offset", String(params.offset));
    const q = qs.toString();
    return request<AuditOut[]>(`/api/audit${q ? `?${q}` : ""}`);
  },
  getSpend: (days = 1, agentId?: string) => {
    const qs = new URLSearchParams({ days: String(days) });
    if (agentId) qs.set("agent_id", agentId);
    return request<SpendSummary>(`/api/spend?${qs.toString()}`);
  },
  getPlatformSpend: (
    params: {
      days?: number;
      agent_id?: string;
      provider_id?: string;
      model?: string;
      purpose?: string;
      kind?: string;
      until?: string;
    } = {},
  ) => {
    const qs = new URLSearchParams({ scope: "platform" });
    if (params.days !== undefined) qs.set("days", String(params.days));
    if (params.agent_id) qs.set("agent_id", params.agent_id);
    if (params.provider_id) qs.set("provider_id", params.provider_id);
    if (params.model) qs.set("model", params.model);
    if (params.purpose) qs.set("purpose", params.purpose);
    if (params.kind) qs.set("kind", params.kind);
    if (params.until) qs.set("until", params.until);
    return request<PlatformSpendSummary>(`/api/spend?${qs.toString()}`);
  },
  listOperatorAudit: (limit = 50, offset = 0) =>
    request<OperatorAuditOut[]>(
      `/api/operator-audit?limit=${limit}&offset=${offset}`,
    ),
  getHealth: () => request<HealthStatus>("/api/health"),
  getDashboardStats: (days = 7) =>
    request<DashboardStats>(
      `/api/stats?days=${days}&tz=${encodeURIComponent(_operatorTz())}`,
    ),
  exportStatsXlsx: (days = 7) =>
    downloadFile(
      `/api/stats/export.xlsx?days=${days}&tz=${encodeURIComponent(_operatorTz())}`,
      "caberos-observability.xlsx",
    ),

  // Global settings
  getHitlTimeout: () =>
    request<{ hitl_timeout: number; pinned: boolean }>(
      "/api/settings/hitl-timeout",
    ),
  updateHitlTimeout: (seconds: number) =>
    request<{ hitl_timeout: number; pinned: boolean }>(
      "/api/settings/hitl-timeout",
      { method: "PUT", body: JSON.stringify({ hitl_timeout: seconds }) },
    ),

  // --- Global tool bindings (W5) ---
  listToolBindings: () =>
    request<{ tools: ToolBindingInfo[] }>("/api/settings/tools"),
  updateToolBinding: (
    key: string,
    body: {
      provider_id?: string | null;
      model?: string | null;
      options?: Record<string, unknown>;
      expected_revision?: number | null;
    },
  ) =>
    request<ToolBindingInfo>(`/api/settings/tools/${key}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  resetToolBinding: (key: string) =>
    request<ToolBindingInfo>(`/api/settings/tools/${key}`, { method: "DELETE" }),

  // --- Browser (W4) ---
  getBrowserSettings: () =>
    request<{
      binary_override: string;
      override_source: "env" | "persisted" | "none";
      resolved_binary: string | null;
      detected: { name: string; path: string }[];
      runtime: BrowserRuntimeInfo;
    }>("/api/settings/browser"),
  updateBrowserSettings: (binaryOverride: string) =>
    request<{
      binary_override: string;
      override_source: "env" | "persisted" | "none";
      resolved_binary: string | null;
      detected: { name: string; path: string }[];
      runtime: BrowserRuntimeInfo;
    }>("/api/settings/browser", {
      method: "PUT",
      body: JSON.stringify({ binary_override: binaryOverride }),
    }),
  getBrowserIdleTimeout: () =>
    request<{ browser_idle_timeout_seconds: number; pinned: boolean }>(
      "/api/settings/browser-idle-timeout",
    ),
  updateBrowserIdleTimeout: (seconds: number) =>
    request<{ browser_idle_timeout_seconds: number; pinned: boolean }>(
      "/api/settings/browser-idle-timeout",
      {
        method: "PUT",
        body: JSON.stringify({ browser_idle_timeout_seconds: seconds }),
      },
    ),
  getNetworkSettings: () =>
    request<{ web_private_allowlist: string[]; pinned: boolean }>(
      "/api/settings/network",
    ),
  updateNetworkSettings: (allowlist: string[]) =>
    request<{ web_private_allowlist: string[]; pinned: boolean }>(
      "/api/settings/network",
      { method: "PUT", body: JSON.stringify({ web_private_allowlist: allowlist }) },
    ),
  installBrowserRuntime: () =>
    request<{
      status: string;
      version?: string;
      binary?: string;
      detail?: string;
    }>("/api/browser/runtime/install", { method: "POST" }),
  removeBrowserRuntime: () =>
    request<{ status: string }>("/api/browser/runtime", { method: "DELETE" }),
  openBrowserTestWindow: () =>
    request<{ status: string; binary: string; auto_close_seconds: number }>(
      "/api/browser/runtime/test-window",
      { method: "POST" },
    ),
  listBrowserProfiles: () =>
    request<
      {
        id: string;
        name: string;
        allowed_domains: string[];
        description: string | null;
      }[]
    >("/api/browser/profiles"),
  createBrowserProfile: (
    name: string,
    allowedDomains: string[],
    description?: string,
  ) =>
    request<{ id: string }>("/api/browser/profiles", {
      method: "POST",
      body: JSON.stringify({
        name,
        allowed_domains: allowedDomains,
        description: description || null,
      }),
    }),
  deleteBrowserProfile: (id: string) =>
    request<{ deleted: string }>(`/api/browser/profiles/${id}`, {
      method: "DELETE",
    }),

  // Desktop control (W7) — run-bound ownership for the indicator.
  desktopStatus: () => request<DesktopStatus>("/api/desktop/status"),

  // Optional tools & runtimes (W11) — readiness reads only.
  getDependencies: () =>
    request<{ dependencies: RuntimeDependency[] }>("/api/dependencies"),
  createDependencyPlan: (dependencyIds: string[]) =>
    request<InstallPlan>(`/api/dependencies/plan`, {
      method: "POST",
      body: JSON.stringify({ dependency_ids: dependencyIds }),
    }),
  startDependencyInstall: (planId: string, consent: boolean) =>
    request<InstallJob>(`/api/dependencies/install`, {
      method: "POST",
      body: JSON.stringify({ plan_id: planId, consent }),
    }),
  getDependencyJob: (jobId: string) =>
    request<InstallJob>(`/api/dependencies/jobs/${jobId}`),
  cancelDependencyJob: (jobId: string) =>
    request<InstallJob>(`/api/dependencies/jobs/${jobId}/cancel`, {
      method: "POST",
    }),
  listDependencyJobs: (signal?: AbortSignal) =>
    request<{ jobs: InstallJob[] }>(`/api/dependencies/jobs`, { signal }),
  recheckDependencies: () =>
    request<{ dependencies: RuntimeDependency[] }>(
      "/api/dependencies/recheck",
      { method: "POST" },
    ),
};

/** PreviewBackend implementations — one per content root. */
export function roomFileBackend(roomId: string, fileId: string): PreviewBackend {
  const root = `/api/rooms/${roomId}/files/${fileId}`;
  return {
    preview: () => request<PreviewPayload>(`${root}/preview`),
    blob: () => fetchBlob(`${root}/raw`),
    pdfPage: (page) => fetchBlob(`${root}/pdf-page/${page}`),
    exportDeckPptx: (_source, filename, sha256) =>
      downloadFile(`${root}/deck-export.pptx?expected_sha256=${encodeURIComponent(sha256)}`, filename),
    deckExportPlan: (_source, sha256) =>
      request(`${root}/deck-export-plan?expected_sha256=${encodeURIComponent(sha256)}`),
    exportDeckWithFallback: (_source, filename, sha256, planHash) =>
      downloadFile(
        `${root}/deck-export.pptx?expected_sha256=${encodeURIComponent(sha256)}&allow_fallback=true&expected_plan=${encodeURIComponent(planHash)}`,
        filename,
      ),
    exportDeckPdf: (_source, filename, sha256) =>
      downloadFile(`${root}/deck-export.pdf?expected_sha256=${encodeURIComponent(sha256)}`, filename),
  };
}

export function workspaceBackend(
  agentId: string,
  sessionId?: string,
): PreviewBackend {
  const pin = (s: PreviewSource): PreviewSource => ({ sessionId, ...s });
  return {
    preview: (source) => api.previewFile(agentId, pin(source)),
    blob: (source) => api.fetchFileBlob(agentId, pin(source)),
    pdfPage: (page, source) => api.fetchPdfPage(agentId, page, pin(source)),
    exportDeckPptx: (source, filename, sha256) => api.exportDeckPptx(agentId, pin(source), filename, sha256),
    deckExportPlan: (source, sha) => request(`/api/agents/${agentId}/workspace/deck-export-plan?${sourceQuery(pin(source))}&expected_sha256=${encodeURIComponent(sha)}`),
    exportDeckWithFallback: (source, filename, sha, planHash) => downloadFile(
      `/api/agents/${agentId}/workspace/deck-export.pptx?${sourceQuery(pin(source))}&expected_sha256=${encodeURIComponent(sha)}&allow_fallback=true&expected_plan=${encodeURIComponent(planHash)}`, filename,
    ),
    exportDeckPdf: (source, filename, sha) => downloadFile(
      `/api/agents/${agentId}/workspace/deck-export.pdf?${sourceQuery(pin(source))}&expected_sha256=${encodeURIComponent(sha)}`, filename,
    ),
  };
}

export function skillBackend(
  skillId: string,
  revision?: number,
): PreviewBackend {
  return {
    preview: (source) =>
      api.previewSkillResource(skillId, { ...source, revision }),
    blob: (source) => api.fetchSkillBlob(skillId, { ...source, revision }),
    pdfPage: (page, source) =>
      api.fetchSkillPdfPage(skillId, page, { ...source, revision }),
  };
}

// --- speech (W10 operator actions) ---

export interface SpeechOpStatus {
  ready: boolean;
  configured: boolean;
  adapter: boolean;
  provider: string | null;
  provider_type: string | null;
  model: string;
  reason: string;
}

export interface SpeechStatus {
  stt: SpeechOpStatus;
  tts: SpeechOpStatus;
}

let _speechStatus: Promise<SpeechStatus> | null = null;

/** Cached per page-view — status changes when the operator edits Tools. */
export function getSpeechStatus(): Promise<SpeechStatus> {
  if (!_speechStatus) {
    _speechStatus = request<SpeechStatus>("/api/speech/status");
    _speechStatus.catch(() => {
      _speechStatus = null;
    });
  }
  return _speechStatus;
}

/** Read-aloud synthesis for a persisted assistant message → audio bytes. */
export function synthesizeSpeech(messageId: string): Promise<Blob> {
  return requestBlob("/api/speech/synthesize", {
    method: "POST",
    body: JSON.stringify({ message_id: messageId }),
  });
}

/** Dictation transcription — recorded blob → transcript. */
export async function transcribeAudio(
  file: Blob,
  filename = "recording.webm",
): Promise<{
  request_id: string;
  transcript: string;
  provider: string | null;
  model: string;
  audio_seconds: number | null;
}> {
  const form = new FormData();
  form.append("file", file, filename);
  return uploadJson("/api/speech/transcribe", form);
}
