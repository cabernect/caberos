// TypeScript types matching backend Pydantic models

export interface Operator {
  id: string;
  username: string;
  must_change_password: boolean;
}

export interface Provider {
  id: string;
  name: string;
  type: string;
  scope?: "model" | "search";
  has_key: boolean;
  base_url: string | null;
  org_id: string | null;
  extra_params: Record<string, unknown>;
  custom_models: string[];
  /** Names of configured extra credentials (azure api_version, bedrock
   *  aws_*). Values never leave the encrypted backend blob. */
  credential_fields: string[];
}

export interface ModelProvenance {
  value?: unknown;
  source?: "models_dev" | "provider" | "user_override" | "unknown" | string;
  as_of?: string | null;
  confidence?:
    | "catalog_documented"
    | "provider_reported"
    | "user_declared"
    | "unknown"
    | string;
}

export interface ModelInfo {
  /** Exact request identifier — always forwarded to the provider as-is. */
  id: string;
  /** Legacy display label — same as id; friendly labels use display_name. */
  name: string;
  /** Friendly display label from the catalog (additive, W11). */
  display_name?: string | null;
  supports_vision?: boolean;
  supports_thinking?: boolean;
  thinking_efforts?: string[];
  max_context_tokens?: number | null;
  context_window_tokens?: number | null;
  max_output_tokens?: number | null;
  availability?: "available" | "unavailable" | "unknown" | null;
  lifecycle?: string | null;
  provenance?: Record<string, ModelProvenance> | null;
  pricing?: Record<string, unknown> | null;
  revision?: number | null;
  snapshot_revision?: string | null;
  discovery_error?: string | null;
  stale?: boolean | null;
  last_confirmed_at?: string | null;
  /** Declared catalog identity for alias providers (azure deployment names,
   * bedrock inference profiles) — set via the metadata endpoint. */
  catalog_provider_id?: string | null;
  catalog_model_id?: string | null;
  catalog_mapping_explicit?: boolean;
  /** "chat" | "media" — consumer gate; discovery reports all model types. */
  model_kind?: "chat" | "media" | string | null;
  output_modalities?: string[] | null;
}

/** GET /api/providers/{id}/models response — additive fields optional so
 * older backends stay compatible. */
export interface ProviderModelsResponse {
  discovery: string;
  models: ModelInfo[];
  revision?: string;
  snapshot_revision?: string | null;
  fetched_at?: string | null;
  refresh_in_progress?: boolean;
}

/** GET /api/dependencies row (W11 readiness — no installers yet). */
export interface RuntimeDependency {
  id: string;
  label: string;
  status: "ready" | "missing" | "incompatible" | "error" | string;
  source: "override" | "system" | "managed" | "none" | string;
  version: string | null;
  executables: Record<string, string>;
  detail: string | null;
  unlocks: string;
  managed_recipe_available: boolean;
  guidance_url: string | null;
}

export interface Agent {
  id: string;
  name: string;
  enabled: boolean;
  model: string | null;
  provider_id: string | null;
  thinking_enabled?: boolean | null;
  thinking_effort?: string | null;
  soul: string;
  persona: string;
  task: string;
  capabilities?: CapabilityGrant[] | null;
  limits?: Limits;
  heartbeat?: HeartbeatConfig;
  compaction?: CompactionConfig;
  workspace?: string;
  /** Resolved absolute root — managed default or the configured external dir. */
  workspace_path?: string;
  workspace_is_managed?: boolean;
  sandbox_mode?: "strict" | "open";
  yolo_mode?: boolean;
}

export interface CapabilityGrant {
  name: string;
  enabled?: boolean;
  subject: "self" | "any" | "none";
  require_approval: boolean;
  always_loaded?: boolean | null;
}

export interface CapabilityInfo {
  name: string;
  kind: string;
  description: string;
  egress: boolean;
  require_approval: boolean;
  server_id: string | null;
  server_name: string | null;
}

export interface Limits {
  max_turns_per_run: number;
  max_cost_per_run: number;
  session_idle_timeout_min: number;
  max_context_tokens: number | null;
  core_max_tokens?: number;
}

export interface HeartbeatConfig {
  enabled: boolean;
  interval_minutes: number;
  task_prompt: string;
  max_cost_per_heartbeat: number;
  consecutive_failure_threshold: number;
}

export interface CompactionConfig {
  auto_compaction: boolean;
  threshold: number;
  protect_first_n: number;
  protect_last_n: number;
  tail_budget_fraction: number;
  prune_tool_results_over: number;
}

export interface AgentVersion {
  id: string;
  version_number: number;
  is_active: boolean;
  created_at: string;
}

export interface Skill {
  /** Governed Skill row id — null for loose file entries. */
  id: string | null;
  name: string;
  type: "directory" | "file";
  description: string;
  status?: string;
}

// W6 Skills Studio — DB-backed skill library.
export type SkillScope = "built-in" | "global" | "agent-local";
export type SkillStatus = "draft" | "published" | "disabled" | "archived";

