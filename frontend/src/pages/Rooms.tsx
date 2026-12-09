import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft,
  ArrowUpRight,
  Archive,
  Bot,
  Camera,
  Check,
  Loader2,
  FolderOpen,
  MessagesSquare,
  Mic,
  Paperclip,
  Plus,
  Reply,
  SendHorizonal,
  ShieldCheck,
  Sparkles,
  Square,
  User,
  Users,
  X,
} from "lucide-react";
import { api, ApiError, roomFileBackend } from "@/lib/api";
import type { Agent, Room, RoomFile, RoomInvocation, RoomMessage, SkillInfo } from "@/lib/types";
import type { ActiveElicitation } from "@/pages/conversation/types";
import {
  DashboardSidebar,
  NAV_ROUTES,
  type NavKey,
} from "@/components/DashboardSidebar";
import { PageHeader } from "@/components/ui/page-header";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Select } from "@/components/ui/select";
import { StatusWord } from "@/components/ui/status-word";
import { JumpToLatestButton } from "@/components/ui/jump-to-latest";
import { Markdown } from "@/components/Markdown";
import { MessageRow, StreamingMessage } from "@/pages/conversation/messages";
import { ProcessSteps } from "@/components/ProcessSteps";
import { applyRoomStreamEvent, createRoomStream, resolveRoomQuestion, type RoomStream } from "./rooms/stream";
import { hasMentionToken, mentionOptions, mentionQueryAt, type MentionOption } from "./rooms/mention";
import { commonSkills, unionSkills } from "./rooms/skills";
import { useRoomView } from "./rooms/view-state";
import { RoomFilesPanel } from "./rooms/files";
import { useObjectUrl } from "@/components/previews/useObjectUrl";
import { RoomAvatar } from "./rooms/avatar";
import { RoomEditDialog } from "./rooms/edit-dialog";
import { MacTitlebarSpacer } from "@/components/MacTitlebarSpacer";
import { formatClock } from "@/lib/time";
import { useDictation } from "@/lib/useDictation";
import { setFocusedEntities } from "@/lib/focusRegistry";
import { markReadForFocusedEntities } from "@/lib/notificationStore";
import { cn } from "@/lib/utils";

const ACTIVE_STATUSES = new Set(["pending", "running", "awaiting_approval"]);

function isActive(invocation: RoomInvocation) {
  return ACTIVE_STATUSES.has(invocation.status);
}

function statusLabel(status: string, awaitingInput = false) {
  if (awaitingInput) return "Awaiting input";
  if (status === "awaiting_approval") return "Awaiting approval";
  if (status === "running") return "Running";
  if (status === "pending") return "Starting";
  if (status === "completed") return "Completed";
  if (status === "failed") return "Failed";
  if (status === "stopped") return "Stopped";
  if (status === "interrupted") return "Interrupted";
  return status;
}

