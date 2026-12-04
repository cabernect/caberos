import type { ReactNode } from "react";
import { CalendarClock, TriangleAlert } from "lucide-react";
import { shortWhen, triggerSummary } from "@/lib/scheduleFormat";
import type { SchedulePolicies, ScheduleTrigger } from "@/lib/types";

/**
 * Structured bodies for approval-gated proposals. The generic approval card
 * in ToolCallBlock renders `detail` (raw args) for capabilities without an
 * entry here; capabilities with a rich proposal shape register a body so the
 * operator approves the normalized artifact, not a truncated JSON blob.
 * Workflow/plan proposals plug into the same dispatcher.
 */
export function ApprovalProposalBody({
  capability,
  args,
  detail,
}: {
  capability: string;
  args: Record<string, unknown>;
  detail?: string;
}) {
  if (capability === "schedule_create" || capability === "schedule_update") {
    const proposal = args?.proposal;
    if (proposal && typeof proposal === "object") {
      return <ScheduleProposalBody proposal={proposal as Record<string, unknown>} />;
    }
  }
  if (!detail) return null;
  return (
    <div className="mt-2 break-all rounded-[8px] border border-line bg-surface px-2.5 py-1.5 font-mono text-[11px] text-ink-muted">
      {detail}
    </div>
  );
}

const str = (v: unknown): string | undefined => (typeof v === "string" && v ? v : undefined);
const num = (v: unknown): number | undefined => (typeof v === "number" ? v : undefined);
const rec = (v: unknown): Record<string, unknown> | undefined =>
  v && typeof v === "object" ? (v as Record<string, unknown>) : undefined;

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex gap-2">
      <span className="w-20 shrink-0 pt-px text-[10px] font-medium uppercase tracking-wide text-ink-faint">
        {label}
      </span>
      <span className="min-w-0 flex-1 text-[12px] text-ink-2">{children}</span>
    </div>
  );
}

function Chip({ children, tone = "muted" }: { children: ReactNode; tone?: "muted" | "warn" }) {
  return (
    <span
      className="inline-flex items-center rounded-[5px] border px-1.5 py-0.5 font-mono text-[10px]"
      style={
        tone === "warn"
          ? { borderColor: "var(--warning)", color: "var(--warning)", background: "var(--warning-tint)" }
          : { borderColor: "var(--line)", color: "var(--ink-2)", background: "var(--surface)" }
      }
    >
      {children}
    </span>
  );
}

/** Non-default policies only — defaults (run_once / skip / no_retry) need no disclosure. */
function policyChips(policies: SchedulePolicies | undefined): string[] {
  if (!policies) return [];
  const chips: string[] = [];
  if (policies.missed && policies.missed !== "run_once") chips.push(`missed: ${policies.missed}`);
  if (policies.overlap && policies.overlap !== "skip") chips.push(`overlap: ${policies.overlap}`);
  const failure = policies.failure;
  if (failure?.mode === "bounded_retry") {
    chips.push(`retry ≤${failure.max_attempts} (${failure.backoff_seconds}s backoff)`);
  }
  return chips;
}

function ScheduleProposalBody({ proposal }: { proposal: Record<string, unknown> }) {
  const config = rec(proposal.config) ?? {};
  const trigger = rec(config.trigger) as ScheduleTrigger | undefined;
  const policies = rec(config.policies) as SchedulePolicies | undefined;
  const preview = Array.isArray(proposal.preview)
    ? (proposal.preview as unknown[]).filter((p): p is string => typeof p === "string")
    : [];
  const autoApprove = Array.isArray(config.auto_approve)
    ? (config.auto_approve as unknown[]).filter((c): c is string => typeof c === "string")
    : [];
  const missedWindow = rec(proposal.missed_window);
  const missedCount = num(missedWindow?.missed_count) ?? 0;
  const willMaterialize = num(missedWindow?.will_materialize) ?? 0;
  const readiness = rec(proposal.readiness);
  const agentEnabled = readiness?.agent_enabled !== false;
  const providerConfigured = readiness?.model_provider_configured !== false;
  const enabled = proposal.enabled !== false;
  const name = str(proposal.name) ?? "Schedule";
  const taskPrompt = str(config.task_prompt);
  const chips = policyChips(policies);

  return (
    <div className="mt-2 space-y-1.5 rounded-[8px] border border-line bg-surface px-2.5 py-2">
      <Row label="Schedule">
        <span className="font-medium text-ink">{name}</span>{" "}
        <Chip tone={enabled ? "muted" : "warn"}>{enabled ? "enabled" : "paused"}</Chip>
        {proposal.op === "update" && num(proposal.expected_revision) != null && (
          <span className="ml-1 font-mono text-[10px] text-ink-faint">
            rev {num(proposal.expected_revision)}
          </span>
        )}
      </Row>
      <Row label="Trigger">
        <span className="inline-flex items-center gap-1">
          <CalendarClock className="h-3 w-3 text-ink-faint" />
          {triggerSummary(trigger)}
        </span>
      </Row>
      {preview.length > 0 && (
        <Row label="Next runs">
          <span className="font-mono text-[11px]">
            {preview.slice(0, 3).map(shortWhen).join("  ·  ")}
            {preview.length > 3 && <span className="text-ink-faint">  +{preview.length - 3} more</span>}
          </span>
        </Row>
      )}
      {taskPrompt && (
        <Row label="Task">
          <span className="line-clamp-2 whitespace-pre-wrap">{taskPrompt}</span>
        </Row>
      )}
      <Row label="Auto-approve">
        {autoApprove.length > 0 ? (
          <span className="flex flex-wrap gap-1">
            {autoApprove.map((c) => (
              <Chip key={c}>{c}</Chip>
            ))}
          </span>
        ) : (
          <span className="text-ink-faint">none — gated tools will ask each run</span>
        )}
      </Row>
      {chips.length > 0 && (
        <Row label="Policies">
          <span className="flex flex-wrap gap-1">
            {chips.map((c) => (
              <Chip key={c}>{c}</Chip>
            ))}
          </span>
        </Row>
      )}
      {missedCount > 0 && (
        <div
          className="flex items-start gap-1.5 rounded-[6px] px-2 py-1.5 text-[11px]"
          style={{ background: "var(--warning-tint)", color: "var(--warning)" }}
        >
          <TriangleAlert className="mt-px h-3 w-3 shrink-0" />
          <span>
            {missedCount} occurrence{missedCount === 1 ? "" : "s"} were missed while paused —{" "}
            {willMaterialize > 0
              ? `policy will run ${willMaterialize} on resume`
              : "policy skips them on resume"}
            .
          </span>
        </div>
      )}
      {(!agentEnabled || !providerConfigured) && (
        <div
          className="flex items-start gap-1.5 rounded-[6px] px-2 py-1.5 text-[11px]"
          style={{ background: "var(--danger-tint)", color: "var(--danger)" }}
        >
          <TriangleAlert className="mt-px h-3 w-3 shrink-0" />
          <span>
            {!agentEnabled && "The agent is disabled — this schedule will not run. "}
            {!providerConfigured && "The model provider is not configured — runs will fail."}
          </span>
        </div>
      )}
      {proposal.revision_unverified === true && (
        <div className="text-[10px] text-ink-faint">
          Revision pinned from the agent's last read — freshness is re-checked when the change applies.
        </div>
      )}
    </div>
  );
}