export interface SkillInfo {
  id: string;
  name: string;
  description: string;
  scope: SkillScope;
  status: SkillStatus;
  owner_agent_id: string | null;
  owner_name: string | null;
  availability: "all" | "selected";
  assigned_agent_ids: string[];
  assigned_names: string[];
  current_revision: number | null;
  resource_count: number;
  builder_session_id: string | null;
  updated_at: string | null;
  activation_count: number;
  last_used_at: string | null;
}

export interface SkillRevisionInfo {
  id: string;
  revision_number: number;
  content_hash: string;
  change_summary: string | null;
  source_run_id: string | null;
  validation_result: { errors?: string[]; warnings?: string[] };
  is_current: boolean;
  created_at: string | null;
}

export interface SkillDetail extends SkillInfo {
  body: string;
  license: string;
  compatibility: string;
  allowed_tools: string;
  revisions: SkillRevisionInfo[];
  validation: {
    errors: string[];
    warnings: string[];
    stats: Record<string, number>;
  };
  usage: { run_id: string; status: string; created_at: string | null }[];
}

export interface EffectiveSkill {
  name: string;
  description: string;
  scope: SkillScope;
  skill_id: string | null;
  revision_id: string | null;
  pin: string;
  shadows: string[];
}

export interface SkillCandidate {
  path: string;
  dir_name: string;
  name: string;
  description: string;
}

export interface SkillImportResult {
  imported: { id: string; name: string }[];
  errors?: string[];
  candidates?: SkillCandidate[];
}

export interface WorkspaceEntry {
  name: string;
  type: "dir" | "file";
  size: number;
}

// --- File previews (W3) ---

export interface ArtifactMeta {
  id: string;
  format: string;
  tracking_status: string;
  current_path: string;
  current_revision_id: string | null;
  current_revision_number: number | null;
  revision_count: number;
  viewing_revision_id: string | null;
  viewing_revision_number: number | null;
  newer_exists: boolean;
}

export interface PreviewElement {
  type:
    | "heading"
    | "paragraph"
    | "list"
    | "table"
    | "image"
    | "chart"
    | "notes"
    | "page_break";
  text?: string;
  level?: number;
  style?: string;
  items?: string[];
  header?: string[];
  rows?: unknown[][];
  data_url?: string;
  categories?: string[];
  series?: { name: string; values: number[] }[];
}

export interface PreviewSlide {
  title: string | null;
  elements: PreviewElement[];
  truncated?: boolean;
}

export interface PreviewSheetCell {
  v: unknown;
  /** Compact style subset: b=bold, i=italic, sz=font size, c=font color,
   *  f=fill color, a=align, w=wrap, n=number format. */
  s?: {
    b?: boolean;
    i?: boolean;
    sz?: number;
    c?: string;
    f?: string;
    a?: string;
    w?: boolean;
    n?: string;
  };
}

export interface PreviewSheet {
  name: string;
  /** Styled cell grid (null = empty). Rows may be jagged — rstripped. */
  grid?: (PreviewSheetCell | null)[][];
  /** Legacy value-only rows — present on older payloads. */
  rows?: unknown[][];
  row_count: number;
  col_count?: number;
  merges?: string[];
  freeze?: string | null;
  col_widths?: Record<string, number>;
  features?: {
    tables?: string[];
    charts?: number;
    data_validations?: number;
    conditional_formats?: number;
  };
  truncated: boolean;
}

/** Canonical .deck.json presentation spec — one source for the in-app
 *  slide renderer and the native PPTX export (see backend deck_spec.py). */
export interface DeckEffect {
  type: "none" | "fade" | "rise" | "slide";
  duration_ms?: number;
}

export interface DeckBlock {
  id?: string;
  type: "heading" | "paragraph" | "bullets" | "table" | "image" | "divider" | string;
  text?: string;
  items?: string[];
  rows?: unknown[][];
  src?: string;
  alt?: string;
  /** two_content layout: 0/undefined = left column, 1 = right column. */
  column?: number;
  reveal?: boolean | "items";
  animation?: DeckEffect;
  chart_type?: "bar" | "line" | "pie";
  categories?: string[];
  series?: {name: string; values: number[]}[];
  [key: string]: unknown;
}

export interface DeckSlide {
  id: string;
  layout?: "title" | "content" | "two_content" | "section" | string;
  title?: string;
  blocks?: DeckBlock[];
  notes?: string;
  transition?: DeckEffect;
  [key: string]: unknown;
}

export interface DeckSpec {
  kind?: string;
  version?: number;
  title?: string;
  motion?: { transition?: DeckEffect; entrance?: DeckEffect };
  theme?: {
    background?: string;
    accent?: string;
    text?: string;
    font?: "sans" | "serif" | "mono" | string;
  };
  slides: DeckSlide[];
  /** Pinned image snapshots embedded at build time — `path` matches the
   *  image block's `src`; `data_uri` carries the exact revision bytes. */
  assets?: {
    path: string;
    mime?: string;
    bytes?: number;
    sha256?: string;
    data_uri?: string;
  }[];
  assets_truncated?: boolean;
}

