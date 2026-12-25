import { useState, useEffect, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { Plus, MessageCircle, Search, Settings2, MoreHorizontal, TriangleAlert, Trash2, X } from "lucide-react";
import { DashboardSidebar, NAV_ROUTES, type NavKey } from "@/components/DashboardSidebar";
import { PageIntro } from "@/components/guidance/PageIntro";
import { INTRO_BY_KEY } from "@/components/guidance/tourStops";
import { PageHeader } from "@/components/ui/page-header";
import { FilterPills } from "@/components/ui/filter-pills";
import { EmptyState } from "@/components/ui/empty-state";
import { StatusWord, type StatusKind } from "@/components/ui/status-word";
import { Button } from "@/components/ui/button";
import { Toggle } from "@/components/ui/toggle";
import { Select } from "@/components/ui/select";
import { api } from "@/lib/api";
import { useConfirm } from "@/lib/confirmHook";
import type { ChannelInfo, Agent } from "@/lib/types";

interface PlatformMeta {
  value: string;
  label: string;
  letter: string;
  tileBg: string;
  tileFg: string;
  subtitle: string;
  hint: string;
}

const PLATFORMS: PlatformMeta[] = [
  { value: "telegram", label: "Telegram", letter: "T", tileBg: "#e3efff", tileFg: "#2f6bd8", subtitle: "Bot token", hint: "Create a bot via @BotFather, paste the token here" },
  { value: "discord", label: "Discord", letter: "D", tileBg: "#ece7fb", tileFg: "#6a5acd", subtitle: "Bot token", hint: "Create a bot at discord.com/developers/applications, enable Message Content Intent, add bot to your server" },
  { value: "zalo_oa", label: "Zalo OA", letter: "Z", tileBg: "#e0f2ea", tileFg: "#2c8a5f", subtitle: "Webhook", hint: "Register OA at oa.zalo.me, create an App, OAuth login to get access_token" },
  { value: "zalo_bot", label: "Zalo Bot", letter: "Z", tileBg: "#e3efff", tileFg: "#2f6bd8", subtitle: "Bot token", hint: "Search 'Zalo Bot Manager' in Zalo app, create a bot, paste the bot token" },
  { value: "slack", label: "Slack", letter: "S", tileBg: "#f0e4f7", tileFg: "#7b3794", subtitle: "Socket Mode", hint: "Create a Slack app at api.slack.com/apps with Socket Mode enabled, add bot scopes + app_mention/message events, install to one workspace, paste both tokens" },
];

const PLATFORM_MODES: Record<string, string[]> = {
  telegram: ["polling", "webhook"],
  discord: ["gateway"],
  zalo_oa: ["webhook"],
  zalo_bot: ["polling", "webhook"],
  slack: ["socket"],
};

const MODE_LABELS: Record<string, string> = {
  polling: "Polling",
  webhook: "Webhook",
  gateway: "Gateway",
  socket: "Socket Mode",
};

function modesFor(platform: string, supported?: string[]): string[] {
  return supported?.length ? supported : PLATFORM_MODES[platform] ?? ["polling", "webhook"];
}

function requiresExplicitAccess(platform: string): boolean {
  return platform === "discord" || platform === "slack";
}

function defaultModeFor(platform: string): string {
  return modesFor(platform)[0];
}

function modeOptionsFor(platform: string, supported: string[] | undefined, current?: string): string[] {
  const base = modesFor(platform, supported);
  return current && !base.includes(current) ? [...base, current] : base;
}

function modeNote(platform: string, mode: string, supported?: string[]): string {
  if (!modesFor(platform, supported).includes(mode)) {
    return `Legacy ${MODE_LABELS[mode] ?? mode} mode is not supported for this platform. It is shown honestly, not converted; choose a supported mode to reconnect.`;
  }
  if (mode === "gateway") {
    return "Discord Gateway runs locally from this machine — no public callback URL. Enable Message Content Intent and invite the bot with channel read/send permissions.";
  }
  if (mode === "socket") {
    return "Socket Mode needs both the Slack bot token (xoxb-…) and an app-level token (xapp-…) with connections:write — no public callback URL. The app needs bot scopes app_mentions:read, chat:write, im:history, channels:history, groups:history, files:read, files:write and event subscriptions app_mention + message.channels/groups/im; reinstall the app after scope changes.";
  }
  if (mode === "webhook") {
    return "Platform pushes updates to your public URL. Lower latency, but needs ngrok/cloudflare tunnel or a public server.";
  }
  if (platform === "zalo_oa") {
    return "Zalo OA requires webhook mode (no polling API). Use webhook mode.";
  }
  return "Bot polls the platform for updates. Works from localhost — no public URL needed.";
}

function readiness(ch: ChannelInfo, agentLabel: string): { status: StatusKind; label: string } {
  if (!ch.enabled) {
    return {
      status: "paused",
      label: `Paused · ${ch.mode} · messages are not being read`,
    };
  }
  const lifecycle = ch.lifecycle;
  const identity = typeof lifecycle?.identity?.username === "string" ? ` as @${lifecycle.identity.username}` : "";
  if (lifecycle?.ready) {
    return {
      status: "success",
      label: `Live · ${ch.mode}${identity} · replies with ${agentLabel}`,
    };
  }
  if (lifecycle?.state === "reconnecting") {
    return {
      status: "running",
      label: `Reconnecting · ${ch.mode}${lifecycle.error ? ` — ${lifecycle.error}` : ""}`,
    };
  }
  if (lifecycle?.state === "error") {
    return {
      status: "failed",
      label: `Connection error · ${ch.mode}${lifecycle.error ? ` — ${lifecycle.error}` : ""}`,
    };
  }
  return {
    status: "running",
    label: `Connecting · ${ch.mode} · verifying the bot before going live`,
  };
}

function platformInfo(p: string): PlatformMeta {
  return PLATFORMS.find((x) => x.value === p) ?? {
    value: p, label: p, letter: p[0]?.toUpperCase() ?? "?", tileBg: "var(--sunken)", tileFg: "var(--ink-2)", subtitle: "", hint: "",
  };
}

const selectCls =
  "w-full rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-ink focus:border-accent focus:outline-none cursor-pointer";

function FieldSelect({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: { value: string; label: string }[];
  onChange: (v: string) => void;
}) {
  return (
    <div className="min-w-0 flex-1">
      <label className="mb-1 block text-[12px] text-ink-muted">{label}</label>
      <Select
        value={value}
        onChange={onChange}
        options={options}
        className={selectCls}
        align="left" panelClassName="text-[13px]"
      />
    </div>
  );
}

export function Channels() {
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [channels, setChannels] = useState<ChannelInfo[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(true);
  const [showAdd, setShowAdd] = useState(false);
  const [channelFilter, setChannelFilter] = useState<"all" | "connected" | "paused">("all");
  const [search, setSearch] = useState("");
  const navigate = useNavigate();
  const { confirm } = useConfirm();

  // Add form state
  const [platform, setPlatform] = useState("telegram");
  const [agentId, setAgentId] = useState("");
  const [botToken, setBotToken] = useState("");
  const [appToken, setAppToken] = useState("");
  const [webhookSecret, setWebhookSecret] = useState("");
  const [mode, setMode] = useState<string>("polling");
  const [accessChoice, setAccessChoice] = useState<"" | "open" | "restricted">("");
  const [accessChatIds, setAccessChatIds] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  // Edit state
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editToken, setEditToken] = useState("");
  const [editAppToken, setEditAppToken] = useState("");
  const [editSecret, setEditSecret] = useState("");
  const [clearEditToken, setClearEditToken] = useState(false);
  const [clearEditAppToken, setClearEditAppToken] = useState(false);
  const [clearEditSecret, setClearEditSecret] = useState(false);
  const [editMode, setEditMode] = useState<string>("polling");
  const [editSaving, setEditSaving] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [editError, setEditError] = useState("");

  // Card chrome
  const [menuFor, setMenuFor] = useState<string | null>(null);
  const [addingChatFor, setAddingChatFor] = useState<string | null>(null);
  const [chatIdDraft, setChatIdDraft] = useState<Record<string, string>>({});

  // Merge an authoritative GET snapshot without clobbering newer SSE
  // transitions — lifecycle.transition_at orders the two projections; all
  // other fields always come from the snapshot. Config-level projections
  // (disabled / token missing / not running) carry transition_at: null and
  // describe current truth, so they always replace cached adapter state.
  const applyChannels = useCallback((chans: ChannelInfo[]) => {
    setChannels((prev) =>
      chans.map((ch) => {
        const old = prev.find((p) => p.id === ch.id)?.lifecycle;
        const newTs = ch.lifecycle?.transition_at ?? null;
        if (!old || newTs === null) return ch;
        return (old.transition_at ?? "") > newTs ? { ...ch, lifecycle: old } : ch;
      }),
    );
  }, []);

  const resyncChannels = useCallback(async () => {
    try {
      applyChannels(await api.listChannels());
    } catch {
      // Transient — the next reconnect or user action retries.
    }
  }, [applyChannels]);

  const fetchData = useCallback(async () => {
    try {
      const [chans, ags] = await Promise.all([api.listChannels(), api.listAgents()]);
      applyChannels(chans);
      setAgents(ags);
      if (ags.length > 0 && !agentId) setAgentId(ags[0].id);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [agentId, applyChannels]);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  // Live lifecycle fan-out with bounded reconnects. Each (re)subscription is
  // followed by an authoritative GET resync on `hello` — subscribe happens
  // before the snapshot read, so no transition can fall between them.
  useEffect(() => {
    const ac = new AbortController();
    const sleep = (ms: number) =>
      new Promise<void>((resolve) => {
        const t = setTimeout(resolve, ms);
        ac.signal.addEventListener(
          "abort",
          () => {
            clearTimeout(t);
            resolve();
          },
          { once: true },
        );
      });
    let attempt = 0;
    (async () => {
      while (!ac.signal.aborted) {
        try {
          for await (const ev of api.streamChannelLifecycle(ac.signal)) {
            if (ev.type === "hello") {
              attempt = 0;
              void resyncChannels();
              continue;
            }
            setChannels((prev) =>
              prev.map((ch) =>
                ch.id === ev.id ||
                (ev.id === null && ch.platform === ev.platform && ch.agent_id === ev.agent_id)
                  ? { ...ch, lifecycle: ev.lifecycle }
                  : ch,
              ),
            );
          }
        } catch {
          // Stream dropped — backoff below, then resubscribe.
        }
        if (ac.signal.aborted) break;
        attempt += 1;
        await sleep(Math.min(30_000, 1000 * 2 ** Math.min(attempt, 5)));
      }
    })();
    return () => ac.abort();
  }, [resyncChannels]);

  const handleLogout = async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST", credentials: "include" });
    } catch {}
    window.location.assign("/login");
  };

  const handleNavigate = (page: NavKey) => {
    navigate(NAV_ROUTES[page]);
  };

  const openAdd = (nextPlatform?: string) => {
    if (nextPlatform) {
      setPlatform(nextPlatform);
      setMode(defaultModeFor(nextPlatform));
    }
    setAccessChoice("");
    setAccessChatIds("");
    setError("");
    setShowAdd(true);
  };

  const handleAdd = async () => {
    setError("");
    if (!agentId) {
      setError("Select an agent");
      return;
    }
    if (!botToken.trim()) {
      setError("Bot token is required");
      return;
    }
    if (platform === "slack" && !appToken.trim()) {
      setError("Slack socket mode requires the app-level token");
      return;
    }
    const explicitAccess = requiresExplicitAccess(platform);
    if (explicitAccess && !accessChoice) {
      setError("Choose who may message this agent");
      return;
    }
    const parsedChatIds = accessChatIds
      .split(/[\s,]+/)
      .map((id) => id.trim())
      .filter(Boolean);
    setSaving(true);
    try {
      await api.createChannel({
        platform,
        agent_id: agentId,
        bot_token: botToken.trim(),
        app_token: appToken.trim() || undefined,
        webhook_secret: webhookSecret.trim() || undefined,
        mode,
        allowed_chat_ids: explicitAccess
          ? accessChoice === "open"
            ? null
            : parsedChatIds
          : undefined,
      });
      setShowAdd(false);
      setBotToken("");
      setAppToken("");
      setWebhookSecret("");
      setMode(defaultModeFor(platform));
      setAccessChoice("");
      setAccessChatIds("");
      fetchData();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Failed to add channel");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string, platform: string) => {
    const ok = await confirm({
      title: "Remove channel?",
      message: `Remove this ${platform} channel?`,
      confirmLabel: "Remove",
      danger: true,
    });
    if (!ok) return;
    try {
      await api.deleteChannel(id);
      fetchData();
    } catch {
      // ignore
    }
  };

  const startEdit = (ch: ChannelInfo) => {
    setEditingId(ch.id);
    setEditToken("");
    setEditAppToken("");
    setEditSecret("");
    setClearEditToken(false);
    setClearEditAppToken(false);
    setClearEditSecret(false);
    setEditMode(ch.mode);
    setEditError("");
  };

  const handleSaveEdit = async (id: string) => {
    setEditSaving(true);
    setEditError("");
    try {
      const updates: {
        bot_token?: string;
        app_token?: string;
        remove_bot_token?: boolean;
        remove_app_token?: boolean;
        webhook_secret?: string;
        remove_webhook_secret?: boolean;
        mode?: string;
      } = {};
      if (clearEditToken) updates.remove_bot_token = true;
      else if (editToken.trim()) updates.bot_token = editToken.trim();
      if (clearEditAppToken) updates.remove_app_token = true;
      else if (editAppToken.trim()) updates.app_token = editAppToken.trim();
      if (clearEditSecret) updates.remove_webhook_secret = true;
      else if (editSecret.trim()) updates.webhook_secret = editSecret.trim();
      const current = channels.find((c) => c.id === id);
      if (editMode && editMode !== current?.mode) updates.mode = editMode;
      await api.updateChannel(id, updates);
      setEditingId(null);
      fetchData();
    } catch (e: unknown) {
      setEditError(e instanceof Error ? e.message : "Failed to update");
    } finally {
      setEditSaving(false);
    }
  };

  const handleToggleEnabled = async (channel: ChannelInfo) => {
    setTogglingId(channel.id);
    try {
      await api.updateChannel(channel.id, { enabled: !channel.enabled });
      await fetchData();
    } catch {
      // ignore
    } finally {
      setTogglingId(null);
    }
  };

  const agentName = (id: string) => agents.find((a) => a.id === id)?.name || id;

  const handleAgentChange = async (ch: ChannelInfo, agentIdNew: string) => {
    try {
      await api.updateChannel(ch.id, { agent_id: agentIdNew });
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to change agent");
    }
  };

  const handlePolicyChange = async (ch: ChannelInfo, policy: string) => {
    try {
      await api.updateChannel(ch.id, {
        // "restricted" keeps the current list (empty = nobody, matches the warning UI)
        allowed_chat_ids: policy === "restricted" ? (ch.allowed_chat_ids ?? []) : null,
      });
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to update allow list");
    }
  };

  const handleApprovalPolicyChange = async (ch: ChannelInfo, policy: string) => {
    try {
      await api.updateChannel(ch.id, { approval_policy: policy });
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to update approval policy");
    }
  };

  const handleAddChatId = async (ch: ChannelInfo) => {
    const id = (chatIdDraft[ch.id] || "").trim();
    if (!id) return;
    try {
      await api.updateChannel(ch.id, {
        allowed_chat_ids: [...(ch.allowed_chat_ids ?? []), id],
      });
      setChatIdDraft((prev) => ({ ...prev, [ch.id]: "" }));
      setAddingChatFor(null);
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to add chat ID");
    }
  };

  const handleRemoveChatId = async (ch: ChannelInfo, chatId: string) => {
    try {
      await api.updateChannel(ch.id, {
        allowed_chat_ids: (ch.allowed_chat_ids ?? []).filter((c) => c !== chatId),
      });
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to remove chat ID");
    }
  };

  return (
    <div className="flex h-screen overflow-hidden" style={{ background: "var(--ground)" }}>
      <DashboardSidebar
        active="channels"
        onNavigate={handleNavigate}
        onLogout={handleLogout}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed(!sidebarCollapsed)}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <PageHeader
          breadcrumbs={[{ label: "Capabilities" }, { label: "Channels" }]}
          title="Channels"
          subtitle="Chat with your agents from the apps you already use."
          actions={
            <Button onClick={() => openAdd()}>
              <Plus />Add channel
            </Button>
          }
        />

        <div className="px-8 pt-4">
          <PageIntro def={INTRO_BY_KEY.channels} />
        </div>

        {/* Filter row — pinned below the header */}
        <div className="px-8 pb-4">
          <div className="flex flex-wrap items-center gap-3">
            <FilterPills
              pills={[
                { key: "all", label: "All", count: channels.length },
                { key: "connected", label: "Connected", count: channels.filter((c) => c.lifecycle?.ready).length },
                { key: "paused", label: "Paused", count: channels.filter((c) => !c.enabled).length },
              ]}
              active={channelFilter}
              onChange={(k) => setChannelFilter(k as typeof channelFilter)}
              variant="segmented"
            />
            {channels.length > 0 && (
              <div className="relative ml-auto w-[240px]">
                <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ink-faint" />
                <input
                  type="text"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Search channels"
                  className="w-full rounded-lg border border-line bg-surface py-2 pl-9 pr-3 text-[13px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
                />
              </div>
            )}
          </div>
        </div>

        {/* Content */}
        <div className="flex-1 overflow-y-auto px-8 pb-6">
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
          <div className="min-w-0 lg:col-span-2">

            {/* Channel list */}
            {(() => {
              const q = search.trim().toLowerCase();
              const visible = channels.filter((ch) => {
                if (channelFilter === "connected" && !ch.lifecycle?.ready) return false;
                if (channelFilter === "paused" && ch.enabled) return false;
                if (q) {
                  const info = platformInfo(ch.platform);
                  const hay = `${info?.label ?? ""} ${ch.platform} ${agentName(ch.agent_id)}`.toLowerCase();
                  if (!hay.includes(q)) return false;
                }
                return true;
              });
              if (loading)
                return <p className="py-20 text-center text-[14px] text-ink-faint">Loading…</p>;
              if (channels.length === 0)
                return (
                  <EmptyState icon={MessageCircle} title="No channels configured yet">
                    Add a Telegram, Discord, or Zalo bot to chat with your agent from anywhere.
                  </EmptyState>
                );
              if (visible.length === 0)
                return (
                  <p className="py-12 text-center text-[13px] text-ink-faint">
                    No channels match this filter.
                  </p>
                );
              return (
              <div className="space-y-3">
                {visible.map((ch) => {
                  const info = platformInfo(ch.platform);
                  const restricted = ch.allowed_chat_ids !== null;
                  const emptyList = restricted && ch.allowed_chat_ids!.length === 0;
                  const state = readiness(ch, agentName(ch.agent_id));
                  return (
                    <div
                      key={ch.id}
                      className="rounded-xl border border-line bg-surface p-4"
                    >
                      <div className="flex items-start justify-between">
                        <div className="flex items-center gap-3">
                          <span
                            className="flex h-9 w-9 items-center justify-center rounded-lg text-[15px] font-semibold"
                            style={{ background: info.tileBg, color: info.tileFg }}
                          >
                            {info.letter}
                          </span>
                          <div>
                            <p className="text-[14px] font-semibold text-ink">
                              {info.label}
                            </p>
                            <StatusWord status={state.status} label={state.label} />
                          </div>
                        </div>
                        <div className="relative flex items-center gap-2">
                          <Toggle
                            checked={ch.enabled}
                            onCheckedChange={() => handleToggleEnabled(ch)}
                            aria-label={`${ch.enabled ? "Disable" : "Enable"} ${info.label} channel`}
                            title={ch.enabled ? "Disable channel" : "Enable channel"}
                            disabled={togglingId === ch.id}
                          />
                          <button
                            onClick={() => setMenuFor(menuFor === ch.id ? null : ch.id)}
                            className="flex h-7 w-7 cursor-pointer items-center justify-center rounded-md text-ink-faint transition hover:bg-sunken hover:text-ink"
                            title="Channel actions"
                          >
                            <MoreHorizontal className="h-4 w-4" />
                          </button>
                          {menuFor === ch.id && (
                            <>
                              <div className="fixed inset-0 z-10" onClick={() => setMenuFor(null)} />
                              <div className="absolute right-0 top-8 z-20 min-w-[160px] overflow-hidden rounded-lg border border-line bg-surface py-1 shadow-lg">
                                <button
                                  onClick={() => {
                                    setMenuFor(null);
                                    startEdit(ch);
                                  }}
                                  className="flex w-full cursor-pointer items-center gap-2 border-none bg-transparent px-3 py-2 text-left text-[12.5px] text-ink-2 transition-colors hover:bg-sunken hover:text-ink"
                                >
                                  <Settings2 className="h-3.5 w-3.5" /> Edit settings
                                </button>
                                <button
                                  onClick={() => {
                                    setMenuFor(null);
                                    handleDelete(ch.id, ch.platform);
                                  }}
                                  className="flex w-full cursor-pointer items-center gap-2 border-none bg-transparent px-3 py-2 text-left text-[12.5px] text-danger transition-colors hover:bg-danger-tint"
                                >
                                  <Trash2 className="h-3.5 w-3.5" /> Remove channel
                                </button>
                              </div>
                            </>
                          )}
                        </div>
                      </div>

                      {/* Routing + allow-list controls */}
                      <div className="mt-4 flex flex-wrap gap-3">
                        <FieldSelect
                          label="Replies with"
                          value={ch.agent_id}
                          options={agents.map((a) => ({ value: a.id, label: a.name }))}
                          onChange={(v) => handleAgentChange(ch, v)}
                        />
                        <FieldSelect
                          label="Allowed senders"
                          value={restricted ? "restricted" : "anyone"}
                          options={[
                            { value: "anyone", label: "Anyone who finds the bot" },
                            { value: "restricted", label: "Allowed chat IDs only" },
                          ]}
                          onChange={(v) => handlePolicyChange(ch, v)}
                        />
                        <FieldSelect
                          label="Approval policy"
                          value={ch.approval_policy ?? "deny"}
                          options={[
                            { value: "auto_approve", label: "Auto-approve" },
                            { value: "operator", label: "Ask operator" },
                            { value: "deny", label: "Deny" },
                          ]}
                          onChange={(v) => handleApprovalPolicyChange(ch, v)}
                        />
                      </div>

                      {/* Allow-list state */}
                      {restricted && (
                        <div className="mt-3">
                          <p className="mb-2 text-[11px] text-ink-3">
                            Don't know your chat ID? Message the bot{" "}
                            <code>chatid</code> — it replies with yours.
                          </p>
                          {emptyList ? (
                            <div className="flex items-center justify-between gap-3 rounded-lg bg-accent-tint px-3 py-2.5">
                              <p className="flex items-center gap-2 text-[12.5px] text-ink">
                                <TriangleAlert className="h-4 w-4 shrink-0 text-accent" />
                                No chat IDs added yet — turn this on and nobody can reach the agent.
                              </p>
                              <button
                                onClick={() => setAddingChatFor(ch.id)}
                                className="shrink-0 cursor-pointer border-none bg-transparent text-[12.5px] font-medium text-accent hover:underline"
                              >
                                Add chat ID
                              </button>
                            </div>
                          ) : (
                            <div className="flex flex-wrap items-center gap-1.5">
                              {ch.allowed_chat_ids!.map((cid) => (
                                <span
                                  key={cid}
                                  className="inline-flex items-center gap-1.5 rounded-full border border-line bg-sunken px-2.5 py-1 font-mono text-[12px] text-ink"
                                >
                                  {cid}
                                  <button
                                    onClick={() => handleRemoveChatId(ch, cid)}
                                    className="flex h-3.5 w-3.5 cursor-pointer items-center justify-center border-none bg-transparent p-0 text-ink-faint transition hover:text-danger"
                                    title={`Remove ${cid}`}
                                  >
                                    <X className="h-3 w-3" />
                                  </button>
                                </span>
                              ))}
                              <button
                                onClick={() => setAddingChatFor(addingChatFor === ch.id ? null : ch.id)}
                                className="cursor-pointer border-none bg-transparent px-1 text-[12.5px] font-medium text-accent hover:underline"
                              >
                                + Add
                              </button>
                            </div>
                          )}
                          {addingChatFor === ch.id && (
                            <div className="mt-2 flex gap-2">
                              <input
                                type="text"
                                value={chatIdDraft[ch.id] || ""}
                                onChange={(e) =>
                                  setChatIdDraft((prev) => ({ ...prev, [ch.id]: e.target.value }))
                                }
                                onKeyDown={(e) => {
                                  if (e.key === "Enter") handleAddChatId(ch);
                                  if (e.key === "Escape") setAddingChatFor(null);
                                }}
                                placeholder="Chat ID, e.g. 123456789"
                                autoFocus
                                className="flex-1 rounded-lg border border-line bg-surface px-3 py-1.5 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
                              />
                              <Button variant="secondary" onClick={() => handleAddChatId(ch)}>Add</Button>
                              <Button variant="secondary" onClick={() => setAddingChatFor(null)}>Cancel</Button>
                            </div>
                          )}
                        </div>
                      )}

                      {/* Decision replies follow the allow-list: any chat that
                          may message the bot can also answer pending
                          approvals/questions with approve/reject/answer
                          commands (v0.2.8). Only relevant when the channel
                          actually posts prompts (operator policy). */}
                      {ch.approval_policy === "operator" && (
                        <p className="mt-3 text-[11px] text-ink-3">
                          Chats allowed to message this bot can also reply{" "}
                          <code>approve &lt;ref&gt;</code>, <code>reject &lt;ref&gt;</code> or{" "}
                          <code>answer &lt;ref&gt; …</code> to pending approval and
                          question prompts in that same conversation or thread — no
                          dashboard needed. On an open group channel, anyone who finds
                          the bot can decide there; actor identity is recorded, but
                          there are no per-person roles.
                        </p>
                      )}
                      {ch.approval_policy === "auto_approve" && (
                        <p className="mt-3 text-[11px] text-ink-3">
                          Auto-approve runs approval-required tools without asking —
                          no prompts are posted to chat.
                        </p>
                      )}

                      {/* Webhook URL (only shown for webhook mode) */}
                      {ch.mode === "webhook" && ch.platform !== "discord" && (
                        <div className="mt-3">
                          <label className="mb-1 block text-[11px] text-[var(--ink-3)]">Webhook URL</label>
                          <div
                            className="rounded-[4px] border px-2 py-1.5 font-mono text-[11px] break-all"
                            style={{ borderColor: "var(--border)", background: "var(--surface)", color: "var(--ink-2)" }}
                          >
                            {window.location.origin}{ch.webhook_url}
                          </div>
                          <p className="mt-1 text-[11px] text-[var(--ink-3)]">
                            Set this as your bot's webhook URL
                            {ch.platform === "telegram" ? " via @BotFather → /setwebhook" : ""}
                            {ch.platform === "discord" ? " in Discord Developer Portal → Webhooks" : ""}
                            {ch.platform === "zalo_oa" ? " in OA Manager → Webhook settings (HTTPS required)" : ""}
                            {ch.platform === "zalo_bot" ? " — CaberOS auto-registers on startup" : ""}
                          </p>
                        </div>
                      )}

                    </div>
                  );
                })}
              </div>
              );
            })()}
          </div>

          {/* Available to connect — every platform stays listed; multiple
              connections per platform are allowed (one per agent). */}
          {(() => {
            const available = PLATFORMS;
            return (
              <aside>
                <p className="mb-2 text-[11px] font-medium uppercase tracking-wider text-ink-faint">
                  Available to connect
                </p>
                <div className="space-y-3">
                  {available.map((p) => (
                    <div
                      key={p.value}
                      className="flex items-center gap-3 rounded-xl border border-line bg-surface px-4 py-3"
                    >
                      <span
                        className="flex h-9 w-9 items-center justify-center rounded-lg text-[15px] font-semibold"
                        style={{ background: p.tileBg, color: p.tileFg }}
                      >
                        {p.letter}
                      </span>
                      <div className="min-w-0 flex-1">
                        <p className="text-[14px] font-semibold text-ink">{p.label}</p>
                        <p className="text-[12px] text-ink-muted">{p.subtitle}</p>
                      </div>
                      <Button
                        variant="secondary"
                        onClick={() => openAdd(p.value)}
                      >
                        <Plus />Connect
                      </Button>
                    </div>
                  ))}
                </div>
              </aside>
            );
          })()}
          </div>
        </div>
      </div>

      {editingId && channels.find((c) => c.id === editingId) && (
        <EditChannelModal
          channel={channels.find((c) => c.id === editingId)!}
          token={editToken}
          setToken={setEditToken}
          appToken={editAppToken}
          setAppToken={setEditAppToken}
          secret={editSecret}
          setSecret={setEditSecret}
          clearToken={clearEditToken}
          setClearToken={setClearEditToken}
          clearAppToken={clearEditAppToken}
          setClearAppToken={setClearEditAppToken}
          clearSecret={clearEditSecret}
          setClearSecret={setClearEditSecret}
          mode={editMode}
          setMode={setEditMode}
          saving={editSaving}
          error={editError}
          onClose={() => setEditingId(null)}
          onSubmit={() => handleSaveEdit(editingId)}
        />
      )}

      {showAdd && (
        <AddChannelModal
          platform={platform}
          setPlatform={setPlatform}
          agentId={agentId}
          setAgentId={setAgentId}
          agents={agents}
          channels={channels}
          botToken={botToken}
          setBotToken={setBotToken}
          appToken={appToken}
          setAppToken={setAppToken}
          webhookSecret={webhookSecret}
          setWebhookSecret={setWebhookSecret}
          accessChoice={accessChoice}
          setAccessChoice={setAccessChoice}
          accessChatIds={accessChatIds}
          setAccessChatIds={setAccessChatIds}
          mode={mode}
          setMode={setMode}
          saving={saving}
          error={error}
          onClose={() => {
            setShowAdd(false);
            setError("");
          }}
          onSubmit={handleAdd}
        />
      )}
    </div>
  );
}

function EditChannelModal({
  channel,
  token,
  setToken,
  appToken,
  setAppToken,
  secret,
  setSecret,
  clearToken,
  setClearToken,
  clearAppToken,
  setClearAppToken,
  clearSecret,
  setClearSecret,
  mode,
  setMode,
  saving,
  error,
  onClose,
  onSubmit,
}: {
  channel: ChannelInfo;
  token: string;
  setToken: (v: string) => void;
  appToken: string;
  setAppToken: (v: string) => void;
  secret: string;
  setSecret: (v: string) => void;
  clearToken: boolean;
  setClearToken: (v: boolean) => void;
  clearAppToken: boolean;
  setClearAppToken: (v: boolean) => void;
  clearSecret: boolean;
  setClearSecret: (v: boolean) => void;
  mode: string;
  setMode: (v: string) => void;
  saving: boolean;
  error: string;
  onClose: () => void;
  onSubmit: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const info = platformInfo(channel.platform);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 p-4"
      onClick={onClose}
    >
      <div
        className="flex max-h-[85vh] w-full max-w-[440px] flex-col overflow-hidden rounded-2xl border border-line bg-surface shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-line px-5 py-3.5">
          <div className="flex items-center gap-2.5">
            <span
              className="flex h-7 w-7 items-center justify-center rounded-md text-[12px] font-semibold"
              style={{ background: info.tileBg, color: info.tileFg }}
            >
              {info.letter}
            </span>
            <h3 className="text-[14px] font-semibold text-ink">{info.label} settings</h3>
          </div>
          <button
            onClick={onClose}
            className="flex h-7 w-7 cursor-pointer items-center justify-center rounded-md text-ink-faint transition hover:bg-sunken hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <div className="space-y-3.5">
            <div>
              <label className="mb-1 block text-[12px] text-ink-muted">Bot Token</label>
              <input
                type="password"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                disabled={clearToken}
                placeholder={channel.has_token ? "•••••••• (leave blank to keep current)" : "Paste the bot token"}
                className="w-full rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none disabled:opacity-50"
              />
              {channel.has_token && (
                <label className="mt-1.5 flex cursor-pointer items-center gap-1.5 text-[12px] text-ink-muted">
                  <input type="checkbox" checked={clearToken} onChange={(e) => setClearToken(e.target.checked)} />
                  Remove stored bot token
                </label>
              )}
            </div>

            {(channel.platform === "slack" || channel.has_app_token) && (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">Slack App-Level Token</label>
                <input
                  type="password"
                  value={appToken}
                  onChange={(e) => setAppToken(e.target.value)}
                  disabled={clearAppToken}
                  placeholder={channel.has_app_token ? "•••••••• (leave blank to keep current)" : "xapp-…"}
                  className="w-full rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none disabled:opacity-50"
                />
                {channel.has_app_token && (
                  <label className="mt-1.5 flex cursor-pointer items-center gap-1.5 text-[12px] text-ink-muted">
                    <input type="checkbox" checked={clearAppToken} onChange={(e) => setClearAppToken(e.target.checked)} />
                    Remove stored app token
                  </label>
                )}
              </div>
            )}

            {channel.platform !== "discord" && (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">Webhook Secret</label>
                <input
                  type="password"
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  disabled={clearSecret}
                  placeholder={
                    channel.has_webhook_secret
                      ? "•••••••• (leave blank to keep current)"
                      : "Secret token for webhook validation"
                  }
                  className="w-full rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none disabled:opacity-50"
                />
                {channel.has_webhook_secret && (
                  <label className="mt-1.5 flex cursor-pointer items-center gap-1.5 text-[12px] text-ink-muted">
                    <input type="checkbox" checked={clearSecret} onChange={(e) => setClearSecret(e.target.checked)} />
                    Remove stored webhook secret
                  </label>
                )}
              </div>
            )}

            <div>
              <label className="mb-1 block text-[12px] text-ink-muted">Mode</label>
              <div className="flex flex-wrap gap-4">
                {modeOptionsFor(channel.platform, channel.supported_modes, channel.mode).map((m) => (
                  <label key={m} className="flex cursor-pointer items-center gap-1.5 text-[13px] text-ink">
                    <input
                      type="radio"
                      checked={mode === m}
                      onChange={() => setMode(m)}
                    />
                    {MODE_LABELS[m] ?? m}
                    {!modesFor(channel.platform, channel.supported_modes).includes(m) ? " (legacy)" : ""}
                  </label>
                ))}
              </div>
              <p className="mt-1.5 text-[11px] text-ink-faint">
                {modeNote(channel.platform, mode, channel.supported_modes)}
              </p>
              {mode === "webhook" && channel.platform !== "discord" && channel.webhook_url && (
                <div className="mt-2">
                  <div className="break-all rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[11px] text-ink-2">
                    {window.location.origin}{channel.webhook_url}
                  </div>
                  <p className="mt-1 text-[11px] text-ink-faint">
                    Set this as your bot's webhook URL
                    {channel.platform === "telegram" ? " via @BotFather → /setwebhook" : ""}
                    {channel.platform === "zalo_oa" ? " in OA Manager → Webhook settings (HTTPS required)" : ""}
                    {channel.platform === "zalo_bot" ? " — CaberOS auto-registers on startup" : ""}
                  </p>
                </div>
              )}
            </div>

            {error && <p className="text-[12px] text-danger">{error}</p>}
          </div>
        </div>

        <div className="flex justify-end gap-2 border-t border-line px-5 py-3.5">
          <Button variant="secondary" onClick={onClose}>Cancel</Button>
          <Button onClick={onSubmit} disabled={saving}>
            {saving ? "Saving…" : "Save"}
          </Button>
        </div>
      </div>
    </div>
  );
}

function AddChannelModal({
  platform,
  setPlatform,
  agentId,
  setAgentId,
  agents,
  channels,
  botToken,
  setBotToken,
  appToken,
  setAppToken,
  webhookSecret,
  setWebhookSecret,
  accessChoice,
  setAccessChoice,
  accessChatIds,
  setAccessChatIds,
  mode,
  setMode,
  saving,
  error,
  onClose,
  onSubmit,
}: {
  platform: string;
  setPlatform: (v: string) => void;
  agentId: string;
  setAgentId: (v: string) => void;
  agents: Agent[];
  channels: ChannelInfo[];
  botToken: string;
  setBotToken: (v: string) => void;
  appToken: string;
  setAppToken: (v: string) => void;
  webhookSecret: string;
  setWebhookSecret: (v: string) => void;
  accessChoice: "" | "open" | "restricted";
  setAccessChoice: (v: "" | "open" | "restricted") => void;
  accessChatIds: string;
  setAccessChatIds: (v: string) => void;
  mode: string;
  setMode: (v: string) => void;
  saving: boolean;
  error: string;
  onClose: () => void;
  onSubmit: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const info = platformInfo(platform);

  // One channel per (platform, agent) — multi-channel means picking a
  // different agent, so only agents without this platform are offered.
  const agentOptions = useMemo(
    () =>
      agents.filter(
        (a) => !channels.some((c) => c.platform === platform && c.agent_id === a.id),
      ),
    [agents, channels, platform],
  );
  useEffect(() => {
    if (agentOptions.length > 0 && !agentOptions.some((a) => a.id === agentId)) {
      setAgentId(agentOptions[0].id);
    }
  }, [agentOptions, agentId, setAgentId]);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 p-4"
      onClick={onClose}
    >
      <div
        className="flex max-h-[85vh] w-full max-w-[440px] flex-col overflow-hidden rounded-2xl border border-line bg-surface shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-line px-5 py-3.5">
          <h3 className="text-[14px] font-semibold text-ink">Add channel</h3>
          <button
            onClick={onClose}
            className="flex h-7 w-7 cursor-pointer items-center justify-center rounded-md text-ink-faint transition hover:bg-sunken hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <div className="space-y-3.5">
            <div>
              <label className="mb-1 block text-[12px] text-ink-muted">Platform</label>
              <div className="grid grid-cols-2 gap-2">
                {PLATFORMS.map((p) => (
                  <button
                    key={p.value}
                    type="button"
                    onClick={() => {
                      setPlatform(p.value);
                      setMode(defaultModeFor(p.value));
                    }}
                    className={`flex cursor-pointer items-center gap-2.5 rounded-lg border px-3 py-2.5 text-left transition ${
                      platform === p.value
                        ? "border-accent bg-accent-tint"
                        : "border-line bg-surface hover:border-ink-faint"
                    }`}
                  >
                    <span
                      className="flex h-7 w-7 items-center justify-center rounded-md text-[12px] font-semibold"
                      style={{ background: p.tileBg, color: p.tileFg }}
                    >
                      {p.letter}
                    </span>
                    <span className="text-[13px] font-medium text-ink">{p.label}</span>
                  </button>
                ))}
              </div>
              <p className="mt-1.5 text-[11px] text-ink-faint">{info.hint}</p>
            </div>

            {agentOptions.length > 0 ? (
              <FieldSelect
                label="Replies with"
                value={agentId}
                options={agentOptions.map((a) => ({ value: a.id, label: a.name }))}
                onChange={setAgentId}
              />
            ) : (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">Replies with</label>
                <p className="rounded-lg border border-line bg-sunken px-3 py-2 text-[12px] text-ink-muted">
                  Every agent already has a {info.label} channel — remove one first or pick
                  another platform.
                </p>
              </div>
            )}

            <div>
              <label className="mb-1 block text-[12px] text-ink-muted">Bot Token</label>
              <input
                type="password"
                value={botToken}
                onChange={(e) => setBotToken(e.target.value)}
                placeholder={platform === "slack" ? "xoxb-…" : "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"}
                className="w-full rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
              />
            </div>

            {platform === "slack" && (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">Slack App-Level Token</label>
                <input
                  type="password"
                  value={appToken}
                  onChange={(e) => setAppToken(e.target.value)}
                  placeholder="xapp-…"
                  className="w-full rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
                />
              </div>
            )}

            {platform !== "discord" && (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">
                  Webhook Secret (optional)
                </label>
                <input
                  type="password"
                  value={webhookSecret}
                  onChange={(e) => setWebhookSecret(e.target.value)}
                  placeholder="Secret token for webhook validation"
                  className="w-full rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
                />
              </div>
            )}

            {requiresExplicitAccess(platform) && (
              <div>
                <label className="mb-1 block text-[12px] text-ink-muted">Who may message this agent?</label>
                <div className="space-y-2">
                  <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-line bg-surface px-3 py-2">
                    <input
                      type="radio"
                      className="mt-0.5"
                      checked={accessChoice === "open"}
                      onChange={() => setAccessChoice("open")}
                    />
                    <span>
                      <span className="block text-[13px] font-medium text-ink">Open access</span>
                      <span className="block text-[11px] text-ink-faint">Anyone who finds the bot may message it.</span>
                    </span>
                  </label>
                  <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-line bg-surface px-3 py-2">
                    <input
                      type="radio"
                      className="mt-0.5"
                      checked={accessChoice === "restricted"}
                      onChange={() => setAccessChoice("restricted")}
                    />
                    <span>
                      <span className="block text-[13px] font-medium text-ink">Allowed chat IDs only</span>
                      <span className="block text-[11px] text-ink-faint">Only the channel/chat IDs you choose may reach the agent.</span>
                    </span>
                  </label>
                </div>
                {accessChoice === "restricted" && (
                  <input
                    type="text"
                    value={accessChatIds}
                    onChange={(e) => setAccessChatIds(e.target.value)}
                    placeholder="Comma-separated IDs — empty blocks all chats"
                    className="mt-2 w-full rounded-lg border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink placeholder:text-ink-faint focus:border-accent focus:outline-none"
                  />
                )}
                <p className="mt-2 text-[11px] leading-relaxed text-ink-faint">
                  In group channels, participants in an allowed conversation can approve,
                  reject or answer actions for that same conversation. Actor identities are
                  recorded, but CaberOS does not add per-person roles. Choose open access
                  only when that authority is acceptable.
                </p>
              </div>
            )}

            <div>
              <label className="mb-1 block text-[12px] text-ink-muted">Mode</label>
              <div className="flex flex-wrap gap-4">
                {modesFor(platform).map((m) => (
                  <label key={m} className="flex cursor-pointer items-center gap-1.5 text-[13px] text-ink">
                    <input
                      type="radio"
                      checked={mode === m}
                      onChange={() => setMode(m)}
                    />
                    {MODE_LABELS[m] ?? m}
                  </label>
                ))}
              </div>
              <p className="mt-1.5 text-[11px] text-ink-faint">
                {modeNote(platform, mode)}
              </p>
            </div>

            {error && <p className="text-[12px] text-danger">{error}</p>}
          </div>
        </div>

        <div className="flex justify-end gap-2 border-t border-line px-5 py-3.5">
          <Button variant="secondary" onClick={onClose}>Cancel</Button>
          <Button onClick={onSubmit} disabled={saving || agentOptions.length === 0}>
            {saving ? "Saving…" : "Add channel"}
          </Button>
        </div>
      </div>
    </div>
  );
}
