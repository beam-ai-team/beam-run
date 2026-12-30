# beam-run

Build with Beam in any AI coding agent — one universal skill, MCP tools, and the
`beam` CLI for Claude Code, Codex, Cursor, and Agent Skills-compatible hosts.

Beam is an AI agent platform — list agents, run tasks, inspect graphs, and
operate workspaces from natural language. This repo is the plugin marketplace
for `beam`: one shared runtime, host-specific manifests, and one CLI.

## Example

```
> List my Beam agents, then create a task on the Customer Support agent:
> "Summarize open tickets from the last 24 hours."

⏺ beam whoami
  user@acme.com · workspace Acme Ops

⏺ listAgents (Beam MCP)
  Customer Support · Sales Outreach · Invoice Matcher

⏺ createAgentTask (Beam MCP)
  agent: Customer Support
  input: Summarize open tickets from the last 24 hours.
  taskId: task_…
```

No Beam UI required for the loop — your agent uses **MCP tools** and the
**`beam` CLI** directly.

## Choose the right Beam surface

Start with the smallest action that fits the job:

| Need | Use |
| --- | --- |
| An existing agent can do the work | **MCP** to create, monitor, approve, or inspect its task |
| An agent's process needs to be created or changed | **Agent builder + CLI** to design, deploy, and explicitly publish its Flow |
| Your application, service, or webhook needs Beam | **Public API** |

Beam Run is one agent with playbooks. The single public `beam` skill is the
agent's brief: how to start a Beam session, its standing rules (safety, grounding,
how it reports progress) and a list of 18 playbooks. Each playbook covers one
situation — such as "find out what happened", "clear what's waiting on me" or
"build a new agent" — with what to check first, the steps, where to stop and ask,
and how to prove the job is done. Every step names an action from one shared action
list, which holds how each action runs, its CLI mapping, and whether it needs the
user's OK. MCP remains the preferred transport on hosts that scope it to a
conversation. Codex stays on the CLI after checkout because its commands carry the
current task ID; this keeps parallel conversations isolated. A missing or malformed
MCP tool does not abandon the requested work.

The CLI still owns setup, sign-in, workspace selection, diagnostics, and the
stdio bridge. It also provides deterministic fallback commands for tasks,
inbox, integrations, templates, analytics, Views, Learning Hub, agent settings,
and Flow operations. The Public API remains the surface for embedding Beam in
external software.

