import type { ScheduleTrigger } from "@/lib/types";

export const DOW_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

export function shortWhen(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

export function triggerSummary(t: ScheduleTrigger | null | undefined): string {
  if (!t) return "—";
  if (t.kind === "once") return `Once — ${t.at ? new Date(t.at).toLocaleString() : "?"}`;
  if (t.kind === "interval") {
    const s = t.every_seconds ?? 0;
    if (s % 86400 === 0) return `Every ${s / 86400} day${s === 86400 ? "" : "s"}`;
    if (s % 3600 === 0) return `Every ${s / 3600} hour${s === 3600 ? "" : "s"}`;
    if (s % 60 === 0) return `Every ${s / 60} min`;
    return `Every ${s}s`;
  }
  if (t.kind === "cron") return `${describeCron(t.cron ?? "")} · ${t.timezone || "UTC"}`;
  return String(t.kind);
}

/** Human description for common cron shapes; falls back to the raw expression. */
export function describeCron(expr: string): string {
  const p = expr.trim().split(/\s+/);
  if (p.length !== 5) return expr;
  const [m, h, dom, , dow] = p;
  const time = `${h.padStart(2, "0")}:${m.padStart(2, "0")}`;
  if (dom === "*" && dow === "*") return `Every day at ${time}`;
  if (dom === "*" && dow === "1-5") return `Weekdays at ${time}`;
  if (dom === "*" && dow === "1-6") return `Mon–Sat at ${time}`;
  if (dom === "*" && dow === "0-6") return `Every day at ${time}`;
  if (dom === "*" && /^[\d,]+$/.test(dow)) {
    const days = dow.split(",").map((d) => DOW_NAMES[Number(d)] ?? d);
    return `${days.join(" + ")} at ${time}`;
  }
  if (dow === "*" && /^\d+$/.test(dom)) return `Day ${dom} of each month at ${time}`;
  return expr;
}
