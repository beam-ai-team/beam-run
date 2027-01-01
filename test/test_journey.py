"""A new user's whole way, with the package as npm installs it: install, set up, sign in, use, update, sign out, remove.
Beam is a stand-in on this computer. The home folder, npm's settings and the browser are the test's own."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
import urllib.parse
import urllib.request

from stand_in import ROOT, StandIn

SPEC = {"agentName": "Greeter", "agentDescription": "Says hello", "nodes": [
    {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "hello"}]},
    {"key": "hello", "name": "Hello", "objective": "Say hello", "edges": []}]}


class Journey(StandIn):
    def setUp(self):
        super().setUp()
        shutil.rmtree(self.home / "config")
        self.version = (ROOT / "beam/VERSION").read_text().strip()
        self.keys, self.lost = set(), None
        self.url, self.seen = self.serve(self.answer)
        self.tools, self.npm_bin = self.home / "tools", self.home / "npm/bin"
        self.tools.mkdir()
        self.tool("curl", 'case "$*" in *"https://discovery.beam.ai/cli/install"*) cat "%s/installer"; exit ;; *https://*) echo "$*" >> "%s/left"; exit 7 ;; esac\nexec "%s" "$@"\n'
                  % (self.home, self.home, shutil.which("curl")))
        for name in ("open", "xdg-open"):
            self.tool(name, 'echo "$1 ${BEAM_API_KEY:-no key}" >> "%s/opened"\n' % self.home)
        for name in ("claude", "cursor", "codex", "uvx", "npx"):
            self.tool(name, "exit 1\n")
        (self.home / "installer").write_text('mkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\necho "discovery $*"\\n\' > "$HOME/.local/bin/discovery"\nchmod +x "$HOME/.local/bin/discovery"\n')
        self.mine = {"command": "mine", "args": []}
        self.cursor = self.home / ".cursor/mcp.json"
        self.cursor.parent.mkdir()
        self.cursor.write_text(json.dumps({"mcpServers": {"other": self.mine}}))

    def tool(self, name, script):
        (self.tools / name).write_text("#!/bin/sh\n" + script)
        (self.tools / name).chmod(0o755)

    def answer(self, path):
        """Beam, as far as this way needs it."""
        path, _, query = path.partition("?")
        query = dict(urllib.parse.parse_qsl(query))
        key = {k.lower(): v for k, v in self.seen[-1][1].items()}.get("x-api-key")
        wrote = self.writes[-1] if self.writes and self.writes[-1][1] == path else None
        if path == "/api/cli/authorize":
            if not query:
                return 200, {}, '{"ok": true, "version": 1}'
            return 302, {"Location": "%s?code=one&state=%s" % (query["redirect_uri"], urllib.parse.quote(query["state"]))}, ""
        if path == "/auth/cli/token":
            self.keys.add("journey-key")
            return 200, {}, json.dumps({"api_key": "journey-key", "user": {"id": "u"}})
        if path in ("/v2/user/me", "/auth/cli/revoke") and key not in self.keys:
            return 401, {}, "{}"
        if path == "/auth/cli/revoke":
            self.keys.discard(key)
            return 200, {}, "{}"
        if wrote and path == self.lost:
            raise ConnectionAbortedError
        nodes = next((body["nodes"] for _, where, body in self.writes if where == "/agent-graphs/complete"), [])
        nodes = [{**node, "id": "n%d" % i} for i, node in enumerate(nodes)]
        return 200, {}, json.dumps({
            "/v2/user/me": {"id": "u", "workspaces": [{"id": "ws1", "name": "Main"}]},
            "/auth/access-token": {"idToken": "t"},
            "/mcp": {"jsonrpc": "2.0", "id": wrote and wrote[2].get("id"), "result": {"content": [{"type": "text", "text": "from Beam"}]}},
            "/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"},
            "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": nodes}},
            "/agent-graphs/history/agent": {"graphs": [{"id": "graph", "isDraft": True, "isActive": False}]},
            "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": nodes},
            **{"/agent-graphs/agent/nodes/" + node["id"]: node for node in nodes},
        }.get(path, {}))

    def run_in_home(self, *command, code=0, input="", path=None):
        env = {"HOME": str(self.home), "PATH": path or "%s:%s:/usr/bin:/bin" % (self.tools, self.npm_bin), "SHELL": "/bin/zsh", "NPM_CONFIG_USERCONFIG": str(self.home / "npmrc"),
               "BEAM_LOCAL_DEV": "1", "BEAM_LOCAL_API_URL": self.url, "https_proxy": "http://127.0.0.1:9", "no_proxy": "127.0.0.1", "TMPDIR": str(self.home)}
        run = subprocess.run([str(c) for c in command], cwd=self.home, env=env, text=True, capture_output=True, timeout=60, input=input)
        self.assertEqual(run.returncode, code, "%s\n%s%s" % (command, run.stdout, run.stderr))
        self.assertNotIn("Traceback", run.stderr)
        return run

    def npm(self, *words):
        return self.run_in_home(shutil.which("npm"), *words, "--offline", "--no-audit", "--no-fund", path=os.environ["PATH"])

    def install(self, folder):
        """npm install -g, of the package that this folder makes."""
        out = self.home / "out"
        out.mkdir()
        self.npm("pack", folder, "--pack-destination", out)
        package, = out.iterdir()
        self.npm("install", "-g", "--prefix", self.home / "npm", package)
        shutil.rmtree(out)

    def test_from_install_to_uninstall(self):
        beam = lambda *words, **more: self.run_in_home("beam", *words, **more)
        answer = lambda *words, **more: json.loads(beam(*words, **more).stdout)

        # Install and set up. Setup leaves one step: signing in.
        self.install(ROOT / "beam")
        self.assertEqual(beam("--version").stdout, "beam %s\n" % self.version)
        said = beam("setup", code=3).stdout
        self.assertIn("Process Discovery installed", said)
        self.assertIn("beam login", said)
        self.assertIn("beam login", beam("agents", "list", code=3).stderr)

        # Sign in with the browser.
        link = answer("login", self.url + "/ws1/agents")["connectUrl"]
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(link, timeout=10) as page:
            self.assertEqual(page.status, 200)
        self.assertEqual(answer("login", "--wait")["status"], "connected")
        self.assertEqual((self.home / "opened").read_text(), link + " no key\n")
        self.assertIn("Beam is connected", beam("setup").stdout)
        beam("doctor")

        # Use it: read, build an agent, start a task whose answer gets lost.
        beam("agents", "list")
        self.assertEqual(answer("agent-builder", "deploy", self.file(SPEC))["agentId"], "agent")
        self.assertNotIn("publish", " ".join(path for _, path, _ in self.writes))
        self.lost = "/agent-tasks"
        before = len(self.writes)
        self.assertIn("unknown", beam("tasks", "create", "agent", self.file({"query": "hello"}, "task.json"), "--draft", code=5).stderr)
        self.assertEqual([path for _, path, _ in self.writes[before:]], ["/agent-tasks"])
        self.assertEqual(beam("discovery", "campaigns").stdout, "discovery campaigns\n")

        # A coding agent starts Beam by the entry that setup saved, without npm's folder on PATH.
        entry = json.loads(self.cursor.read_text())["mcpServers"]["beam"]
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "listAgents", "arguments": {}}}]
        host = lambda *words, input="": self.run_in_home(entry["command"], *words, input=input, path="%s:/usr/bin:/bin" % self.tools).stdout
        bridge = lambda: [json.loads(line) for line in host(*entry["args"], input="".join(json.dumps(one) + "\n" for one in lines)).splitlines()]
        self.assertEqual([(one["id"], one["result"]["content"][0]["text"]) for one in bridge()], [(1, "from Beam"), (2, "from Beam")])

        # Update. The sign-in and the entry go on working, with the new version.
        newer = self.home / "newer"
        shutil.copytree(ROOT / "beam", newer, ignore=shutil.ignore_patterns("__pycache__"))
        (newer / "VERSION").write_text("98.0.0\n")
        (newer / "package.json").write_text((newer / "package.json").read_text().replace('"version": "%s"' % self.version, '"version": "98.0.0"'))
        self.install(newer)
        self.assertEqual(beam("--version").stdout, "beam 98.0.0\n")
        beam("whoami")
        self.assertEqual(host("--version"), "beam 98.0.0\n")
        self.assertEqual([one["id"] for one in bridge()], [1, 2])

        # Sign out and remove. Beam forgets the key, and nothing of it stays here.
        self.assertTrue(answer("logout")["revoked"])
        self.assertEqual(self.keys, set())
        self.assertIn("npm uninstall -g @beam-ai/cli", beam("uninstall").stderr)
        self.npm("uninstall", "-g", "--prefix", self.home / "npm", "@beam-ai/cli")
        self.assertEqual(json.loads(self.cursor.read_text())["mcpServers"], {"other": self.mine})
        self.assertFalse(os.path.lexists(self.home / ".local/bin/beam"))
        self.assertFalse(os.path.lexists(self.npm_bin / "beam"))
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"journey-key", path.read_bytes(), path)
        left = self.home / "left"
        self.assertEqual(left.read_text() if left.exists() else "", "", "a request went to another address")


if __name__ == "__main__":
    unittest.main()
