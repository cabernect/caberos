import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DesktopControlIndicator } from "./DesktopControlIndicator";
import type { DesktopStatus } from "@/lib/api";

const apiMock = vi.hoisted(() => ({
  desktopStatus: vi.fn(),
  stopRun: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    desktopStatus: apiMock.desktopStatus,
    stopRun: apiMock.stopRun,
  },
}));

const OWNER = {
  run_id: "run-1",
  agent_id: "caber",
  session_id: "sess-1",
  acquired_at: 1700000000,
};

function status(owner: DesktopStatus["owner"]): DesktopStatus {
  return { supported: true, owner };
}

describe("DesktopControlIndicator", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.stopRun.mockResolvedValue({ status: "stopped" });
  });

  it("renders nothing when no run owns the desktop", async () => {
    apiMock.desktopStatus.mockResolvedValue(status(null));
    render(<DesktopControlIndicator />);
    await waitFor(() => expect(apiMock.desktopStatus).toHaveBeenCalled());
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("shows the owning agent and stops the run", async () => {
    apiMock.desktopStatus.mockResolvedValue(status(OWNER));
    render(<DesktopControlIndicator />);
    expect(await screen.findByText(/is controlling your desktop/)).toBeInTheDocument();
    expect(screen.getByText("caber")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /stop/i }));
    await waitFor(() =>
      expect(apiMock.stopRun).toHaveBeenCalledWith("caber", "run-1"),
    );
  });

  it("clears when ownership is released on the next poll", async () => {
    apiMock.desktopStatus
      .mockResolvedValueOnce(status(OWNER))
      .mockResolvedValue(status(null));
    render(<DesktopControlIndicator />);
    expect(await screen.findByRole("status")).toBeInTheDocument();
    // Second poll happens on the 4s interval — simulate via focus event.
    window.dispatchEvent(new Event("focus"));
    await waitFor(() =>
      expect(screen.queryByRole("status")).not.toBeInTheDocument(),
    );
  });
});
