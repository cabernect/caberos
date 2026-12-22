import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import type { ComponentProps } from "react";
import { createRef } from "react";
import { ChatInputBar, type ChatInputBarHandle } from "./ChatInputBar";
import { ThemeProvider } from "@/lib/theme";
import { api } from "@/lib/api";
import type { SkillInfo } from "@/lib/types";

vi.stubGlobal("matchMedia", (q: string) => ({
  matches: false, media: q, addEventListener: () => {}, removeEventListener: () => {},
  addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
}));
vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
vi.mock("@/lib/confirmHook", () => ({
  useConfirm: () => ({ confirm: vi.fn(async () => true), toast: vi.fn() }),
}));
vi.mock("@/lib/api", async (orig) => {
  const real = await orig<typeof import("@/lib/api")>();
  return {
    ...real,
    api: {
      ...real.api,
      listAvailableSkills: vi.fn(async () => []),
      previewAttachment: vi.fn(async () => ({ thumb_png: null })),
    },
  };
});

type OnSend = ComponentProps<typeof ChatInputBar>["onSend"];

function mount(props: Partial<ComponentProps<typeof ChatInputBar>> = {}) {
  const ref = createRef<ChatInputBarHandle>();
  render(
    <ThemeProvider>
      <ChatInputBar
        ref={ref}
        agentId="a1"
        defaultProviderId="p1"
        defaultModelName="m1"
        onSend={vi.fn(async () => true)}
        {...props}
      />
    </ThemeProvider>,
  );
  return ref;
}

// jsdom File lacks .text() — attach per-file instead of polluting the
// global prototype.
function readable(f: File): File {
  Object.defineProperty(f, "text", {
    value: function (this: File) {
      return new Promise<string>((res, rej) => {
        const r = new FileReader();
        r.onload = () => res(r.result as string);
        r.onerror = () => rej(r.error);
        r.readAsText(this);
      });
    },
  });
  return f;
}

const sendButton = () => screen.getByTitle(/Send/) as HTMLButtonElement;

it.each([false, true])("shows cache-hit percentage with breakdown=%s", (expanded) => {
  mount({
    contextTokens: 1000, cachedTokens: 750, maxContextTokens: 10000,
    ...(expanded ? { contextBreakdown: { system_prompt: 100, conversation: 800, tools: 100 } } : {}),
  });
  fireEvent.mouseEnter(screen.getByTitle("Context window usage").parentElement!);
  expect(screen.getByText(/75% cached/)).toBeInTheDocument();
});

it("prefers provider prompt tokens as the cache-hit denominator", () => {
  mount({
    contextTokens: 16857, cachedTokens: 17920, cachedBaseTokens: 18157,
    maxContextTokens: 10000,
  });
  fireEvent.mouseEnter(screen.getByTitle("Context window usage").parentElement!);
  expect(screen.getByText(/99% cached/)).toBeInTheDocument();
  expect(screen.queryByText(/10[0-9]% cached/)).not.toBeInTheDocument();
});

it("does not divide by zero when context usage is empty", () => {
  mount({ contextTokens: 0, cachedTokens: 0, maxContextTokens: 10000 });
  fireEvent.mouseEnter(screen.getByTitle("Context window usage").parentElement!);
  expect(screen.queryByText(/% cached/)).not.toBeInTheDocument();
});

const stage = async (ref: React.RefObject<ChatInputBarHandle | null>, files: File[]) => {
  await act(async () => {
    await ref.current!.addFiles(files);
  });
};
const textFile = (name: string, content = "hello") =>
  readable(new File([content], name, { type: "text/plain" }));

