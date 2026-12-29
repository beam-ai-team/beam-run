"""A redirect to another address must not take the API key with it. Local servers, an invented key."""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
KEY = "invented-key"


class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Redirects(unittest.TestCase):
    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%s" % server.server_address[1]

    def setUp(self):
        self.elsewhere, self.beam = elsewhere, beam = [], []

        class Elsewhere(Quiet):
            def do_GET(self):
                elsewhere.append(str(self.headers))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        target = self.serve(Elsewhere)

        class Beam(Quiet):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                beam.append(str(self.headers))
                self.send_response(302)
                self.send_header("Location", target + "/x")
                self.end_headers()

            do_GET = do_POST = answer

        self.url = self.serve(Beam)

    def check(self):
        self.assertTrue(self.beam and self.elsewhere, "the redirect was not followed, so this proves nothing")
        self.assertIn(KEY, self.beam[0])
        self.assertNotIn(KEY, "".join(self.elsewhere))

    def test_same_address_keeps_the_key(self):
        seen = []

        class Beam(Quiet):
            def do_GET(self):
                if self.path == "/a":
                    self.send_response(307)
                    self.send_header("Location", "/a/")
                    self.end_headers()
                    return
                seen.append(self.headers.get("x-api-key"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        url = self.serve(Beam) + "/a"
        self.load("beam/bin/mcp_proxy.py").request_json(url, KEY)
        self.load("beam/internal/agent-builder/scripts/beam.py")._http("GET", url, {"x-api-key": KEY})
        self.assertEqual(seen, [KEY, KEY])

    def test_mcp_bridge(self):
        with tempfile.TemporaryDirectory() as config:
            for folder, name, extra in (("instances", "t", "BEAM_API_KEY=%s\nBEAM_API_URL=%s\nBEAM_MCP_URL=%s/mcp\n" % (KEY, self.url, self.url)),
                                        ("sessions", "s", "BEAM_WORKSPACE_ID=w\nBEAM_SESSION_LOCKED=1\n")):
                os.mkdir(os.path.join(config, folder))
                Path(config, folder, name).write_text("BEAM_INSTANCE_ID=t\n" + extra)
            subprocess.run([sys.executable, "-I", str(ROOT / "beam/bin/mcp_proxy.py")], text=True, capture_output=True, timeout=20, check=True,
                           input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
                           env={**os.environ, "BEAM_CONFIG_DIR": config, "BEAM_SESSION_ID": "s", "no_proxy": "*"})
        self.check()

    def test_mcp_bridge_profile_request(self):
        self.load("beam/bin/mcp_proxy.py").request_json(self.url, KEY)
        self.check()

    def test_agent_builder(self):
        for method, body in (("GET", None), ("POST", {"a": 1})):
            with self.subTest(method):
                self.beam.clear(), self.elsewhere.clear()
                self.load("beam/internal/agent-builder/scripts/beam.py")._http(
                    method, self.url, {"x-api-key": KEY, "Authorization": "Bearer " + KEY}, body=body)
                self.check()

    def load(self, path):
        spec = importlib.util.spec_from_file_location("under_test", ROOT / path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


if __name__ == "__main__":
    os.environ["no_proxy"] = "*"
    sys.dont_write_bytecode = True
    unittest.main()
