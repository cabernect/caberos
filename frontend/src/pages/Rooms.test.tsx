import { fireEvent, render, screen, within } from "@testing-library/react";
import { act, StrictMode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import type { Room, RoomFile, RoomMessage, SkillInfo } from "@/lib/types";
import { Rooms } from "./Rooms";

vi.mock("@/components/DashboardSidebar", () => ({
  DashboardSidebar: () => null,
  NAV_ROUTES: {},
}));

const room: Room = {
  id: "room-1",
  name: "Launch",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  archived_at: null,
  member_count: 2,
  members: [
    {
      id: "m1",
      agent_id: "a1",
      agent_name: "Researcher",
      added_at: "2026-01-01T00:00:00Z",
      active: false,
    },
    {
      id: "m2",
      agent_id: "a2",
      agent_name: "Writer",
      added_at: "2026-01-01T00:00:00Z",
      active: false,
    },
  ],
};

const source: RoomMessage = {
  id: "msg-1",
  room_id: room.id,
  seq: 1,
  kind: "user",
  content: "@Researcher find launch risks",
  reply_to_message_id: null,
  recipients: [{ agent_id: "a1", agent_name: "Researcher" }],
  client_message_id: null,
  created_at: "2026-01-01T00:00:00Z",
  invocations: [
    {
      id: "inv-1",
      agent_id: "a1",
      agent_name: "Researcher",
      position: 0,
      run_id: "run-1",
      session_id: "sess-1",
      status: "completed",
      error: null,
      answer: "Finding: launch risk",
      created_at: "2026-01-01T00:00:00Z",
      completed_at: "2026-01-01T00:00:01Z",
    },
  ],
};

function mount(path = `/rooms/${room.id}`) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/rooms" element={<Rooms />} />
        <Route path="/rooms/:roomId" element={<Rooms />} />
      </Routes>
    </MemoryRouter>,
  );
}

function pickRecipient(name: string) {
  if (!screen.queryByRole("menu", { name: "Room members" })) {
    fireEvent.click(screen.getByRole("button", { name: /^(Agents|Add)$/ }));
  }
  fireEvent.click(screen.getByRole("menuitem", { name }));
}