describe("ChatInputBar attachment-only sends", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => vi.restoreAllMocks());

  it("attachment-only enables Send and delivers empty text + attachment payload", async () => {
    const onSend = vi.fn(async () => true);
    const ref = mount({ onSend });
    await stage(ref, [textFile("notes.txt")]);
    expect(sendButton().disabled).toBe(false);
    fireEvent.click(sendButton());
    await vi.waitFor(() => expect(onSend).toHaveBeenCalled());
    const [text, , , attachments] = onSend.mock.calls[0] as unknown as Parameters<NonNullable<OnSend>>;
    expect(text).toBe("");
    expect(attachments![0].filename).toBe("notes.txt");
    expect(attachments![0].data).toBe("hello");
    // tray cleared on success
    await vi.waitFor(() => expect(sendButton().disabled).toBe(true));
  });

  it("attachment-only send via Enter", async () => {
    const onSend = vi.fn(async () => true);
    const ref = mount({ onSend });
    await stage(ref, [textFile("a.txt")]);
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false });
    await vi.waitFor(() => expect(onSend).toHaveBeenCalled());
    expect((onSend.mock.calls[0] as unknown as Parameters<NonNullable<OnSend>>)[0]).toBe("");
  });

  it("failed send keeps the attachment", async () => {
    const onSend = vi.fn(async () => false);
    const ref = mount({ onSend });
    await stage(ref, [textFile("keep.txt")]);
    fireEvent.click(sendButton());
    await vi.waitFor(() => expect(onSend).toHaveBeenCalled());
    expect(sendButton().disabled).toBe(false);
  });

  it("Send stays disabled while a file is still processing", async () => {
    const onSend = vi.fn(async () => true);
    let resolveRead: ((v: string) => void) | null = null;
    const slow = new File(["x"], "slow.txt", { type: "text/plain" });
    Object.defineProperty(slow, "text", {
      value: () => new Promise<string>((r) => { resolveRead = r; }),
    });
    const ref = mount({ onSend });
    const pending = ref.current!.addFiles([slow]);  // un-awaited on purpose
    await act(async () => { /* flush staging state */ });
    // bytes still being read — Send stays disabled until the payload lands
    await vi.waitFor(() => expect(resolveRead).not.toBeNull());
    expect(sendButton().disabled).toBe(true);
    resolveRead!("slow-body");
    await act(async () => { await pending; });
    await vi.waitFor(() => expect(sendButton().disabled).toBe(false));
  });

  it("disabled composer blocks attachment-only send", async () => {
    const onSend = vi.fn(async () => true);
    const ref = mount({ onSend, disabled: true });
    await stage(ref, [textFile("d.txt")]);
    expect(sendButton().disabled).toBe(true);
    expect(onSend).not.toHaveBeenCalled();
  });

  it("no attachment and no text leaves Send disabled", () => {
    mount();
    expect(sendButton().disabled).toBe(true);
  });

  it("text-only still works", async () => {
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "hello" } });
    fireEvent.click(sendButton());
    await vi.waitFor(() => expect(onSend).toHaveBeenCalled());
    expect((onSend.mock.calls[0] as unknown as Parameters<NonNullable<OnSend>>)[0]).toBe("hello");
  });
});


describe("ChatInputBar failed reads", () => {
  it("a file that can't be read never stages a card and Send stays off", async () => {
    const onSend = vi.fn(async () => true);
    const ref = mount({ onSend });
    const bad = new File(["x"], "broken.txt", { type: "text/plain" });
    Object.defineProperty(bad, "text", {
      value: () => Promise.reject(new Error("read failed")),
    });
    await act(async () => { await ref.current!.addFiles([bad]); });
    expect(sendButton().disabled).toBe(true);
    expect(onSend).not.toHaveBeenCalled();
    // tray note explains, no failed card
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain("Could not read")
    );
    // the only mention is the error note — no staged card exists
    expect(document.body.textContent!.match(/broken\.txt/g)).toHaveLength(1);
  });
});