export interface PreviewPayload {
  kind:
    | "markdown"
    | "code"
    | "text"
    | "json"
    | "table"
    | "image"
    | "pdf"
    | "document"
    | "slides"
    | "workbook"
    | "deck"
    | "html"
    | "media"
    | "unknown";
  size: number;
  name: string;
  path: string;
  /** Operator-only absolute path — the desktop shell uses it for
   *  open/reveal-in-finder. Always the live file, even for revision views. */
  absolute_path?: string;
  artifact: ArtifactMeta | null;
  /** Set when a stale path resolved to a uniquely-named file elsewhere in
   *  the workspace (the agent renamed/moved it after producing it). */
  moved_from?: string;
  content?: string;
  /** Static, sanitized document with an embedded restrictive CSP. */
  html_document?: string | null;
  truncated?: boolean;
  language?: string;
  valid?: boolean;
  header?: string[];
  rows?: unknown[][];
  total_rows?: number;
  mime?: string;
  svg?: boolean;
  page_count?: number;
  format?: string;
  /** Fidelity class per the preview contract — "approximate" marks an
   *  extracted-content view, never native Office layout. */
  mode?: "approximate" | "content" | "native" | "design";
  /** Stable limitation codes for approximate views (layout, fonts, effects…). */
  limitations?: string[];
  elements?: PreviewElement[];
  slides?: PreviewSlide[];
  slide_count?: number;
  /** PPTX canvas dims in EMU — lets the panel frame slides at their true aspect. */
  slide_width?: number;
  slide_height?: number;
  sheets?: PreviewSheet[];
  formulas_recalculated?: boolean;
  media?: "audio" | "video";
  too_large?: boolean;
  /** Canonical presentation source — present only for kind "deck"
   *  (.deck.json). The panel renders these slides directly; the same spec
   *  feeds the native PPTX export. */
  spec?: DeckSpec;
  /** Ephemeral-upload previews only — first PDF page as base64 PNG. */
  thumb_png?: string;
  error?: string;
  /** Preview implementation version — bumped when extraction semantics change. */
  preview_version?: string;
  /** Identity + hash of the exact bytes rendered: "revision" is pinned
   *  managed-revision bytes, "live_file" is a fresh workspace-file read,
   *  "room_file" is a frozen shared-room copy. */
  source?: {
    kind: "revision" | "live_file" | "room_file";
    artifact_id: string | null;
    revision_id: string | null;
    sha256: string;
  };
}

export interface ArtifactRevisionInfo {
  revision_id: string;
  revision_number: number;
  content_hash: string;
  byte_size: number;
  change_summary: string | null;
  created_by: string | null;
  created_at: string | null;
  source_run_id: string | null;
  source_message_id: string | null;
  base_revision_id: string | null;
  current: boolean;
}

export interface KnowledgeScope {
  id: string;
  name: string;
  document_count: number;
  chunk_count: number;
}

export interface KnowledgeStructure {
  sections: string[][];
  pages: number[];
  tables: string[];
  images: string[];
  sheets: string[];
}

export interface KnowledgeDocument {
  id: string;
  agent_id: string | null;
  source_path: string;
  storage_path: string;
  display_name: string;
  mime_type: string;
  content_hash: string;
  size_bytes: number;
  status: "pending" | "indexed" | "failed";
  error: string | null;
  indexed_at: string | null;
  chunk_count?: number;
  structure?: KnowledgeStructure;
}

export interface KnowledgeChunk {
  id: string;
  kind: "parent" | "child" | "chunk";
  parent_id: string | null;
  seq: number;
  heading_path: string[];
  page_number: number | null;
  source_location: string | null;
  block_type: string | null;
  token_count: number | null;
  has_children: boolean;
  preview: string;
  preview_truncated: boolean;
}

export interface KnowledgeChunksPage {
  document_id: string;
  corpus_version: string;
  status: KnowledgeDocument["status"];
  chunk_count: number;
  preview_chars: number;
  items: KnowledgeChunk[];
  next_cursor: string | null;
}

export interface KnowledgeSheetColumn {
  id: string;
  label: string;
  kind: string;
}

export interface KnowledgeSheet {
  id: string;
  name: string;
  sheet_index: number;
  row_count: number;
  columns: KnowledgeSheetColumn[];
  warnings: string[];
}

export interface KnowledgeRow {
  row_number: number;
  coord: string;
  cells: Record<string, unknown>;
}

export interface KnowledgeRowsPage {
  document_id: string;
  corpus_version: string;
  sheet: string;
  columns: KnowledgeSheetColumn[];
  items: KnowledgeRow[];
  next_cursor: string | null;
}

export interface KnowledgeResult {
  chunk_id: string;
  document_id: string;
  /** Owning scope — null = Shared knowledge. */
  agent_id?: string | null;
  text: string;
  source_path: string;
  storage_path: string;
  heading_path: string[];
  page_number: number | null;
  sheet_name: string | null;
  source_location: string | null;
}

