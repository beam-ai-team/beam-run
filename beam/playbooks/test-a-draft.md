# Test a draft

## When to use

- "Test it with this email", "try the new prompt on these three examples",
  "does step 3 work with this input?"
- Right after building or changing a draft, or whenever the user wants a trial run
  of the unpublished flow. A one-off test can use real accounts. For separate
  test accounts, use `use-test-mode.md`.
- Not for real runs: use `run-an-agent.md`.

## What you need first

- The agent and both graph ids from `agent.get`: `draftGraphId` and `activeGraphId`.
- Which one to test. A test that follows unpublished draft work in this
  conversation uses the draft. An explicit "live" or "production" request uses the
  live path instead. Ask only when the evidence genuinely conflicts.
- The test input, or a set of realistic inputs if the user asked for general
  validation.

## Steps

1. Read `agent.get` to confirm a draft exists.
2. Use `graph.test-node` only when the user explicitly asks to test one step in
   isolation. A node test alone does not verify the flow's routing or downstream reply.
3. Otherwise run the whole draft with `task.create-draft`, using the first input.
   "Test it" after building, changing or repairing an agent means this whole-flow
   test, even when the fix changed only one prompt. A node test may supplement it,
   never replace it.
4. Read it with `task.get` and check its `agentGraphId` is the draft before
   sending any further inputs.
5. For each run, compare what happened with what the user expected, step by step:
   outputs, the branch taken, and any pause.

## Stop and ask

- For `task.create-draft` and `graph.test-node`, "test it" picks the draft.
  It does not authorize real account access. Test Mode readiness covers a
  different run. Never switch to a live account to get past a missing connection.
- On `confirmation_required`, read each affected `graph.node`. Check attached
  tools and destinations. Name the real accounts and what this input can do.
  Say when a destination is determined at runtime. Keep raw parameters private.
- For steps that send, post, or change data, recommend **Consent required** if
  it is off. “This test can post to #sales through Ops Slack. I recommend turning
  on Consent required so you can review the message first. Turn it on, run
  once as configured, or cancel?” Clarify an ambiguous “yes” before acting.
- Change the setting only if requested, using `change-an-agents-flow.md`.
  Verify it on the exact action. A parent step's setting cannot confirm an
  attached tool is protected. If unsure, explain the gap. After a change, ask
  separately to run the updated draft. Never approve a later action for the user.
- Only after a clear yes to this run, repeat the same request with
  `--confirm-live <confirmationToken>`. Keep the token private. On a change,
  expiry, or a new input, ask again. On refusal, stop. If checks fail, stop
  and explain what needs fixing. Never retry via another command or the API.

## Done when

- Each test run is reported with its task id, status, and a plain verdict:
  did it do what was expected, and if not, at which step.

## If it goes wrong

- The first run landed on the live graph: stop, report it, and do not send more.
- A step's output is wrong: name the step and the likely cause, then offer
  `change-an-agents-flow.md` with the smallest fix.
- A run pauses for input or consent: use `clear-whats-waiting-on-me.md`, and only
  with made-up test values the user agrees to.
- Detailed diagnosis guides: `../internal/agent-builder/references/validation.md`
  and `../internal/agent-builder/references/troubleshooting.md`.

## Actions

Generated from `../contracts/operations.yaml`; do not edit by hand. Run each
action through its MCP tool, or its CLI command when MCP is unavailable (always
the CLI in Codex). Re-read with the re-check action after a change.

| Action | MCP tool | CLI | Needs OK | Re-check | Notes |
| --- | --- | --- | --- | --- | --- |
| `agent.get` | `getAgentGraph` | `beam agents get <agentId>` | no | — | Shows activeGraphId (live) and draftGraphId (unpublished). Report the model token exactly as returned. createdAt is the default start date for analytics. |
| `agent.list` | `listAgents` | `beam agents list` | no | — | When more than one agent matches a name, ask which one; never pick by display name alone. |
| `graph.node` | `getAgentGraph` | `beam agent-builder get-node <agentId> <nodeId>` | no | — | — |
| `graph.test-node` | — | `beam agent-builder test-node <agentId> <graphId> <nodeId> <paramsJson> [--confirm-live <token>]` | required-if-production-side-effect | — | Test one draft step with a JSON object. On not_supported nothing ran: this Beam cannot test one step, so offer task.create-draft. If confirmation_required, show the real accounts and effects, then wait for explicit permission for this run before passing confirmationToken. Never reuse it. |
| `graph.validate` | — | `beam agent-builder validate` | no | — | Run before the first builder read or write. Exit 3 means sign in with beam login; exit 2 means a workspace is needed; exit 5 is a network problem (suggest beam doctor). Read the JSON next field on any failure. |
| `task.create-draft` | — | `beam tasks test <agentId> <input> [--confirm-live <token>]` | required-if-production-side-effect | `task.get` | Test the unpublished draft once. If confirmation_required, show the real accounts and effects, then wait for explicit permission for this run before passing confirmationToken. Never reuse it. |
| `task.get` | `getTaskDetails` | `beam tasks get <taskId>` | no | — | Fields are at the top level. agentTaskNodes[] holds each step's status; USER_CONSENT_REQUIRED and USER_INPUT_REQUIRED mark a paused step and carry its taskNodeId; the agent id is agentGraph.agentId. |
| `user.current` | `getCurrentUser` | `beam whoami` | no | — | Gives the user id that Learning Hub writes need. Never invent a user id. |
