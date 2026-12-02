import { act, useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import { ConfirmProvider } from "@/lib/confirm";
import type { PreviewPayload, RoomFile, RoomInvocation } from "@/lib/types";
import { RoomFilesPanel } from "./files";

const file: RoomFile = {
  id: "file-1", room_id: "room-1", name: "brief.txt", mime_type: "text/plain",
  byte_size: 6, sha256: "a".repeat(64), source_kind: "upload",
  source_agent_id: null, source_agent_name: null, source_run_id: null,
  source_path: null, artifact_id: null, revision_id: null, published_by: "operator",
  created_at: "2026-11-27T00:00:00Z", available: true,
};
const invocation: RoomInvocation = {
  id: "inv-1", agent_id: "a1", agent_name: "Researcher", position: 0,
  run_id: "run-1", session_id: "session-1", status: "completed", error: null,
  answer: "Output is artifacts/report.txt", created_at: "2026-11-27T00:00:00Z",
  completed_at: "2026-11-27T00:01:00Z",
};
const preview: PreviewPayload = {
  kind: "text", name: "report.txt", path: "artifacts/report.txt", size: 6,
  artifact: null, content: "selected output",
  source: { kind: "live_file", artifact_id: null, revision_id: null, sha256: "b".repeat(64) },
};

function mount(overrides: Partial<Parameters<typeof RoomFilesPanel>[0]> = {}) {
  const published = vi.fn();
  const toggled = vi.fn();
  const closed = vi.fn();
  function Wrapper() {
    const [selected, setSelected] = useState<RoomFile[]>(overrides.selected ?? []);
    return <ConfirmProvider><RoomFilesPanel
      roomId="room-1" active source={null} onPublished={published} onClose={closed}
      {...overrides} selected={selected} onToggle={(item) => {
        toggled(item);
        setSelected((current) => current.some((candidate) => candidate.id === item.id)
          ? current.filter((candidate) => candidate.id !== item.id) : [...current, item]);
      }}
    /></ConfirmProvider>;
  }
  return { ...render(<Wrapper />), published, toggled, closed };
}

beforeEach(() => {
  vi.spyOn(api, "listRoomFiles").mockResolvedValue([]);
});
afterEach(() => vi.restoreAllMocks());

it("retains a newly uploaded selection when an older file-list request finishes", async () => {
  let finishList!: (files: RoomFile[]) => void;
  vi.mocked(api.listRoomFiles).mockReturnValue(new Promise((resolve) => { finishList = resolve; }));
  const upload = vi.spyOn(api, "uploadRoomFile").mockResolvedValue(file);
  const { toggled, published } = mount();
  const input = new File(["frozen"], "brief.txt", { type: "text/plain" });
  fireEvent.change(screen.getByLabelText("Upload room input"), { target: { files: [input] } });
  await act(async () => {});
  expect(upload).toHaveBeenCalledWith("room-1", input);
  expect(toggled).toHaveBeenCalledWith(file);
  expect(published).toHaveBeenCalledOnce();
  await act(async () => finishList([]));
  expect(screen.getByRole("button", { name: "Preview brief.txt" })).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Use brief.txt in next message" })).toBeChecked();
});

it("shares only the inspected output and its expected hash, not its source directory", async () => {
  vi.spyOn(api, "previewFile").mockResolvedValue(preview);
  const share = vi.spyOn(api, "shareRoomOutput").mockResolvedValue({
    ...file, source_kind: "workspace_snapshot", source_agent_id: "a1",
  });
  mount({ source: invocation });
  await act(async () => {});
  fireEvent.change(screen.getByLabelText("Workspace-relative output path"), { target: { value: "artifacts/report.txt" } });
  fireEvent.click(screen.getByRole("button", { name: "Inspect selected output" }));
  fireEvent.click(await screen.findByRole("button", { name: "Share frozen copy" }));
  await act(async () => {});
  expect(share).toHaveBeenCalledWith("room-1", {
    invocation_id: invocation.id, path: "artifacts/report.txt", expected_sha256: "b".repeat(64),
  });
});

it("pins the selected older artifact revision rather than silently sharing the current file", async () => {
  vi.spyOn(api, "previewFile").mockImplementation(async (_agent, source = {}) => ({
    ...preview, content: source.revisionId === "rev-1" ? "revision one" : "revision two",
    artifact: {
      id: "artifact-1", format: "other", tracking_status: "tracked",
      current_path: preview.path, current_revision_id: "rev-2", current_revision_number: 2,
      revision_count: 2, viewing_revision_id: source.revisionId ?? null,
      viewing_revision_number: source.revisionId === "rev-1" ? 1 : null,
      newer_exists: source.revisionId === "rev-1",
    },
  }));
  vi.spyOn(api, "listArtifactRevisions").mockResolvedValue({
    revisions: [1, 2].map((number) => ({
      revision_id: `rev-${number}`, revision_number: number, content_hash: String(number).repeat(12),
      byte_size: 6, change_summary: null, created_by: null, created_at: null,
      source_run_id: null, source_message_id: null, base_revision_id: null, current: number === 2,
    })),
  });
  const share = vi.spyOn(api, "shareRoomOutput").mockResolvedValue({
    ...file, source_kind: "artifact_revision", artifact_id: "artifact-1", revision_id: "rev-1",
  });
  mount({ source: invocation });
  await act(async () => {});
  fireEvent.change(screen.getByLabelText("Workspace-relative output path"), { target: { value: preview.path } });
  fireEvent.click(screen.getByRole("button", { name: "Inspect selected output" }));
  const picker = await screen.findByRole("combobox", { name: "Version to share" });
  fireEvent.change(picker, { target: { value: "rev-1" } });
  expect(await screen.findByText("revision one")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Share frozen copy" }));
  await act(async () => {});
  expect(share).toHaveBeenCalledWith("room-1", {
    invocation_id: invocation.id, artifact_id: "artifact-1", revision_id: "rev-1",
  });
});

it("shows missing bytes honestly and prevents selection or download", async () => {
  vi.mocked(api.listRoomFiles).mockResolvedValue([{ ...file, available: false }]);
  mount();
  expect(await screen.findByText(/Retained bytes unavailable/)).toBeVisible();
  expect(screen.getByRole("checkbox")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Download brief.txt" })).toBeDisabled();
});

it("keeps archived shares readable without publication or recipient-selection controls", async () => {
  vi.mocked(api.listRoomFiles).mockResolvedValue([file]);
  mount({ active: false });
  expect(await screen.findByRole("button", { name: "Preview brief.txt" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Download brief.txt" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Upload room input" })).toBeNull();
  expect(screen.queryByRole("checkbox")).toBeNull();
});

it("refuses an over-limit upload before making a request", async () => {
  const upload = vi.spyOn(api, "uploadRoomFile");
  mount();
  const large = new File(["small body"], "large.bin");
  Object.defineProperty(large, "size", { value: 21 * 1024 * 1024 });
  fireEvent.change(screen.getByLabelText("Upload room input"), { target: { files: [large] } });
  expect(await screen.findByRole("alert")).toHaveTextContent("20 MiB");
  expect(upload).not.toHaveBeenCalled();
});
