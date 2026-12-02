export interface MentionMember {
  agent_id: string;
  label: string;
}

export interface MentionOption {
  kind: "everyone" | "member";
  id: string;
  label: string;
}

export interface MentionQuery {
  start: number;
  end: number;
  query: string;
}

export function mentionQueryAt(text: string, caret: number): MentionQuery | null {
  if (caret <= 0 || caret > text.length) return null;
  const at = text.lastIndexOf("@", caret - 1);
  if (at === -1) return null;
  if (at > 0) {
    const prev = text[at - 1];
    if (prev !== " " && prev !== "\n" && prev !== "\t" && prev !== "\r") return null;
  }
  const query = text.slice(at + 1, caret);
  if (query.includes("\n")) return null;
  return { start: at, end: caret, query };
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function hasMentionToken(text: string, token: string): boolean {
  return new RegExp(`(^|\\s)${escapeRegExp(token)}`).test(text);
}

export function mentionOptions(query: string, members: MentionMember[]): MentionOption[] {
  const q = query.trim().toLowerCase();
  const options: MentionOption[] = [];
  if (members.length > 0 && (!q || "everyone".startsWith(q) || "all".startsWith(q))) {
    options.push({ kind: "everyone", id: "everyone", label: "Everyone" });
  }
  const scored = members
    .map((member) => {
      const label = member.label.toLowerCase();
      const score = !q ? 0 : label.startsWith(q) ? 1 : label.includes(q) ? 2 : -1;
      return { member, score };
    })
    .filter((entry) => entry.score >= 0)
    .sort((a, b) => a.score - b.score || a.member.label.localeCompare(b.member.label));
  for (const { member } of scored) {
    options.push({ kind: "member", id: member.agent_id, label: member.label });
  }
  return options;
}
