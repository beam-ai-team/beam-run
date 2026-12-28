# Connect or fix an integration

## When to use

- "Is Gmail connected?", "what can I connect?", "connect Salesforce", "rename this
  connection", "make this the default Slack", "remove the duplicate Gmail",
  "add a custom integration for our internal API".
- Workspace connections. Adding an integration step to a flow uses
  `change-an-agents-flow.md`. Which live or test connection each step of one agent
  uses, and which are missing, is `use-test-mode.md`.

## What you need first

- The provider and, for changes, the exact connection row. Connection actions take
  the connection row id (`providerId`), not the catalog id.
- For a custom integration: name, endpoints (method, URL, parameters), auth type,
  and category.

## Steps

For a broken test connection, inspect `connection.health`. A missing active
record can mean removal or expiry. Use the affected action's setupUrl for
reauthorization. Never delete or replace a live account. After repair, check
health again. If the binding still appears active, choose the new account
with `connection.options` and confirm before `connection.set`.

For all missing integrations, use `connection.plan` and work through the groups
below in order. Recheck the plan after each group. In a local terminal the user
can run `beam agent setup <agentId>` for interactive setup. Never pipe answers
into it. For one integration, start at step 1.

1. Read `graph.readiness`. Use the exact integration ID from `firstRun.missing`.
   Group its actions. Keep different IDs separate even when their names match.
2. Run `connection.authorize`. For `authorization_required`, show one clickable
   **Connect [integration]** link using `setupUrl`, the workspace and the actions.
   Tell the user setup will resume here. Never request a token or callback URL.
3. Immediately call `connection.authorize` with the returned `setupId` as
   `--resume`. Do not wait for a chat reply. On `timed_out`, repeat up to twice.
   On cancellation or final timeout, stop and keep the same resume arguments
   for later. Never relaunch the browser on resume.
4. On `review_account`, show the eligible account names, permissions if available
   and exact test actions. Identify unknown permissions. Ask the user to verify
   access in Beam when scopes are absent. A workspace connection can belong to
   someone else. Never pick a default or claim actions are linked yet.
5. After confirmation, recheck `connection.authorize` with the same setup ID.
   If the account or actions changed, stop. Use `connection.set` in test mode for
   each approved action only. Re-read `connection.summary` and `graph.readiness`.
   For `already_bound`, skip writes and recheck readiness directly.
6. Report verified bindings, saved approvals and the next missing requirement.
   Keep trigger setup separate. Never run, publish or send a message on return.

For workspace connection management, use these steps.

1. Read what is connected with `integration.connected`. Only status `active` counts.
2. Browse the catalog with `integration.list` (filtered, small pages) and categories
   with `integration.categories`.
3. For one provider's connections, use `integration.connections` with the
   integration UUID. For whether a specific tool's integration is connected, use
   `integration.is-connected`.
4. Act:
   - add a credential-based connection: `integration.connect`
   - rename: `integration.update`
   - set the default: `integration.set-default`
   - remove: `integration.remove`
   - custom integration: `integration.custom-create`, then `integration.connect`
     (it is unconnected until then); later `integration.custom-update` (full
     replace) or `integration.custom-remove`
5. Re-read with `integration.connections` or `integration.connected`.

## Stop and ask

- `connection.set` requires explicit approval of the account, test mode and
  named actions. Browser authorization alone does not grant this approval.

- `integration.connect`: confirm the provider and connection name first. Never ask
  for a secret in the chat and never repeat one back; the user puts credentials in a
  local payload file, or finishes OAuth in the browser.
- `integration.remove`, `integration.custom-remove`: always confirm, naming the
  connection; agents using it may stop working.
- `integration.update`, `integration.set-default`: no confirmation needed.

## Done when

- The re-read shows the expected state (for example, the new connection `active`,
  or the duplicate gone), and the user is told which connection is now default.

## If it goes wrong

- A different workspace, draft, account or connector requires a fresh check.
  If the browser does not open, share the exact workspace link returned by Beam.
- "Which agents use this connection?": there is no lookup for that; say so plainly.
- A slug such as "gmail" returns 400: use the UUID from `integration.connected`.

## Actions

Generated from `../contracts/operations.yaml`; do not edit by hand. Run each
action through its MCP tool, or its CLI command when MCP is unavailable (always
the CLI in Codex). Re-read with the re-check action after a change.

