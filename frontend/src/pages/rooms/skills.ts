import type { SkillInfo } from "@/lib/types";

function dedupe(skills: SkillInfo[]): SkillInfo[] {
  const seen = new Map<string, SkillInfo>();
  for (const skill of skills) {
    if (!seen.has(skill.name)) seen.set(skill.name, skill);
  }
  return [...seen.values()].sort((a, b) => a.name.localeCompare(b.name));
}

/** Skills every listed agent can load — the honest set for an addressed run. */
export function commonSkills(lists: SkillInfo[][]): SkillInfo[] {
  if (!lists.length) return [];
  const [first, ...rest] = lists;
  const names = new Set(first.map((skill) => skill.name));
  for (const list of rest) {
    const allowed = new Set(list.map((skill) => skill.name));
    for (const name of names) {
      if (!allowed.has(name)) names.delete(name);
    }
  }
  const byName = new Map(first.map((skill) => [skill.name, skill]));
  return dedupe([...names].map((name) => byName.get(name)!));
}

/** Union of skills across agents — used before recipients are chosen. */
export function unionSkills(lists: SkillInfo[][]): SkillInfo[] {
  return dedupe(lists.flat());
}
