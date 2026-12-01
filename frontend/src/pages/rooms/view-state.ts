import { useCallback, useEffect, useState, type SetStateAction } from "react";
import type { RoomFile, RoomMessage } from "@/lib/types";

interface RoomView {
  roomId: string | undefined;
  text: string;
  recipients: [string, string][];
  mentions: Record<string, string>;
  replyTo: RoomMessage | null;
  scrollTop: number;
  follow: boolean;
  historyPages: number;
  submission: { payload: string; key: string } | null;
  retries: Record<string, string>;
  files: RoomFile[];
}

function readView(roomId: string | undefined): RoomView {
  const empty: RoomView = {
    roomId, text: "", recipients: [], mentions: {}, replyTo: null, scrollTop: 0,
    follow: true, historyPages: 1, submission: null, retries: {}, files: [],
  };
  try {
    const stored = sessionStorage.getItem(`room-view:${roomId}`);
    if (!stored) return empty;
    const view = JSON.parse(stored);
    if (view.roomId !== roomId || typeof view.text !== "string" ||
        !Array.isArray(view.recipients)) return empty;
    const merged = { ...empty, ...view };
    merged.mentions =
      view.mentions && typeof view.mentions === "object" ? view.mentions : {};
    return merged;
  } catch {
    return empty;
  }
}

export function useRoomView(roomId: string | undefined) {
  const [view, setView] = useState(() => readView(roomId));
  if (view.roomId !== roomId) setView(readView(roomId));

  useEffect(() => {
    if (!view.roomId) return;
    try {
      sessionStorage.setItem(`room-view:${view.roomId}`, JSON.stringify(view));
    } catch {
      // Storage may be unavailable; the current room still works in memory.
    }
  }, [view]);

  const update = useCallback((action: SetStateAction<RoomView>) => {
    setView((current) => current.roomId !== roomId
      ? current
      : typeof action === "function" ? action(current) : action);
  }, [roomId]);

  const setText = (text: string) => update((current) => ({ ...current, text }));
  const setReplyTo = (replyTo: RoomMessage | null) =>
    update((current) => ({ ...current, replyTo }));
  const setRecipients = (action: SetStateAction<Map<string, string>>) =>
    update((current) => ({
      ...current,
      recipients: Array.from((typeof action === "function"
        ? action(new Map(current.recipients)) : action).entries()),
    }));

  return { view, update, setText, setReplyTo, setRecipients };
}
