---
name: agent-creation
description: Use when the user asks to create, design or spin up a new agent — a researcher, a reviewer, a monitor, any specialized helper — or asks what a new agent would need (model, tools, skills, workspace).
license: MIT
compatibility: CaberOS >= 0.2.10
allowed-tools: capabilities_search capabilities_load agent_discover agent_propose agent_create agent_ask_user datetime_now
---

# Agent creation — discover, propose, review, create

Creating an agent writes real configuration with real authority, so the procedure is: discover what exists, propose an exact configuration, show it, then create — never improvise a config straight into `agent_create`. The operator always approves the normalized proposal in the dashboard; your job is to make that proposal worth approving.

## 1. Understand before you configure

If the request is vague, ask ONE focused question with `agent_ask_user` — what should the agent do, what does a good result look like, what should it never do? Do not ask for things you can discover yourself (models, capabilities, skills — that is step 2).

**Done when:** you can say the agent's mission in one sentence and name the tools it obviously needs.

## 2. Discover real resources with `agent_discover`

Call `agent_discover` before proposing anything. It returns the configured providers and their actual model offerings, the grantable capabilities with their approval/egress effects, and the published skills. Everything you reference must come from this inventory:

- Pick a real `provider_id` + model `name` pair. If several fit, prefer what the user already uses; if none are configured, say so instead of inventing one.
- Choose capabilities honestly: an agent that only reads does not need `terminal`; anything with `egress` reaches the network. Capabilities marked `require_approval` will prompt per call — that is normal and safe, not a defect.
- Built-in skills and global skills with `availability=all` reach every agent automatically — only name a skill in the proposal when the agent's task actually uses it.

Control-plane tools (`agent_discover`/`agent_propose`/`agent_create`) can never be granted to a child, and MCP server grants are out of scope for reviewed creation. Children always run Standard mode with a strict sandbox — do not promise yolo or open filesystem access.

**Done when:** every provider, model, capability and skill you plan to use appears in the discovery result.

## 3. Propose with `agent_propose`

Call `agent_propose` with `name`, `model`, `task`, `soul`, `persona`, `capabilities`, `limits`, `skills`. Write the identity in the user's language: `soul` is who the agent is, `persona` is how it talks, `task` is what it does — concrete, with its inputs, outputs and boundaries.

Pitfalls:
- An empty `capabilities` list means the child has NO tools — the proposal will warn. Omit tools deliberately, not by accident.
- Omit `limits` unless the user asks for specific ones — platform defaults (200 turns, $10 per run) apply. Do not invent tighter numbers on your own.
- `id` is optional; a slug is derived from the name. If the id is taken, propose a different one.
- If validation fails, read the `errors` array, fix exactly what it names and propose again — proposing persists nothing, so retrying is free. Do not retry an identical failing call.

**Done when:** `agent_propose` returns `ok: true` with a `payload_hash` and `expires_at`.

## 4. Show the proposal, then create

Summarize the normalized config before creating: name and id, model, the capability list (flag anything powerful — terminal, browser, anything with egress), limits, skills, workspace. Mention what you fixed regardless: Standard mode, strict sandbox, explicit grants. Then call `agent_create` with the `proposal` object **verbatim** — do not trim, reorder or recompute anything — plus an `idempotency_key` you reuse only for retries of this same proposal.

The operator will see an approval card with the exact config. They may reject or let it expire — that is a normal outcome, not a failure; ask what to change and propose again. Never treat a clarification answer as approval, and never claim creation before `agent_create` returns `ok: true`.

**Done when:** `agent_create` returns `ok: true` with the new `agent_id`.

## 5. Report honestly

Confirm what exists: the agent's id, its first version, where to find it (`/agents`). Creation proves nothing about whether the agent works — say that, and offer to open its chat for a first test message. Creation starts no run, no schedule and no channel; if the user wants those, they are separate decisions with their own approvals.

**Done when:** the reply states only facts present in tool results and names anything the operator still has to do (test the agent, adjust grants, add channels).
