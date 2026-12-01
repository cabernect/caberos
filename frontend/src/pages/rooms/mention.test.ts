import { describe, expect, it } from "vitest";
import { hasMentionToken, mentionOptions, mentionQueryAt } from "./mention";

const members = [
  { agent_id: "a1", label: "Researcher" },
  { agent_id: "a2", label: "Writer" },
];

describe("mentionQueryAt", () => {
  it("detects an active mention at the caret", () => {
    expect(mentionQueryAt("hi @Res", 7)).toEqual({ start: 3, end: 7, query: "Res" });
    expect(mentionQueryAt("@", 1)).toEqual({ start: 0, end: 1, query: "" });
  });

  it("rejects email-like text and mid-word @", () => {
    expect(mentionQueryAt("mail a@b", 8)).toBeNull();
    expect(mentionQueryAt("x@y z", 5)).toBeNull();
  });

  it("rejects mentions spanning newlines and out-of-range carets", () => {
    expect(mentionQueryAt("@a\nb", 4)).toBeNull();
    expect(mentionQueryAt("@ab", 9)).toBeNull();
    expect(mentionQueryAt("@ab", 0)).toBeNull();
  });
});

describe("hasMentionToken", () => {
  it("matches tokens at start or after whitespace only", () => {
    expect(hasMentionToken("@Writer hi", "@Writer")).toBe(true);
    expect(hasMentionToken("hey @Writer hi", "@Writer")).toBe(true);
    expect(hasMentionToken("mail a@Writer", "@Writer")).toBe(false);
    expect(hasMentionToken("no tag", "@Writer")).toBe(false);
  });

  it("escapes regex characters in labels", () => {
    expect(hasMentionToken("@QA (Writer) go", "@QA (Writer)")).toBe(true);
    expect(hasMentionToken("@QA XWriter) go", "@QA (Writer)")).toBe(false);
  });
});

describe("mentionOptions", () => {
  it("lists Everyone first, then members, for an empty query", () => {
    expect(mentionOptions("", members)).toEqual([
      { kind: "everyone", id: "everyone", label: "Everyone" },
      { kind: "member", id: "a1", label: "Researcher" },
      { kind: "member", id: "a2", label: "Writer" },
    ]);
  });

  it("filters members by prefix before substring matches", () => {
    const options = mentionOptions("re", [
      { agent_id: "a1", label: "Researcher" },
      { agent_id: "a2", label: "Code Reviewer" },
    ]);
    expect(options.map((option) => option.label)).toEqual(["Researcher", "Code Reviewer"]);
  });

  it("shows Everyone for everyone/all prefixes and hides it without members", () => {
    expect(mentionOptions("eve", members)[0]).toMatchObject({ kind: "everyone" });
    expect(mentionOptions("all", members)[0]).toMatchObject({ kind: "everyone" });
    expect(mentionOptions("", [])).toEqual([]);
  });

  it("returns no options when nothing matches", () => {
    expect(mentionOptions("zzz", members)).toEqual([]);
  });
});
