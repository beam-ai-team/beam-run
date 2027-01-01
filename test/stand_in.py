"""A stand-in for Beam on this computer, and a person's home folder that is empty but for one invented sign-in."""
import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
KEY = "invented-key"


class StandIn(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        (self.home / "config/instances").mkdir(parents=True)
        self.saved = self.home / "config/instances/app"
        self.saved.write_text("BEAM_INSTANCE_ID=app\nBEAM_INSTANCE_NAME=App\nBEAM_API_KEY=%s\nBEAM_API_URL=https://api.beamstudio.ai\n" % KEY)

    def serve(self, answer):
        """answer(path) gives (status, headers, body). Returns the address and the requests it got. self.writes has what changes something."""
        seen, writes = [], []
        self.writes = writes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                try:
                    status, headers, body = answer(self.path)
                except ConnectionAbortedError:
                    self.close_connection = True
                    return
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body.encode())

            def write(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if "json" in self.headers.get("Content-Type", "json"):
                    body = json.loads(body or "null")
                if self.path != "/auth/access-token":
                    writes.append((self.command, self.path, body))
                self.do_GET()

            do_POST = do_PUT = do_PATCH = do_DELETE = write

            def log_message(self, *args):
                pass

        # Not HTTPServer: it first looks up this computer's name, which takes seconds on some Macs.
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%s" % server.server_address[1], seen

    def beam(self, *args, cwd=None, program="agent-builder", input=None, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("BEAM_", "CLAUDE", "CODEX", "PYTHON")) and not k.lower().endswith("_proxy")}
        return subprocess.run(["sh", str(ROOT / "beam/bin/beam"), program, *args], cwd=cwd or self.home, text=True, capture_output=True, timeout=30, input=input,
                              env={**clean, "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "config"), "no_proxy": "*", **env})

    def sign_in(self, *lines):
        self.saved.write_text("\n".join(("BEAM_INSTANCE_ID=app", "BEAM_INSTANCE_NAME=App") + lines) + "\n")
        (self.home / "config/sessions").mkdir(exist_ok=True)
        (self.home / "config/sessions/s").write_text("BEAM_INSTANCE_ID=app\nBEAM_WORKSPACE_ID=w\nBEAM_SESSION_LOCKED=1\n")

    def path_without_python(self, **programs):
        """A folder with this computer's own tools, no Python, and the given scripts in place of the real programs."""
        tools = self.home / "tools"
        tools.mkdir()
        for name, script in programs.items():
            (tools / name).write_text("#!/bin/sh\n" + script)
            (tools / name).chmod(0o755)
        for folder in ("/usr/bin", "/bin"):
            for name in os.listdir(folder):
                if not name.startswith(("python", "uvx", "npx")) and not os.path.lexists(tools / name):
                    (tools / name).symlink_to(os.path.join(folder, name))
        return str(tools)

    def local(self, *args, answers=None, program="agent-builder"):
        """Run a command signed in to a local server. Gives the run, its answer, and every request."""
        self.saved.unlink(missing_ok=True)
        def answer(path):
            body = {"/auth/access-token": {"idToken": "t"}, **(answers or {})}.get(path.split("?")[0], {})
            return 200, {}, json.dumps((body(path) if body.__code__.co_varnames[:1] == ("path",) else body()) if callable(body) else body)
        url, seen = self.serve(answer)
        run = self.beam(*args, BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1", program=program)
        return run, seen

    def file(self, content, name="input.json"):
        path = self.home / name
        path.write_text(json.dumps(content))
        return str(path)

    def answering(self, drop=(), status=(), answers=None):
        """A server that carries out a request in drop and then closes the connection, and answers one in status with (code, body). "any write" is each one that changes something."""
        self.saved.unlink(missing_ok=True)
        counts = {}
        def answer(path):
            one = path.split("?")[0]
            counts[one] = counts.get(one, 0) + 1
            wrote = bool(self.writes) and self.writes[-1][1] == path
            for where, code, body, first in status:
                if (where == one or where == "any write" and wrote) and counts[one] >= first:
                    return code, {}, body
            if (one in drop or "any write" in drop) and wrote:
                raise ConnectionAbortedError
            body = {"/auth/access-token": {"idToken": "t"}, **(answers or {})}.get(one, {})
            return 200, {}, json.dumps((body(path) if body.__code__.co_varnames[:1] == ("path",) else body()) if callable(body) else body)
        url, _ = self.serve(answer)
        return lambda *args, program="agent-builder", **env: self.beam(*args, BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1", program=program, **env)