describe("Rooms composer", () => {
  beforeEach(() => {
    sessionStorage.clear();
    Element.prototype.scrollIntoView = vi.fn();
    vi.spyOn(api, "listRooms").mockResolvedValue([room]);
    vi.spyOn(api, "getRoom").mockResolvedValue(room);
    vi.spyOn(api, "listRoomMessages").mockResolvedValue({
      messages: [source],
      has_more: false,
    });
    vi.spyOn(api, "listAgents").mockResolvedValue([]);
    vi.spyOn(api, "getRoomMessage").mockResolvedValue(source);
    vi.spyOn(api, "getRoomRunMessage").mockResolvedValue({ messages: [source], has_more: false });
    vi.spyOn(api, "streamRunEvents").mockImplementation(async function* () { yield* []; });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("opens room details from the avatar and saves a description", async () => {
    const update = vi.spyOn(api, "updateRoom").mockResolvedValue({
      ...room, description: "Launch plans and decisions.",
    });
    mount();
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Edit room details" }));
    const dialog = screen.getByRole("dialog", { name: "Edit room" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Description" }), {
      target: { value: "Launch plans and decisions." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    await act(async () => {});
    expect(update).toHaveBeenCalledWith(room.id, {
      name: room.name, description: "Launch plans and decisions.",
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByText("Launch plans and decisions.")).toBeInTheDocument();
  });

  it("opens the editor from the dashboard avatar without entering the room", async () => {
    mount("/rooms");
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Edit Launch" }));
    expect(screen.getByRole("dialog", { name: "Edit room" })).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Message to room" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("link", { name: /Launch/ })).toHaveAttribute("href", "/rooms/room-1");
  });

  it("discards unsaved room details when the editor closes", async () => {
    const update = vi.spyOn(api, "updateRoom");
    mount();
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Edit room details" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Room name" }), {
      target: { value: "Not saved" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit room details" }));
    expect(screen.getByRole("textbox", { name: "Room name" })).toHaveValue(room.name);
    expect(update).not.toHaveBeenCalled();
  });

  it("retains avatar edits and reports partial saves honestly so they can be retried", async () => {
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = vi.fn(() => "blob:preview");
      static revokeObjectURL = vi.fn();
    });
    const changed = { ...room, description: "Plans", has_avatar: true };
    const update = vi.spyOn(api, "updateRoom").mockResolvedValue({ ...room, description: "Plans" });
    const upload = vi.spyOn(api, "uploadRoomAvatar")
      .mockRejectedValueOnce(new Error("Upload failed")).mockResolvedValue(changed);
    vi.spyOn(api, "fetchRoomAvatar").mockResolvedValue("blob:uploaded");
    mount();
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Edit room details" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "Plans" },
    });
    const file = new File(["png"], "avatar.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Room avatar file"), { target: { files: [file] } });
    expect(screen.getByAltText("New room avatar preview")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await act(async () => {});
    expect(screen.getByRole("alert")).toHaveTextContent("Room details saved, but the avatar wasn't updated.");
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await act(async () => {});
    expect(update).toHaveBeenCalledTimes(1);
    expect(upload).toHaveBeenCalledTimes(2);
    expect(upload).toHaveBeenLastCalledWith(room.id, file);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("stages avatar removal until Save changes", async () => {
    const withAvatar = { ...room, has_avatar: true };
    vi.spyOn(api, "getRoom").mockResolvedValue(withAvatar);
    vi.spyOn(api, "fetchRoomAvatar").mockResolvedValue("blob:avatar");
    vi.stubGlobal("URL", class extends URL {
      static revokeObjectURL = vi.fn();
    });
    const remove = vi.spyOn(api, "deleteRoomAvatar").mockResolvedValue(room);
    const update = vi.spyOn(api, "updateRoom");
    mount();
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Edit room details" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await act(async () => {});
    expect(remove).toHaveBeenCalledWith(room.id);
    expect(update).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("restores explicit shared inputs and sends them only to selected recipients", async () => {
    const file: RoomFile = {
      id: "file-1", room_id: room.id, name: "brief.txt", mime_type: "text/plain",
      byte_size: 6, sha256: "a".repeat(64), source_kind: "upload",
      source_agent_id: null, source_agent_name: null, source_run_id: null,
      source_path: null, artifact_id: null, revision_id: null,
      published_by: "operator", created_at: source.created_at, available: true,
    };
    sessionStorage.setItem(`room-view:${room.id}`, JSON.stringify({
      roomId: room.id, text: "Read only selected input",
      recipients: [["a2", "Writer"]], files: [file],
    }));
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});
    expect(screen.getByLabelText("Selected shared files")).toHaveTextContent("brief.txt");
    fireEvent.click(screen.getByRole("button", { name: "Assign" }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id, "Read only selected input", ["a2"], expect.any(String), undefined, ["file-1"],
    );
    expect(screen.queryByLabelText("Selected shared files")).toBeNull();
  });

  it("restores the room draft, recipients and reply after navigating away", async () => {
    const mounted = mount();
    await act(async () => {});
    fireEvent.change(screen.getByRole("textbox", { name: "Message to room" }), {
      target: { value: "Keep my draft" },
    });
    pickRecipient("@Writer");
    fireEvent.click(screen.getAllByRole("button", { name: "Reply" })[0]);
    mounted.unmount();
    mount();
    await act(async () => {});

    expect(screen.getByRole("textbox", { name: "Message to room" })).toHaveValue("Keep my draft");
    expect(screen.getByRole("button", { name: "@Writer" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText(/Replying to #1/)).toBeTruthy();
  });

  it("reuses a submission key after an uncertain transport failure", async () => {
    const post = vi.spyOn(api, "postRoomMessage")
      .mockRejectedValueOnce(new Error("Connection lost"))
      .mockResolvedValueOnce(source);
    mount();
    await act(async () => {});
    fireEvent.change(screen.getByRole("textbox", { name: "Message to room" }), {
      target: { value: "Send once" },
    });
    pickRecipient("@Writer");
    fireEvent.click(screen.getByRole("button", { name: "Assign" }));
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Assign" }));
    await act(async () => {});

    expect(post.mock.calls).toHaveLength(2);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it("does not erase a newer draft when a slow submission is acknowledged", async () => {
    let acknowledge!: (message: RoomMessage) => void;
    vi.spyOn(api, "postRoomMessage").mockReturnValue(new Promise((resolve) => {
      acknowledge = resolve;
    }));
    mount();
    await act(async () => {});
    const input = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(input, { target: { value: "First note" } });
    fireEvent.click(screen.getByRole("button", { name: "Note" }));
    fireEvent.change(input, { target: { value: "My next note" } });
    await act(async () => acknowledge(source));
    expect(input).toHaveValue("My next note");
  });

  it("restores the reader's scroll position instead of following new output", async () => {
    const mounted = mount();
    await act(async () => {});
    const timeline = screen.getByLabelText("Room timeline");
    Object.defineProperty(timeline, "scrollHeight", { value: 1000 });
    Object.defineProperty(timeline, "clientHeight", { value: 400 });
    timeline.scrollTop = 120;
    fireEvent.scroll(timeline);
    mounted.unmount();
    mount();
    await act(async () => {});
    expect(screen.getByLabelText("Room timeline").scrollTop).toBe(120);
  });

  it("restores older pages despite StrictMode's overlapping initial requests", async () => {
    sessionStorage.setItem(`room-view:${room.id}`, JSON.stringify({
      roomId: room.id, text: "", recipients: [], historyPages: 2,
    }));
    vi.mocked(api.listRoomMessages).mockImplementation(async (_id, _limit, before) => (
      before ? { messages: [source], has_more: false } : {
        messages: [{ ...source, id: "latest", seq: 51, content: "Recent note", invocations: [] }],
        has_more: true,
      }
    ));
    render(
      <StrictMode>
        <MemoryRouter initialEntries={[`/rooms/${room.id}`]}>
          <Routes><Route path="/rooms/:roomId" element={<Rooms />} /></Routes>
        </MemoryRouter>
      </StrictMode>,
    );
    await act(async () => {});
    expect(screen.getByText(source.content)).toBeTruthy();
    expect(screen.getByText("Recent note")).toBeTruthy();
  });

  it("hydrates a notification target outside the latest history page", async () => {
    vi.mocked(api.listRoomMessages).mockResolvedValue({ messages: [], has_more: true });
    mount(`/rooms/${room.id}#run-run-1`);
    await act(async () => {});
    expect(api.getRoomRunMessage).toHaveBeenCalledWith(room.id, "run-1");
    expect(screen.getByText("Finding: launch risk")).toBeTruthy();
    expect(screen.getByRole("link", { name: "View trace" })).toHaveAttribute("href", "/traces/a1/run-1");
  });

  it("answers one multi-select question without removing a sibling question", async () => {
    vi.mocked(api.listRoomMessages).mockResolvedValue({
      messages: [{ ...source, invocations: [{ ...source.invocations[0], status: "running", answer: null }] }],
      has_more: false,
    });
    vi.mocked(api.streamRunEvents).mockImplementation(async function* () {
      yield { event: "clarifying_question", id: 1, data: {
        id: "q1", tool_call_id: "c1", question: "Choose environments",
        options: [{ label: "dev", description: "" }, { label: "staging", description: "" }],
        multi_select: true,
      } };
      yield { event: "clarifying_question", id: 2, data: {
        id: "q2", tool_call_id: "c2", question: "Another question", subagent_id: "sub-1",
      } };
    });
    const respond = vi.spyOn(api, "respondToElicitation").mockResolvedValue({ status: "answered" });
    mount();
    await act(async () => {});
    const form = screen.getByRole("form", { name: "Choose environments" });
    fireEvent.click(within(form).getByRole("button", { name: "dev" }));
    fireEvent.click(within(form).getByRole("button", { name: "staging" }));
    expect(respond).not.toHaveBeenCalled();
    fireEvent.submit(form);
    await act(async () => {});
    expect(respond).toHaveBeenCalledWith("q1", "dev, staging");
    expect(screen.queryByRole("form", { name: "Choose environments" })).toBeNull();
    expect(screen.getByRole("form", { name: "Another question" })).toBeTruthy();
  });

  it("selects multiple recipients and submits a same-room reply handoff", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);

    mount();
    await act(async () => {});

    pickRecipient("@Researcher");
    pickRecipient("@Writer");
    fireEvent.click(screen.getAllByRole("button", { name: "Reply" })[0]);
    expect(screen.getByText(/Replying to #1/)).toBeTruthy();
    expect(
      screen.getByRole("textbox", { name: "Message to room" }),
    ).toHaveFocus();
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.change(screen.getByPlaceholderText(/Give the mentioned agents/), {
      target: { value: "@Writer continue from that" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});

    expect(post).toHaveBeenCalledWith(
      room.id,
      "@Writer continue from that",
      ["a1", "a2"],
      expect.any(String),
      source.id,
      [],
    );
  });

  it("opens a member picker on @ and assigns the picked member", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "@" } });
    const picker = screen.getByRole("listbox", { name: "Mention a room member" });
    expect(within(picker).getByRole("option", { name: "@Everyone" })).toBeTruthy();
    expect(within(picker).getByRole("option", { name: "@Researcher" })).toBeTruthy();
    expect(within(picker).getByRole("option", { name: "@Writer" })).toBeTruthy();

    fireEvent.mouseDown(within(picker).getByRole("option", { name: "@Researcher" }));
    expect(composer).toHaveValue("@Researcher ");
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByRole("listbox")).toBeNull();

    fireEvent.change(composer, { target: { value: "@Researcher find risks" } });
    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id,
      "@Researcher find risks",
      ["a1"],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("selects every member with @Everyone for independent runs", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "@every" } });
    const picker = screen.getByRole("listbox", { name: "Mention a room member" });
    fireEvent.mouseDown(within(picker).getByRole("option", { name: "@Everyone" }));

    expect(composer).toHaveValue("@Everyone ");
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: "@Writer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.change(composer, { target: { value: "@Everyone status update" } });
    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id,
      "@Everyone status update",
      ["a1", "a2"],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("supports keyboard navigation and dismissal in the mention picker", async () => {
    mount();
    await act(async () => {});

    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "@" } });
    expect(screen.getByRole("listbox")).toBeTruthy();

    fireEvent.keyDown(composer, { key: "ArrowDown" });
    fireEvent.keyDown(composer, { key: "Enter" });
    fireEvent.keyUp(composer, { key: "Enter" });
    expect(composer).toHaveValue("@Researcher ");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.change(composer, { target: { value: "@Researcher ping @" } });
    expect(screen.getByRole("listbox")).toBeTruthy();
    fireEvent.keyDown(composer, { key: "Escape" });
    fireEvent.keyUp(composer, { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("uploads dropped files and sends them with the next assignment", async () => {
    const shared: RoomFile = {
      id: "file-drop", room_id: room.id, name: "brief.txt", mime_type: "text/plain",
      byte_size: 5, sha256: "b".repeat(64), source_kind: "upload",
      source_agent_id: null, source_agent_name: null, source_run_id: null,
      source_path: null, artifact_id: null, revision_id: null,
      published_by: "operator", created_at: source.created_at, available: true,
    };
    const upload = vi.spyOn(api, "uploadRoomFile").mockResolvedValue(shared);
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    const dropped = new File(["hello"], "brief.txt", { type: "text/plain" });
    const form = screen.getByRole("textbox", { name: "Message to room" }).closest("form")!;
    fireEvent.drop(form, { dataTransfer: { files: [dropped], types: ["Files"] } });
    await act(async () => {});

    expect(upload).toHaveBeenCalledWith(room.id, dropped);
    expect(screen.getByLabelText("Selected shared files")).toHaveTextContent("brief.txt");

    pickRecipient("@Writer");
    fireEvent.change(screen.getByRole("textbox", { name: "Message to room" }), {
      target: { value: "read the brief" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id, "read the brief", ["a2"], expect.any(String), undefined, ["file-drop"],
    );
  });

  it("attaches files through the composer paperclip", async () => {
    const shared: RoomFile = {
      id: "file-pick", room_id: room.id, name: "notes.md", mime_type: "text/markdown",
      byte_size: 4, sha256: "c".repeat(64), source_kind: "upload",
      source_agent_id: null, source_agent_name: null, source_run_id: null,
      source_path: null, artifact_id: null, revision_id: null,
      published_by: "operator", created_at: source.created_at, available: true,
    };
    const upload = vi.spyOn(api, "uploadRoomFile").mockResolvedValue(shared);
    mount();
    await act(async () => {});

    const input = document.querySelector<HTMLInputElement>('input[aria-label="Attach files to room message"]')!;
    const picked = new File(["note"], "notes.md", { type: "text/markdown" });
    fireEvent.change(input, { target: { files: [picked] } });
    await act(async () => {});

    expect(upload).toHaveBeenCalledWith(room.id, picked);
    expect(screen.getByLabelText("Selected shared files")).toHaveTextContent("notes.md");
  });

  it("deselects a mention recipient when its @tag is deleted from the text", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "@" } });
    fireEvent.mouseDown(
      within(screen.getByRole("listbox")).getByRole("option", { name: "@Researcher" }),
    );
    fireEvent.change(composer, { target: { value: "@Researcher @" } });
    fireEvent.mouseDown(
      within(screen.getByRole("listbox")).getByRole("option", { name: "@Writer" }),
    );
    expect(composer).toHaveValue("@Researcher @Writer ");
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "@Writer" })).toHaveAttribute("aria-pressed", "true");

    fireEvent.change(composer, { target: { value: "@Researcher do the thing" } });
    expect(screen.getByRole("button", { name: "@Researcher" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: /^Add$/ }));
    expect(screen.getByRole("menuitem", { name: "@Researcher" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("menuitem", { name: "@Writer" })).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(screen.getByRole("button", { name: /^Add$/ }));

    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id,
      "@Researcher do the thing",
      ["a1"],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("keeps chip-only recipients when unrelated text changes", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    pickRecipient("@Writer");
    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "no mention here" } });
    fireEvent.change(composer, { target: { value: "still no mention" } });
    expect(screen.getByRole("button", { name: "@Writer" })).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});
    expect(post).toHaveBeenCalledWith(
      room.id,
      "still no mention",
      ["a2"],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("does not open the picker for email-like text", async () => {
    mount();
    await act(async () => {});

    fireEvent.change(screen.getByRole("textbox", { name: "Message to room" }), {
      target: { value: "mail a@b" },
    });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("offers only skills the addressed agents share and keeps the /prefix on send", async () => {
    const sk = (name: string): SkillInfo => ({
      id: `sk-${name}`, name, description: `${name} skill`, scope: "global",
      status: "published", owner_agent_id: null, owner_name: null,
      availability: "all", assigned_agent_ids: [], assigned_names: [],
      current_revision: null, resource_count: 0, builder_session_id: null,
      updated_at: null, activation_count: 0, last_used_at: null,
    });
    vi.spyOn(api, "listAvailableSkills").mockImplementation(async (agentId) =>
      agentId === "a1" ? [sk("pdf"), sk("charts")] : [sk("pdf")],
    );
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    pickRecipient("@Researcher");
    pickRecipient("@Writer");
    const composer = screen.getByRole("textbox", { name: "Message to room" });
    fireEvent.change(composer, { target: { value: "/" } });

    const menu = await screen.findByRole("listbox", { name: "Room skills" });
    expect(within(menu).getByRole("option", { name: /\/pdf/ })).toBeTruthy();
    expect(within(menu).queryByRole("option", { name: /charts/ })).toBeNull();

    fireEvent.mouseDown(within(menu).getByRole("option", { name: /\/pdf/ }));
    expect(composer).toHaveValue("/pdf ");
    fireEvent.change(composer, { target: { value: "/pdf summarize the deck" } });
    fireEvent.click(screen.getByRole("button", { name: /Assign/ }));
    await act(async () => {});

    expect(post).toHaveBeenCalledWith(
      room.id,
      "/pdf summarize the deck",
      ["a1", "a2"],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("creates a room from the directory and opens its conversation", async () => {
    const create = vi.spyOn(api, "createRoom").mockResolvedValue(room);
    mount("/rooms");
    await act(async () => {});

    expect(screen.getByRole("heading", { name: "Your rooms" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "New room" }));
    fireEvent.change(screen.getByLabelText("Room name"), {
      target: { value: "  Launch  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create room" }));
    await act(async () => {});

    expect(create).toHaveBeenCalledWith("Launch");
    expect(
      screen.getByRole("textbox", { name: "Message to room" }),
    ).toBeTruthy();
  });

  it("leaves an unassigned message as a note", async () => {
    const post = vi.spyOn(api, "postRoomMessage").mockResolvedValue(source);
    mount();
    await act(async () => {});

    fireEvent.change(screen.getByRole("textbox", { name: "Message to room" }), {
      target: { value: "@Researcher is plain text, not an assignment" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Note" }));
    await act(async () => {});

    expect(post).toHaveBeenCalledWith(
      room.id,
      "@Researcher is plain text, not an assignment",
      [],
      expect.any(String),
      undefined,
      [],
    );
  });

  it("adds a member through the panel with sharing disclosure visible", async () => {
    vi.mocked(api.listAgents).mockResolvedValue([
      {
        id: "a3",
        name: "Reviewer",
        enabled: true,
        model: "test",
        provider_id: "test",
        soul: "",
        persona: "",
        task: "",
      },
    ]);
    const add = vi.spyOn(api, "addRoomMember").mockResolvedValue(room);
    mount();
    await act(async () => {});

    expect(
      screen.queryByRole("complementary", { name: "Room members" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Members/ }));
    expect(
      screen.getByText(/Members can read this room's history/),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Agent to add" }));
    fireEvent.click(screen.getByRole("option", { name: /Reviewer/ }));
    fireEvent.click(screen.getByRole("button", { name: "Add to room" }));
    await act(async () => {});

    expect(add).toHaveBeenCalledWith(room.id, "a3");
    fireEvent.click(screen.getByRole("button", { name: "Hide members" }));
    expect(
      screen.queryByRole("complementary", { name: "Room members" }),
    ).toBeNull();
  });

  it("keeps stop controls on active responses and disables archiving while working", async () => {
    vi.mocked(api.listRoomMessages).mockResolvedValue({
      messages: [
        {
          ...source,
          invocations: [
            { ...source.invocations[0], status: "running", answer: null },
          ],
        },
      ],
      has_more: false,
    });
    const stop = vi
      .spyOn(api, "stopRun")
      .mockResolvedValue({ status: "stopped" });
    mount();
    await act(async () => {});

    fireEvent.click(screen.getByRole("button", { name: /Members/ }));
    expect(screen.getByRole("button", { name: "Archive room" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Hide members" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await act(async () => {});
    expect(stop).toHaveBeenCalledWith("a1", "run-1");
  });

  it("pages from the contiguous history cursor rather than an older active assignment", async () => {
    vi.mocked(api.getRoom).mockResolvedValue({
      ...room,
      active_messages: [{
        ...source,
        invocations: [{ ...source.invocations[0], status: "running", answer: null }],
      }],
    });
    vi.mocked(api.listRoomMessages)
      .mockResolvedValueOnce({
        messages: [{ ...source, id: "msg-51", seq: 51, content: "Latest note", invocations: [] }],
        has_more: true,
      })
      .mockResolvedValueOnce({
        messages: [{ ...source, id: "msg-50", seq: 50, content: "Earlier note", invocations: [] }],
        has_more: true,
      });
    mount();
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Load earlier messages" }));
    await act(async () => {});

    expect(api.listRoomMessages).toHaveBeenLastCalledWith(room.id, 50, "msg-51");
    expect(screen.getByText("Earlier note")).toBeTruthy();
  });

  it("renders archived rooms read-only without assignment or member mutation controls", async () => {
    vi.mocked(api.getRoom).mockResolvedValue({ ...room, status: "archived" });
    mount();
    await act(async () => {});

    expect(
      screen.getByText("This room is archived and read-only."),
    ).toBeTruthy();
    expect(
      screen.queryByRole("textbox", { name: "Message to room" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Reply" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Members/ }));
    expect(
      screen.queryByRole("button", { name: /Remove Researcher/ }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Archive room" })).toBeNull();
  });

  it("hydrates an active assignment outside the latest page and scopes its stop control", async () => {
    const active = {
      ...source,
      invocations: [{ ...source.invocations[0], status: "running", answer: null }],
    };
    vi.mocked(api.getRoom).mockResolvedValue({
      ...room,
      active_messages: [active],
      active_invocations: active.invocations,
    });
    vi.mocked(api.listRoomMessages).mockResolvedValue({
      messages: [{ ...source, id: "msg-51", seq: 51, content: "Latest note", invocations: [] }],
      has_more: true,
    });
    const stop = vi.spyOn(api, "stopRun").mockResolvedValue({ status: "stopped" });
    mount();
    await act(async () => {});

    expect(screen.getByText(source.content)).toBeTruthy();
    expect(screen.getByText("Latest note")).toBeTruthy();
    expect(api.streamRunEvents).toHaveBeenCalledWith("a1", "run-1", 0, expect.any(AbortSignal));
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await act(async () => {});
    expect(stop).toHaveBeenCalledWith("a1", "run-1");
    expect(api.getRoomMessage).toHaveBeenCalledWith(room.id, source.id);
    expect(screen.getByText("Finding: launch risk")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("reuses persisted chat rows without duplicating the final answer", async () => {
    vi.mocked(api.listRoomMessages).mockResolvedValue({
      has_more: false,
      messages: [{
        ...source,
        invocations: [{
          ...source.invocations[0],
          cost: 0,
          messages: [
            {
              id: "tool-row", run_id: "run-1", role: "tool_call",
              content: JSON.stringify({
                id: "call-1", capability: "datetime_now", args: {}, status: "complete",
              }),
              created_at: source.created_at,
            },
            {
              id: "answer-row", run_id: "run-1", role: "assistant",
              content: source.invocations[0].answer!,
              created_at: source.created_at,
            },
          ],
        }],
      }],
    });
    mount();
    await act(async () => {});

    expect(screen.getByText("Worked through 1 step")).toBeTruthy();
    expect(screen.queryByText("Check the time")).toBeNull();
    fireEvent.click(screen.getByText("Worked through 1 step"));
    expect(screen.getByText("Check the time")).toBeTruthy();
    expect(screen.getAllByText("Finding: launch risk")).toHaveLength(1);
    expect(screen.getByText("Cost unknown")).toBeTruthy();
    expect(screen.queryByText("$0.000")).toBeNull();
  });

});
