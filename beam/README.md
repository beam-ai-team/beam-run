# @beam-ai/cli

The `beam` command: use your Beam agents, tasks and workspaces from a terminal or a coding agent.

```
npm install -g @beam-ai/cli
beam setup
```

`beam setup` also installs Beam Process Discovery (`beam discovery`) and connects Beam in your
browser. There is no API key to copy.

If you already have the Beam plugin, run setup by its full path this once. `beam` may still start
the plugin's older copy:

```
"$(npm prefix -g)/bin/beam" setup
```

- **Needs:** macOS or Linux, Python 3.8 or newer, and Node 22.18.0 or newer for Process Discovery.
- **Update:** `npm install -g @beam-ai/cli@latest`
- **Another Node version:** install it there again, then run `beam setup`.
- **npm says `EACCES` (permission denied):** npm's own folder belongs to the system. Don't use `sudo`.
  [Give npm a folder of your own](https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally),
  then install again.
- **npm says `~/.local/bin/beam` already exists:** if its second line says `beam launcher`, it is
  Beam's own. Add `--force` to the install command.
- **Remove:** `beam logout` for each instance (it also deletes the key in Beam), then `beam uninstall`,
  then `npm uninstall -g @beam-ai/cli`. Beam takes out only what it put there itself, and names the rest.
  Process Discovery stays.
- **Keeping the plugin?** Run only `npm uninstall -g @beam-ai/cli`. If `beam` is then not found, run
  the plugin's setup again.
- **Help:** `beam --help`, or `beam doctor` when something doesn't work.

To give Claude Code, Codex or Cursor Beam's playbooks as well, add the
[Beam Run plugin](https://github.com/beam-ai-team/beam-run/blob/main/GETTING_STARTED.md). With both
installed, `beam` runs the newer of the two.
