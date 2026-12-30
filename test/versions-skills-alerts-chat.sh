#!/bin/sh
# beam agents compare/restore, beam skills, beam alerts and beam chat, against a fake Beam.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
PATH="$ROOT/test/fixtures/stub-bin:$PATH"; export PATH; unset CLAUDE_CONFIG_DIR
fail() { printf 'FAIL: %s\n' "$1" >&2; cat "$tm/err" >&2; exit 1; }
ok() { printf '  ok   %s\n' "$1"; }
tm="$(mktemp -d)"; mkdir -p "$tm/fake" "$tm/home"
python3 test/fake_beam.py "$tm/fake" & PID=$!
trap 'kill $PID 2>/dev/null || true; rm -rf "$tm"' EXIT
n=0; while [ ! -s "$tm/fake/port" ]; do n=$((n + 1)); [ "$n" -lt 100 ] || exit 1; sleep 0.1; done
URL="http://127.0.0.1:$(cat "$tm/fake/port")/api.test"
bt() {
  if env HOME="$tm/home" BEAM_CONFIG_DIR="$tm/home/config" BEAM_API_KEY=test-key BEAM_WORKSPACE_ID=ws-1 \
    BEAM_API_URL="$URL" BEAM_LOCAL_DEV=1 sh beam/bin/beam "$@" > "$tm/out" 2> "$tm/err"; then rc=0; else rc=$?; fi
}
calls() { if [ -f "$tm/fake/calls" ]; then wc -l < "$tm/fake/calls" | tr -d ' '; else echo 0; fi; }
is() { # $1 = python expression over out (d) and the last call (c)
  python3 - "$tm" "$1" <<'PY' || fail "$1"
import json, os, sys
tm, expr = sys.argv[1:]
d = json.load(open(tm + "/out"))
p = tm + "/fake/calls"
c = json.loads(open(p).read().splitlines()[-1]) if os.path.exists(p) else None
assert eval(expr), (d, c)
PY
}
refused() { [ "$rc" -eq 2 ] || fail "$1: exit $rc"; [ "$(calls)" = "$before" ] || fail "$1: something was sent"; }

printf '\n=== versions ===\n'
bt agents compare agent-1 g-live g-draft; [ "$rc" -eq 0 ] || fail "compare"
is '"Log the ticket" in [x["step"] for x in d["added"]] and not d["removed"] and d["same"] == 2'
python3 - <<'PY' || fail "a changed prompt, a moved branch and new ids"
import sys
sys.path.insert(0, "beam/bin")
from compare_versions import compare
def graph(tag, prompt, target):
    return {"graph": {"id": tag, "nodes": [
        {"id": tag + "1", "customId": "a", "objective": "Sort", "updatedAt": tag, "toolConfiguration": {"id": tag, "prompt": prompt},
         "childEdges": [{"id": tag, "targetAgentGraphNodeId": tag + target, "condition": "urgent"}]},
        {"id": tag + "2", "customId": "b", "objective": "Reply"}, {"id": tag + "3", "customId": "c", "objective": "Ask"}]}}
assert compare(graph("x", "Old", "2"), graph("y", "Old", "2"))["same"] == 3
out = compare(graph("x", "Old", "2"), graph("y", "New", "3"))
assert out["same"] == 2 and out["changed"][0]["fromNodeId"] == "x1" and out["changed"][0]["toNodeId"] == "y1"
assert {f["field"]: (f["from"], f["to"]) for f in out["changed"][0]["fields"]} == {
    "toolConfiguration.prompt": ("Old", "New"), "next: Reply": ("urgent", None), "next: Ask": (None, "urgent")}, out
