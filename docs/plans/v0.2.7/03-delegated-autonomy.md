# W3 - Delegated Autonomy Within Mandatory Gates

Status: planned. Depends on W0 D02/D04 and W1 resolution.
Owns A01-A03; policy compatibility in A17 and scheduling in A20/A23.

## Operator Outcome

"Routine work proceeds within the scope I delegated. Important decisions still
come to me, and the agent can ask for review without acquiring new authority."

## Implementation Slices

- [ ] W3.1 Resolve the existing global/per-agent YOLO, channel policy,
  session remember grants, schedule auto-approval and restricted execution
  into a single inspectable effective policy. Preserve legacy behavior until
  deliberate opt-in; prevent global bypass inheritance into Delegated.
- [ ] W3.2 Implement W0's mandatory/routine scope matrix in server mediation,
  after capability/subject/sandbox/Plan Mode checks. Agent instructions and
  labels cannot downgrade mandatory rules or enable unavailable tools.
- [ ] W3.3 Keep opaque powerful tools gated without enforceable scope:
  arbitrary terminal commands, mutating browser actions and unknown MCP
  operations. MCP read-only hints alone do not prove safety.
- [ ] W3.4 Apply remembered/session/schedule grants only where the effective
  policy allows. Mandatory review cannot be remembered away under Delegated.
  Parent/sub-agent and restricted reflection paths share the same ceiling.
- [ ] W3.5 Add agent-requested review to a precise pending call, using the
  existing approval record/card. W0 selects the smallest tool-call interface;
  schema/prompt metadata cannot themselves authorize the action. Reuse
  `agent_ask_user` for clarification, not permission.
- [ ] W3.6 Bind approval to normalized execution args and relevant binding
  version; changed args/target invalidate the pending authorization. Recheck
  authority and cancellation before effect, with clear changed-input errors.
- [ ] W3.7 Expose mode/effective-policy explanation in existing agent/global
  settings and decision cards, including which rule caused a prompt.
  Do not advertise Delegated as universally safe autonomous shell execution.
- [ ] W3.8 Record allow/deny/gate reasons and human/model/policy provenance in
  existing audit/trace projections without exposing secrets.

## Primary Files

`backend/src/agentos/syscall/mediator.py`, `config_schema.py`, `config.py`,
`api/{agents,settings}.py`, `capabilities/{registry,effects}.py`,
`harness/base_prompt.py`, MCP registration/binding paths and schedule context
application in `pipeline.py`; corresponding frontend settings/types.

No per-tool risk-classification LLM, regex claim of arbitrary command safety,
second approval engine, or permission expansion through memory/skills.

## Verification

- Extend `test_syscall.py`, `test_channel_approval.py`,
  `test_capability_effects.py`, `test_approval_registry.py` and reflection/
  Plan Mode/restriction tests; use F05 with real mediation.
- Table-test every policy layer and conflict: global YOLO + Delegated,
  remembered capability + mandatory rule, scheduled grants + mandatory rule,
  explicit denies, agent escalation and no-grant calls.
- Adversarial prose says "approved"; fake MCP metadata claims read-only;
  sub-agent tries privilege escalation; arguments/bindings change while waiting.
  None can remove a gate.
- Prove one scoped routine action executes without a prompt and one mandatory
  action waits; avoid test-only automatic approval paths.
- Round-trip old settings and opt into Delegated through the actual UI.

## Exit

- [ ] Mandatory-rule coverage is explicit and tested for terminal/browser/MCP.
- [ ] Legacy configuration mapping is visible and deliberate.
- [ ] Agent escalation and exact-call binding reuse W1's decision semantics.
- [ ] Scheduled and restricted execution cannot bypass effective authority.
- [ ] Settings, audit reasons, focused tests and browser interaction agree.