export interface KnowledgeGeneration {
  id: string;
  revision: number;
  status: "building" | "active" | "superseded" | "failed";
  profile_revision: number;
  embedding_model: string | null;
  dimensions: number | null;
  adapter: string | null;
  stats: {
    embedded?: number;
    failed?: number;
    total?: number;
    reason?: string;
  };
  /** Spend attributed to this generation's vector set (index/ingest/repair calls). */
  cost?: number;
  tokens_in?: number;
  error: string | null;
  activated_at: string | null;
  created_at: string | null;
}

export interface KnowledgeEmbeddingResource {
  configured: boolean;
  id?: string;
  provider_id?: string;
  provider_name?: string | null;
  provider_type?: string | null;
  model_name?: string;
  dimensions?: number | null;
  status?: string;
  last_error?: string | null;
  last_validated_at?: string | null;
  egress_allowed?: boolean;
  provider_local?: boolean | null;
  hint?: string;
}

export interface KnowledgeIndexOverview {
  profile: { id: string; revision: number; config: Record<string, unknown> };
  embedding_resource: KnowledgeEmbeddingResource;
  active_generation: KnowledgeGeneration | null;
  building_generation: KnowledgeGeneration | null;
  documents: { pending: number };
  embedding_spend: { calls: number; tokens_in: number; cost: number };
}

export interface Citation {
  id: string;
  source_type?: "knowledge" | "web";
  chunk_id: string | null;
  document_id: string | null;
  source_path: string;
  storage_path: string;
  title?: string;
  heading_path: string[];
  page_number: number | null;
  sheet_name: string | null;
  source_location: string | null;
  excerpt: string;
  rank: number | null;
}

export interface Message {
  id: string;
  role:
    | "user"
    | "assistant"
    | "system"
    | "tool"
    | "tool_call"
    | "thinking"
    | "heartbeat";
  content: string;
  created_at: string;
  run_id: string;
  run_status?: string;
  trigger?: string;
  is_test?: boolean;
  channel_config_id?: string | null;
  actor_id?: string | null;
  event_id?: string | null;
  conversation_key?: string | null;
  reply_address?: Record<string, unknown> | null;
  tokens_in?: number;
  tokens_out?: number;
  cost?: number;
  subagent_id?: string | null;
  attachments?: string | null;
  citations?: Citation[];
}

export interface MemoryEntry {
  id: string;
  contact_id: string | null;
  key: string;
  value: string;
  tags: string[];
  source_refs: string[];
  run_id: string | null;
  revoked_at: string | null;
  revision: number;
  corrected_by: string | null;
  corrected_at: string | null;
  created_at: string;
  /** Sessions whose user messages cite this entry — not exclusive ownership. */
  cited_session_ids?: string[];
}

export interface SessionLearningContribution {
  id: string;
  key: string;
  value: string;
  value_truncated: boolean;
  tags: string[];
  revoked_at: string | null;
  revision: number;
  corrected_at: string | null;
  cited_session_ids: string[];
}

export interface SessionLearningReceipt {
  id: string;
  run_id: string | null;
  purpose: string;
  operation: string | null;
  status: string;
  error: string | null;
  latency_ms: number;
  created_at: string;
}

export interface SessionLearning {
  session_id: string;
  agent_id: string;
  closed: boolean;
  /** pending_close | still_learning | completed | no_changes | failed | not_recorded */
  learning_state: string;
  summary: string | null;
  receipt: Record<string, unknown> | null;
  /** Persisted close-retry policy — attempts/deadline/exhaustion for a
   * failed close (v0.2.10/W5). Null when no failure is recorded. */
  close_retry?: {
    attempts: number | null;
    next_retry_at: string | null;
    exhausted: boolean;
    last_error: { stage?: string; error?: string } | null;
  } | null;
  contributions: SessionLearningContribution[];
  contributions_truncated: boolean;
  receipts: SessionLearningReceipt[];
}

export interface SessionInfo {
  id: string;
  title: string;
  status: string;
  started_at: string;
  last_activity_at: string;
  message_count: number;
  channel?: string | null;
  external_user_id?: string | null;
  /** True when the session belongs to a non-dashboard contact (schedule,
   * heartbeat, system) — viewable but not continuable from the dashboard. */
  read_only?: boolean;
  active_run_id?: string | null;
  active_run_status?: string | null;
  /** Canonical root pinned at session creation — where this chat's files live. */
  workspace_path?: string | null;
  learning?: boolean;
  /** Close-time learning summary — what this session taught the agent. */
  summary?: string | null;
}

// Transient session-activity frame (close-time learning indicator)
export interface SessionActivityEvent {
  type: "session_activity";
  kind: string;
  phase: "started" | "finished" | "failed";
  session_id: string;
  agent_id: string;
}

// SSE event payloads
export interface TypingEvent {
  // empty
}

export interface ThinkingEvent {
  content: string;
}

export interface TokenEvent {
  content: string;
}

export interface ToolCallEvent {
  id: string;
  capability: string;
  args: Record<string, unknown>;
  status:
    | "pending"
    | "pending_approval"
    | "pending_input"
    | "running"
    | "complete"
    | "denied"
    | "failed"
    | "timeout"
    | "interrupted"
    | "expired";
  result?: unknown;
  approval_id?: string;
  approval_batch_id?: string;
  approval_batch_size?: number;
  deadline_at?: string | null;
  gate_reason?: string | null;
}

