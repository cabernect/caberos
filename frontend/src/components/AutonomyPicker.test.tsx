import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AutonomyPicker } from "./AutonomyPicker";

describe("AutonomyPicker", () => {
  it.each(["standard", "yolo"] as const)(
    "offers only Standard and YOLO with %s selected",
    (value) => {
      const onChange = vi.fn();
      render(<AutonomyPicker value={value} onChange={onChange} />);

      fireEvent.click(screen.getByRole("button", { name: "Autonomy mode" }));
      expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
        "Standard",
        "YOLO",
      ]);
      expect(screen.getByRole("option", { selected: true })).toHaveTextContent(
        value === "yolo" ? "YOLO" : "Standard",
      );

      const next = value === "standard" ? "yolo" : "standard";
      fireEvent.click(screen.getByRole("option", { name: next === "yolo" ? "YOLO" : "Standard" }));
      expect(onChange).toHaveBeenCalledWith(next);
      expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    },
  );
});
