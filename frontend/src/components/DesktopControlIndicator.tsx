import { useCallback, useEffect, useRef, useState } from "react";
import { Monitor, Square } from "lucide-react";
import { api, type DesktopStatus } from "@/lib/api";

const POLL_MS = 4000;

/**
 * Persistent indicator while a run holds desktop control (W7/D10). Polls
 * the cheap ownership snapshot — the endpoint never spawns the helper —
 * and offers Stop, which routes through the normal run-stop path (the
 * registry releases ownership on the run's terminal transition).
 */
export function DesktopControlIndicator() {
  const [status, setStatus] = useState<DesktopStatus | null>(null);
  const [stopping, setStopping] = useState(false);
  const alive = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const s = await api.desktopStatus();
      if (alive.current) setStatus(s);
    } catch {
      // Indicator is best-effort — a failed poll just retries next tick.
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    void refresh();
    const interval = setInterval(() => void refresh(), POLL_MS);
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      alive.current = false;
      clearInterval(interval);
      window.removeEventListener("focus", onFocus);
    };
  }, [refresh]);

  const owner = status?.owner ?? null;
  if (!owner) return null;

  const stop = async () => {
    if (stopping) return;
    setStopping(true);
    try {
      await api.stopRun(owner.agent_id, owner.run_id);
    } catch {
      // The run may already be terminal — refresh shows the truth either way.
    } finally {
      setStopping(false);
      void refresh();
    }
  };

  return (
    <div
      role="status"
      className="fixed bottom-5 left-1/2 z-[80] flex -translate-x-1/2 items-center gap-3 rounded-full border px-4 py-2 shadow-lg"
      style={{
        background: "var(--white)",
        borderColor: "var(--border)",
      }}
    >
      <Monitor size={15} className="shrink-0 text-[var(--ink-2)]" />
      <span className="text-[13px] text-[var(--ink)]">
        <span className="font-medium">{owner.agent_id}</span> is controlling
        your desktop
      </span>
      <button
        type="button"
        onClick={() => void stop()}
        disabled={stopping}
        className="flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[12px] font-medium"
        style={{
          background: "var(--ink)",
          color: "var(--white)",
          border: "none",
          cursor: stopping ? "default" : "pointer",
          opacity: stopping ? 0.6 : 1,
        }}
      >
        <Square size={11} />
        {stopping ? "Stopping…" : "Stop"}
      </button>
    </div>
  );
}
