import { Select } from "@/components/ui/select";
import { AUTONOMY_DESCRIPTIONS, type AutonomyLevel } from "@/lib/autonomy";

export function AutonomyPicker({
  value,
  onChange,
  field = false,
}: {
  value: AutonomyLevel;
  onChange: (level: AutonomyLevel) => void;
  field?: boolean;
}) {
  return (
    <Select
      value={value}
      onChange={(next) => onChange(next as AutonomyLevel)}
      options={[
        { value: "standard", label: "Standard" },
        { value: "yolo", label: "YOLO" },
      ]}
      ariaLabel="Autonomy mode"
      title={AUTONOMY_DESCRIPTIONS[value]}
      align="left"
      className={`rounded-md border px-2.5 py-1.5 text-[12px] transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ${
        field ? "w-full" : "min-w-[112px]"
      } ${
        value === "yolo"
          ? "border-danger/40 bg-danger-tint text-danger"
          : "border-line bg-surface text-ink-2 hover:border-ink-3"
      }`}
    />
  );
}