describe("ChatInputBar slash commands", () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => vi.restoreAllMocks());

  const typeText = (value: string) =>
    fireEvent.change(screen.getByRole("textbox"), { target: { value } });

  it("exact '/compact' + Enter submits instead of completing", async () => {
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    typeText("/compact");
    // The menu shows 'compact' as the selected suggestion — Enter must
    // still send, not just append a space and wait for a second Enter.
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false });
    await vi.waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect((onSend.mock.calls[0] as unknown as Parameters<NonNullable<OnSend>>)[0]).toBe("/compact");
  });

  it("partial '/comp' + Enter completes the suggestion without sending", async () => {
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    typeText("/comp");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false });
    await act(async () => {});
    expect(onSend).not.toHaveBeenCalled();
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("/compact ");
  });

  it("exact match wins over a longer skill suggestion", async () => {
    vi.mocked(api.listAvailableSkills).mockResolvedValueOnce([
      { name: "compactify", description: "" } as unknown as SkillInfo,
    ]);
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    await act(async () => {});
    typeText("/compact");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false });
    await vi.waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect((onSend.mock.calls[0] as unknown as Parameters<NonNullable<OnSend>>)[0]).toBe("/compact");
  });

  it("arrowing to a different suggestion makes Enter complete it", async () => {
    vi.mocked(api.listAvailableSkills).mockResolvedValueOnce([
      { name: "compactify", description: "" } as unknown as SkillInfo,
    ]);
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    await act(async () => {});
    typeText("/compact");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "ArrowDown" });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false });
    await act(async () => {});
    expect(onSend).not.toHaveBeenCalled();
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("/compactify ");
  });

  it("IME-composition Enter still does not send", async () => {
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    typeText("/compact");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", shiftKey: false, keyCode: 229 });
    await act(async () => {});
    expect(onSend).not.toHaveBeenCalled();
  });
});

describe("ChatInputBar workspace file drops (W6)", () => {
  const MIME = "application/x-caberos-workspace-file";

  function workspaceDt(payload: unknown, extraTypes: string[] = []) {
    const raw = typeof payload === "string" ? payload : JSON.stringify(payload);
    return {
      types: [MIME, ...extraTypes],
      files: [],
      getData: (t: string) => (t === MIME ? raw : ""),
    } as unknown as DataTransfer;
  }

  const goodPayload = {
    v: 1,
    agent_id: "a1",
    workspace_path: "/ws/root",
    session_id: "s1",
    path: "reports/q4.md",
  };

  function textarea(): HTMLTextAreaElement {
    return screen.getByRole("textbox") as HTMLTextAreaElement;
  }

  it("inserts a validated path at the caret without clobbering the draft", async () => {
    mount({ workspacePath: "/ws/root" });
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "check this " } });
    ta.setSelectionRange(12, 12);
    fireEvent.drop(ta, { dataTransfer: workspaceDt(goodPayload) });
    await act(async () => {});
    expect(textarea().value).toBe("check this reports/q4.md");
  });

  it("rejects a payload from a different agent", async () => {
    mount({ workspacePath: "/ws/root" });
    fireEvent.change(textarea(), { target: { value: "draft" } });
    fireEvent.drop(textarea(), {
      dataTransfer: workspaceDt({ ...goodPayload, agent_id: "other-agent" }),
    });
    await act(async () => {});
    expect(textarea().value).toBe("draft");
  });

  it("rejects a payload pinned to a different workspace", async () => {
    mount({ workspacePath: "/ws/root" });
    fireEvent.change(textarea(), { target: { value: "draft" } });
    fireEvent.drop(textarea(), {
      dataTransfer: workspaceDt({ ...goodPayload, workspace_path: "/elsewhere" }),
    });
    await act(async () => {});
    expect(textarea().value).toBe("draft");
  });

  it("rejects a malformed payload without attaching anything", async () => {
    mount({ workspacePath: "/ws/root" });
    fireEvent.change(textarea(), { target: { value: "draft" } });
    fireEvent.drop(textarea(), { dataTransfer: workspaceDt("{not json") });
    await act(async () => {});
    expect(textarea().value).toBe("draft");
    expect(screen.queryByText(/already attached|Could not read/)).not.toBeInTheDocument();
  });

  it("OS file drops still stage attachments", async () => {
    const onSend = vi.fn(async () => true);
    mount({ onSend });
    const file = readable(new File(["hi"], "note.txt", { type: "text/plain" }));
    const dt = {
      types: ["Files"],
      files: [file],
      getData: () => "",
    } as unknown as DataTransfer;
    fireEvent.drop(textarea(), { dataTransfer: dt });
    expect(await screen.findByText("note.txt")).toBeInTheDocument();
  });
});
