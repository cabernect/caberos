import { useEffect, useState } from "react";
import { api } from "@/lib/api";

/** Installation-wide human-in-the-loop timeout — how long an approval or
 * clarifying question waits for an operator decision before expiring.
 * Applies to every agent on this installation. */
export function HitlTimeoutSettings() {
  const [timeout, setTimeout] = useState<number | null>(null);
  const [pinned, setPinned] = useState(false);
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let alive = true;
    api
      .getHitlTimeout()
      .then((r) => {
        if (!alive) return;
        setTimeout(r.hitl_timeout);
        setPinned(r.pinned);
        setValue(String(r.hitl_timeout));
      })
      .catch((e) => {
        if (alive) setError(e instanceof Error ? e.message : "Failed to load");
      });
    return () => {
      alive = false;
    };
  }, []);

  const save = async () => {
    setSaving(true);
    setError(null);
    setSaved(false);
    try {
      const seconds = Number(value);
      if (!Number.isSafeInteger(seconds) || seconds < 0 || seconds > 86400)
        throw new Error(
          "Enter a whole number of seconds between 0 (wait forever) and 86400 (24h)",
        );
      const r = await api.updateHitlTimeout(seconds);
      setTimeout(r.hitl_timeout);
      setPinned(r.pinned);
      setValue(String(r.hitl_timeout));
      setSaved(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div>
      <p className="text-[12px] text-[var(--ink-3)]">
        How long an approval or clarifying question waits for your decision
        before it expires unanswered. Applies to every agent on this
        installation; pending decisions keep the deadline they were created
        with.
      </p>

      {timeout === null && error === null && (
        <p className="mt-3 text-[12px] text-[var(--ink-3)]">Loading…</p>
      )}

      {timeout !== null && (
        <>
          <div
            className="mt-3 flex items-center justify-between gap-4"
            style={{ borderColor: "var(--border-soft)" }}
          >
            <div className="min-w-0">
              <p className="flex items-center gap-2 text-[13px] font-medium text-[var(--ink)]">
                Decision timeout
                {pinned && (
                  <span
                    className="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    style={{
                      background: "var(--warning-tint)",
                      color: "var(--warning)",
                    }}
                  >
                    Pinned by environment
                  </span>
                )}
              </p>
              <p className="mt-0.5 text-[12px] text-[var(--ink-3)]">
                0 waits forever — the run stays paused until you answer, stop
                it, or restart.
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <input
                type="number"
                min={0}
                max={86400}
                step={1}
                aria-label="Decision timeout (seconds)"
                value={value}
                disabled={pinned}
                onChange={(e) => setValue(e.target.value)}
                className="w-[90px] rounded-md border px-2 py-1.5 text-center text-[13px] disabled:opacity-50"
                style={{
                  borderColor: "var(--border)",
                  background: "var(--white)",
                  color: "var(--ink)",
                }}
              />
              <span className="w-14 text-[12px] text-[var(--ink-3)]">
                seconds
              </span>
            </div>
          </div>
          <div className="mt-3 flex items-center justify-end gap-3">
            {error && (
              <p className="text-[12px]" style={{ color: "var(--danger)" }}>
                {error}
              </p>
            )}
            {saved && (
              <p className="text-[12px]" style={{ color: "var(--success)" }}>
                Saved.
              </p>
            )}
            <button
              onClick={save}
              disabled={saving || pinned}
              className="rounded-md px-4 py-1.5 text-[13px] font-medium transition hover:opacity-90 disabled:opacity-50"
              style={{
                background: "var(--ink)",
                color: "var(--white)",
                border: "1px solid var(--ink)",
              }}
            >
              Save
            </button>
          </div>
        </>
      )}

      {timeout === null && error !== null && (
        <p className="mt-3 text-[12px]" style={{ color: "var(--danger)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
