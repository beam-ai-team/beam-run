# Host-managed execution

A host supplies `BEAM_MANAGED_CONTEXT=1`, `BEAM_API_KEY`, `BEAM_API_URL`,
`BEAM_WORKSPACE_ID`, and `BEAM_SESSION_ID` for one admitted command. The host
must authenticate the caller, enforce workspace membership, validate operation
arguments, park required approvals, and reconcile ambiguous mutations before retry.
`BEAM_API_URL` must start with `https://`. Commands that would send the key to any other address,
an internal one included, exit 2. Only localhost with `BEAM_LOCAL_DEV=1` is excepted.

A draft test can return `confirmation_required` with the actions and accounts
it would use. Ask for explicit permission for that input. Pass `confirmationToken`
as `confirmLive` only for the approved request. The token expires after ten minutes
and is tied to the session, workspace, draft, actions and input. Since workers are
ephemeral, the host must consume each approval once and prevent duplicate dispatch.

For guided draft setup, `connection.plan` always runs `beam agent setup <agentId> --dry-run`.
Managed mode also forces a preview when the flag is omitted. Use the existing
`connection.authorize` handoff for each group and require confirmation before
each `connection.set`. A successful preview only means the check completed.
Inspect `status` and `firstRun.ready` before reporting readiness for Test Mode.

Use `connection.health` for Beam metadata. `connection.check-slack` requires
separate consent because provider rejection can disconnect a credential.
Show the `testmode.preview` result before requesting approval for `task.first-test`.
Forward the unchanged input and confirmationToken as `confirm` only after that
approval. The host must consume the approval exactly once, including across
workers, and reconcile uncertain submissions using the existing task list.
A test approval never authorizes a Slack post or a live run.

Managed mode never reads a local profile. Checkout is read-only and locked;
login, logout, registration, local MCP and instance/workspace selection are
unavailable. Credential values must remain outside command arguments, persistent
environments, images, snapshots and logs. Use a private work/config directory and
destroy it after execution.

`beam manifest` exports the canonical operation contract as JSON. Each operation
has a closed JSON input schema, argument/file serializer, effect class,
confirmation floor, and any verification operation. The exporter fails on an
incomplete mapping. Pin this CLI, exporter, Python builder, skill and playbooks
from the same source revision. The host stages JSON/text files and resolves
artifact handles before invoking the generated argument array without a shell.

`BEAM_MANAGED_HTTP_STATUS_FILE`, when supplied by the host, receives only the latest numeric
API response status, including successful fallback responses. This lets hosts distinguish reconnect-required
credentials from insufficient permissions without exposing HTTP headers.

Run managed boundary checks with:

```sh
python3 -m unittest discover -s beam/scripts/tests -p test_managed_runtime.py
python3 beam/scripts/check_playbooks.py
```

## Standalone browser Connect compatibility

The standalone Connect flow in [PR #21](https://github.com/beam-ai-team/beam-run/pull/21)
uses Studio's `/api/cli/authorize` and Platform's `/auth/cli/*` endpoints with a
loopback callback. It owns local profiles, pending login state and key revocation.
Managed execution must never invoke that flow, including `login --wait`,
`--paste`, `--callback` or `--replace`; the host owns authorization and revocation.
Prism's registered HTTPS callback and confidential application grant remain a
separate adapter over Platform's existing API-key service. Do not widen the
standalone loopback allowlist to arbitrary hosted callbacks.

The managed regression curl fixture supports both direct headers and Connect's
private `curl -K` header transport. Compose the managed changes with PR #21,
rerun both suites, then pin the combined immutable revision in Prism's source
lock and runner image. The existing Prism pin does not advance automatically.