export interface TurnCompleteEvent {
  turn_number: number;
  tokens_in: number;
  tokens_out: number;
  cost: number;
}

export interface MessageCompleteEvent {
  run_id: string;
  session_id?: string;
  status: string;
  total_cost?: number;
  total_turns?: number;
  error?: string;
  context_tokens?: number;
  max_context_tokens?: number;
  compacted?: boolean;
  context_breakdown?: {
    system_prompt: number;
    conversation: number;
    tools: number;
  };
  loaded_capabilities?: string[];
}

export interface Approval {
  id: string;
  run_id: string;
  agent_id: string;
  capability_name: string;
  args: Record<string, unknown>;
  status: string;
  created_at: string;
  decided_by: string | null;
  decided_at: string | null;
  deadline_at: string | null;
  wait_policy: Record<string, unknown> | null;
  gate_reason: string | null;
}

export interface PendingElicitation {
  id: string;
  run_id: string;
  question: string;
  options: { label: string; description?: string }[] | string[] | null;
  status: string;
  deadline_at: string | null;
  wait_policy: Record<string, unknown> | null;
}

export interface HeartbeatStatus {
  agent_id: string;
  agent_name: string;
  enabled: boolean;
  interval_minutes: number;
  task_prompt: string;
  max_cost_per_heartbeat: number;
  consecutive_failure_threshold: number;
  last_fired: string | null;
  last_status: string | null;
  last_error: string | null;
  consecutive_failures: number;
  next_fire: string | null;
}

export interface SchedulerAlert {
  agent_id: string;
  agent_name: string;
  consecutive_failures: number;
  threshold: number;
  last_error: string | null;
  timestamp: string;
}

export type ScheduleTriggerKind = "once" | "interval" | "cron";

export interface ScheduleTrigger {
  kind: ScheduleTriggerKind;
  at?: string | null;
  every_seconds?: number | null;
  cron?: string | null;
  timezone?: string | null;
}

export interface ScheduleFailurePolicy {
  mode: "no_retry" | "bounded_retry";
  max_attempts: number;
  backoff_seconds: number;
}

export interface SchedulePolicies {
  missed: "skip" | "run_once" | "catch_up";
  overlap: "skip" | "queue" | "cancel_previous" | "allow_parallel";
  failure: ScheduleFailurePolicy;
}

export interface Schedule {
  id: string;
  agent_id: string;
  agent_name: string;
  name: string;
  enabled: boolean;
  managed: string | null;
  revision_number: number;
  trigger: ScheduleTrigger | null;
  task_prompt: string | null;
  policies: SchedulePolicies | null;
  auto_approve: string[];
  max_cost: number | null;
  plan_revision_id: string | null;
  model_override: Record<string, string> | null;
  skill: string | null;
  result_destination: ScheduleResultDestination | null;
  next_fire_at: string | null;
  last_fired_at: string | null;
  last_status: string | null;
  last_error: string | null;
  consecutive_failures: number;
  archived: boolean;
  created_at: string | null;
  preview?: string[];
  occurrences?: ScheduleOccurrence[];
}

export interface ChannelReplyAddress {
  chat_id?: string;
  thread_id?: string;
  reply_to_message_id?: string;
}

export interface ScheduleResultDestination {
  channel_config_id: string;
  chat_id: string;
  /** Explicit optional thread/reply routing; chat_id stays platform-native. */
  reply_address?: ChannelReplyAddress | null;
  /** "selected" = also deliver files the run queued via channel_send_file;
      absent = text-only forever (W6). */
  file_policy?: string | null;
}

export interface ScheduleOccurrence {
  id: string;
  schedule_id: string;
  revision_id: string;
  run_id: string | null;
  scheduled_for: string;
  status: string;
  attempt: number;
  retry_of: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  delivery_status: string | null;
  delivery_error: string | null;
}

export interface SchedulePayload {
  agent_id: string;
  name: string;
  enabled: boolean;
  trigger: ScheduleTrigger;
  task_prompt: string;
  policies: SchedulePolicies;
  auto_approve: string[];
  max_cost: number | null;
  // Not editable in the schedule dialog — echoed back on update so a
  // full-replacement PUT doesn't wipe API-set values.
  plan_revision_id?: string | null;
  model_override?: Record<string, string> | null;
  skill?: string | null;
  result_destination?: ScheduleResultDestination | null;
}

export interface McpServerInfo {
  id: string;
  name: string;
  transport: string;
  command: string | null;
  args: string[] | null;
  url: string | null;
  enabled: boolean;
  connected: boolean;
  connect_error: string | null;
  tool_count: number;
  tool_filter: string[] | null;
  require_approval: boolean;
  env_template: Record<string, string> | null;
  headers_template: Record<string, string> | null;
  oauth_config: { scope?: string; redirect_uri?: string } | null;
  auth_type: "api_key" | "oauth" | "none";
  has_credentials: boolean;
  created_at: string | null;
}

