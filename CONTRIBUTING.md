# Contributing

This repository is the distribution home for the Beam agent plugin (skills, MCP
wiring, and the `beam` CLI launcher).

Issues and pull requests are welcome:

- Bugs / install failures → open an issue with your agent host (Claude Code / Codex / Cursor), OS, and the output of `beam whoami`.
- Skill or docs improvements → PRs preferred; keep changes small and reviewable.

Do not commit API keys, workspace secrets, or absolute `/Users/...` paths.

## Releasing the CLI

1. Set the same version in `beam/VERSION`, `beam/package.json` and the plugin manifests in `beam/`
   (`sh test/npm-package.sh` checks that they agree), and merge that to `main`.
2. Push the tag `v<version>` on that commit. The `release` workflow tests, packs and makes a GitHub
   release with `beam.tgz`.
3. When the repository variable `NPM_PUBLISH` is `true`, it also hands the package to npm as
   `@beam-ai/cli`. Nothing is public there until a maintainer approves it on npmjs.com with 2FA.
