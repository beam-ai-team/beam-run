# Getting started with Beam

> This file is written to be handed to your coding agent. Point it here (paste
> the link or the file itself) and ask it to set Beam up for you — installing,
> putting `beam` on PATH, and authenticating are all things the agent can do on
> your behalf by following the steps below.

Build with Beam in your AI coding agent — skills, MCP tools, and the Beam CLI.

## Installation

### Claude Code

How you install depends on **which Claude Code you're using** — this matters, because
the slash commands below exist only in the terminal CLI.

**Desktop app (Mac/Windows):** there is no `/plugin` command. Typing one does nothing
and shows no error. Use the UI instead:

> **+** button next to the prompt box → **Plugins** → **Add plugin** → add the
> marketplace `beam-ai-team/beam-run`, then install **beam**.

**Terminal (`claude` CLI):**

```
/plugin marketplace add beam-ai-team/beam-run
/plugin install beam@beam-run
```

Either way, **fully restart** Claude Code afterwards. The desktop app and the CLI share
the same `~/.claude/plugins/` registry, so installing in one shows up in the other.

Then run setup: ask your agent to "set up Beam", or do it [in a terminal](#run-setup).

#### Without the plugin

You don't need the plugin for the `beam` command and the MCP tools. You'll miss only the bundled
skills. On macOS or Linux, with Python 3.8 or newer:

- **Install:** `npm install -g @beam-ai/cli`, then `beam setup`
- **Update:** `npm install -g @beam-ai/cli@latest`
- **Remove:** `beam logout` for each instance, `beam uninstall`, then `npm uninstall -g @beam-ai/cli`

If npm can't find `@beam-ai/cli`, or npmjs.com is blocked where you work, install the same package
from GitHub: `npm install -g https://github.com/beam-ai-team/beam-run/releases/latest/download/beam.tgz`

**No npm?** This downloads Beam Run to a temporary folder, puts it in `~/.config/beam-plugin` once
the download is complete, and runs setup:

```
new="$(mktemp -d)" &&
curl -fsSL https://github.com/beam-ai-team/beam-run/archive/refs/heads/main.tar.gz -o "$new/beam-run.tar.gz" &&
tar -xzf "$new/beam-run.tar.gz" -C "$new" &&
sh "$new/beam-run-main/beam/install.sh"
```

To update that copy, run the same lines again. If the download fails, what you had keeps working.
Files you changed or added in that copy are kept in a folder beside it, and the update says where.

### Codex

```
codex plugin marketplace add beam-ai-team/beam-run
```

Then open **Plugins** and install **beam**, or run `codex plugin add beam@beam-run`. Start a new
session and ask it to "set up Beam", or run setup [in a terminal](#run-setup).

### Cursor

A plain local copy into `~/.cursor/plugins/local/beam` can silently fail on Teams/Enterprise org
policy — don't guess. Clone the marketplace repo, then hand off to the bundled **`setup` skill**,
which reads the effective policy and picks a path that works (see the skill's own **Cursor
only** step for why and how):

```
git clone https://github.com/beam-ai-team/beam-run.git /tmp/beam-run
```

Then read `/tmp/beam-run/beam/skills/setup/SKILL.md` and follow it like a runbook —
see [Run setup](#run-setup) below. Once setup finishes, delete the clone
(`rm -rf /tmp/beam-run`) — whichever path the skill picked already copied what it
needs to a permanent location.

## Run setup

Once the plugin is installed, ask your agent to run the bundled **`setup` skill**.

To run it yourself in a terminal, use this line **the first time**. Installing a plugin does not add
the `beam` command to your terminal; setup does:

```
sh "$(find ~/.claude/plugins ~/.codex/plugins ~/.cursor/plugins -path '*/bin/beam-launcher' 2>/dev/null | head -n 1)" setup
```

From the next terminal you open, it is just `beam setup`.

Setup puts `beam` on your PATH and installs Beam Process Discovery (`beam discovery`), which needs Node 22.18.0 or newer. If that install fails, setup shows the reason and carries on. Then, in a terminal, it asks which Beam instance to connect.

**Only here for Process Discovery?** You can stop at that question with Ctrl-C: if setup showed ✅ for Process Discovery, it is installed. It has its own sign-in. Open a new terminal and run `beam discovery --help`: it lists the commands, also the one to sign in.

To install Discovery without Beam Run, for example for someone who doesn't use a coding agent, run its own install line in a terminal:

```
curl -fsSL https://discovery.beam.ai/cli/install | sh
```

It also needs Node 22.18.0 or newer. If it prints a line that puts `discovery` on your PATH, run that line. `discovery --help` then lists its commands. One of them prints the setup steps, another signs you in.

For Beam itself, answer with your instance (or a workspace URL). Setup prints a Connect link and opens it in your browser: sign in if asked, then click Connect. There is no API key to copy. Then open a new terminal, run the `beam login --wait` command it printed, and select or create a workspace. When an agent or CI runs setup without a terminal, it prints the next command, `beam login <instance>`, instead of asking. Users upgrading from the old single-instance connection reconnect once. Each coding-agent conversation selects and locks its own instance and workspace.

Installing the plugin wires up the connection, but it can't authenticate you: until you run `beam login <instance>` (`app`, `staging`, `enterprise` or a region such as `anz`; a workspace URL also works), the Beam server has no key and exposes a single `beam_setup_status` tool that tells your agent exactly what to do next. `beam login` prints a Connect link; you open it in your browser, sign in if asked, then click Connect (no key to copy), and Beam Run saves the connection and registers it with your agent automatically — including the Claude desktop app, which has no `claude` CLI. Instances that have not been upgraded still ask for an API key at a hidden prompt.

**No restart is needed after connecting:** the Beam server reads the saved connection on every request, so a sign-in that finishes while your agent is running is picked up straight away. Restart only when the plugin itself was just installed and its skills or tools do not show up.

- Try invoking the plugin's `setup` skill directly by its fully qualified name, `beam:setup` — Claude Code's Skill tool supports this, and Codex or Cursor may too depending on version.
- If it doesn't, or the skill doesn't show up right after installing (some platforms don't register a newly installed plugin until restarted), locate `SKILL.md` yourself and follow it like a runbook:

  ```
  find ~/.codex ~/.cursor ~/.claude ~/.config -type f -path '*/skills/setup/SKILL.md' 2>/dev/null | sort | grep -i beam | tail -n1
  ```

  If that prints nothing, use the clone path from the Cursor install step above:
  `/tmp/beam-run/beam/skills/setup/SKILL.md`.

  Read the path that prints and carry out its steps directly.

If something doesn't work, the skill's own **Troubleshooting** table covers the common
symptoms — a plugin that never appears, missing tools after install, and auth failures.

## After an update

Update the plugin, then start a new session in your agent.

Claude Code:

```
claude plugin marketplace update beam-run
claude plugin update beam@beam-run
```

Codex:

```
codex plugin marketplace upgrade beam-run
```

Running the install commands again does not update it.

Without the plugin: `npm install -g @beam-ai/cli@latest`. If you installed without npm,
[run those lines](#without-the-plugin) again.

`beam` in your terminal runs
the newest version that npm or any of your agents has installed; `beam --version` shows which. Your sign-in
and settings stay. (Before `0.7.1-prism.10`, `beam` stayed on the version that ran `beam setup`.
The first new session after the update repairs that.)

**Coming from a version before `0.7.1-prism.11`?** After the update, start a new session in your
agent first, so that `beam` is the new version (check with `beam --version`). Then run this once, and
start one more session:

```
beam register
```

Those versions registered Beam in Claude Code and Cursor, also as part of `beam login`, with the
folder of one version. No update corrects that by itself: after a Codex update such an entry no
longer starts at all, and after a Claude Code update it keeps starting the old version.
`beam register` corrects each one. `beam setup` and `beam doctor` tell you when there is one.

**If Beam's tools show twice in Claude Code**, its plugin and an entry in its settings both start Beam.
`beam register` takes no entry out. When the plugin is on in every project, it says how to take out each
entry Beam wrote, for example:

```
To have Beam only once in Claude Code: claude mcp remove --scope user beam
```

For an entry of one project it prints a line with that project's folder. Where such a line could take
out another entry, as in a subfolder or a worktree of a git repository, it names the file and the entry
to take out by hand instead. Follow only what it prints for you, then start a new session.

When the plugin is installed but perhaps not on in every project, Beam still needs its entry for all
projects, so `beam register` says that Beam can show twice, and how to take out a project's own entry only.

Every time Beam rewrites a settings file, it first saves a copy of the file as it is at that moment
in `~/.config/beam/settings-backup`. Those copies can hold credentials of other servers, so only you
can read them. Beam never deletes them, also not with `beam uninstall`. You can, at any time.

Any other `beam` entry stays as it is.

## What's next

Once you're set up, run the bundled **`beam` skill**. It first helps your coding
agent choose the right action:

- Use an existing agent's task when it can already do the work.
- Build or change a Flow only when no existing agent fits.
- Use MCP for live agent work, the CLI for setup and Flow deployment, and the
  Public API for your own applications and backends.