export interface McpToolInfo {
  id: string;
  tool_name: string;
  capability_name: string;
  description: string;
  parameters_schema: Record<string, unknown>;
  egress: boolean;
  require_approval: boolean;
  subject_scoped: boolean;
}

export interface McpCatalogEntry {
  name: string;
  category: string;
  description: string;
  transport: string;
  command: string | null;
  args: string[] | null;
  url: string | null;
  auth_type: string; // "none", "api_key", "oauth"
  env_template: Record<string, string> | null;
  headers: Record<string, string> | null;
  vendor: string;
  homepage: string;
  installable?: boolean;
}

export interface ChannelLifecycle {
  state: "disabled" | "connecting" | "ready" | "reconnecting" | "error";
  ready: boolean;
  error?: string | null;
  transition_at?: string | null;
  last_ready_at?: string | null;
  identity?: Record<string, unknown>;
}

export interface ChannelInfo {
  id: string;
  platform: string;
  agent_id: string;
  enabled: boolean;
  mode: string; // platform-specific: polling/webhook/gateway/socket
  has_webhook_secret: boolean;
  webhook_url: string;
  has_token: boolean;
  has_app_token?: boolean;
  supported_modes?: string[];
  extra_config: Record<string, unknown> | null;
  /** null = anyone may message the agent; a list (even empty) = only these chat IDs.
      The same policy also gates decision replies (approve/reject/answer). */
  allowed_chat_ids: string[] | null;
  /** auto_approve | operator | deny — governs approval-required tools on this channel */
  approval_policy?: string;
  /** W6 audited adapter capabilities — offer media UI only where supported. */
  supports_inbound_media?: boolean;
  supports_outbound_files?: boolean;
  lifecycle?: ChannelLifecycle | null;
}

export interface ChannelLifecycleEvent {
  type: "channel_lifecycle";
  /** ChannelConfig row id — matches ChannelInfo.id; null for unattached adapters. */
  id: string | null;
  platform: string;
  agent_id: string;
  lifecycle: ChannelLifecycle;
}

export interface ChannelChat {
  chat_id: string;
  /** passes the channel's inbound allow-list policy */
  allowed: boolean;
  last_active: string | null;
  reply_address?: ChannelReplyAddress | null;
}

// Observability (Ticket 09)

export interface RunSummary {
  id: string;
  agent_id: string;
  agent_name: string | null;
  session_id: string;
  room_id?: string | null;
  room_message_id?: string | null;
  status: string;
  trigger: string;
  tokens_in: number;
  tokens_out: number;
  cost: number;
  latency_ms: number;
  is_test: boolean;
  started_at: string;
  completed_at: string | null;
  error: string | null;
}

export interface MessageOut {
  id: string;
  run_id: string;
  role: string;
  content: string;
  seq: number;
  created_at: string;
  subagent_id: string | null;
}

export interface AuditOut {
  id: string;
  run_id: string;
  agent_id: string;
  sub_agent_id: string | null;
  call_id: string | null;
  capability_name: string;
  allowed: boolean;
  outcome: string;
  denied_reason: string | null;
  cost: number;
  latency_ms: number;
  args: string;
  result: string | null;
  effects: string[] | null;
  created_at: string | null;
}

export interface ModelCallOut {
  id: string;
  run_id: string | null;
  session_id: string | null;
  agent_id: string | null;
  sub_agent_id: string | null;
  turn: number;
  kind: string;
  purpose: string;
  provider_id: string | null;
  model_name: string | null;
  model_str: string | null;
  streamed: boolean;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number | null;
  thinking_tokens: number | null;
  detail: Record<string, unknown> | null;
  cost: number;
  latency_ms: number;
  status: string;
  error: string | null;
  created_at: string;
}

export interface ManifestOut {
  agent_version_id: string | null;
  agent_version_number: number | null;
  model_provider_id: string | null;
  model_name: string | null;
  plan_revision_id: string | null;
  schedule_revision_id: string | null;
  skill_revision_ids: Record<string, string> | string[];
  retrieval_profile_revision_id: string | null;
  knowledge_snapshot_ids: string[];
  browser_profile_id: string | null;
  artifact_base_revision_ids: string[];
  core_revision_id?: string | null;
  core_identity_source_version_id?: string | null;
}

export interface TimelineEvent {
  id: string;
  type: string;
  at: string | null;
  call_id: string | null;
  sub_agent_id: string | null;
  parent_id: string | null;
  status: string | null;
  data: Record<string, unknown>;
  redacted: boolean;
  truncated: boolean;
  estimated_time: boolean;
}

