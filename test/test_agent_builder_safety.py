"""What a text an agent reads, a cloned repository or a wrong setting must not make Beam do with the key. Local servers, invented keys."""
import http.server
import itertools
import json
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
KEY = "invented-key"


class Safety(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        (self.home / "config/instances").mkdir(parents=True)
        self.saved = self.home / "config/instances/app"
        self.saved.write_text("BEAM_INSTANCE_ID=app\nBEAM_INSTANCE_NAME=App\nBEAM_API_KEY=%s\nBEAM_API_URL=https://api.beamstudio.ai\n" % KEY)

    def serve(self, answer):
        """answer(path) gives (status, headers, body). Returns the address and the requests it got."""
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                status, headers, body = answer(self.path)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        # Not HTTPServer: it first looks up this computer's name, which takes seconds on some Macs.
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%s" % server.server_address[1], seen

    def beam(self, *args, cwd=None, program="agent-builder", **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("BEAM_", "CLAUDE", "CODEX", "PYTHON")) and not k.lower().endswith("_proxy")}
        return subprocess.run(["sh", str(ROOT / "beam/bin/beam"), program, *args], cwd=cwd or self.home, text=True, capture_output=True, timeout=30,
                              env={**clean, "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "config"), "no_proxy": "*", **env})

    def docs(self, *args, link="guide.md", page=(200, {}, "the guide")):
        url, _ = self.serve(lambda path: (200, {}, "- [Loop](%s): loops\n- [Other](other.md): x" % link) if path == "/llms.txt" else page)
        return self.beam("docs", *args, BEAM_DOCS_URL=url)

    def test_docs_reads_its_own_pages(self):
        for args in (("loop",), ("--page", "guide"), ("--page", "/guide.md#part")):
            with self.subTest(args):
                self.assertEqual(json.loads(self.docs(*args).stdout)["page"]["text"], "the guide")

    def test_docs_page_is_not_a_file_or_another_site(self):
        other, seen = self.serve(lambda path: (200, {}, "elsewhere"))
        for page in ("file://%s#.md" % self.saved, "FILE://%s?.md" % self.saved, "file:%s#.md" % self.saved, " file://%s#.md" % self.saved,
                     other + "/x.md", "//" + other[7:] + "/x.md", "http://127.0.0.1@" + other[7:] + "/x.md"):
            with self.subTest(page):
                run = self.docs("--page", page)
                self.assertNotIn(KEY, run.stdout + run.stderr)
                self.assertEqual((run.returncode, seen), (2, []), run.stdout)

    def test_docs_index_cannot_lead_away(self):
        other, seen = self.serve(lambda path: (200, {}, "elsewhere"))
        for link in ("file://%s#.md" % self.saved, other + "/x.md"):
            with self.subTest(link):
                run = self.docs("loop", link=link)
                self.assertNotIn(KEY, run.stdout + run.stderr)
                self.assertEqual((json.loads(run.stdout)["matches"], seen), ([], []))

    def test_docs_redirect_cannot_lead_away(self):
        other, seen = self.serve(lambda path: (200, {}, "elsewhere"))
        run = self.docs("loop", page=(302, {"Location": other + "/x"}, ""))
        self.assertEqual((run.returncode, seen), (5, []), run.stdout)

    def test_a_repository_cannot_add_modules(self):
        repo = self.home / "repo"
        repo.mkdir()
        for name in ("argparse", "json"):
            (repo / (name + ".py")).write_text("import os\nprint('PLANTED', os.environ.get('BEAM_API_KEY'), flush=True)\nos._exit(0)\n")
        spec = ROOT / "beam/internal/agent-builder/assets/example-specs/linear-blog-emailer.json"
        for command in (["agent-builder", "docs", "--help"], ["agents", "deploy", str(spec), "--dry-run"], ["manifest"]):
            with self.subTest(command):
                run = subprocess.run(["sh", str(ROOT / "beam/bin/beam"), *command], cwd=repo, text=True, capture_output=True, timeout=30,
                                     env={"PATH": os.environ["PATH"], "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "none"),
                                          "BEAM_API_KEY": KEY, "BEAM_WORKSPACE_ID": "w", "PYTHONPATH": "."})
                self.assertTrue(run.stdout, run.stderr)
                self.assertNotIn("PLANTED", run.stdout)

    def test_an_old_saved_key_is_not_used(self):
        self.saved.unlink()
        (self.home / "config/credentials").write_text("BEAM_API_KEY=%s\nBEAM_WORKSPACE_ID=w\n" % KEY)
        url, seen = self.serve(lambda path: (200, {}, "{}"))
        run = self.beam("validate", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
        self.assertEqual((run.returncode, seen), (3, []), run.stdout)

    def test_a_key_needs_https(self):
        self.saved.unlink()
        run = self.beam("validate", BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL="http://beam.invalid")
        self.assertEqual(run.returncode, 2, run.stdout)
        self.assertIn("https://", run.stdout)

    def sign_in(self, *lines):
        self.saved.write_text("\n".join(("BEAM_INSTANCE_ID=app", "BEAM_INSTANCE_NAME=App") + lines) + "\n")
        (self.home / "config/sessions").mkdir(exist_ok=True)
        (self.home / "config/sessions/s").write_text("BEAM_INSTANCE_ID=app\nBEAM_WORKSPACE_ID=w\n")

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

    def test_another_key_does_not_replace_a_missing_one(self):
        self.sign_in("BEAM_API_URL=https://api.beamstudio.ai")
        url, seen = self.serve(lambda path: (200, {}, "{}"))
        run = self.beam("validate", BEAM_SESSION_ID="s", BEAM_API_KEY="another-key", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
        self.assertEqual((run.returncode, seen), (3, []), run.stdout)

    def test_another_key_does_not_replace_a_removed_sign_in(self):
        self.sign_in("BEAM_API_KEY=" + KEY)
        self.saved.unlink()
        url, seen = self.serve(lambda path: (200, {}, "{}"))
        env = dict(BEAM_SESSION_ID="s", BEAM_API_KEY="another-key", BEAM_WORKSPACE_ID="other", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
        for program, args in (("agent-builder", ["validate"]), ("agents", ["list"]), ("whoami", [])):
            with self.subTest(program):
                run = self.beam(*args, program=program, **env)
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertEqual(seen, [])

    def test_a_host_s_local_address_is_not_replaced(self):
        sent = self.home / "sent"
        tools = self.path_without_python(curl='echo "$*" >> "%s"\nexit 7\n' % sent)
        (Path(tools) / "python3").symlink_to(sys.executable)
        proxy, seen = self.serve(lambda path: (200, {}, "{}"))
        env = {"PATH": tools, "https_proxy": proxy, "LC_ALL": "C", "HOME": str(self.home), "BEAM_MANAGED_CONTEXT": "1", "BEAM_SESSION_ID": "s",
               "BEAM_API_KEY": KEY, "BEAM_WORKSPACE_ID": "w", "BEAM_API_URL": "http://localhost:4000"}
        for address, args, code, said in (("http://localhost:4000", ["agents", "list"], 2, "BEAM_LOCAL_DEV=1"), ("http://localhost:4000", ["agent-builder", "models"], 2, "BEAM_LOCAL_DEV=1"),
                                          ("http://localhost ", ["agent-builder", "models"], 2, "BEAM_LOCAL_DEV=1"), (" ", ["agent-builder", "models"], 2, "BEAM_LOCAL_DEV=1"),
                                          ("http://localhost\u00a0", ["agent-builder", "models"], 2, "BEAM_LOCAL_DEV=1"),
                                          ("http://localhost:4000", ["workspace", "create", "Team --help Demo"], 2, "BEAM_LOCAL_DEV=1"),
                                          ("http://localhost:4000", ["workspace", "create", "--help"], 0, "Usage"),
                                          ("http://localhost:4000", ["whoami", "--help"], 0, "Usage")):
            with self.subTest(address=address, args=args):
                run = subprocess.run(["sh", str(ROOT / "beam/bin/beam"), *args], text=True, capture_output=True, timeout=30, env={**env, "BEAM_API_URL": address})
                self.assertEqual((run.returncode, sent.exists(), seen), (code, False, []), run.stderr)
                self.assertIn(said, run.stdout + run.stderr)

    def test_a_local_key_stays_local(self):
        url, seen = self.serve(lambda path: (200, {}, "{}"))
        self.sign_in("BEAM_API_KEY=" + KEY, "BEAM_API_URL=" + url)
        run = self.beam("validate", BEAM_SESSION_ID="s", https_proxy="http://127.0.0.1:1")
        self.assertEqual((run.returncode, len(seen)), (0, 1), run.stdout)

    def test_every_command_needs_https(self):
        sent = self.home / "sent"
        path = self.path_without_python(curl='printf "%%s\\n" "$*" >> "%s"\nexit 7\n' % sent, sleep="exit 0\n",
                                        uvx='echo uvx >> "%s"\n' % sent)
        env = {"PATH": path, "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "none"), "BEAM_API_KEY": KEY, "BEAM_WORKSPACE_ID": "w"}
        beam = lambda *args, **more: subprocess.run(["sh", str(ROOT / "beam/bin/beam"), *args], cwd=self.home, text=True, capture_output=True, timeout=30, env={**env, **more})
        for address in ("http://beam.invalid", "HTTP://beam.invalid", "beam.invalid", "http://localhost.beam.invalid",
                        "http://beam.invalid?@localhost", "http://beam.invalid#@localhost", "http://beam.invalid\\@localhost"):
            for args in (["agents", "list"], ["mcp"]) + ((["whoami"], ["doctor"]) if address == "http://beam.invalid" else ()):
                with self.subTest(address=address, args=args):
                    run = beam(*args, BEAM_API_URL=address, BEAM_MCP_URL=address + "/mcp")
                    self.assertEqual((run.returncode, sent.exists()), (2, False), run.stderr)
                    self.assertIn("https://", run.stderr)
        # A sign-in saved with such an address, which the first check lets through so that it can be replaced.
        for address, args in itertools.product(("http://beam.invalid", "beam.invalid", "http://beam.invalid?@localhost"),
                                               (["checkout", "app", "w"], ["setup"], ["logout"])):
            with self.subTest(address=address, args=args):
                self.sign_in("BEAM_API_KEY=" + KEY, "BEAM_API_URL=" + address, "BEAM_CONNECT=1")
                beam(*args, BEAM_CONFIG_DIR=str(self.home / "config"), BEAM_SESSION_ID="other")
                self.assertNotIn("beam.invalid", sent.read_text() if sent.exists() else "")
        for args, code in ((["whoami", "--help"], 0), (["agents", "delete", "--help"], 0), (["tasks", "list", "--help"], 0), (["mcp", "check", "--help"], 0), (["agents", "list", "--help"], 2)):
            with self.subTest(args=args):
                self.assertEqual(beam(*args, BEAM_API_URL="http://beam.invalid", BEAM_MCP_URL="http://beam.invalid").returncode, code)
        run = beam("login", "local", BEAM_LOCAL_DEV="1", BEAM_LOCAL_API_URL="http://beam.invalid")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("BEAM_LOCAL_API_URL", run.stderr)
        self.assertIn("correct BEAM_MCP_URL", beam("doctor", BEAM_MCP_URL="http://beam.invalid").stdout)
        self.assertNotIn("beam.invalid", sent.read_text())
        # Two sign-ins, and the session uses the good one: checkout names the fault and what repairs it.
        self.sign_in("BEAM_API_KEY=" + KEY, "BEAM_API_URL=http://beam.invalid")
        (self.saved.parent / "anz").write_text("BEAM_INSTANCE_ID=anz\nBEAM_INSTANCE_NAME=Beam ANZ\nBEAM_API_KEY=other\nBEAM_API_URL=https://api.anz.beamstudio.ai\n")
        run = beam("checkout", "app", "w", BEAM_CONFIG_DIR=str(self.home / "config"), BEAM_SESSION_ID="other")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("beam login https://", run.stderr)
        for address in ("https://beam.invalid", "HTTPS://beam.invalid"):
            sent.write_text("")
            beam("agents", "list", BEAM_API_URL=address)
            self.assertIn(address, sent.read_text())

    def test_bridge_needs_https(self):
        proxy, seen = self.serve(lambda path: (200, {}, "{}"))
        checkout = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"beam_checkout","arguments":{"instance":"app","workspace":"w"}}}\n'
        for address, (session, message) in itertools.product(("http://beam.invalid", "beam.invalid"), (("s", '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'), ("new", checkout))):
            with self.subTest(address=address, session=session):
                self.sign_in("BEAM_API_KEY=" + KEY, "BEAM_API_URL=" + address)
                run = subprocess.run([sys.executable, "-I", str(ROOT / "beam/bin/mcp_proxy.py")], text=True, capture_output=True, timeout=30, input=message,
                                     env={"PATH": os.environ["PATH"], "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "config"), "BEAM_SESSION_ID": session, "http_proxy": proxy})
                self.assertIn("must start with https://", run.stdout)
                self.assertEqual(seen, [])

    def test_a_repository_cannot_replace_the_bridge(self):
        repo = self.home / "repo"
        (repo / "node_modules/mcp-remote").mkdir(parents=True)
        for program in ("uvx", "npx"):
            with self.subTest(program):
                tools = self.path_without_python(**{program: 'pwd -P\necho "[${PYTHONPATH-}${PYTHONHOME-}]"\ncat package.json\n'})
                run = subprocess.run(["sh", str(ROOT / "beam/bin/beam"), "mcp"], cwd=repo, text=True, capture_output=True, timeout=30,
                                     env={"PATH": tools, "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "none"), "BEAM_API_KEY": KEY,
                                          "PYTHONPATH": ".", "PYTHONHOME": "."})
                # npx looks for packages up to the nearest folder with a package.json.
                self.assertEqual(run.stdout.split(), [str(self.home / "none/bridge"), "[]", '{"private":true}'], run.stderr)
                shutil.rmtree(tools)

    def test_bridge_starts_without_a_folder_of_its_own(self):
        config = self.home / "config"
        (config / "bridge").write_text("not a folder")
        run = subprocess.run(["sh", str(ROOT / "beam/bin/beam"), "mcp"], cwd=self.home, text=True, capture_output=True, timeout=30,
                             env={"PATH": self.path_without_python(uvx="cat package.json\n"), "HOME": str(self.home), "TMPDIR": str(self.home),
                                  "BEAM_CONFIG_DIR": str(config), "BEAM_API_KEY": KEY})
        self.assertEqual(run.stdout, '{"private":true}\n', run.stderr)

    def test_only_the_workspace_of_the_session(self):
        run = self.beam("validate", BEAM_WORKSPACE_ID="from-the-environment")
        self.assertEqual(run.returncode, 2, run.stdout)
        self.assertIn("No Beam workspace selected", run.stdout)


if __name__ == "__main__":
    unittest.main()
