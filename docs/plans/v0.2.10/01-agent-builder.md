# W1 - Agent Builder: Reviewed Creation

Status: planned. Depends on W0; contracts D01-D02. Owns A01-A05.

## Outcome

Replace the mandatory YAML-copy step with discover -> prepare -> review ->
confirm -> create -> handoff. Keep manual/YAML creation intact.
Refresh both the governed agent-creation skill and the default AgentBuilder
agent against current configuration defaults, with an explicit upgrade path
for installed builders rather than a fresh-install-only template change.

## Tasks

- [ ] W1.1 Add narrowly scoped mediated metadata discovery for configured
  provider/model offerings, allowed capability metadata and assignable skills.
  Reuse catalog/skills resolution; return no secrets or unneeded private data.
  Distinguish builder execution grants from target-agent proposal choices.
- [ ] W1.2 Implement proposal normalization and validation against AgentConfig.
  Include explicit tool grants and approval flags, model reference, identity,
  limits, strict sandbox/Standard mode, selected skills and validated workspace.
  Reject unknown capabilities, recursive creation grants and unavailable
  resources. Return structured warnings, expiry and payload identity.
- [ ] W1.3 Present a structured dashboard review using the existing decision
  lifecycle. Render the actual normalized config, permission effects and
  resolved defaults, not an LLM summary. Require affirmative confirmation
  under YOLO too; rejection/expiry/Stop/restart creates nothing.
- [ ] W1.4 Implement the explicitly granted creation capability. Revalidate
  the exact approved proposal and current resource availability at execution.
  Make agent/version/skill assignments/receipt one transaction by minimally
  adjusting agent-service transaction ownership; preserve existing API callers.
  Ensure duplicate and concurrent execution returns one committed result.
- [ ] W1.5 Return a source-backed receipt and agent/settings/chat links.
  Distinguish created from successfully tested. Handle duplicate target IDs,
  expired proposals, unavailable models and post-approval skill changes with
  actionable errors, never a silent alternate configuration.
- [ ] W1.6 Add an agent-creation skill to the governed built-in library and
  improve AgentBuilder's instructions to discover rather than guess; explicitly
  explain omitted grants versus `[]`. Use existing skill menus/loading.
  Keep the skill distinct from the existing skill-creation procedure.
  Refresh existing creation guidance/examples to match the reviewed creation
  flow and current validated defaults, including omitted grants versus `[]`,
  model/catalog resolution, limits, memory, compaction and sandbox behavior.
  Assign/load the skill for AgentBuilder through existing governed mechanisms;
  a skill file shipped on disk alone does not complete the integration.
- [ ] W1.7 Provide operator-visible upgrade/setup for existing AgentBuilder
  instances. Seed changes alone do not update existing agents. Preserve
  customized identity, provider and grants; show a diff/consent path before
  adding creation authority. Do not grant new control-plane tools through
  omitted-as-all legacy defaults.
  Include the skill revision/assignment and W1.9's default-setting refresh in
  the review. Keep the existing agent ID/history and preserve custom settings
  unless the operator explicitly selects their replacement. Apply approved
  config changes as a new AgentVersion; repeated setup must not duplicate
  versions or assignments when nothing changes.
- [ ] W1.8 Verify the full dashboard journey with a fake model, then an
  operator-approved live example if available; cover manual form/YAML regression.
  Update EN/VI agent-creation documentation and migration guidance.
- [ ] W1.9 Refresh `defaults/agent-builder.yaml` and its prompt/examples
  against the current `AgentConfig` schema and canonical creation defaults
  at implementation time; record the reviewed baseline. Cover model/reasoning
  and context settings, limits, memory, compaction, heartbeat, sandbox/autonomy
  and explicit mediated grants/skill assignments. Use canonical defaults
  rather than another hard-coded set in the skill or generated YAML.
  Document intentional builder-specific overrides and leave provider/model
  selection operator-controlled. Generated child proposals also use current
  defaults, subject to D02's explicit grants and Standard/strict first slice.
  Test fresh installs and accepted/declined upgrades of stock/customized
  builders, skill resolution, preserved custom values and no-op repeat setup.

## Interface And Test Surface

Reuse `agent_service`, `api/agents`, the capability registry/catalog and
schedule mutation's exact-proposal pattern. Proposed tool labels such as
`agent_propose`/`agent_create` are design candidates, not existing tool names.
Keep proposal/creation semantics in a deep module exercised identically by
the builder capability and dashboard review; do not make an internal HTTP
call to operator routes or duplicate validation in prompt text.

Tests must prove tampered/stale/foreign proposals cannot execute, two callers
create one agent, and a crash cannot leave a child with no receipt or partial
skill assignments. A clarification answer is never an approval.

## Exit

A01-A05 evidence, refreshed skill/default agent, explicit grant/upgrade behavior and a browser-verified
creation/rejection journey. No automatic activation run, schedules or channel
binding is smuggled into creation.