export interface RunDetail {
  id: string;
  agent_id: string;
  agent_name: string | null;
  session_id: string;
  room_id?: string | null;
  room_message_id?: string | null;
  status: string;
  trigger: string;
  tokens_in: number;
  tokens_out: number;
  cost: number;
  latency_ms: number;
  is_test: boolean;
  started_at: string;
  completed_at: string | null;
  error: string | null;
  context_tokens: number;
  max_context_tokens: number;
  compacted: boolean;
  context_breakdown: {
    system_prompt: number;
    conversation: number;
    tools: number;
    // W5.11 — billable calls whose cost could not be assessed; the run's
    // cost ceiling was not fully enforceable.
    budget_unpriced_calls?: number;
  };
  loaded_capabilities: string[];
  manifest: ManifestOut | null;
  messages: MessageOut[];
  audit_records: AuditOut[];
  model_calls: ModelCallOut[];
  timeline: TimelineEvent[];
}

export interface SpendBreakdown {
  agent_id: string;
  agent_name: string | null;
  total_cost: number;
  run_count: number;
  tokens_in: number;
  tokens_out: number;
}

export interface SpendSummary {
  total_cost: number;
  total_runs: number;
  total_tokens_in: number;
  total_tokens_out: number;
  by_agent: SpendBreakdown[];
  by_trigger: Record<string, number>;
  lifecycle_cost?: number;
  unattributed_cost?: number;
}

export interface PlatformSpendRow {
  agent_id?: string | null;
  agent_name?: string | null;
  provider_id?: string | null;
  model_name?: string | null;
  kind?: string;
  call_count: number;
  run_count: number;
  total_cost: number;
  tokens_in: number;
  tokens_out: number;
  thinking_tokens: number | null;
  // v0.2 pricing coverage — optional for older backends
  priced_calls?: number;
  unpriced_calls?: number;
  thinking_reported_calls?: number;
}

export interface PlatformSpendSummary {
  scope: "platform";
  since: string;
  until: string | null;
  total_cost: number;
  total_calls: number;
  total_runs: number;
  total_tokens_in: number;
  total_tokens_out: number;
  thinking_tokens: number | null;
  cached_tokens: number | null;
  priced_calls?: number;
  unpriced_calls?: number;
  thinking_reported_calls?: number;
  by_agent: PlatformSpendRow[];
  by_provider: PlatformSpendRow[];
  by_model: PlatformSpendRow[];
  by_kind: PlatformSpendRow[];
}

export interface RunFilters {
  agent_id?: string;
  session_id?: string;
  status?: string;
  trigger?: string;
  is_test?: boolean;
  provider_id?: string;
  model?: string;
  purpose?: string;
  kind?: string;
  schedule_id?: string;
  channel?: string;
  capability?: string;
  tool_status?: string;
  browser_profile?: string;
  artifact_format?: string;
  retrieval_mode?: string;
  retrieval_degraded?: boolean;
  effect?: string;
  since?: string;
  until?: string;
  limit?: number;
  offset?: number;
}

export interface LifecycleSpend {
  cost: number;
  calls: number;
  by_operation: Record<string, number>;
}

export interface Notification {
  id: string;
  notification_type: string;
  severity: "info" | "success" | "warning" | "error";
  title: string;
  message: string;
  action_path: string | null;
  entity_id: string | null;
  entity_type: string | null;
  /** Which agent produced the event (null for system-scoped events).
   *  agent_name is a snapshot taken at emit time — it survives renames. */
  agent_id: string | null;
  agent_name: string | null;
  event_id: string | null;
  read: boolean;
  created_at: string;
}

// W9 — per-event x per-surface prefs + quiet hours + permission state.
export type NotifSurface = "inbox" | "toast" | "browser" | "system";
export type SurfacePrefs = Record<NotifSurface, boolean>;

export interface NotificationPrefs {
  defaults: SurfacePrefs;
  overrides: Record<string, Partial<SurfacePrefs>>;
  quiet_hours: {
    enabled: boolean;
    start: string; // "HH:MM" local
    end: string;
    tz: string | null;
  };
  permissions: { browser_asked: boolean; tauri_asked: boolean };
}

/** Write-side shape for PUT /prefs — clients send only the fields they
 *  mean to change; the backend merges onto the stored blob (B35). A null
 *  override deletes that event's entry (omission can't express delete). */
export interface NotificationPrefsPatch {
  defaults?: Partial<SurfacePrefs>;
  overrides?: Record<string, Partial<SurfacePrefs> | null>;
  quiet_hours?: Partial<NotificationPrefs["quiet_hours"]>;
  permissions?: Partial<NotificationPrefs["permissions"]>;
}

export interface OperatorAuditOut {
  id: string;
  operator_id: string;
  action: string;
  target: string;
  created_at: string;
}

export interface SandboxHealth {
  kind: string;
  /**
   * available = a trusted, vendor-verified isolation boundary is working.
   * experimental = commands genuinely run, but the backend's own vendor does
   *   not yet call it a security boundary (see `reason` for the caveat). This
   *   is the normal working state on Windows (MXC).
   * unavailable = `terminal` is refused; every other capability still works.
   */
  state: "available" | "experimental" | "unavailable";
  /** For unavailable: why, and how to fix it. For experimental: the trust
   * caveat to show the operator. Null only when state is available. */
  reason: string | null;
  /** Unavailable only because a one-time, user-approved host setup has not run
   * yet — the desktop app can offer to run it. */
  setup_required?: boolean;
}

