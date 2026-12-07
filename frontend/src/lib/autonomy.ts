export type AutonomyLevel = "standard" | "yolo";

export const AUTONOMY_DESCRIPTIONS: Record<AutonomyLevel, string> = {
  standard: "Follow each tool's approval checkbox.",
  yolo: "Skip approval prompts for this agent. Tool permissions still apply.",
};