export function Rooms() {
  const { roomId } = useParams<{ roomId?: string }>();
  const { hash } = useLocation();
  const targetRun = hash.startsWith("#run-") ? hash.slice(5) : null;
  const navigate = useNavigate();
  const [rooms, setRooms] = useState<Room[]>([]);
  const [room, setRoom] = useState<Room | null>(null);
  const [messages, setMessages] = useState<RoomMessage[]>([]);
  const messagesRef = useRef<RoomMessage[]>([]);
  const historyCursor = useRef<string | undefined>(undefined);
  const currentRoomId = useRef(roomId);
  currentRoomId.current = roomId;
  messagesRef.current = messages;
  const [hasMore, setHasMore] = useState(false);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingRooms, setLoadingRooms] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [newRoomName, setNewRoomName] = useState("");
  const [memberToAdd, setMemberToAdd] = useState("");
  const { view, update: updateView, setText, setRecipients, setReplyTo } = useRoomView(roomId);
  const { text, replyTo } = view;
  const recipients = useMemo(() => new Map(view.recipients), [view.recipients]);
  const viewRef = useRef(view);
  viewRef.current = view;
  const [sending, setSending] = useState(false);
  const [mention, setMention] = useState<{
    start: number;
    end: number;
    query: string;
    index: number;
  } | null>(null);
  const mentionSuppressRef = useRef<{ text: string; caret: number } | null>(null);
  const [skillsByAgent, setSkillsByAgent] = useState<Record<string, SkillInfo[]>>({});
  const [skillIndex, setSkillIndex] = useState(0);
  const [skillDismissed, setSkillDismissed] = useState(false);
  const [recipientMenuOpen, setRecipientMenuOpen] = useState(false);
  const recipientMenuRef = useRef<HTMLDivElement>(null);
  const [showJump, setShowJump] = useState(false);
  const prefersReducedMotion = useRef(
    typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
  const [dragging, setDragging] = useState(false);
  const [attaching, setAttaching] = useState(false);
  const dragCounter = useRef(0);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [creating, setCreating] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [membersOpen, setMembersOpen] = useState(false);
  const [filesOpen, setFilesOpen] = useState(false);
  const [shareSource, setShareSource] = useState<RoomInvocation | null>(null);
  const [filePreview, setFilePreview] = useState<RoomFile | null>(null);
  const timelineRef = useRef<HTMLDivElement>(null);
  const restoreScroll = useRef(true);
  const prependAnchor = useRef<{ height: number; top: number } | null>(null);
  const readerAnchor = useRef<{ id: string; top: number } | null>(null);
  const followRef = useRef(true);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const membersToggleRef = useRef<HTMLButtonElement>(null);
  const membersPanelRef = useRef<HTMLElement>(null);
  const [editingRoom, setEditingRoom] = useState<Room | null>(null);
  const [streams, setStreams] = useState<Map<string, RoomStream>>(new Map());
  const streamMeta = useRef(
    new Map<string, { runId: string; lastEventId: number; controller: AbortController }>(),
  );
  const streamCursors = useRef(
    new Map<string, { runId: string; lastEventId: number }>(),
  );
  const loadDetailRef = useRef<() => void>(() => {});
  const detailSequence = useRef(0);

  const updateStream = useCallback(
    (invocationId: string, event: string, data: any, id = 0) => {
      setStreams((current) => {
        const next = new Map(current);
        const prev = next.get(invocationId) ?? createRoomStream();
        next.set(invocationId, applyRoomStreamEvent(prev, event, data, id));
        return next;
      });
    },
    [],
  );

  const streamRun = useCallback(
    async (invocation: RoomInvocation) => {
      if (!invocation.run_id) return;
      const ownerRoom = currentRoomId.current;
      const key = invocation.id;
      const existing = streamMeta.current.get(key);
      if (existing?.runId === invocation.run_id && !existing.controller.signal.aborted) return;
      existing?.controller.abort();
      const cursor = streamCursors.current.get(key);
      const controller = new AbortController();
      let lastEventId = cursor?.runId === invocation.run_id ? cursor.lastEventId : 0;
      const meta = { runId: invocation.run_id, lastEventId, controller };
      streamMeta.current.set(key, meta);
      try {
        for await (const { event, data, id } of api.streamRunEvents(
          invocation.agent_id,
          invocation.run_id,
          lastEventId,
          controller.signal,
        )) {
          if (controller.signal.aborted || currentRoomId.current !== ownerRoom) break;
          if (id > lastEventId) {
            lastEventId = id;
            meta.lastEventId = id;
            const activeCursor = streamCursors.current.get(key);
            if (activeCursor?.runId === invocation.run_id) {
              activeCursor.lastEventId = id;
            } else if (cursor?.runId !== invocation.run_id) {
              streamCursors.current.set(key, {
                runId: invocation.run_id,
                lastEventId: id,
              });
            }
          }
          updateStream(key, event, data, id);
          if (event === "message_complete") {
            window.setTimeout(() => {
              void loadDetailRef.current();
            }, 0);
          }
        }
      } catch {
        // Aborted or stream ended — polling reconciles durable status.
      } finally {
        if (streamMeta.current.get(key) === meta) streamMeta.current.delete(key);
      }
    },
    [updateStream],
  );

  const reconcileStreams = useCallback(
    (pageMessages: RoomMessage[], activeInvocations: RoomInvocation[] = []) => {
      const active = new Map<string, RoomInvocation>();
      for (const invocation of activeInvocations) {
        if (isActive(invocation) && invocation.run_id) active.set(invocation.id, invocation);
      }
      for (const message of pageMessages) {
        for (const invocation of message.invocations) {
          if (isActive(invocation) && invocation.run_id) active.set(invocation.id, invocation);
          else active.delete(invocation.id);
        }
      }
      for (const [key, meta] of Array.from(streamMeta.current.entries())) {
        if (!active.has(key) || active.get(key)?.run_id !== meta.runId) {
          meta.controller.abort();
          streamMeta.current.delete(key);
          streamCursors.current.delete(key);
        }
      }
      for (const invocation of active.values()) void streamRun(invocation);
      setStreams((current) => {
        const next = new Map(current);
        for (const key of Array.from(next.keys())) {
          if (!active.has(key)) {
            next.delete(key);
            streamCursors.current.delete(key);
          }
        }
        return next;
      });
    },
    [streamRun],
  );

  const loadRooms = useCallback(async () => {
    try {
      setRooms(await api.listRooms());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't load rooms");
    } finally {
      setLoadingRooms(false);
    }
  }, []);

  const loadDetail = useCallback(async () => {
    if (!roomId) return null;
    const sequence = ++detailSequence.current;
    const initialHistory = !historyCursor.current;
    const historyPages = viewRef.current.historyPages;
    try {
      const [nextRoom, page] = await Promise.all([
        api.getRoom(roomId),
        api.listRoomMessages(roomId, 50),
      ]);
      if (currentRoomId.current !== roomId) return null;
      if (initialHistory) {
        let cursor = page.messages[0]?.id;
        for (let index = 1; index < historyPages && page.has_more && cursor; index++) {
          const earlier = await api.listRoomMessages(roomId, 50, cursor);
          if (currentRoomId.current !== roomId) return null;
          page.messages = [...earlier.messages, ...page.messages];
          page.has_more = earlier.has_more;
          cursor = earlier.messages[0]?.id;
        }
      }
      const pageIds = new Set(page.messages.map((message) => message.id));
      const refreshed = await Promise.all(
        messagesRef.current
          .filter((message) => !pageIds.has(message.id) && message.invocations.some(isActive))
          .map((message) => api.getRoomMessage(roomId, message.id)),
      );
      if (currentRoomId.current !== roomId) return null;
      const linked = targetRun ? await api.getRoomRunMessage(roomId, targetRun) : null;
      if (currentRoomId.current !== roomId || sequence !== detailSequence.current) return null;
      if (!historyCursor.current) historyCursor.current = page.messages[0]?.id;
      setRoom(nextRoom);
      setMessages((current) => {
        const pageIds = new Set(page.messages.map((message) => message.id));
        const byId = new Map<string, RoomMessage>();
        for (const message of current) {
          if (!pageIds.has(message.id)) byId.set(message.id, message);
        }
        for (const message of nextRoom.active_messages ?? []) {
          byId.set(message.id, message);
        }
        for (const message of page.messages) {
          byId.set(message.id, message);
        }
        for (const message of refreshed) byId.set(message.id, message);
        for (const message of linked?.messages ?? []) byId.set(message.id, message);
        return [...byId.values()].sort((a, b) => a.seq - b.seq);
      });
      reconcileStreams(
        [...(nextRoom.active_messages ?? []), ...page.messages, ...refreshed, ...(linked?.messages ?? [])],
        nextRoom.active_invocations ?? [],
      );
      setError(null);
      return page;
    } catch (e) {
      if (currentRoomId.current !== roomId || sequence !== detailSequence.current) return null;
      setError(e instanceof Error ? e.message : "Couldn't load room");
      return null;
    } finally {
      if (currentRoomId.current === roomId && sequence === detailSequence.current) setLoading(false);
    }
  }, [roomId, reconcileStreams, targetRun]);

  useEffect(() => {
    loadDetailRef.current = () => {
      void loadDetail();
    };
  }, [loadDetail]);

  useEffect(() => {
    setLoading(true);
    void loadRooms();
    void api
      .listAgents()
      .then(setAgents)
      .catch(() => {});
  }, [loadRooms]);

  useEffect(() => {
    const metas = streamMeta.current;
    const cursors = streamCursors.current;
    return () => {
      for (const meta of metas.values()) meta.controller.abort();
      metas.clear();
      cursors.clear();
    };
  }, [roomId]);

  useEffect(() => {
    setLoading(true);
    setRoom(null);
    setMembersOpen(false);
    setFilesOpen(false);
    followRef.current = viewRef.current.follow;
    restoreScroll.current = true;
    readerAnchor.current = null;
    setMessages([]);
    messagesRef.current = [];
    historyCursor.current = undefined;
    setHasMore(false);
    setLoadingEarlier(false);
    setSending(false);
    void loadDetail().then((page) => {
      if (page) setHasMore(page.has_more);
    });
  }, [loadDetail]);

  // W9 — declare the open room so notifications deep-linking into it
  // suppress their pings and auto-read (inbox still records).
  useEffect(() => {
    if (!roomId) return;
    const keys = [`room:${roomId}`];
    setFocusedEntities(keys);
    markReadForFocusedEntities(keys);
    return () => setFocusedEntities([]);
  }, [roomId]);

  useEffect(() => {
    if (!recipientMenuOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!recipientMenuRef.current?.contains(event.target as Node)) {
        setRecipientMenuOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setRecipientMenuOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [recipientMenuOpen]);

  const hasActiveWork = useMemo(
    () => messages.some((m) => m.invocations.some(isActive)),
    [messages],
  );

  useEffect(() => {
    if (!roomId) return;
    const interval = setInterval(
      () => {
        void loadDetail();
      },
      hasActiveWork ? 1500 : 5000,
    );
    return () => clearInterval(interval);
  }, [hasActiveWork, loadDetail, roomId]);

  useLayoutEffect(() => {
    const node = timelineRef.current;
    if (!node || loading) return;
    if (restoreScroll.current) {
      node.scrollTop = viewRef.current.scrollTop;
      const target = targetRun ? document.getElementById(`run-${targetRun}`) : null;
      if (target) {
        target.scrollIntoView({ block: "center" });
        followRef.current = false;
      }
      restoreScroll.current = false;
    } else if (prependAnchor.current) {
      node.scrollTop = prependAnchor.current.top + node.scrollHeight - prependAnchor.current.height;
      prependAnchor.current = null;
    } else if (!followRef.current && readerAnchor.current) {
      const anchor = Array.from(node.querySelectorAll<HTMLElement>("[data-scroll-anchor]"))
        .find((item) => item.dataset.scrollAnchor === readerAnchor.current?.id);
      if (anchor) node.scrollTop += anchor.getBoundingClientRect().top - readerAnchor.current.top;
    }
    if (followRef.current && node) node.scrollTop = node.scrollHeight;
  }, [messages, streams, loading, targetRun]);

  useEffect(() => {
    if (membersOpen) membersPanelRef.current?.focus();
  }, [membersOpen]);

  const closeMembers = () => {
    setMembersOpen(false);
    membersToggleRef.current?.focus();
  };

  const handleLogout = async () => {
    try {
      await api.logout();
    } catch {}
    window.location.assign("/login");
  };

  const handleNavigate = (page: NavKey) => navigate(NAV_ROUTES[page]);

  const createRoom = async () => {
    const name = newRoomName.trim();
    if (!name || creating) return;
    setCreating(true);
    try {
      const created = await api.createRoom(name);
      setNewRoomName("");
      setShowCreate(false);
      await loadRooms();
      navigate(`/rooms/${created.id}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't create room");
    } finally {
      setCreating(false);
    }
  };

  const addMember = async () => {
    if (!room || !memberToAdd) return;
    try {
      const updated = await api.addRoomMember(room.id, memberToAdd);
      setRoom(updated);
      setMemberToAdd("");
      await loadRooms();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't add member");
    }
  };

  const removeMember = async (agentId: string) => {
    if (!room) return;
    try {
      const updated = await api.removeRoomMember(room.id, agentId);
      setRoom(updated);
      setRecipients((current) => {
        const next = new Map(current);
        next.delete(agentId);
        return next;
      });
      updateView((current) => {
        if (!(agentId in current.mentions)) return current;
        const mentions = { ...current.mentions };
        delete mentions[agentId];
        return { ...current, mentions };
      });
      await loadRooms();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't remove member");
    }
  };

  const archiveRoom = async () => {
    if (!room) return;
    try {
      const updated = await api.archiveRoom(room.id);
      setRoom(updated);
      await loadRooms();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't archive room");
    }
  };

  const toggleRecipient = (agentId: string, agentName: string) => {
    const wasSelected = recipients.has(agentId);
    setRecipients((current) => {
      const next = new Map(current);
      if (next.has(agentId)) next.delete(agentId);
      else next.set(agentId, agentName);
      return next;
    });
    if (wasSelected) {
      updateView((current) => {
        if (!(agentId in current.mentions)) return current;
        const mentions = { ...current.mentions };
        delete mentions[agentId];
        return { ...current, mentions };
      });
    }
  };

  const selectAllMembers = () => {
    if (!room) return;
    setRecipients(
      () =>
        new Map(
          room.members.map((member) => [
            member.agent_id,
            memberLabels.get(member.agent_id) ?? member.agent_name,
          ]),
        ),
    );
  };

  const submit = async () => {
    if (!room || !text.trim() || sending) return;
    setSending(true);
    setError(null);
    const signature = (draft: typeof view) => JSON.stringify([
      draft.text.trim(), draft.recipients.map(([id]) => id), draft.replyTo?.id,
      ...(draft.files.length ? [draft.files.map((file) => file.id)] : []),
    ]);
    const payload = signature(view);
    const key = view.submission?.payload === payload ? view.submission.key : crypto.randomUUID();
    updateView((current) => ({ ...current, submission: { payload, key } }));
    try {
      await api.postRoomMessage(
        room.id,
        text.trim(),
        Array.from(recipients.keys()),
        key,
        replyTo?.id,
        view.files.map((file) => file.id),
      );
      if (currentRoomId.current !== room.id) return;
      updateView((current) => current.submission?.key !== key ? current : {
        ...current,
        submission: null,
        ...(signature(current) === payload ? { text: "", recipients: [], mentions: {}, replyTo: null, files: [] } : {}),
      });
      if (signature(viewRef.current) === payload) followRef.current = true;
      await loadDetail();
    } catch (e) {
      if (currentRoomId.current === room.id) {
        setError(e instanceof Error ? e.message : "Couldn't send message");
      }
    } finally {
      if (currentRoomId.current === room.id) setSending(false);
    }
  };

  const attachFiles = async (files: FileList | File[]) => {
    if (!room || attaching) return;
    const list = Array.from(files);
    if (!list.length) return;
    setAttaching(true);
    setError(null);
    try {
      for (const file of list) {
        if (
          file.size > 20 * 1024 * 1024 ||
          (file.type.startsWith("image/") && file.size > 15 * 1024 * 1024)
        ) {
          setError(`${file.name}: files must be at most 20 MiB; images at most 15 MiB.`);
          continue;
        }
        const shared = await api.uploadRoomFile(room.id, file);
        updateView((current) => {
          if (current.files.some((item) => item.id === shared.id)) return current;
          const total = current.files.reduce((sum, item) => sum + item.byte_size, 0);
          if (current.files.length >= 8 || total + shared.byte_size > 40 * 1024 * 1024) {
            return current;
          }
          return { ...current, files: [...current.files, shared] };
        });
      }
      await loadDetail();
    } catch (e) {
      if (currentRoomId.current === room.id) {
        setError(e instanceof Error ? e.message : "Couldn't attach file");
      }
    } finally {
      if (currentRoomId.current === room.id) setAttaching(false);
    }
  };

  const loadEarlier = async () => {
    if (!roomId || loadingEarlier || messages.length === 0) return;
    const beforeId = historyCursor.current;
    setLoadingEarlier(true);
    try {
      const page = await api.listRoomMessages(roomId, 50, beforeId);
      if (currentRoomId.current !== roomId) return;
      const node = timelineRef.current;
      if (node) prependAnchor.current = { height: node.scrollHeight, top: node.scrollTop };
      updateView((current) => ({ ...current, historyPages: current.historyPages + 1 }));
      historyCursor.current = page.messages[0]?.id ?? beforeId;
      setMessages((current) => {
        const known = new Set(current.map((message) => message.id));
        return [
          ...page.messages.filter((message) => !known.has(message.id)),
          ...current,
        ].sort((a, b) => a.seq - b.seq);
      });
      setHasMore(page.has_more);
      setError(null);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Couldn't load earlier messages",
      );
    } finally {
      setLoadingEarlier(false);
    }
  };

  const stopInvocation = async (invocation: RoomInvocation) => {
    if (!invocation.run_id) return;
    try {
      await api.stopRun(invocation.agent_id, invocation.run_id);
      await loadDetail();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't stop run");
    }
  };

  const retryInvocation = async (invocation: RoomInvocation) => {
    if (!room) return;
    const warning =
      "Retrying may repeat side effects that already completed. Continue?";
    if (!window.confirm(warning)) return;
    const key = view.retries[invocation.id] ?? crypto.randomUUID();
    updateView((current) => ({ ...current, retries: { ...current.retries, [invocation.id]: key } }));
    try {
      await api.retryRoomInvocation(room.id, invocation.id, key);
      updateView((current) => {
        const retries = { ...current.retries };
        delete retries[invocation.id];
        return { ...current, retries };
      });
      await loadDetail();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't retry invocation");
    }
  };

  const respondElicitation = async (invocationId: string, elicitation: ActiveElicitation, response: string) => {
    try {
      await api.respondToElicitation(elicitation.id, response);
    } catch (e) {
      // 409 = the question already reached a terminal state elsewhere —
      // resolve the local card instead of leaving a dead prompt up.
      if (!(e instanceof ApiError && e.status === 409)) {
        setError(e instanceof Error ? e.message : "Couldn't send answer");
        return;
      }
    }
    setStreams((current) => {
      const next = new Map(current);
      const prev = next.get(invocationId);
      if (prev) next.set(invocationId, resolveRoomQuestion(prev, elicitation.id));
      return next;
    });
  };

  const availableAgents = useMemo(() => {
    const memberIds = new Set(room?.members.map((m) => m.agent_id) ?? []);
    return agents.filter((a) => a.enabled && !memberIds.has(a.id));
  }, [agents, room]);

  const memberLabels = useMemo(() => {
    const counts = new Map<string, number>();
    for (const member of room?.members ?? []) {
      counts.set(member.agent_name, (counts.get(member.agent_name) ?? 0) + 1);
    }
    return new Map(
      (room?.members ?? []).map((member) => [
        member.agent_id,
        (counts.get(member.agent_name) ?? 0) > 1
          ? `${member.agent_name} (${member.agent_id.slice(0, 8)})`
          : member.agent_name,
      ]),
    );
  }, [room]);

  const mentionMembers = useMemo(
    () =>
      (room?.members ?? []).map((member) => ({
        agent_id: member.agent_id,
        label: memberLabels.get(member.agent_id) ?? member.agent_name,
      })),
    [room, memberLabels],
  );

  const mentionQuery = useMemo(() => {
    if (!mention) return null;
    const found = mentionQueryAt(text, mention.end);
    return found && found.start === mention.start && found.query === mention.query
      ? mention
      : null;
  }, [mention, text]);

  const options = useMemo(
    () => (mentionQuery ? mentionOptions(mentionQuery.query, mentionMembers) : []),
    [mentionQuery, mentionMembers],
  );
  const activeMention = mentionQuery && options.length > 0 ? mentionQuery : null;
  const mentionIndex = activeMention
    ? Math.min(activeMention.index, options.length - 1)
    : 0;

  const memberKey = (room?.members ?? [])
    .map((member) => member.agent_id)
    .sort()
    .join(",");
  useEffect(() => {
    const ids = memberKey ? memberKey.split(",") : [];
    if (!ids.length) {
      setSkillsByAgent({});
      return;
    }
    let cancelled = false;
    void Promise.all(
      ids.map(async (agentId) => {
        try {
          return [agentId, await api.listAvailableSkills(agentId)] as const;
        } catch {
          return [agentId, [] as SkillInfo[]] as const;
        }
      }),
    ).then((entries) => {
      if (!cancelled) setSkillsByAgent(Object.fromEntries(entries));
    });
    return () => {
      cancelled = true;
    };
  }, [memberKey]);

  const skillQuery = text.startsWith("/")
    ? text.match(/^\/([a-z0-9-]*)$/)?.[1] ?? null
    : null;
  const skillOptions = useMemo(() => {
    if (skillQuery === null) return [];
    const agentIds = recipients.size
      ? [...recipients.keys()]
      : mentionMembers.map((member) => member.agent_id);
    const lists = agentIds.map((id) => skillsByAgent[id] ?? []);
    const base = recipients.size ? commonSkills(lists) : unionSkills(lists);
    return base.filter((skill) => skill.name.startsWith(skillQuery));
  }, [skillQuery, recipients, mentionMembers, skillsByAgent]);
  const showSkillMenu =
    skillQuery !== null && skillOptions.length > 0 && !skillDismissed && !activeMention;
  const skillMenuIndex = Math.min(skillIndex, skillOptions.length - 1);

  useEffect(() => {
    setSkillIndex(0);
    setSkillDismissed(false);
  }, [skillQuery]);

  const syncMention = () => {
    const el = composerRef.current;
    if (!el) {
      setMention(null);
      return;
    }
    const caret = el.selectionStart ?? el.value.length;
    const suppress = mentionSuppressRef.current;
    if (suppress && el.value === suppress.text && caret === suppress.caret) {
      setMention(null);
      return;
    }
    mentionSuppressRef.current = null;
    const found = mentionQueryAt(el.value, caret);
    setMention((current) =>
      found
        ? current && current.start === found.start && current.query === found.query
          ? current
          : { ...found, index: 0 }
        : null,
    );
  };

  const draftText = (next: string) => {
    setText(next);
    updateView((current) => {
      const stale = Object.entries(current.mentions).filter(
        ([, token]) => !hasMentionToken(next, token),
      );
      if (!stale.length) return current;
      const drop = new Set(stale.map(([id]) => id));
      const mentions = { ...current.mentions };
      for (const id of drop) delete mentions[id];
      return {
        ...current,
        mentions,
        recipients: current.recipients.filter(([id]) => !drop.has(id)),
      };
    });
  };

  const applySkill = (name: string) => {
    draftText(`/${name} `);
    setSkillDismissed(true);
    requestAnimationFrame(() => composerRef.current?.focus());
  };

  const applyMention = (option: MentionOption) => {
    if (!activeMention) return;
    const after = text.slice(activeMention.end);
    const separator = after === "" || !/^\s/.test(after) ? " " : "";
    const token = option.kind === "everyone" ? "@Everyone" : `@${option.label}`;
    const next = `${text.slice(0, activeMention.start)}@${option.label}${separator}${after}`;
    const caret = activeMention.start + option.label.length + separator.length + 1;
    draftText(next);
    setMention(null);
    mentionSuppressRef.current = { text: next, caret };
    if (option.kind === "everyone") {
      setRecipients(
        new Map(
          mentionMembers.map((member) => [member.agent_id, member.label]),
        ),
      );
      updateView((current) => ({
        ...current,
        mentions: {
          ...current.mentions,
          ...Object.fromEntries(mentionMembers.map((m) => [m.agent_id, token])),
        },
      }));
    } else {
      setRecipients((current) =>
        current.has(option.id)
          ? current
          : new Map(current).set(option.id, option.label),
      );
      updateView((current) => ({
        ...current,
        mentions: { ...current.mentions, [option.id]: token },
      }));
    }
    requestAnimationFrame(() => {
      const el = composerRef.current;
      el?.focus();
      el?.setSelectionRange(caret, caret);
    });
  };

  // Voice dictation lands in the editable draft at the caret — never
  // clobbers existing text and never auto-sends (same as agent chat).
  const insertTranscript = (transcript: string) => {
    const el = composerRef.current;
    const start = el ? el.selectionStart : -1;
    const end = el ? el.selectionEnd : -1;
    const pos = start >= 0 ? start : text.length;
    const endPos = end >= 0 ? end : pos;
    const before = text.slice(0, pos);
    const after = text.slice(endPos);
    const sepL = before && !/\s$/.test(before) ? " " : "";
    const sepR = after && !/^\s/.test(after) ? " " : "";
    const caretPos = (before + sepL + transcript).length;
    draftText(before + sepL + transcript + sepR + after);
    requestAnimationFrame(() => {
      const node = composerRef.current;
      if (!node) return;
      node.focus();
      node.setSelectionRange(caretPos, caretPos);
    });
  };
  const {
    dictation,
    sttReady,
    recordSecs,
    levels,
    startDictation,
    stopDictation,
    cancelDictation,
  } = useDictation({ insertTranscript, onNote: setError });

  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 192)}px`;
  }, [text]);

  const chooseReply = (message: RoomMessage, invocation?: RoomInvocation) => {
    setReplyTo(message);
    if (invocation) {
      setRecipients(
        () => new Map([[invocation.agent_id, invocation.agent_name]]),
      );
    }
    composerRef.current?.focus();
  };

  const createForm = showCreate && (
    <form
      className="rounded-lg border border-line bg-surface p-3"
      onSubmit={(e) => {
        e.preventDefault();
        void createRoom();
      }}
    >
      <label
        htmlFor="room-name"
        className="mb-2 block text-[12px] font-medium text-ink"
      >
        Room name
      </label>
      <input
        id="room-name"
        autoFocus
        value={newRoomName}
        onChange={(e) => setNewRoomName(e.target.value)}
        placeholder="e.g. Product launch"
        className="h-9 w-full min-w-0 rounded-md border border-line bg-ground px-3 text-[13px] text-ink outline-none focus:border-accent"
      />
      <div className="mt-3 flex justify-end gap-2">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={() => setShowCreate(false)}
        >
          Cancel
        </Button>
        <Button
          type="submit"
          size="sm"
          disabled={!newRoomName.trim() || creating}
        >
          {creating ? "Creating…" : "Create room"}
        </Button>
      </div>
    </form>
  );

  return (
    <div className="flex h-dvh overflow-hidden bg-ground">
      <DashboardSidebar
        active="rooms"
        onNavigate={handleNavigate}
        onLogout={handleLogout}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed(!sidebarCollapsed)}
      />
      {editingRoom && (
        <RoomEditDialog key={editingRoom.id} room={editingRoom}
          onUpdated={(updated) => {
            setRooms((current) => current.map((item) => item.id === updated.id ? updated : item));
            setRoom((current) => current?.id === updated.id ? updated : current);
            setEditingRoom(updated);
          }}
          onClose={() => setEditingRoom(null)} />
      )}

      {!roomId ? (
        <main className="min-w-0 flex-1 overflow-y-auto">
          <PageHeader
            className="px-5 sm:px-8"
            breadcrumbs={[{ label: "Workspace" }, { label: "Rooms" }]}
            title="Rooms"
            subtitle="Bring your agents together. Keep the conversation in one place."
            actions={
              <Button
                onClick={() => setShowCreate(!showCreate)}
                aria-expanded={showCreate}
              >
                <Plus /> New room
              </Button>
            }
          />
          <div className="mx-auto max-w-5xl space-y-6 px-5 pb-8 pt-3 sm:px-8">
            {error && <RoomError message={error} />}
            {showCreate && <div className="max-w-md">{createForm}</div>}
            <div className="flex items-start gap-3 rounded-lg border border-line px-4 py-4">
              <MessagesSquare className="mt-0.5 h-5 w-5 shrink-0 text-accent" />
              <div className="text-[13px] leading-5 text-ink-muted">
                <p className="font-medium text-ink">
                  A shared conversation, not a shared identity.
                </p>
                <p>
                  Add existing agents, leave notes, and choose who responds.
                  Each agent keeps its own private session.
                </p>
              </div>
            </div>
            {loadingRooms ? (
              <p className="py-10 text-center text-[13px] text-ink-muted">
                Loading rooms…
              </p>
            ) : rooms.length === 0 ? (
              <EmptyState
                icon={MessagesSquare}
                title="A place to work together"
              >
                Create your first room, add your agents, and give them something
                to work on.
              </EmptyState>
            ) : (
              <>
                <div className="flex items-center justify-between">
                  <h2 className="text-[14px] font-medium text-ink">
                    Your rooms
                  </h2>
                  <span className="font-mono text-[11px] text-ink-faint">
                    {rooms.length} total
                  </span>
                </div>
                <div className="grid gap-4 sm:grid-cols-2">
                  {rooms.map((item) => (
                    <div
                      key={item.id}
                      className="group relative flex min-w-0 flex-col rounded-lg border border-line bg-surface p-5 text-left transition-colors hover:border-accent/40"
                    >
                      <div className="mb-5 flex w-full items-center justify-between">
                        <button type="button" aria-label={`Edit ${item.name}`}
                          disabled={item.status === "archived"}
                          onClick={() => setEditingRoom(item)}
                          className="relative z-10 rounded-md hover:opacity-80 focus-visible:outline-2 focus-visible:outline-accent">
                          <RoomAvatar roomId={item.id} hasAvatar={item.has_avatar} version={item.updated_at}
                            className="h-9 w-9" fallback={<MessagesSquare className="h-4 w-4" />} />
                        </button>
                        {item.status === "archived" ? (
                          <span className="flex items-center gap-1 text-[11px] text-ink-faint">
                            <Archive className="h-3 w-3" /> Archived
                          </span>
                        ) : (
                          <ArrowUpRight className="h-4 w-4 text-ink-faint transition-colors group-hover:text-accent" />
                        )}
                      </div>
                      <Link to={`/rooms/${item.id}`} className="after:absolute after:inset-0 focus-visible:outline-2 focus-visible:outline-accent">
                        <h3 className="w-full truncate text-[16px] font-semibold text-ink">
                          {item.name}
                        </h3>
                        {item.description && <p className="mt-1 line-clamp-2 text-[13px] text-ink-muted">{item.description}</p>}
                        <div className="mt-2 flex items-center gap-2 text-[12px] text-ink-muted">
                          <Users className="h-3.5 w-3.5" />
                          {item.member_count} agent
                          {item.member_count === 1 ? "" : "s"}
                          <span className="text-line">/</span>
                          {item.status === "archived"
                            ? "Read-only"
                            : "Shared conversation"}
                        </div>
                      </Link>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        </main>
      ) : (
        <div className="flex min-w-0 flex-1">
          <aside
            aria-label="Room navigation"
            className="hidden w-56 shrink-0 flex-col border-r border-line lg:flex"
          >
            <MacTitlebarSpacer />
            <div className="flex h-[76px] shrink-0 items-center justify-between px-4">
              <button
                onClick={() => navigate("/rooms")}
                className="flex items-center gap-2 text-[13px] font-medium text-ink-muted hover:text-ink"
              >
                <ArrowLeft className="h-3.5 w-3.5" /> All rooms
              </button>
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label="New room"
                onClick={() => setShowCreate(!showCreate)}
              >
                <Plus />
              </Button>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto px-3 pb-4">
              {createForm && <div className="mb-4">{createForm}</div>}
              <p className="mb-2 px-2 font-mono text-[10px] uppercase tracking-wider text-ink-faint">
                Conversations
              </p>
              {rooms.map((item) => (
                <button
                  key={item.id}
                  onClick={() => navigate(`/rooms/${item.id}`)}
                  aria-current={item.id === roomId ? "page" : undefined}
                  className={cn(
                    "mb-1 flex w-full items-start gap-2.5 rounded-md px-3 py-3 text-left transition-colors",
                    item.id === roomId
                      ? "bg-accent-tint text-accent"
                      : "text-ink-muted hover:bg-sunken",
                  )}
                >
                  {item.status === "archived" ? (
                    <Archive className="mt-0.5 h-4 w-4 shrink-0" />
                  ) : (
                    <RoomAvatar
                      roomId={item.id}
                      hasAvatar={item.has_avatar}
                      version={item.updated_at}
                      className="mt-0.5 h-7 w-7"
                      fallback={<MessagesSquare className="h-3.5 w-3.5" />}
                    />
                  )}
                  <span className="min-w-0">
                    <span className="block truncate text-[13px] font-medium">
                      {item.name}
                    </span>
                    <span className="mt-1 block text-[11px] text-ink-faint">
                      {item.member_count} agent
                      {item.member_count === 1 ? "" : "s"}
                      {item.status === "archived" ? " · Archived" : ""}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          </aside>
          <main className="relative flex min-w-0 flex-1 flex-col">
            <header
              className="flex min-h-[76px] shrink-0 items-center gap-3 border-b border-line px-4 sm:px-6"
              data-tauri-drag-region="deep"
            >
              <Button
                variant="ghost"
                size="icon-sm"
                className="lg:hidden"
                aria-label="All rooms"
                onClick={() => navigate("/rooms")}
              >
                <ArrowLeft />
              </Button>
              <span className="relative block">
                {room && room.status !== "archived" ? (
                  <button
                    type="button"
                    aria-label="Edit room details"
                    title="Edit room"
                    onClick={() => setEditingRoom(room)}
                    className="group relative block h-9 w-9 rounded-md transition-opacity hover:opacity-80 disabled:opacity-60"
                  >
                    <RoomAvatar
                      roomId={room.id}
                      hasAvatar={room.has_avatar}
                      version={room.updated_at}
                      className="h-9 w-9"
                      fallback={<MessagesSquare className="h-4 w-4" />}
                    />
                    <span className="absolute inset-0 flex items-center justify-center rounded-md bg-black/45 opacity-0 transition-opacity group-hover:opacity-100">
                      <Camera className="h-3.5 w-3.5 text-white" />
                    </span>
                  </button>
                ) : room ? (
                  <RoomAvatar
                    roomId={room.id}
                    hasAvatar={room.has_avatar}
                    version={room.updated_at}
                    className="h-9 w-9"
                    fallback={<MessagesSquare className="h-4 w-4" />}
                  />
                ) : (
                  <span className="flex h-9 w-9 items-center justify-center rounded-md border border-line bg-surface text-ink-muted">
                    <MessagesSquare className="h-4 w-4" />
                  </span>
                )}
              </span>
              <div className="min-w-0 flex-1">
                <h1 className="truncate text-[15px] font-semibold text-ink">
                  {room?.name ?? "Room"}
                </h1>
                <p className="mt-0.5 truncate text-[12px] text-ink-muted" title={room?.description}>
                  {room?.status === "archived"
                    ? "Archived · Read-only"
                    : hasActiveWork
                      ? "Agents are working"
                      : room?.description || "Shared conversation"}
                </p>
              </div>
              {room && <Button variant="outline" aria-label="Shared files" onClick={() => {
                setShareSource(null); setFilePreview(null); setFilesOpen(true);
              }}><FolderOpen /><span className="hidden sm:inline">Files</span></Button>}
              {room && (
                <Button
                  ref={membersToggleRef}
                  variant={membersOpen ? "secondary" : "outline"}
                  aria-expanded={membersOpen}
                  aria-controls="room-members"
                  onClick={() => setMembersOpen(!membersOpen)}
                >
                  <Users />
                  <span className="hidden sm:inline">Members</span>
                  <span className="font-mono text-[11px]">
                    {room.member_count}
                  </span>
                  <span className="sr-only sm:hidden">Members</span>
                </Button>
              )}
            </header>
            {error && (
              <div className="px-4 pt-3 sm:px-6">
                <RoomError message={error} />
              </div>
            )}
            {!room ? (
              <div className="flex flex-1 items-center justify-center p-6 text-[13px] text-ink-muted">
                {loading ? (
                  "Loading room…"
                ) : (
                  <EmptyState icon={MessagesSquare} title="Room unavailable">
                    Choose another room, or try reloading this page.
                  </EmptyState>
                )}
              </div>
            ) : (
              <div className="relative flex min-h-0 flex-1">
                <div
                  className="flex min-w-0 flex-1 flex-col"
                  onDragEnter={(e) => {
                    if (!e.dataTransfer.types.includes("Files")) return;
                    e.preventDefault();
                    dragCounter.current += 1;
                    setDragging(true);
                  }}
                  onDragOver={(e) => {
                    if (e.dataTransfer.types.includes("Files")) {
                      e.preventDefault();
                    }
                  }}
                  onDragLeave={() => {
                    dragCounter.current = Math.max(0, dragCounter.current - 1);
                    if (!dragCounter.current) setDragging(false);
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    dragCounter.current = 0;
                    setDragging(false);
                    if (e.dataTransfer.files.length) {
                      void attachFiles(e.dataTransfer.files);
                    }
                  }}
                >
                  <div
                    ref={timelineRef}
                    aria-label="Room timeline"
                    className="min-h-0 flex-1 overflow-y-auto px-4 sm:px-8"
                    onScroll={(e) => {
                      const node = e.currentTarget;
                      followRef.current =
                        node.scrollHeight - node.scrollTop - node.clientHeight <
                        100;
                      setShowJump(!followRef.current);
                      updateView((current) => ({
                        ...current, scrollTop: node.scrollTop, follow: followRef.current,
                      }));
                      const top = node.getBoundingClientRect().top;
                      const anchors = Array.from(node.querySelectorAll<HTMLElement>("[data-scroll-anchor]"));
                      const anchor = anchors.find((item) => item.getBoundingClientRect().bottom > top);
                      readerAnchor.current = anchor
                        ? { id: anchor.dataset.scrollAnchor!, top: anchor.getBoundingClientRect().top }
                        : null;
                    }}
                  >
                    <div className="mx-auto flex min-h-full max-w-3xl flex-col py-8">
                      {hasMore && (
                        <button
                          type="button"
                          onClick={() => void loadEarlier()}
                          disabled={loadingEarlier}
                          className="mb-6 self-center text-[12px] text-ink-muted hover:text-accent"
                        >
                          {loadingEarlier
                            ? "Loading earlier messages…"
                            : "Load earlier messages"}
                        </button>
                      )}
                      {messages.length === 0 ? (
                        <div className="flex flex-1 flex-col items-center justify-center py-10 text-center">
                          <span className="mb-5 flex h-12 w-12 items-center justify-center rounded-lg border border-line bg-surface">
                            <MessagesSquare className="h-5 w-5 text-accent" />
                          </span>
                          <h2 className="text-[20px] font-medium tracking-tight text-ink">
                            Start with a conversation.
                          </h2>
                          <p className="mt-2 max-w-sm text-[14px] leading-6 text-ink-muted">
                            {room.members.length
                              ? "Leave a note for the room, or select an agent below to bring them into the conversation."
                              : "Add your agents, then share a task or an idea. You choose who responds."}
                          </p>
                          {!room.members.length && room.status === "active" && (
                            <Button
                              variant="outline"
                              className="mt-5"
                              onClick={() => setMembersOpen(true)}
                            >
                              <Plus /> Add agents
                            </Button>
                          )}
                        </div>
                      ) : (
                        <div className="flex flex-col gap-8">
                          {messages.map((message) => (
                            <RoomMessageCard
                              key={message.id}
                              message={message}
                              replyTarget={messages.find(
                                (item) =>
                                  item.id === message.reply_to_message_id,
                              )}
                              onReply={
                                room.status === "active"
                                  ? chooseReply
                                  : undefined
                              }
                              onStop={
                                room.status === "active"
                                  ? stopInvocation
                                  : undefined
                              }
                              onRetry={
                                room.status === "active"
                                  ? retryInvocation
                                  : undefined
                              }
                              streams={streams}
                              onElicitation={respondElicitation}
                              onPreviewFile={(file) => {
                                setShareSource(null); setFilePreview(file); setFilesOpen(true);
                              }}
                              onShareOutput={room.status === "active" ? (invocation) => {
                                setShareSource(invocation); setFilePreview(null); setFilesOpen(true);
                              } : undefined}
                            />
                          ))}
                        </div>
                      )}
                      <div />
                    </div>
                  </div>
                  {room.status === "active" ? (
                    <div className="shrink-0 px-3 pb-3 pt-2 sm:px-8 sm:pb-5">
                      <div className="relative mx-auto max-w-3xl">
                        {showJump && (
                          <JumpToLatestButton
                            onClick={() => {
                              followRef.current = true;
                              updateView((current) => ({ ...current, follow: true }));
                              setShowJump(false);
                              const node = timelineRef.current;
                              if (node) {
                                if (prefersReducedMotion.current) {
                                  node.scrollTop = node.scrollHeight;
                                } else {
                                  node.scrollTo({ top: node.scrollHeight, behavior: "smooth" });
                                }
                              }
                            }}
                            className="-top-11 z-10"
                          />
                        )}
                        <form
                          className={cn(
                            "relative rounded-xl border bg-surface shadow-sm transition-colors focus-within:border-accent/50",
                            dragging ? "border-accent/60" : "border-line",
                          )}
                          onSubmit={(e) => {
                            e.preventDefault();
                            void submit();
                          }}
                        >
                          <input
                            ref={fileInputRef}
                            type="file"
                            multiple
                            className="sr-only"
                            tabIndex={-1}
                            aria-label="Attach files to room message"
                            disabled={attaching}
                            onChange={(e) => {
                              const files = e.target.files;
                              e.target.value = "";
                              if (files?.length) void attachFiles(files);
                            }}
                          />
                          {dragging && (
                            <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center rounded-xl bg-accent-tint/80 text-[13px] font-medium text-accent">
                              Drop files to share with the room
                            </div>
                          )}
                          {replyTo && (
                            <div className="mx-4 mt-3 flex items-center gap-2 border-l-2 border-accent bg-accent-tint/40 py-2 pl-3 pr-2 text-[12px] text-ink-muted">
                              <Reply className="h-3.5 w-3.5 shrink-0" />
                              <span className="min-w-0 flex-1 truncate">
                                Replying to #{replyTo.seq}: {replyTo.content}
                                {recipients.size === 0 && (
                                  <span className="text-ink-faint">
                                    {" "}— no agent selected, sends as a note
                                  </span>
                                )}
                              </span>
                              <button
                                type="button"
                                onClick={() => setReplyTo(null)}
                                aria-label="Clear reply target"
                                className="rounded p-1 hover:bg-sunken"
                              >
                                <X className="h-3.5 w-3.5" />
                              </button>
                            </div>
                          )}
                          {view.files.length > 0 && <div className="flex flex-wrap gap-2 px-4 pt-3" aria-label="Selected shared files">
                            {view.files.map((file) => <span key={file.id} className="inline-flex max-w-full items-center gap-2 rounded-md border border-line px-2 py-1 text-[12px] text-ink-muted">
                              <span className="truncate">{file.name}</span>
                              <button type="button" aria-label={`Remove shared file ${file.name}`} onClick={() => updateView((current) => ({
                                ...current, files: current.files.filter((item) => item.id !== file.id),
                              }))}><X className="h-3 w-3" /></button>
                            </span>)}
                          </div>}
                          <div className="relative">
                            {dictation === "recording" && (
                              <div className="flex items-center gap-2 px-4 pb-1">
                                <span
                                  className="flex h-[14px] min-w-0 flex-1 items-center gap-[2px]"
                                  aria-hidden="true"
                                >
                                  {levels.map((v, i) => (
                                    <span
                                      key={i}
                                      className="min-w-[2px] flex-1 rounded-full"
                                      style={{
                                        height: `${3 + Math.round(v * 12)}px`,
                                        background: "var(--danger, #dc2626)",
                                        opacity: 0.55 + v * 0.45,
                                      }}
                                    />
                                  ))}
                                </span>
                                <span
                                  className="text-[11px] font-medium tabular-nums text-danger"
                                  aria-live="polite"
                                >
                                  {Math.floor(recordSecs / 60)}:
                                  {String(recordSecs % 60).padStart(2, "0")}
                                </span>
                              </div>
                            )}
                            {showSkillMenu && (
                              <div
                                role="listbox"
                                aria-label="Room skills"
                                className="absolute inset-x-3 bottom-full z-20 mb-1 max-h-56 overflow-y-auto rounded-lg border border-line bg-surface py-1 shadow-lg"
                              >
                                {skillOptions.map((skill, index) => (
                                  <button
                                    key={skill.id}
                                    type="button"
                                    role="option"
                                    aria-selected={index === skillMenuIndex}
                                    onMouseDown={(e) => {
                                      e.preventDefault();
                                      applySkill(skill.name);
                                    }}
                                    onMouseEnter={() => setSkillIndex(index)}
                                    className={cn(
                                      "flex w-full items-start gap-2 px-3 py-1.5 text-left",
                                      index === skillMenuIndex
                                        ? "bg-accent-tint"
                                        : "hover:bg-sunken",
                                    )}
                                  >
                                    <Sparkles className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent" />
                                    <span className="min-w-0 flex-1">
                                      <span className="block truncate font-mono text-[13px] text-ink">
                                        /{skill.name}
                                      </span>
                                      {skill.description && (
                                        <span className="block truncate text-[11px] text-ink-faint">
                                          {skill.description}
                                        </span>
                                      )}
                                    </span>
                                  </button>
                                ))}
                              </div>
                            )}
                            {activeMention && (
                              <div
                                role="listbox"
                                aria-label="Mention a room member"
                                className="absolute inset-x-3 bottom-full z-20 mb-1 max-h-56 overflow-y-auto rounded-lg border border-line bg-surface py-1 shadow-lg"
                              >
                                {options.map((option, index) => (
                                  <button
                                    key={option.id}
                                    type="button"
                                    role="option"
                                    aria-selected={index === mentionIndex}
                                    onMouseDown={(e) => {
                                      e.preventDefault();
                                      applyMention(option);
                                    }}
                                    onMouseEnter={() =>
                                      setMention((current) =>
                                        current ? { ...current, index } : current,
                                      )
                                    }
                                    className={cn(
                                      "flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px]",
                                      index === mentionIndex
                                        ? "bg-accent-tint text-ink"
                                        : "text-ink-muted hover:bg-sunken",
                                    )}
                                  >
                                    {option.kind === "everyone" ? (
                                      <Users className="h-3.5 w-3.5 shrink-0 text-accent" />
                                    ) : (
                                      <Bot className="h-3.5 w-3.5 shrink-0 text-ink-faint" />
                                    )}
                                    <span className="truncate">@{option.label}</span>
                                    {option.kind === "everyone" && (
                                      <span
                                        aria-hidden="true"
                                        className="ml-auto shrink-0 text-[11px] text-ink-faint"
                                      >
                                        all members
                                      </span>
                                    )}
                                  </button>
                                ))}
                              </div>
                            )}
                            <textarea
                              ref={composerRef}
                              aria-label="Message to room"
                              value={text}
                              onChange={(e) => {
                                draftText(e.target.value);
                                const caret =
                                  e.target.selectionStart ?? e.target.value.length;
                                const found = mentionQueryAt(e.target.value, caret);
                                setMention((current) =>
                                  found
                                    ? {
                                        ...found,
                                        index:
                                          current &&
                                          current.start === found.start &&
                                          current.query === found.query
                                            ? current.index
                                            : 0,
                                      }
                                    : null,
                                );
                              }}
                              onSelect={syncMention}
                              onKeyUp={syncMention}
                              onClick={syncMention}
                              onKeyDown={(e) => {
                                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                                if (e.key === "Escape" && dictation === "recording") {
                                  e.preventDefault();
                                  cancelDictation();
                                  return;
                                }
                                if (showSkillMenu) {
                                  if (e.key === "ArrowDown") {
                                    e.preventDefault();
                                    setSkillIndex((i) =>
                                      Math.min(i + 1, skillOptions.length - 1),
                                    );
                                    return;
                                  }
                                  if (e.key === "ArrowUp") {
                                    e.preventDefault();
                                    setSkillIndex((i) => Math.max(i - 1, 0));
                                    return;
                                  }
                                  if (e.key === "Enter" || e.key === "Tab") {
                                    const skill = skillOptions[skillMenuIndex];
                                    if (skill && skill.name !== skillQuery) {
                                      e.preventDefault();
                                      applySkill(skill.name);
                                      return;
                                    }
                                    if (e.key === "Tab") {
                                      e.preventDefault();
                                      return;
                                    }
                                  }
                                  if (e.key === "Escape") {
                                    e.preventDefault();
                                    setSkillDismissed(true);
                                    return;
                                  }
                                }
                                if (activeMention && e.key === "Escape") {
                                  e.preventDefault();
                                  const el = composerRef.current;
                                  mentionSuppressRef.current = el
                                    ? {
                                        text: el.value,
                                        caret: el.selectionStart ?? el.value.length,
                                      }
                                    : null;
                                  setMention(null);
                                  return;
                                }
                                if (activeMention && options.length > 0) {
                                  if (e.key === "ArrowDown") {
                                    e.preventDefault();
                                    setMention((current) =>
                                      current
                                        ? {
                                            ...current,
                                            index: (current.index + 1) % options.length,
                                          }
                                        : current,
                                    );
                                    return;
                                  }
                                  if (e.key === "ArrowUp") {
                                    e.preventDefault();
                                    setMention((current) =>
                                      current
                                        ? {
                                            ...current,
                                            index:
                                              (current.index - 1 + options.length) %
                                              options.length,
                                          }
                                        : current,
                                    );
                                    return;
                                  }
                                  if (e.key === "Enter" || e.key === "Tab") {
                                    e.preventDefault();
                                    applyMention(options[mentionIndex]);
                                    return;
                                  }
                                }
                                if (
                                  e.key === "Enter" &&
                                  !e.shiftKey
                                ) {
                                  e.preventDefault();
                                  void submit();
                                }
                              }}
                              rows={1}
                              placeholder={
                                recipients.size
                                  ? "Give the mentioned agents a task…  / for skills"
                                  : "Write a note for the room…  @ mention · / skill"
                              }
                              className="block max-h-48 min-h-[44px] w-full resize-none bg-transparent px-4 pb-2 pt-4 text-[14px] leading-6 text-ink outline-none placeholder:text-ink-faint"
                            />
                          </div>
                          <div className="flex items-end justify-between gap-3 px-3 pb-3">
                            <div
                              ref={recipientMenuRef}
                              className="relative flex min-w-0 flex-wrap items-center gap-1.5"
                            >
                              {room.members.length > 0 ? (
                                <>
                                  <span className="mr-1 text-[11px] text-ink-faint">
                                    To
                                  </span>
                                  {room.members
                                    .filter((member) =>
                                      recipients.has(member.agent_id),
                                    )
                                    .map((member) => {
                                      const label =
                                        memberLabels.get(member.agent_id) ??
                                        member.agent_name;
                                      return (
                                        <button
                                          key={member.agent_id}
                                          type="button"
                                          aria-pressed="true"
                                          onClick={() =>
                                            toggleRecipient(
                                              member.agent_id,
                                              label,
                                            )
                                          }
                                          className="inline-flex max-w-full items-center gap-1 rounded-md border border-accent/30 bg-accent-tint px-2 py-1 text-[12px] text-accent transition-colors"
                                        >
                                          <Check className="h-3 w-3 shrink-0" />
                                          <span className="truncate">
                                            @{label}
                                          </span>
                                        </button>
                                      );
                                    })}
                                  <button
                                    type="button"
                                    aria-expanded={recipientMenuOpen}
                                    aria-haspopup="menu"
                                    onClick={() =>
                                      setRecipientMenuOpen((open) => !open)
                                    }
                                    className="flex items-center gap-1 rounded-md border border-dashed border-line px-2 py-1 text-[12px] text-ink-muted transition-colors hover:border-accent/40 hover:text-ink"
                                  >
                                    <Plus className="h-3 w-3" />
                                    {recipients.size ? "Add" : "Agents"}
                                  </button>
                                  {recipientMenuOpen && (
                                    <div
                                      role="menu"
                                      aria-label="Room members"
                                      className="absolute bottom-full left-0 z-20 mb-1 max-h-56 w-64 overflow-y-auto rounded-lg border border-line bg-surface py-1 shadow-lg"
                                    >
                                      <button
                                        type="button"
                                        role="menuitem"
                                        onClick={() => {
                                          selectAllMembers();
                                          setRecipientMenuOpen(false);
                                        }}
                                        className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px] text-ink hover:bg-sunken"
                                      >
                                        <Users className="h-3.5 w-3.5 text-ink-muted" />
                                        Everyone
                                      </button>
                                      <div className="my-1 border-t border-line" />
                                      {room.members.map((member) => {
                                        const label =
                                          memberLabels.get(
                                            member.agent_id,
                                          ) ?? member.agent_name;
                                        const selected = recipients.has(
                                          member.agent_id,
                                        );
                                        return (
                                          <button
                                            key={member.agent_id}
                                            type="button"
                                            role="menuitem"
                                            aria-pressed={selected}
                                            onClick={() =>
                                              toggleRecipient(
                                                member.agent_id,
                                                label,
                                              )
                                            }
                                            className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px] text-ink hover:bg-sunken"
                                          >
                                            <span className="flex h-3.5 w-3.5 shrink-0 items-center justify-center">
                                              {selected && (
                                                <Check className="h-3.5 w-3.5 text-accent" />
                                              )}
                                            </span>
                                            <span className="truncate">
                                              @{label}
                                            </span>
                                          </button>
                                        );
                                      })}
                                    </div>
                                  )}
                                </>
                              ) : (
                                <button
                                  type="button"
                                  onClick={() => setMembersOpen(true)}
                                  className="flex items-center gap-1.5 py-1 text-[12px] text-ink-muted hover:text-ink"
                                >
                                  <Plus className="h-3.5 w-3.5" /> Add agents
                                </button>
                              )}
                            </div>
                            <div className="flex items-center gap-1.5">
                              {attaching ? (
                                <Loader2 className="h-4 w-4 animate-spin text-ink-faint" />
                              ) : (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon-sm"
                                  aria-label="Attach files"
                                  title="Attach files"
                                  onClick={() => fileInputRef.current?.click()}
                                >
                                  <Paperclip />
                                </Button>
                              )}
                              {sttReady && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    dictation === "recording"
                                      ? stopDictation()
                                      : void startDictation()
                                  }
                                  disabled={dictation === "transcribing"}
                                  title={
                                    dictation === "recording"
                                      ? "Stop recording (Esc cancels)"
                                      : dictation === "transcribing"
                                        ? "Transcribing…"
                                        : "Dictate — audio is sent to your configured STT provider"
                                  }
                                  aria-label={
                                    dictation === "recording"
                                      ? "Stop dictation"
                                      : "Start dictation"
                                  }
                                  className={cn(
                                    "relative flex h-8 w-8 shrink-0 items-center justify-center rounded-md border transition",
                                    dictation === "recording"
                                      ? "border-danger bg-danger text-white"
                                      : "border-line text-ink-muted hover:text-ink",
                                    dictation === "transcribing" && "opacity-70",
                                  )}
                                >
                                  {dictation === "recording" && (
                                    <span
                                      className="absolute inset-0 animate-ping rounded-md bg-danger opacity-30"
                                      aria-hidden="true"
                                    />
                                  )}
                                  {dictation === "transcribing" ? (
                                    <Loader2 className="relative h-3.5 w-3.5 animate-spin" />
                                  ) : dictation === "recording" ? (
                                    <Square className="relative h-3 w-3 fill-current" />
                                  ) : (
                                    <Mic className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              )}
                              <Button
                                type="submit"
                                disabled={!text.trim() || sending}
                                className="dark:bg-accent dark:text-[var(--accent-foreground)]"
                              >
                              {sending ? (
                                <Loader2 className="animate-spin" />
                              ) : (
                                <SendHorizonal />
                              )}
                              {sending
                                ? "Sending…"
                                : recipients.size
                                  ? "Assign"
                                  : "Note"}
                              </Button>
                            </div>
                          </div>
                        </form>
                        <p className="mt-2 text-center text-[11px] leading-4 text-ink-faint">
                          {recipients.size
                            ? `${recipients.size} agent${recipients.size === 1 ? "" : "s"} will respond. Room context is shared with their providers.`
                            : "Notes stay in the room. Select an agent to ask them to respond."}
                        </p>
                      </div>
                    </div>
                  ) : (
                    <div className="flex items-center justify-center gap-2 border-t border-line px-4 py-5 text-[12px] text-ink-muted">
                      <Archive className="h-3.5 w-3.5" /> This room is archived
                      and read-only.
                    </div>
                  )}
                </div>
                {membersOpen && (
                  <>
                    <button
                      aria-label="Close members panel"
                      onClick={closeMembers}
                      className="absolute inset-0 z-10 bg-ink/10 xl:hidden"
                    />
                    <aside
                      id="room-members"
                      ref={membersPanelRef}
                      tabIndex={-1}
                      aria-label="Room members"
                      onKeyDown={(e) => {
                        if (
                          e.key === "Escape" &&
                          !(
                            e.target instanceof Element &&
                            e.target.closest('[role="listbox"]')
                          )
                        ) {
                          e.stopPropagation();
                          closeMembers();
                        }
                      }}
                      className="absolute inset-y-0 right-0 z-20 flex w-[min(288px,100%)] shrink-0 flex-col overflow-y-auto border-l border-line bg-ground outline-none xl:static"
                    >
                      <div className="flex items-center justify-between px-5 pb-4 pt-5">
                        <h2 className="text-[14px] font-semibold text-ink">
                          Members{" "}
                          <span className="ml-1 font-mono text-[11px] font-normal text-ink-faint">
                            {room.member_count}
                          </span>
                        </h2>
                        <Button
                          variant="ghost"
                          size="icon-xs"
                          aria-label="Hide members"
                          onClick={closeMembers}
                        >
                          <X />
                        </Button>
                      </div>
                      <div className="px-5 pb-5">
                        <div className="divide-y divide-line">
                          {room.members.map((member) => (
                            <div
                              key={member.id}
                              className="flex items-center gap-2.5 py-3"
                            >
                              <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-line bg-surface">
                                <Bot className="h-4 w-4 text-ink-muted" />
                              </span>
                              <div className="min-w-0 flex-1">
                                <p className="truncate text-[13px] font-medium text-ink">
                                  {memberLabels.get(member.agent_id) ??
                                    member.agent_name}
                                </p>
                                <StatusWord
                                  status={member.active ? "running" : "idle"}
                                  label={member.active ? "Working" : "Idle"}
                                  className="text-[11px]"
                                />
                              </div>
                              {room.status === "active" && (
                                <Button
                                  variant="ghost"
                                  size="icon-xs"
                                  aria-label={`Remove ${memberLabels.get(member.agent_id) ?? member.agent_name}`}
                                  disabled={member.active}
                                  onClick={() =>
                                    void removeMember(member.agent_id)
                                  }
                                >
                                  <X />
                                </Button>
                              )}
                            </div>
                          ))}
                        </div>
                        {!room.members.length && (
                          <p className="pb-4 text-[13px] leading-5 text-ink-muted">
                            No agents here yet. Add one to get started.
                          </p>
                        )}
                        {room.status === "active" &&
                          availableAgents.length > 0 && (
                            <div className="mt-3 space-y-2 border-t border-line pt-4">
                              <label className="block text-[12px] font-medium text-ink">
                                Add an agent
                              </label>
                              <Select
                                ariaLabel="Agent to add"
                                value={memberToAdd}
                                onChange={setMemberToAdd}
                                options={availableAgents.map((agent) => ({
                                  value: agent.id,
                                  label: `${agent.name} (${agent.id.slice(0, 8)})`,
                                }))}
                                placeholder="Choose an agent…"
                                className="h-9 w-full rounded-md border border-line bg-surface px-3 text-[12px] text-ink"
                              />
                              <Button
                                variant="outline"
                                className="w-full"
                                disabled={!memberToAdd}
                                onClick={() => void addMember()}
                              >
                                <Plus /> Add to room
                              </Button>
                            </div>
                          )}
                        <div className="mt-5 rounded-md bg-sunken p-3">
                          <ShieldCheck className="mb-2 h-4 w-4 text-ink-muted" />
                          <p className="text-[12px] font-medium text-ink">
                            Shared context. Private sessions.
                          </p>
                          <p className="mt-1 text-[12px] leading-5 text-ink-muted">
                            Members can read this room's history. Mentions send
                            room content to the agent's configured provider.
                            Private conversations stay separate.
                          </p>
                        </div>
                        {room.status === "active" && (
                          <div className="mt-6 border-t border-line pt-4">
                            <Button
                              variant="ghost"
                              size="sm"
                              disabled={hasActiveWork}
                              onClick={() => void archiveRoom()}
                            >
                              <Archive /> Archive room
                            </Button>
                            <p className="mt-1 text-[11px] leading-4 text-ink-faint">
                              {hasActiveWork
                                ? "Wait for active work to finish before archiving."
                                : "Keeps the history and makes this room read-only."}
                            </p>
                          </div>
                        )}
                      </div>
                    </aside>
                  </>
                )}
              </div>
            )}
          </main>
        </div>
      )}
      {room && filesOpen && <RoomFilesPanel
        key={`${room.id}:${shareSource?.id ?? ""}:${filePreview?.id ?? ""}`}
        roomId={room.id} active={room.status === "active"} source={shareSource}
        initialPreview={filePreview} selected={view.files}
        onToggle={(file) => updateView((current) => ({
          ...current, files: current.files.some((item) => item.id === file.id)
            ? current.files.filter((item) => item.id !== file.id)
            : [...current.files, file],
        }))}
        onPublished={() => { void loadDetail(); }}
        onClose={() => setFilesOpen(false)}
      />}
    </div>
  );
}

function InvocationMessages({ invocation }: { invocation: RoomInvocation }) {
  const items = (invocation.messages ?? []).filter((item) => !item.subagent_id);
  const subagentMessages = (invocation.messages ?? []).filter((item) =>
    Boolean(item.subagent_id),
  );
  const rendered: ReactNode[] = [];
  let group: typeof items = [];
  const flush = () => {
    if (!group.length) return;
    rendered.push(
      <ProcessSteps
        key={`steps-${group[0].id}`}
        steps={group.map((item) => ({
          type: item.role as "thinking" | "tool_call",
          content: item.content,
        }))}
        subagentMessages={subagentMessages}
        agentInitial={invocation.agent_name.charAt(0).toUpperCase()}
      />,
    );
    group = [];
  };
  for (const item of items) {
    if (item.role === "thinking" || item.role === "tool_call") {
      group.push(item);
    } else {
      flush();
      rendered.push(
        <MessageRow
          key={item.id}
          message={item}
          subagentMessages={subagentMessages}
          agentId={invocation.agent_id}
          sessionId={invocation.session_id}
        />,
      );
    }
  }
  flush();
  return <>{rendered}</>;
}

/** One shared file on a room message — images render inline (same as chat
 *  attachments), everything else stays a chip that opens the files panel. */
function RoomFileItem({
  roomId,
  file,
  onPreview,
}: {
  roomId: string;
  file: RoomFile;
  onPreview: (file: RoomFile) => void;
}) {
  const isImage = file.available && file.mime_type?.startsWith("image/");
  const { url } = useObjectUrl(
    isImage ? () => roomFileBackend(roomId, file.id).blob({}) : null,
    [roomId, file.id],
  );
  if (isImage && url) {
    return (
      <button
        type="button"
        onClick={() => onPreview(file)}
        title={file.name}
        className="cursor-pointer border-none bg-transparent p-0"
      >
        <img
          src={url}
          alt={file.name}
          className="max-h-72 w-auto max-w-full rounded-[10px] object-contain transition-opacity hover:opacity-90"
        />
      </button>
    );
  }
  return (
    <button
      className="flex items-center gap-2 rounded-md border border-line px-3 py-2 text-[12px] text-ink-muted hover:bg-sunken"
      onClick={() => onPreview(file)}
    >
      <FolderOpen className="h-3.5 w-3.5" />
      {file.name}
      {!file.available && " (unavailable)"}
    </button>
  );
}

function RoomMessageCard({
  message,
  replyTarget,
  onReply,
  onStop,
  onRetry,
  streams,
  onElicitation,
  onPreviewFile,
  onShareOutput,
}: {
  message: RoomMessage;
  replyTarget?: RoomMessage | null;
  onReply?: (message: RoomMessage, invocation?: RoomInvocation) => void;
  onStop?: (invocation: RoomInvocation) => void;
  onRetry?: (invocation: RoomInvocation) => void;
  streams: Map<string, RoomStream>;
  onPreviewFile: (file: RoomFile) => void;
  onShareOutput?: (invocation: RoomInvocation) => void;
  onElicitation?: (
    invocationId: string,
    elicitation: ActiveElicitation,
    response: string,
  ) => void;
}) {
  const fileChips = message.files?.map((file) => (
    <RoomFileItem
      key={file.id}
      roomId={message.room_id}
      file={file}
      onPreview={onPreviewFile}
    />
  ));
  if (message.kind === "file_share") {
    return (
      <article data-scroll-anchor={message.id} className="flex min-w-0 flex-col items-center gap-2">
        <div className="flex items-center gap-2 rounded-full border border-line bg-surface px-3 py-1.5 text-[12px] text-ink-muted">
          <FolderOpen className="h-3.5 w-3.5 shrink-0" />
          <span>{message.content}</span>
          <span className="text-ink-faint">{formatClock(message.created_at)}</span>
        </div>
        {fileChips && fileChips.length > 0 && (
          <div className="flex flex-wrap justify-center gap-2">{fileChips}</div>
        )}
      </article>
    );
  }
  return (
    <article data-scroll-anchor={message.id} className="flex min-w-0 flex-col gap-6">
      {fileChips && fileChips.length > 0 && <div className="flex flex-wrap justify-end gap-2">{fileChips}</div>}
      <div className="min-w-0 max-w-[90%] self-end sm:max-w-[85%]">
        <div className="mb-2 flex items-center justify-end gap-2 text-[11px] text-ink-faint">
          <User className="h-3 w-3" />
          <span>You</span>
          <span className="font-mono">{formatClock(message.created_at)}</span>
        </div>
        <div className="rounded-lg bg-ink px-4 py-3 text-surface dark:bg-accent-tint dark:text-ink">
          {message.recipients.length > 0 && (
            <div className="mb-1 flex flex-wrap gap-1">
              {message.recipients.map((recipient) => (
                <span
                  key={recipient.agent_id}
                  className="text-[12px] opacity-70"
                >
                  @{recipient.agent_name}
                </span>
              ))}
            </div>
          )}
          {message.reply_to_message_id && (
            <div className="mb-2 border-l-2 border-current/30 pl-2 text-[12px] opacity-70">
              Replying to{" "}
              {replyTarget ? `#${replyTarget.seq}` : "an earlier message"}
              {replyTarget
                ? ` — ${replyTarget.content.slice(0, 80)}${replyTarget.content.length > 80 ? "…" : ""}`
                : ""}
            </div>
          )}
          <div className="whitespace-pre-wrap break-words text-[14px] leading-6">
            {message.content}
          </div>
        </div>
        <div className="mt-1.5 flex justify-end">
          {onReply && (
            <button
              type="button"
              onClick={() => onReply(message)}
              className="flex items-center gap-1 rounded px-1 py-1 text-[11px] text-ink-faint hover:bg-sunken hover:text-ink"
            >
              <Reply className="h-3 w-3" /> Reply
            </button>
          )}
        </div>
      </div>

      {message.invocations.map((invocation) => (
        <div key={invocation.id} id={`run-${invocation.run_id}`} data-scroll-anchor={invocation.id} className="flex min-w-0 gap-3">
          <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-line bg-surface text-accent">
            <Bot className="h-4 w-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex items-center justify-between gap-3">
              <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
                <span className="truncate text-[13px] font-semibold text-ink">
                  {invocation.agent_name}
                </span>
                <StatusWord
                  status={
                    invocation.status === "completed"
                      ? "success"
                      : invocation.status === "failed"
                        ? "failed"
                        : invocation.status === "awaiting_approval"
                          ? "needs_setup"
                          : streams.get(invocation.id)?.elicitation
                            ? "paused"
                            : isActive(invocation)
                              ? "running"
                              : "idle"
                  }
                  label={statusLabel(
                    invocation.status,
                    Boolean(
                      streams.get(invocation.id)?.elicitation,
                    ),
                  )}
                  className="text-[11px]"
                />
              </div>
              {(onReply ||
                (onStop && isActive(invocation) && invocation.run_id)) && (
                <div className="flex items-center gap-1">
                  {onShareOutput && invocation.run_id && !isActive(invocation) && <Button
                    variant="ghost" size="xs" onClick={() => onShareOutput(invocation)}
                  ><FolderOpen className="h-3 w-3" />Share output</Button>}
                  {onStop && isActive(invocation) && invocation.run_id && (
                    <Button
                      variant="ghost"
                      size="xs"
                      onClick={() => onStop(invocation)}
                    >
                      <Square className="h-3 w-3" /> Stop
                    </Button>
                  )}
                  {onRetry &&
                    ["failed", "stopped", "interrupted"].includes(invocation.status) && (
                      <Button
                        variant="ghost"
                        size="xs"
                        onClick={() => onRetry(invocation)}
                      >
                        Retry
                      </Button>
                    )}
                </div>
              )}
            </div>
            {invocation.error && (
              <div className="mt-2 text-[12px] text-danger">
                {invocation.error}
              </div>
            )}
            {(() => {
              const stream = streams.get(invocation.id);
              if (stream && isActive(invocation)) {
                return (
                  <div className="mt-3">
                    <StreamingMessage
                      streaming={{ ...stream.streaming, turnCosts: [] }}
                      agentId={invocation.agent_id}
                      sessionId={invocation.session_id}
                    />
                    {onElicitation && stream.questions.map((question) => (
                      <RoomElicitation
                        key={question.id}
                        elicitation={question}
                        onSubmit={(response) =>
                          onElicitation(invocation.id, question, response)
                        }
                      />
                    ))}
                  </div>
                );
              }
              return null;
            })()}
            {invocation.messages?.length ? (
              <div className="mt-3">
                <InvocationMessages invocation={invocation} />
              </div>
            ) : invocation.answer && !streams.has(invocation.id) ? (
              <div className="markdown-body mt-3 break-words text-[14px] leading-7 text-ink">
                <Markdown>{invocation.answer}</Markdown>
              </div>
            ) : !invocation.error && isActive(invocation) && !streams.has(invocation.id) ? (
              <div className="mt-3 flex items-center gap-2 text-[13px] text-ink-muted">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                {invocation.status === "awaiting_approval"
                  ? "Waiting for operator approval…"
                  : streams.get(invocation.id)?.elicitation
                    ? "Waiting for your answer…"
                    : "Working…"}
              </div>
            ) : null}
            {(() => {
              const parts: string[] = [];
              if (invocation.cost != null && (invocation.cost > 0 ||
                  (invocation.cost_source && invocation.cost_source !== "unknown"))) {
                parts.push(`$${invocation.cost.toFixed(3)} (${invocation.cost_source ?? "recorded"})`);
              } else {
                parts.push("Cost unknown");
              }
              if (invocation.tokens_in != null || invocation.tokens_out != null) {
                parts.push(
                  `${(invocation.tokens_in ?? 0) + (invocation.tokens_out ?? 0)} tokens`,
                );
              }
              if (invocation.latency_ms != null) {
                parts.push(`${(invocation.latency_ms / 1000).toFixed(1)}s`);
              }
              return parts.length > 0 ? (
                <div className="mt-1 font-mono text-[11px] text-ink-faint">
                  {parts.join(" · ")}
                </div>
              ) : null;
            })()}
            {invocation.run_id && (
              <Link to={`/traces/${invocation.agent_id}/${invocation.run_id}`}
                className="mt-1 inline-block text-[11px] text-ink-faint hover:text-accent">
                View trace
              </Link>
            )}
            {onReply && (
              <button
                type="button"
                onClick={() => onReply(message, invocation)}
                className="mt-2 flex items-center gap-1.5 rounded px-1 py-1 text-[11px] text-ink-faint hover:bg-sunken hover:text-ink"
              >
                <Reply className="h-3 w-3" /> Reply
              </button>
            )}
          </div>
        </div>
      ))}
    </article>
  );
}

function RoomElicitation({
  elicitation,
  onSubmit,
}: {
  elicitation: ActiveElicitation;
  onSubmit: (response: string) => void;
}) {
  const [value, setValue] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const options = (elicitation.options ?? []).map((option) =>
    typeof option === "string" ? { label: option, description: "" } : option,
  );
  return (
    <form aria-label={elicitation.question}
      onSubmit={async (event) => {
        event.preventDefault();
        const response = [...selected, ...(value.trim() ? [value.trim()] : [])].join(", ");
        if (!response || submitting) return;
        setSubmitting(true);
        try { await onSubmit(response); } finally { setSubmitting(false); }
      }}
      className="mt-3 rounded-md border border-warning/40 bg-warning-tint p-3">
      <div className="text-[13px] font-medium text-ink">{elicitation.question}</div>
      {elicitation.deadlineAt && (
        <div className="mt-1 text-[11px] text-ink-3">
          Expires {new Date(elicitation.deadlineAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} if unanswered
        </div>
      )}
      {options.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2">
          {options.map((option) => (
            <Button
              key={option.label}
              type="button"
              variant="secondary"
              size="xs"
              disabled={submitting}
              aria-pressed={elicitation.multiSelect ? selected.includes(option.label) : undefined}
              onClick={async () => {
                if (elicitation.multiSelect) {
                  setSelected((current) => current.includes(option.label)
                    ? current.filter((item) => item !== option.label) : [...current, option.label]);
                } else {
                  setSubmitting(true);
                  try { await onSubmit(option.label); } finally { setSubmitting(false); }
                }
              }}
            >
              {option.label}
            </Button>
          ))}
        </div>
      )}
      <div className="mt-2 flex gap-2">
        <input
          value={value}
          onChange={(event) => setValue(event.target.value)}
          placeholder="Type an answer"
          aria-label="Answer"
          className="min-w-0 flex-1 rounded-md border border-line bg-surface px-3 py-1.5 text-[13px]"
        />
        <Button
          size="xs"
          type="submit"
          disabled={submitting || (!value.trim() && selected.length === 0)}
        >
          Send
        </Button>
      </div>
    </form>
  );
}

function RoomError({ message }: { message: string }) {
  return (
    <div
      role="alert"
      className="rounded-md border border-danger/20 bg-danger-tint px-4 py-3 text-[13px] text-danger"
    >
      {message}
    </div>
  );
}
