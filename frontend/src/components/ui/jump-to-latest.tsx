import { ArrowDown } from "lucide-react";
import { cn } from "@/lib/utils";

/** Floating "Jump to latest" pill — position via className (e.g. -top-10). */
export function JumpToLatestButton({
  onClick,
  className,
}: {
  onClick: () => void;
  className?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "absolute left-1/2 -translate-x-1/2 rounded-full px-3 py-1.5 text-[12px] font-medium shadow-lg transition-shadow focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]",
        className,
      )}
      style={{
        background: "var(--white)",
        border: "1px solid var(--border)",
        color: "var(--ink-2)",
        cursor: "pointer",
      }}
    >
      <ArrowDown className="mr-1 inline h-3 w-3" />
      Jump to latest
    </button>
  );
}