export interface HealthStatus {
  status: string;
  database: string;
  providers: number;
  agents: number;
  active_runs: number;
  sandbox?: SandboxHealth | null;
  /** Gateway version. Compared against the shell's own to catch a stale gateway after an update. */
  version?: string | null;
  timestamp: string;
}

export interface TimeSeriesPoint {
  date: string;
  runs: number;
  cost: number;
  tokens: number;
  errors: number;
}

export interface AgentStat {
  agent_id: string;
  agent_name: string | null;
  run_count: number;
  total_cost: number;
  total_tokens: number;
  error_count: number;
  last_active: string | null;
}

export interface DashboardStats {
  total_runs: number;
  total_cost: number;
  total_tokens: number;
  error_count: number;
  error_rate: number;
  avg_latency_ms: number;
  time_series: TimeSeriesPoint[];
  by_agent: AgentStat[];
  recent_runs: RunSummary[];
}

export interface InstallPlanDependency {
  id: string;
  label: string;
  action: "install" | "reuse";
  version: string | null;
  publisher: string;
  license: string | null;
  verification: string | null;
  download_url: string | null;
  metadata_url: string | null;
  sha256: string | null;
  download_bytes: number | null;
  destination: string | null;
  unlocks: string;
}

export interface InstallPlan {
  id: string;
  operator_id: string;
  platform: string | null;
  expires_at: string;
  recipe_sha256: string;
  dependencies: InstallPlanDependency[];
  total_download_bytes: number | null;
}

export interface InstallJobDep {
  id: string;
  action: string;
  version: string | null;
  status: string;
  detail: string | null;
}

export interface InstallJob {
  id: string;
  plan_id: string;
  operator_id: string;
  state: string;
  progress_bytes: number;
  current_dep: string | null;
  created_at: string;
  completed_at?: string;
  dependencies: InstallJobDep[];
  log?: { at: string; text: string }[];
}

// --- Global tool bindings (W5) ---

export interface ToolBindingOptionField {
  name: string;
  kind: "string" | "number" | "boolean" | "select" | "engine_order";
  label: string;
  default: unknown;
  choices: string[];
  required: boolean;
  /** When set, this option only applies to these backend values. */
  backends?: string[];
}

export interface ToolBindingInfo {
  key: string;
  title: string;
  description: string;
  kind: "engine" | "model";
  implemented: boolean;
  planned_note: string | null;
  capability_names: string[];
  service_types?: string[] | null;
  state: "unconfigured" | "ready" | "invalid" | "unimplemented";
  ready: boolean;
  reason: string;
  options: Record<string, unknown>;
  options_schema: ToolBindingOptionField[];
  // exec.terminal only: per-backend readiness (OS support, isolation
  // strength, what Auto resolves to) — separate from binding state.
  backends?: {
    name: string;
    os_requirement: string;
    supported_here: boolean;
    available: boolean;
    experimental: boolean;
    auto: boolean;
    reason: string | null;
  }[] | null;
  model_modalities: string[] | null;
  binding: {
    provider_id: string | null;
    provider_name: string | null;
    provider_type: string | null;
    model: string;
    revision: number;
    updated_at: string | null;
  } | null;
}

// --- Agent rooms (v0.2.6 W1) ---

export interface RoomMember {
  id: string;
  agent_id: string;
  agent_name: string;
  added_at: string;
  active: boolean;
}

export interface Room {
  id: string;
  name: string;
  description?: string;
  status: "active" | "archived" | string;
  created_at: string;
  updated_at: string;
  archived_at: string | null;
  members: RoomMember[];
  member_count: number;
  has_avatar?: boolean;
  active_invocations?: RoomInvocation[];
  active_messages?: RoomMessage[];
}

export interface RoomInvocation {
  id: string;
  agent_id: string;
  agent_name: string;
  position: number;
  run_id: string | null;
  session_id: string | null;
  status: string;
  error: string | null;
  answer: string | null;
  messages?: Message[];
  cost?: number | null;
  cost_source?: string;
  tokens_in?: number | null;
  tokens_out?: number | null;
  latency_ms?: number | null;
  created_at: string;
  completed_at: string | null;
}

export interface RoomMessage {
  id: string;
  room_id: string;
  seq: number;
  kind: string;
  content: string;
  reply_to_message_id: string | null;
  retry_of_message_id?: string | null;
  recipients: { agent_id: string; agent_name: string }[];
  client_message_id: string | null;
  created_at: string;
  invocations: RoomInvocation[];
  files?: RoomFile[];
}

export interface RoomFile {
  id: string;
  room_id: string;
  name: string;
  mime_type: string;
  byte_size: number;
  sha256: string;
  source_kind: "upload" | "workspace_snapshot" | "artifact_revision";
  source_agent_id: string | null;
  source_agent_name: string | null;
  source_run_id: string | null;
  source_path: string | null;
  artifact_id: string | null;
  revision_id: string | null;
  published_by: string;
  created_at: string;
  available: boolean;
}

export interface RoomMessagesPage {
  messages: RoomMessage[];
  has_more: boolean;
}