| Action | MCP tool | CLI | Needs OK | Re-check | Notes |
| --- | --- | --- | --- | --- | --- |
| `agent.get` | `getAgentGraph` | `beam agents get <agentId>` | no | — | Shows activeGraphId (live) and draftGraphId (unpublished). Report the model token exactly as returned. createdAt is the default start date for analytics. |
| `agent.list` | `listAgents` | `beam agents list` | no | — | When more than one agent matches a name, ask which one; never pick by display name alone. |
| `connection.authorize` | — | `beam connections authorize <agentId> <integrationId> [--resume <setupId>]` | no | — | Return the exact draft setup link or eligible accounts. Resume waits up to 30 seconds and checks the original workspace, draft and test actions. No binding or execution. Local CLI users may request --open on the first call. |
| `connection.health` | — | `beam agent health <agentId>` | no | — | Inspect draft test bindings and saved Slack consent. Account status alone cannot verify provider permissions. |
| `connection.options` | — | `beam connections options <agentId> --node <nodeId> [--tool <toolId>] \| --trigger <triggerId>` | no | — | Lists the active connections that can fill one slot. Pass --tool for an LLM-step tool. --mode defaults to test. |
| `connection.plan` | — | `beam agent setup <agentId> --dry-run` | no | — | Group missing draft test actions by integration. This preview never opens a browser or writes connections. |
| `connection.set` | — | `beam connections set <agentId> --node <nodeId> [--tool <toolId>] \| --trigger <triggerId> --mode live\|test --connection <connectionId> [--confirm-live\|--confirm-restart]` | always | `connection.summary` | Sends only the connection field (PATCH /agent-graphs/:agentId/nodes/:nodeId/connection) and re-reads it; input params and output examples are untouched and no empty connection is sent. --mode live changes the published agent: the first call explains and changes nothing; repeat with --confirm-live only after the user agrees. It also writes the same connection to the draft so the next publish keeps it, and says nextPublishReverts: true when it could not. Never suggest the live connection as a test connection. A trigger's test connection restarts test mode and resets runsUsed to 0: the first call explains and changes nothing; repeat with --confirm-restart only after the user agrees. A trigger's live connection is changed in Beam, not here. |
| `connection.summary` | — | `beam connections summary <agentId> [--mode live\|test]` | no | — | One row per step tool, LLM-step tool, custom API tool, MCP integration and trigger, with liveConnection, testConnection, candidates, missing and nextStep, plus missingCount. Test mode runs the draft graph and test connections are read from the draft; live connections are read from the active (published) graph. integrationProviderId and --connection are a connection row id, not an integration id. |
| `graph.readiness` | — | `beam agent-builder readiness <agentId>` | no | — | firstRun checks Test Mode connections only. Report graph validity separately. Show missing connections and their next steps. A one-off draft test uses live accounts and needs separate consent. |
| `graph.validate` | — | `beam agent-builder validate` | no | — | Run before the first builder read or write. Exit 3 means sign in with beam login; exit 2 means a workspace is needed; exit 5 is a network problem (suggest beam doctor). Read the JSON next field on any failure. |
| `integration.categories` | `beam_list_integration_categories` | `beam integrations categories` | no | — | — |
| `integration.connect` | — | `beam integrations connect <payloadFile>` | required-if-credentials-or-external-effect | — | OAuth providers must be finished by the user in the browser: use the workspace HTTPS link from the connection report. Never ask for a secret in chat or echo one back; credentials go only in a local payload file. A custom integration uses provider custom with identifier httpCustomAuth (token) or httpBasicAuth (basic). |
| `integration.connected` | — | `beam integrations connected` | no | — | Only status 'active' counts as connected; pending and inactive do not. |
| `integration.connections` | — | `beam integrations connections <integrationId>` | no | — | Needs the integration UUID from integration.connected, not a slug such as 'gmail' (that returns 400). Offer to tidy up when a provider has two or more active connections. |
| `integration.custom-create` | — | `beam integrations custom-create <payloadFile>` | no | — | Creates an unconnected definition; follow with integration.connect. authType is none, token, basic or oauth (there is no 'apiKey'); token also needs apiKeyType. Resolve the category with integration.categories; never invent its id. |
| `integration.custom-remove` | — | `beam integrations custom-remove <id> --confirm <id>` | always | — | — |
| `integration.custom-update` | — | `beam integrations custom-update <id> <payloadFile>` | no | — | A full replace, not a partial change. |
| `integration.is-connected` | `beam_is_integration_connected` | `beam integrations is-connected <toolFunctionName>` | no | — | Workspace connection state. A step's own isIntegrationConnected is per-agent wiring; never infer one from the other. |
| `integration.list` | — | `beam integrations list` | no | — | The catalog can be large; filter and use a small page size. |
| `integration.remove` | — | `beam integrations remove <providerId> --confirm <providerId>` | always | — | providerId is the connection row id, not the catalog integrationId. |
| `integration.set-default` | — | `beam integrations set-default <providerId> <integrationId>` | no | — | providerId is the connection row id, not the catalog integrationId. |
| `integration.update` | `integration_update_connection` | `beam integrations update <payloadFile>` | no | `integration.connections` | providerId is the connection row id, not the catalog integrationId. |
| `user.current` | `getCurrentUser` | `beam whoami` | no | — | Gives the user id that Learning Hub writes need. Never invent a user id. |