PY
before="$(calls)"
bt agents restore agent-1 g-live; refused "restore without a yes"
bt agents restore agent-1 g-draft --confirm g-draft; refused "restoring the draft"
bt agents restore agent-1 g-other --confirm g-other; refused "restoring another agent's version"
bt agents restore-step agent-1 g-live n-live-mail g-live n-live-mail --confirm n-live-mail; refused "restoring a step into the live version"
bt agents compare agent-1 'g-live&x=1' g-draft; refused "an id that is not an id"
bt agents restore agent-1 g-live --confirm g-live; [ "$rc" -eq 0 ] || fail "restore"
is 'c[1] == "/agent-graphs" and c[3] == {"operation": "RESTORE_AS_DRAFT", "agentId": "agent-1", "graphId": "g-live"}'
bt agents restore-step agent-1 g-draft n-draft-mail g-live n-live-mail --confirm n-draft-mail; [ "$rc" -eq 0 ] || fail "restore-step"
is 'c[3] == {"graphId": "g-draft", "nodeId": "n-draft-mail", "versionNodeId": "n-live-mail", "versionNodeGraphId": "g-live"}'
ok "compare reads; restore needs a yes, an old version and the draft"

printf '\n=== skills ===\n'
bt skills list system; is 'c[2] == {"type": "system", "isEnabled": "all"}'
bt skills list user --agent agent-1 --assignable; is 'c[2] == {"type": "user", "isEnabled": "disabled", "agentId": "agent-1"}'
before="$(calls)"; bt skills assign agent-1 my-skill on; refused "assigning without a yes"
bt skills assign agent-1 'my "skill"' off --confirm agent-1; is 'c[:2] == ["PATCH", "/agent/agent-1/skills/assign"] and c[3] == {"skillPaths": ["my \"skill\""], "enabled": False}'
printf x > "$tm/new.skill"; bt skills import "$tm/new.skill"; is 'c[:2] == ["POST", "/workspace/skills/import"]'
before="$(calls)"; printf x > "$tm/new.txt"; bt skills import "$tm/new.txt"; refused "a file that is no skill"
ok "skills are listed, imported, given and taken"

printf '\n=== chat agents ===\n'
echo '{"name":"Triage","instructions":"Sort the mail"}' > "$tm/agent"
bt agents create-chat "$tm/agent"; is 'c[:2] == ["POST", "/agent"] and c[3]["name"] == "Triage"'
before="$(calls)"; bt agents update-chat agent-1 "$tm/agent"; refused "changing a chat agent without a yes"
bt agents update-chat agent-1 "$tm/agent" --confirm agent-1; is 'c[:2] == ["PUT", "/agent/agent-1"]'
ok "a chat agent is made, and changed only after a yes"

printf '\n=== alert rules ===\n'
echo '{"agentId":"agent-1","frequency":"DAILY","recipientUserIds":["u"]}' > "$tm/rule"; echo '{"agentId":"agent-2"}' > "$tm/wrong"
before="$(calls)"
bt alerts create agent-1 "$tm/rule"; refused "a rule without a yes"
bt alerts create agent-1 "$tm/wrong" --confirm agent-1; refused "a rule for another agent"
bt alerts delete alert-1; refused "deleting without a yes"
bt alerts create agent-1 "$tm/rule" --confirm agent-1; is 'c[:2] == ["POST", "/agent-monitor"] and c[3]["frequency"] == "DAILY"'
bt alerts update alert-1 "$tm/rule" --confirm alert-1; is 'c[:2] == ["PATCH", "/agent-monitor/alert-1"]'
bt alerts delete alert-1 --confirm alert-1; is 'd == {"ok": True} and c[:2] == ["DELETE", "/agent-monitor/alert-1"]'
bt alerts list agent-1; is 'c[2] == {"agentId": "agent-1"}'
ok "alert rules are read freely and changed only after a yes"

printf '\n=== chat ===\n'
bt chat send agent-1 'Say "hi"'; [ "$rc" -eq 0 ] || fail "send"
is 'c[1] == "/agent/agent-1/chat/stream" and c[3]["message"] == "Say \"hi\"" and c[3]["threadId"] == d["threadId"] and len(d["threadId"]) == 36'
bt chat send agent-1 again --thread t-1; is 'c[3]["threadId"] == "t-1"'
bt chat read agent-1 t-1 --wait 3; is 'd["stillReplying"] is False and d["history"]["messages"]'
: > "$tm/fake/replying"; bt chat read agent-1 t-1 --wait 2; is 'd["stillReplying"] is True'
ok "a chat keeps its thread, and says when the agent is still replying"
printf '\nVersions, skills, alerts and chat checks PASSED.\n'
