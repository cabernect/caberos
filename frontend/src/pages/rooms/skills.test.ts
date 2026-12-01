import { describe, expect, it } from "vitest";
import type { SkillInfo } from "@/lib/types";
import { commonSkills, unionSkills } from "./skills";

function skill(name: string): SkillInfo {
  return {
    id: `id-${name}`,
    name,
    description: "",
    scope: "global",
    status: "published",
    owner_agent_id: null,
    owner_name: null,
    availability: "all",
    assigned_agent_ids: [],
    assigned_names: [],
    current_revision: null,
    resource_count: 0,
    builder_session_id: null,
    updated_at: null,
    activation_count: 0,
    last_used_at: null,
  };
}

describe("room skill options", () => {
  it("intersects skills across addressed agents", () => {
    const options = commonSkills([
      [skill("pdf"), skill("charts")],
      [skill("pdf"), skill("translate")],
    ]);
    expect(options.map((s) => s.name)).toEqual(["pdf"]);
  });

  it("unions skills when no recipients are chosen yet", () => {
    const options = unionSkills([[skill("pdf")], [skill("charts"), skill("pdf")]]);
    expect(options.map((s) => s.name)).toEqual(["charts", "pdf"]);
  });
});