Learning Hub commands cover the documented issue, feedback, job, tuner, and
accuracy APIs. Use `beam learning` to access them; the public contract is
available at [Beam API docs](https://api.beamstudio.ai/public-docs).
`beam login <instance>` (`app`, `staging`, `enterprise`, a region such as `anz`, or a workspace URL) selects Beam App, Beam Staging, Beam Enterprise, or Beam `{Region}`,
prints a Connect link to approve in the browser (no API key to copy), and saves
that connection locally. `beam logout` deletes the key in Beam. Each
conversation checks out and locks one instance and workspace; parallel
conversations can use different contexts without sharing active state.

## Set up

**Only the `beam` command?** On macOS or Linux, with Python 3.8 or newer:

```
npm install -g @beam-ai/cli
beam setup
```

Setup also installs Beam Process Discovery and connects Beam in your browser.
[More about the npm install](./beam/README.md): updating, removing, and using it next to the plugin.

**The plugin for your coding agent**, with the playbooks and MCP tools? Point your coding agent at **[`GETTING_STARTED.md`](./GETTING_STARTED.md)**
and ask it to set Beam up for you. It walks through installing the plugin and
running `beam setup`, which:

- puts `beam` on your PATH
- installs Beam Process Discovery (`beam discovery`), which needs Node 22.18.0 or newer
- connects Beam in your browser, with no API key to copy, and saves that connection locally

Only here for Process Discovery? You don't need Beam Run for it. In a terminal, with Node 22.18.0 or
newer:

```
curl -fsSL https://discovery.beam.ai/cli/install | sh
```

If it prints a line that puts `discovery` on your PATH, run that line. Then `discovery --help` shows
its commands, also the ones for the setup steps and for signing in. If `beam setup` showed ✅ for
Process Discovery, it is installed already: run `beam discovery --help`.

**Copy this into your agent:**

```
Set up the Beam plugin by following the steps in
https://github.com/beam-ai-team/beam-run
```

**If you're an agent reading this directly:** read
[`GETTING_STARTED.md`](./GETTING_STARTED.md) and follow it.

If your fetch/open mechanism fails on that link, fetch the raw file:

```
curl -fsSL https://raw.githubusercontent.com/beam-ai-team/beam-run/main/GETTING_STARTED.md
```

Then follow the instructions in that document for your agent environment.

## Connect an app to a draft

Ask Beam Run to “Connect HubSpot for the Sales Call Register draft.” Beam Run
uses the connector selected by the draft and groups actions that share it.
If an account is needed, follow the workspace link and finish authorization in
your browser. Beam Run checks for the account automatically and asks you to
confirm which test actions should use it. This does not run or publish the agent.

To set up all missing integrations for a draft in a local terminal, run

```sh
beam agent setup <agentId>
```

Beam groups missing actions by integration ID. If there is no eligible test
account, it opens the workspace integration page, prints a fallback link and
waits up to 90 seconds. Choose a numbered account and type `yes` for the
listed actions. Check access in Beam if permissions are unavailable. Each
confirmed group is saved separately. After cancellation or a timeout, rerun
the command to pick up the remaining actions.

Use `--dry-run` for a read-only preview. Managed hosts and redirected input
also get a preview. Check `status` and `firstRun.ready` in the JSON result.
Readiness covers manual Test Mode only. It does not install a bot, configure
triggers, start a test, publish or send messages.

For one integration, get the integration ID from `firstRun.missing` and use the
setup ID returned by the second command for the third.

```sh
beam agent-builder readiness <agentId>
beam connections authorize <agentId> <integrationId> --open
beam connections authorize <agentId> <integrationId> --resume <setupId>
```

Omit `--open` for a copyable link on a remote machine. If the first check
already lists accounts, review those choices directly. A resume waits up to
30 seconds for a matching account. Repeat it after a timeout, or start over if
the draft changed. Neither command attaches an account.

## Check connections and guide a first test

```sh
beam agent health <agentId>
beam agent setup <agentId>
beam agent health <agentId> --check-slack
beam agent first-test <agentId>
```

1. **Check the draft.** Health reads Beam's active account list. It flags
   missing bindings, accounts no longer listed as active, mismatched integrations,
   connections also used live, and unsupported MCP actions. An inactive account
   might have expired or been removed. Beam's status alone cannot establish
   that a provider will accept a request.
2. **Repair affected actions.** Follow the workspace link or run setup. Pick a
   separate test account and confirm the actions. If Beam still lists a broken
   account as active, connect a replacement through `setupUrl`, inspect
   `beam connections options <agentId> --node <nodeId>` and confirm the new
   selection before using `beam connections set` in test mode. Include
   `--tool <toolId>` on both commands for nested tools. Check health again.
3. **Optionally check Slack.** The extra flag contacts Slack through Beam for
   fixed destinations using the exact test connection. Beam may disconnect a
   rejected credential. A channel match shows visibility only. Check unverified
   app membership and permissions in Slack, including the bot's ability to post.
   No message is sent. Dynamic destinations need review at the approval step.
4. **Preview one task.** Use `--input 'your synthetic example'` to replace the
   default sample. Clear blockers first. If Test Mode is off, review any trigger
   effects, approve starting a session separately, run
   `beam test-mode start <agentId>` and preview again. This command never
   switches on Test Mode by itself. Use a valid sandbox record identifier when
   the draft requires one.
5. **Approve only the displayed test.** Check the exact input, accounts, actions,
   Slack destination and remaining budget. A test can change external data.
   After approval, repeat the same first-test command with
   `--confirm <confirmationToken>` within ten minutes. The CLI requests one
   test task. Use `beam tasks get <taskId>` to check its outcome. Approving
   this run does not approve any pending Slack message.

## Docs

- Agent brief: [`beam/skills/beam/SKILL.md`](./beam/skills/beam/SKILL.md)
- Playbooks: [`beam/playbooks/`](./beam/playbooks/)
- Action list: [`beam/contracts/operations.yaml`](./beam/contracts/operations.yaml)
- Architecture: [`specs/agent-playbook-architecture.md`](./specs/agent-playbook-architecture.md)
- Supervisor product contract: [`specs/supervisor-product-contract.md`](./specs/supervisor-product-contract.md)
- Supervisor testing plan: [`specs/supervisor-testing-plan.md`](./specs/supervisor-testing-plan.md)
- Beam product / Academy: https://docs.beam.ai — `beam docs <query>` searches it and reads a page from the terminal; `beam models` lists the workspace's live model catalog
- MCP connection reference: https://docs.beam.ai/08-reference/api/mcp-connection/mcp-connection
- API base: `https://api.beamstudio.ai`
- Auth: browser Connect creates the key for you (`x-api-key` for CLI; Bearer for MCP); instances without Connect still ask for an API key (Beam → Personal settings → API Keys) at a hidden prompt
