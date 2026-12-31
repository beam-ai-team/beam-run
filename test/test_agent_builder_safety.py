"""What a text an agent reads, a cloned repository or a wrong setting must not make Beam do with the key. Local servers, invented keys."""
import contextlib
import functools
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
import urllib.parse

from stand_in import KEY, ROOT, StandIn


@functools.lru_cache()
def load(path):
    module = importlib.util.spec_from_file_location("beam_" + path.stem, path)
    beam = importlib.util.module_from_spec(module)
    module.loader.exec_module(beam)
    return beam


class Safety(StandIn):
    def local(self, *args, answers=None, **more):
        def answer(path):
            body = (answers or {}).get(path.split("?")[0], {})
            return (body(path) if body.__code__.co_varnames[:1] == ("path",) else body()) if callable(body) else body
        self.same_in_every_order(args, answer)
        return super().local(*args, answers=answers, **more)

    def same_in_every_order(self, args, answer):
        """Every deploy to an agent in this file goes through here. The order of the saved steps and of the spec says nothing,
        so turning either around must give the same update, or the same refusal."""
        if args[0] != "deploy" or "--agent-id" not in args:
            return
        beam, spec = load(ROOT / "beam/internal/agent-builder/scripts/beam.py"), json.loads(Path(args[1]).read_text())
        beam.Api._bearer_token, beam.resolve_creds = lambda api: "t", lambda: (KEY, "w", "http://127.0.0.1:1")
        def outcome(saved_turned, spec_turned):
            def http(method, url, *_, params=None, **__):
                self.assertEqual(method, "GET", url)
                found = json.loads(json.dumps(answer(url.split(":1", 1)[1] + ("?" + urllib.parse.urlencode(params) if params else ""))))
                for part in (found, found.get("graph")) if isinstance(found, dict) and saved_turned else ():
                    if isinstance(part, dict) and isinstance(part.get("nodes"), list):
                        part["nodes"].reverse()
                        for node in part["nodes"]:
                            (node.get("childEdges") or []).reverse()
                return found
            beam._http = http
            path = self.file({**spec, "nodes": spec["nodes"][::-1]} if spec_turned else spec, "turned.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = beam.main(["deploy", path, "--agent-id", args[args.index("--agent-id") + 1], "--dry-run"])
            said = json.loads(out.getvalue())
            if code:
                return code, said.get("code"), sorted(re.findall(r"\w+", said["error"]))
            return code, self.without_new_ids(said["payload"], json.dumps(answer("/agent-graphs/agent"))), said["integrationsToAttach"]
        first = outcome(False, False)
        for turned in ((True, False), (False, True), (True, True)):
            self.assertEqual(outcome(*turned), first, f"turned around: saved steps {turned[0]}, spec {turned[1]}")

    @staticmethod
    def without_new_ids(payload, before):
        """The steps by id. A new id is random, so a new step goes by its objective. Where a step is drawn doesn't count."""
        names = {n["id"]: n["id"] if json.dumps(n["id"]) in before else "new " + n["objective"] for n in payload["nodes"]}
        def plain(value, key=None):
            if isinstance(value, dict):
                return {k: plain(v, k) for k, v in value.items() if k not in ("xCoordinate", "yCoordinate")}
            if isinstance(value, list):
                one = [plain(v) for v in value]
                return sorted(one, key=json.dumps) if key == "parentEdges" else one
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) and json.dumps(value) not in before:
                return names.get(value, "new")
            return names.get(value, value) if isinstance(value, str) else value
        return {**plain({k: v for k, v in payload.items() if k != "nodes"}), "nodes": {names[n["id"]]: plain(n) for n in payload["nodes"]}}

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
        url, _ = self.serve(lambda path: (200, {}, "{}"))
        for command in (["agent-builder", "docs", "--help"], ["agents", "deploy", str(spec), "--dry-run"], ["manifest"]):
            with self.subTest(command):
                run = subprocess.run(["sh", str(ROOT / "beam/bin/beam"), *command], cwd=repo, text=True, capture_output=True, timeout=30,
                                     env={"PATH": os.environ["PATH"], "HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "none"),
                                          "BEAM_API_KEY": KEY, "BEAM_WORKSPACE_ID": "w", "BEAM_API_URL": url, "BEAM_LOCAL_DEV": "1", "PYTHONPATH": "."})
                self.assertTrue(run.stdout, run.stderr)
                self.assertNotIn("PLANTED", run.stdout)

    def test_a_link_to_an_output_that_is_gone_is_broken(self):
        def step(link):
            return {"id": "n", "objective": "Send it", "toolConfiguration": {"inputParams": [{"paramName": "to", "fillType": "linked", "linkParamOutputId": link}], "outputParams": [{"id": "mine"}]}}
        for link, fine in (("mine", True), ("gone", False), (None, False)):
            with self.subTest(link):
                run, _ = self.local("verify-links", "agent", answers={"/agent-graphs/agent/nodes/lite": {"nodes": [step(link)]}, "/agent-graphs/agent/nodes/n": step(link)})
                self.assertEqual((json.loads(run.stdout)["allOk"], "gone" in run.stdout), (fine, link == "gone"), run.stdout)

    def test_docs_reads_no_file_of_this_computer(self):
        (self.home / "llms.txt").write_text("- [Loop](loop.md): secret")
        run = self.beam("docs", "loop", BEAM_DOCS_URL="file://localhost%s" % self.home)
        self.assertNotIn("secret", run.stdout)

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
        for args, code in ((["whoami", "--help"], 0), (["agents", "delete", "--help"], 0), (["tasks", "list", "--help"], 0), (["mcp", "check", "--help"], 0), (["agents", "list", "--help"], 0)):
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

    def test_an_id_cannot_reach_another_operation(self):
        bad = "agent/a?x="
        commands = [["get-node", "agent", one] for one in ("a/b", "../agent/a", "a?b=c", "a#b", "..", "a b", "a%2fb", "", "a\nb")]
        commands += [["get-graph", bad], ["toggle-trigger", bad, "--confirm", bad], ["delete-webhook", bad, "--confirm", bad],
                     ["publish", bad, "--agent-id", "agent", "--confirm", bad], ["publish", "graph", "--agent-id", bad, "--confirm", "graph"]]
        for command in commands:
            with self.subTest(command):
                run, seen = self.local(*command)
                self.assertEqual((run.returncode, seen), (2, []), run.stdout + run.stderr)

    def test_an_id_of_another_command_cannot_either(self):
        for bad in ("../agent-trigger/one", "a/../../agent-trigger/one", "a/%2e%2E/one", "..", "a/..?b=c", "view?x=/one", "a#b", "{a,b}", "a[1-2]"):
            for program, command in (("agents", ["delete", bad, "--confirm", bad]), ("tasks", ["delete", bad, "--confirm", bad]), ("agents", ["get", bad]),
                                     ("agents", ["tools", bad]), ("agents", ["upload-file", bad, self.file({})])):
                with self.subTest(program=program, command=command):
                    run, seen = self.local(*command, program=program)
                    self.assertEqual((run.returncode, run.stdout, seen), (2, "", []), run.stderr)
                    self.assertRegex(run.stderr, "no id has|not an agent id|is not an id")
                    self.assertNotIn("network_error", run.stderr)
        run, seen = self.local("delete", "one", "--confirm", "one", program="tasks")
        self.assertEqual((run.returncode, self.writes), (0, [("DELETE", "/agent-tasks/one", None)]), run.stdout + run.stderr)
        run, seen = self.local("latest", "one", program="tasks")
        self.assertEqual((run.returncode, len(seen)), (0, 1), run.stdout + run.stderr)

    def test_an_id_from_a_file_cannot_either(self):
        for node_id in ("../../agent/a?x=", "a b", "", None, 7):
            for tool in ({"toolFunctionName": "t"}, {"toolFunctionName": "t", "requiresConsent": False}, None):
                with self.subTest(node_id=node_id, tool=tool):
                    run, _ = self.local("update-node", "agent", "graph", self.file({"id": node_id, "toolConfiguration": tool}))
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                    self.assertIn("validation_error", run.stdout)

    def test_an_id_in_a_request_body_is_checked(self):
        for program, command in (("agents", ["get", "a b"]), ("tasks", ["retry", "a b"]), ("tasks", ["retry", "a", "--task-node-id", "b c"]),
                                 ("tasks", ["create", "a b", "Do it"]), ("tasks", ["approve", "a", "b c", "--confirm", "b c"]),
                                 ("tasks", ["reject", "a b", "c", "--confirm", "c"]), ("analytics", ["export", "a b", "2026-01-01", "2026-01-02"]),
                                 ("integrations", ["remove", "a b", "--confirm", "a b"]), ("integrations", ["set-default", "a", "b c"])):
            with self.subTest(program=program, command=command):
                run, seen = self.local(*command, program=program)
                self.assertEqual((run.returncode, seen), (2, []), run.stdout + run.stderr)
                self.assertIn("validation_error", run.stderr)
        run, _ = self.local("retry", "one", "--task-node-id", "two", program="tasks")
        self.assertEqual((run.returncode, self.writes), (0, [("POST", "/agent-tasks/retry", {"taskId": "one", "taskNodeId": "two"})]), run.stdout + run.stderr)

    def test_a_file_key_may_have_a_written_out_dot(self):
        for key in ("reports/Quarter%2Epdf", "reports%2fQuarter.v1.pdf", "a..b.pdf"):
            with self.subTest(key):
                run, _ = self.local("context-file-delete", "agent", key, "--confirm", key, program="agents")
                self.assertEqual((run.returncode, self.writes), (0, [("DELETE", "/context/agent/agent/file/" + key, None)]), run.stdout + run.stderr)
        for key in ("%2e%2E/x", "a/.%2e/x", "a%2F..%2fx", "a/%2e"):
            with self.subTest(key):
                run, seen = self.local("context-file-delete", "agent", key, "--confirm", key, program="agents")
                self.assertEqual((run.returncode, seen), (2, []), run.stdout + run.stderr)
                self.assertIn("validation_error", run.stderr)

    def test_the_action_list_has_what_each_command_needs(self):
        """A host builds commands from the action list, so each has to be one the agent builder takes."""
        spec = importlib.util.spec_from_file_location("builder", ROOT / "beam/internal/agent-builder/scripts/beam.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        checked = 0
        for name, line in re.findall(r"^  ([a-z][a-z0-9.-]+):\n    execution: (.*)$", (ROOT / "beam/contracts/operations.yaml").read_text(), re.M):
            entry = json.loads(line)
            for command in entry["commands"]:
                if command[0] != {"literal": "agent-builder"}:
                    continue
                words = []
                for part in command[1:]:
                    if not part.get("optional"):
                        choices = entry["inputSchema"]["properties"].get(part.get("field"), {}).get("enum", ["x1"])
                        words += [part["literal"]] if "literal" in part else [part["flag"], choices[0]] if part.get("flag") else [choices[0]]
                with self.subTest(name), contextlib.redirect_stderr(io.StringIO()) as problem:
                    try:
                        args = builder.build_parser().parse_args(words)
                        builder._check_ids(args)
                        builder._check_confirmed(args)
                    except SystemExit:
                        self.fail(problem.getvalue())
                    checked += 1
        self.assertGreater(checked, 25)

    def test_a_change_that_goes_live_or_deletes_needs_its_id_again(self):
        text = self.home / "prompt.md"
        text.write_text("Do it.")
        spec = str(ROOT / "beam/internal/agent-builder/assets/example-specs/linear-blog-emailer.json")
        for expected, command in (
                ("graph", ["publish", "graph", "--agent-id", "agent"]), ("node", ["remove-node", "agent", "node"]),
                ("node", ["remove-node", "agent", "node", "--publish"]), ("trigger", ["delete-trigger", "trigger"]),
                ("trigger", ["toggle-trigger", "trigger"]), ("agent", ["delete-webhook", "agent"]),
                ("publish", ["deploy", spec, "--publish"]), ("agent", ["deploy", spec, "--agent-id", "agent", "--publish"]),
                ("agent", ["update-node-prompt", "agent", "node", str(text), "--publish"]),
                ("agent", ["update-node-params", "agent", "node", "--publish"]),
                ("agent", ["update-metadata", "agent", "--name", "x", "--publish"]),
                ("agent", ["add-node", "agent", self.file({"name": "Post", "objective": "Post it"}), "--publish"])):
            for extra in ([], ["--confirm"], ["--confirm", "yes"]):
                with self.subTest(command + extra):
                    run, seen = self.local(*command, *extra, answers={"/agent-graphs/agent": {"graph": {"id": "graph", "nodes": [{**self.STEP, "id": "node"}]}}})
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                    self.assertIn("confirmation_required", run.stdout)
                    self.assertIn("--confirm " + expected, run.stdout)

    def test_a_confirmed_change_is_made(self):
        for method, path, command in (("DELETE", "/agent-trigger/one", ["delete-trigger", "one", "--confirm", "one"]),
                                      ("PATCH", "/agent-trigger/one/toggle-deactivation", ["toggle-trigger", "one", "--confirm", "one"]),
                                      ("DELETE", "/agent/webhook", ["delete-webhook", "agent", "--confirm", "agent"])):
            with self.subTest(command):
                run, _ = self.local(*command)
                self.assertEqual((run.returncode, [w[:2] for w in self.writes]), (0, [(method, path)]), run.stdout + run.stderr)

    def test_publishing_a_graph_needs_its_id_again(self):
        """beam agents publish is the builder's publish, so it has the same questions and the same checks."""
        for args in (["graph"], ["graph", "--confirm", "graph"], ["graph", "--agent-id", "agent"], ["graph", "--agent-id", "agent", "--confirm"],
                     ["graph", "--agent-id", "agent", "--confirm", "other"], ["a/b", "--agent-id", "agent", "--confirm", "a/b"], ["graph", "--yes"]):
            with self.subTest(args):
                run, _ = self.local("publish", *args, program="agents")
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)

        run, _ = self.local("publish", "graph", "--agent-id", "agent", "--confirm", "graph", answers=self.graphs([], []), program="agents")
        self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
        self.assertIn("readiness", run.stdout)
        ready = self.graphs([], [{"id": "e", "objective": "Start", "isEntryNode": True, "childEdges": [{"id": "x", "targetAgentGraphNodeId": "n"}]}, {**self.STEP, "toolConfiguration": {"id": "t", "toolFunctionName": "Mail_Send"}, "parentEdges": [{"id": "x", "sourceAgentGraphNodeId": "e"}]}])
        run, _ = self.local("publish", "graph", "--agent-id", "agent", "--confirm", "graph", answers=ready, program="agents")
        self.assertEqual((run.returncode, [w[:2] for w in self.writes]), (0, [("PATCH", "/agent-graphs/graph/publish")]), run.stdout + run.stderr)

    def update(self, steps, integrations, stops=False, command="deploy"):
        """Dry-run an update. steps: (objective, tool, asks for approval now). One that stops gives its answer."""
        def saved(name, objective, **more):
            return {"id": name, "objective": objective, "nodeType": "executionNode", **more}
        graph = {"graph": {"nodes": [saved("e", "Start", isEntryNode=True)] + [
            saved("n%d" % i, objective, toolConfiguration={"id": "t%d" % i, "toolFunctionName": tool, "requiresConsent": asks})
            for i, (objective, tool, asks) in enumerate(steps)]}}
        spec = {"agentName": "A", "agentDescription": "d", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "k0"}]}] + [
            {"key": "k%d" % i, "name": "Step %d" % i, "objective": objective, "edges": [{"target": "k%d" % (i + 1)}] if i + 1 < len(integrations) else [],
             **(more if tool is None else {})} for i, (objective, tool, more) in enumerate(integrations)],
            "integrations": [{"node_key": "k%d" % i, "tool_function_name": tool, "tool_name": "T", **more}
                             for i, (_, tool, more) in enumerate(integrations) if tool]}
        run, _ = self.local(command, self.file(spec), "--agent-id", "agent", "--dry-run", answers={"/agent-graphs/agent": graph})
        self.assertEqual((run.returncode, self.writes), (2 if stops else 0, []), run.stdout + run.stderr)
        result = json.loads(run.stdout)
        if stops:
            return result
        self.asks = [(n.get("toolConfiguration") or {}).get("requiresConsent") for n in result["payload"]["nodes"][1:]]
        return [i.get("requires_consent") for i in result.get("integrationsToAttach", [])], json.dumps([s for s in result["steps"] if s["step"] != "changes"])

    def test_an_update_keeps_an_approval_the_spec_leaves_out(self):
        now = [("Send it", "Mail_Send", True), ("File it", "Mail_Send", False)]
        kept, steps = self.update(now, [("Send it", "Mail_Send", {}), ("File it", "Mail_Send", {})])
        self.assertEqual(kept, [True, None])
        self.assertIn('Still ask a person first: \\"Send it\\"', steps)
        self.assertEqual(self.update(now, [("Send it", "Other_Send", {"requires_consent": True})])[0], [True])
        self.assertEqual(self.update(now[:1], [("Send the reworded mail", "Mail_Send", {})])[0], [True])

    def test_a_new_step_does_not_take_over_an_approval(self):
        now = [("Send it", "Mail_Send", True)]
        kept, steps = self.update(now, [("Send it", "Mail_Send", {}), ("Send a second mail", "Mail_Send", {})])
        self.assertEqual(kept, [True, None])
        self.assertNotIn("second", steps)

    def test_an_approval_whose_step_is_not_recognised_is_named(self):
        two = [("Send invoice", "Mail_Send", True), ("Send receipt", "Mail_Send", True)]
        self.assertEqual(self.update(two, [("Email both", "Mail_Send", {})], stops=True)["setRequiresConsentOn"], ["k0"])
        kept, steps = self.update(two, [("Email both", "Mail_Send", {"requires_consent": True})])
        self.assertEqual(kept, [True])
        self.assertIn('not in the spec: \\"Send invoice\\", \\"Send receipt\\"', steps)
        now = [("Send it", "Mail_Send", True), ("File it", "Drive_Save", False)]
        for spec in ([("Mail it out", "Other_Send", {"requires_consent": False})], [("File it", "Drive_Save", {})]):
            with self.subTest(spec):
                kept, steps = self.update(now, spec)
                self.assertEqual(kept, [spec[0][2].get("requires_consent")])
                self.assertIn('not in the spec: \\"Send it\\"', steps)

    def test_an_update_stops_when_it_cannot_tell_whose_approval_it_is(self):
        """Nothing is written until the spec says for each step in doubt if it asks a person first."""
        sends = ("Send it", "Mail_Send", True)
        for now, spec in (([sends], [("Mail it out", "Other_Send")]), ([sends], [("Mail it out", None)]),
                          ([sends], [("Mail the invoice", "Mail_Send"), ("Mail the receipt", "Mail_Send")]),
                          ([sends, ("Send a copy", "Mail_Send", False)], [("Mail it out", "Mail_Send"), ("Mail a copy", "Mail_Send")]),
                          ([sends, ("Send a copy", "Mail_Send", False)], [("Mail it out", "Mail_Send")]),
                          ([sends, ("Log it", "GPTAction_Custom_Step0", False)], [("Mail it out", "Mail_Send")])):
            for command in ("deploy", "create") if spec == [("Mail it out", "Other_Send")] else ("deploy",):
                with self.subTest(spec=spec, command=command):
                    answer = self.update(now, [(*step, {}) for step in spec], stops=True, command=command)
                    self.assertIn("Send it", answer["error"])
                    for objective, _ in spec:
                        self.assertIn(objective, answer["next"])
            for says in (True, False):
                with self.subTest(spec=spec, says=says):
                    self.update(now, [(*step, {"requires_consent": says}) for step in spec])
                    self.assertEqual(self.asks, [says] * len(spec))
        self.update([sends, ("File it", "Drive_Save", False)], [("File it", "Drive_Save", {}), ("Send it", "Mail_Send", {}), ("Something new", "Other_Send", {})])

    def test_a_shared_tool_or_objective_alone_does_not_move_an_approval(self):
        """The step that asks may be the other changed one, so the update stops and names both."""
        now = [("Write it", "GPTAction_Custom_Step0", False), ("Send the offer", "Mail_Send", True)]
        for name, spec in (("moved to another tool", [("Send it by Outlook", "Outlook_Send"), ("Tell the sales lead", "Mail_Send")]),
                           ("its objective reused", [("Mail the customer", "Mail_Send"), ("Send the offer", "Chat_Post")]),
                           ("became a custom step", [("Prepare the offer", None), ("Tell the sales lead", "Mail_Send")])):
            for order in (spec, spec[::-1]):
                with self.subTest(name, order=order):
                    steps = [("Write it", None, {})] + [(*step, {}) for step in order]
                    answer = self.update(now, steps, stops=True)
                    self.assertEqual((answer["asksNow"], answer["setRequiresConsentOn"]), (["Send the offer"], ["k1", "k2"]))
                    for objective, _ in spec:
                        self.assertIn(json.dumps(objective), answer["next"])
                    kept, _ = self.update(now, steps[:1] + [(*step, {"requires_consent": step == spec[0]}) for step in order])
                    if order[0][1] and order[1][1]:
                        self.assertEqual(kept, [step == spec[0] for step in order])
                    # The step that asks has its old tool until the other one is attached, and that one goes on asking.
                    self.assertEqual(self.asks, [False] + [step == spec[0] or step == ("Send the offer", "Chat_Post") for step in order])

    def test_every_small_update_keeps_each_approval_on_its_step_or_stops(self):
        """Up to two steps become up to three. A spec doesn't say which changes led to it, so this goes through all that could have,
        up to one change more than the fewest. No approval may be lost, or be on another step, in any of them. A step that says yes or no itself is as it says."""
        path = ROOT / "beam/internal/agent-builder/scripts/beam.py"
        module = importlib.util.spec_from_file_location("beam_small_updates", path)
        beam = importlib.util.module_from_spec(module)
        module.loader.exec_module(beam)
        tools, went, stopped = ("Mail", "Chat", "File"), 0, 0
        for size, count, stated in itertools.product((1, 2), (1, 2, 3), (None, 0, 1)):
            if count == 3 and stated is not None or stated == 1 and count == 1:
                continue
            for has, asks in itertools.product(itertools.product(tools, repeat=size), itertools.product((True, False), repeat=size)):
                old = [("old%d" % i, tool) for i, tool in enumerate(has)]
                existing = {"graph": {"nodes": [{"id": o, "objective": o, "nodeType": "executionNode", "toolConfiguration": {
                    "id": o, "toolFunctionName": t, "requiresConsent": a}} for (o, t), a in zip(old, asks)]}}
                texts = itertools.permutations([o for o, _ in old] + ["new%d" % i for i in range(count)], count)
                for new, answer in itertools.product((list(zip(text, uses)) for text in texts for uses in itertools.product(tools, repeat=count)), (None,) if stated is None else (True, False)):
                    spec = {"agentName": "A", "nodes": [{"key": o, "name": "Step " + o, "objective": o, "edges": []} for o, _ in new]}
                    integrations = [{"node_key": o, "tool_function_name": t, "tool_name": t} for o, t in new]
                    if stated is not None:
                        integrations[stated]["requires_consent"] = answer
                    readings = {}
                    for was in itertools.product((None, *range(size)), repeat=count):
                        known = [i for i in was if i is not None]
                        if len(set(known)) == len(known) and all(was[new.index(step)] == i for i, step in enumerate(old) if step in new):
                            readings[was] = size - len(known) + sum(
                                1 if i is None else (step[0] != old[i][0]) + (step[1] != old[i][1]) for step, i in zip(new, was))
                    try:
                        named = beam._keep_approvals(integrations, spec, existing, beam.build_payload_update({**spec, "integrations": []}, existing, {}))
                    except beam.BeamError:
                        stopped += 1
                        self.assertGreater(min(readings.values()), 1, (old, asks, new, stated, answer))
                        continue
                    went += 1
                    got = [i.get("requires_consent", False) for i in integrations]
                    if stated is not None:
                        self.assertIs(got[stated], answer)
                        still = sum(g for i, g in enumerate(got) if i != stated or not answer)
                        self.assertGreaterEqual(still + bool(answer) + len(named["turnedOff"]) + len(named["gone"]), sum(asks), (old, asks, new, stated, answer))
                    for was, changes in readings.items():
                        if changes <= min(readings.values()) + (stated is None):
                            unsaid = [i for i in range(count) if i != stated]
                            should = [i is not None and asks[i] for i in was]
                            self.assertFalse([i for i in unsaid if should[i] and not got[i]], (old, asks, new, was, stated, answer))
                            if stated is None:
                                removed = sum(a for i, a in enumerate(asks) if i not in was)
                                self.assertLessEqual(sum(g and not s for g, s in zip(got, should)), removed, (old, asks, new, was))
        self.assertGreater(min(went, stopped), 1000)

    def test_ordinary_updates_do_not_stop(self):
        now = [("Read it", "Mail_Read", False), ("Write it", "GPTAction_Custom_Step1", False), ("Send it", "Mail_Send", True)]
        same = [("Read it", "Mail_Read"), ("Write it", None), ("Send it", "Mail_Send")]
        for name, spec in (("nothing", same), ("reworded", [*same[:2], ("Send the offer", "Mail_Send")]),
                           ("others reworded", [("Read the mail", "Mail_Read"), ("Write the offer", None), same[2]]),
                           ("all reworded", [("Read the mail", "Mail_Read"), ("Write the offer", None), ("Send the offer", "Mail_Send")]),
                           ("another one removed", [("Send it", "Mail_Send")]), ("added", [*same, ("Log it", "Mail_Send"), ("Post it", "Chat_Post")]),
                           ("added and removed", [("Log it", "Chat_Post"), same[1], same[2]])):
            with self.subTest(name):
                self.update(now, [(*step, {}) for step in spec])
                self.assertEqual(self.asks, [step[1] == "Mail_Send" and step[0] != "Log it" for step in spec])
        other = [*[(*step, {}) for step in same[:2]], ("Send it", "Outlook_Send", {})]
        self.assertEqual(self.update(now, other, stops=True)["setRequiresConsentOn"], ["k2"])
        self.update(now, [*other[:2], ("Send it", "Outlook_Send", {"requires_consent": True})])
        self.assertEqual(self.asks, [False, False, True])

    def test_an_objective_with_a_semicolon_is_still_one_step(self):
        answer = self.update([("Send it; then wait", "Mail_Send", True)], [("Mail it; wait", "Other_Send", {})], stops=True)
        self.assertIn('"Send it; then wait". In the spec', answer["error"])
        self.assertEqual(answer["asksNow"], ["Send it; then wait"])

    def test_a_step_that_the_update_reuses_keeps_its_approval(self):
        """Its objective and tool are both new, but Beam still has it as the same step."""
        now = [("Review invoice", "GPTAction_Custom_Step0", True)]
        self.assertIn("the tool is new on the step", self.update(now, [("Inspect invoice", "Mail_Send", {})], stops=True)["error"])
        kept, steps = self.update(now, [("Inspect invoice", "Mail_Send", {"requires_consent": True})])
        self.assertEqual((kept, self.asks), ([True], [True]))
        self.assertIn('Ask a person first: \\"Inspect invoice\\"', steps)
        self.assertNotIn("not in the spec", steps)
        self.update(now, [("Inspect invoice", None, {"requires_consent": False})])
        self.assertEqual(self.asks, [False])

    def test_an_approval_does_not_spread(self):
        """Two steps of one name, one with an approval: deploy doesn't choose. With names of their own, each keeps its own."""
        now = [("Send it", "Mail_Send", False), ("Send it ", "Sms_Send", True)]
        for order in (now, now[::-1]):
            self.update(order, [("Send it", "Mail_Send", {})], stops=True)
        now = [("Send it", "Mail_Send", False), ("Text it", "Sms_Send", True)]
        for order in (now, now[::-1]):
            kept, steps = self.update(order, [("Send it", "Mail_Send", {})])
            self.assertEqual(kept, [None])
            self.assertIn('not in the spec: \\"Text it\\"', steps)

    def test_a_step_without_an_integration_can_ask(self):
        spec = {"agentName": "A", "agentDescription": "d", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "k"}]},
            {"key": "k", "name": "Send", "objective": "Send it", "edges": [], "requires_consent": True}]}
        run, _ = self.local("deploy", self.file(spec), "--dry-run")
        self.assertIs(json.loads(run.stdout)["payload"]["nodes"][1]["toolConfiguration"]["requiresConsent"], True)
        spec["integrations"] = [{"node_key": "k", "tool_function_name": "Mail_Send", "tool_name": "T"}]
        run, _ = self.local("deploy", self.file(spec), "--dry-run")
        self.assertIs(json.loads(run.stdout)["integrationsToAttach"][0]["requires_consent"], True)
        for change in ({"requires_consent": "yes"}, {"requires_consent": False}, {"node_type": "exitNode"}):
            with self.subTest(change):
                wrong = {**spec, "nodes": [spec["nodes"][0], {**spec["nodes"][1], **change}], "integrations": [{**spec["integrations"][0], "requires_consent": True}]}
                run, seen = self.local("deploy", self.file(wrong))
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)

    def test_objectives_that_differ_in_a_space(self):
        """Fine for steps that nothing is attached to: deploy doesn't have to find them again."""
        spec = {"agentName": "A", "agentDescription": "d", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "a"}, {"target": "b"}]},
            {"key": "a", "name": "First", "objective": "Check input", "edges": []}, {"key": "b", "name": "Second", "objective": "Check input ", "edges": []}]}
        for integrations, expected in (([], 0), ([{"node_key": "a", "tool_function_name": "Mail_Send", "tool_name": "T"}], 2)):
            with self.subTest(integrations):
                run, _ = self.local("deploy", self.file({**spec, "integrations": integrations}), "--dry-run")
                self.assertEqual(run.returncode, expected, run.stdout + run.stderr)

    def test_a_link_goes_to_the_step_it_names(self):
        """Two objectives that differ in a space are two steps, also when deploy looks the saved ones up again."""
        def step(key, objective, **more):
            return {"key": key, "name": "Step " + key, "objective": objective, "edges": [], **more}
        out = {"output_params": [{"name": "summary", "type": "string"}]}
        spec = {"agentName": "A", "agentDescription": "d", "integrations": [{"node_key": "m", "tool_function_name": "Mail_Send", "tool_name": "T"}], "nodes": [
            step("entry", "Start", is_entry=True), step("a", "Summarise", **out), step("b", "Summarise ", **out), step("m", "Mail it"),
            step("z", "Finish", input_params=[{"name": "x", "fill_type": "linked", "linked_node": "b", "linked_param": "summary", "type": "string"}])]}
        spec["nodes"][0]["edges"] = [{"target": key} for key in "abmz"]
        def saved(index):
            node = {**self.writes[0][2]["nodes"][index], "id": "n%d" % index}
            for _, path, body in self.writes:
                if path == "/agent-graphs/update-node" and body["node"]["id"] == node["id"]:
                    node.update(body["node"])
            for output in (node.get("toolConfiguration") or {}).get("outputParams") or []:
                output["id"] = "output-of-n%d" % index
            return node
        for order in ("ab", "ba"):
            with self.subTest(order):
                spec["nodes"][1:3] = sorted(spec["nodes"][1:3], key=lambda n: order.index(n["key"]))
                run, _ = self.local("deploy", self.file(spec), answers={
                    "/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"},
                    "/agent-graphs/agent/nodes/lite": lambda: {"graphId": "graph", "nodes": [saved(i) for i in range(5)]},
                    **{"/agent-graphs/agent/nodes/n%d" % i: lambda i=i: saved(i) for i in range(5)}})
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(saved(4)["toolConfiguration"]["inputParams"][0]["linkParamOutputId"], "output-of-n%d" % (1 + order.index("b")))

    def test_a_new_step_that_cannot_ask_or_says_two_things_is_not_added(self):
        for node, integration in (({"requires_consent": True}, {"requires_consent": False}), ({"requires_consent": False}, {"requires_consent": True}),
                                  ({"requires_consent": True, "node_type": "conditionNode"}, None), ({"requires_consent": False, "node_type": "conditionNode"}, None),
                                  ({"requires_consent": "yes"}, None)):
            with self.subTest(node=node, integration=integration):
                more = ["--integration-file", self.file({"tool_function_name": "Mail_Send", "tool_name": "T", **integration}, "tool.json")] if integration else []
                run, _ = self.local("add-node", "agent", self.file({"key": "k", "name": "Send", "objective": "Send it", **node}), *more, answers={
                    "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": []}}})
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                self.assertIn("Nothing was changed", run.stdout)

    def test_a_confirm_without_its_id_says_what_is_missing(self):
        for program, *command in (("tasks", "approve", "task", "one"), ("tasks", "reject", "task", "one"), ("agents", "delete", "one"), ("integrations", "remove", "one")):
            with self.subTest(command=command, program=program):
                run, _ = self.local(*command, "--confirm", program=program)
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                self.assertIn("--confirm one", run.stdout + run.stderr)

    def test_a_step_without_its_integration(self):
        """The update reuses a step that still does something, with its approval. A step that ends the flow has none."""
        graph = {"graph": {"nodes": [{"id": "n", "objective": "Send it", "nodeType": "executionNode",
                                      "toolConfiguration": {"id": "t", "toolFunctionName": "Mail_Send", "requiresConsent": True}}]}}
        for kind, objective, tool, warned in (("executionNode", "Send it", "Mail_Send", False), ("exitNode", "Send it", "Mail_Send", True),
                                              ("executionNode", "Send it now", "GPTAction_Custom_Send", False)):
            with self.subTest(kind=kind, objective=objective):
                graph["graph"]["nodes"][0]["toolConfiguration"]["toolFunctionName"] = tool
                spec = {"agentName": "A", "agentDescription": "d", "nodes": [
                    {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "k"}]},
                    {"key": "k", "name": "Send", "objective": objective, "node_type": kind, "edges": []}]}
                run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", "--dry-run", answers={"/agent-graphs/agent": graph})
                result = json.loads(run.stdout)
                self.assertEqual((result["payload"]["nodes"][1].get("toolConfiguration") or {}).get("requiresConsent"), None if warned else True)
                self.assertEqual("not in the spec" in json.dumps(result["steps"]), warned)

    def test_a_space_after_an_objective_does_not_stop_an_update_halfway(self):
        tool = {"id": "t", "toolFunctionName": "Mail_Send", "requiresConsent": True, "inputParams": []}
        node = {"id": "n", "objective": "Send it", "nodeType": "executionNode", "toolConfiguration": tool}
        spec = {"agentName": "A", "agentDescription": "d", "integrations": [{"node_key": "k", "tool_function_name": "Mail_Send", "tool_name": "T"}], "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "k"}]},
            {"key": "k", "name": "Send", "objective": "Send it ", "edges": []}]}
        run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", answers={
            "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"nodes": [node]}},
            "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": [node]}, "/agent-graphs/agent/nodes/n": node})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIs(self.writes[-1][2]["node"]["toolConfiguration"]["requiresConsent"], True)

    def test_a_reused_step_that_lost_its_approval_is_not_published(self):
        tool = {"id": "t", "toolFunctionName": "GPTAction_Custom_Send", "requiresConsent": True, "inputParams": []}
        node = {"id": "n", "objective": "Send it", "nodeType": "executionNode", "toolConfiguration": tool}
        spec = {"agentName": "A", "agentDescription": "d", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "k"}]},
            {"key": "k", "name": "Send", "objective": "Send it now", "edges": []}]}
        for saved in (True, False):
            with self.subTest(saved=saved):
                run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", *([] if saved else ["--publish", "--confirm", "agent"]), answers={
                    "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"nodes": [node]}},
                    "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": [node]},
                    "/agent-graphs/agent/nodes/n": {**node, "toolConfiguration": {**tool, "requiresConsent": saved}}})
                self.assertEqual(run.returncode, 0 if saved else 2, run.stdout + run.stderr)
                self.assertEqual([w[0] for w in self.writes], ["PUT"])
                self.assertIs(self.writes[0][2]["nodes"][1]["toolConfiguration"]["requiresConsent"], True)

    def test_two_steps_of_one_name(self):
        now = [("Send it", "Mail_Send", True), ("Send it ", "Sms_Send", True)]
        for order in (now, now[::-1]):
            for steps in ([("Send it", "Mail_Send", {})], [("Send it", "Slack_Send", {}), ("Mail it", "Mail_Send", {})]):
                self.update(order, steps, stops=True)
        spec = {"agentName": "A", "agentDescription": "d", "integrations": [{"node_key": "b", "tool_function_name": "Mail_Send", "tool_name": "T"}], "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "a"}, {"target": "b"}]},
            {"key": "a", "name": "First", "objective": "", "edges": []}, {"key": "b", "name": "Send", "objective": " ", "edges": []}]}
        for blank, objective in (("", " "), ("First", "Start")):
            spec["nodes"][1]["objective"], spec["nodes"][2]["objective"] = blank, objective
            run, seen = self.local("deploy", self.file(spec))
            self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)

    def test_reused_steps_that_cannot_be_told_apart_are_not_written(self):
        """A reused step keeps its objective, so two objectives in the spec can still be one in Beam."""
        def saved(name, objective, tool, **more):
            return {"id": name, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {"id": "t" + name, "toolFunctionName": tool, "requiresConsent": True}, **more}
        nodes = [saved("a", "Send invoice", "GPTAction_Custom_Send"), saved("b", "Send invoice ", "GPTAction_Custom_Text")]
        spec = {"agentName": "A", "agentDescription": "d", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "a"}, {"target": "b"}]},
            {"key": "a", "name": "Send", "objective": "Mail it", "edges": []}, {"key": "b", "name": "Text", "objective": "Text it", "edges": []}]}
        run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", "--publish", "--confirm", "agent", answers={"/agent-graphs/agent": {"graph": {"nodes": nodes}}})
        self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
        self.assertIn("same objective", run.stdout)

    def test_a_kept_approval_cannot_be_in_a_parallel_loop(self):
        spec = {"agentName": "A", "agentDescription": "d", "integrations": [{"node_key": "send", "tool_function_name": "Mail_Send", "tool_name": "T"}], "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "loop"}]},
            {"key": "loop", "name": "Loop", "objective": "Repeat", "node_type": "loopingNode", "node_configurations": {"iterationCount": 2, "maxConcurrency": 3}, "edges": []},
            {"key": "send", "name": "Send", "objective": "Send it", "parent": "loop", "edges": []}]}
        for asks, integrations, expected in ((True, spec["integrations"], 2), (False, spec["integrations"], 0), (True, [], 2)):
            with self.subTest(asks=asks, integrations=integrations):
                spec["integrations"] = integrations
                graph = {"graph": {"nodes": [{"id": "n", "objective": "Send it", "nodeType": "executionNode",
                                              "toolConfiguration": {"id": "t", "toolFunctionName": "Mail_Send", "requiresConsent": asks}}]}}
                run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", "--dry-run", answers={"/agent-graphs/agent": graph})
                self.assertEqual((run.returncode, self.writes), (expected, []), run.stdout + run.stderr)

    def test_an_update_that_turns_an_approval_off_says_so(self):
        now = [("Send it", "Mail_Send", True)]
        kept, steps = self.update(now, [("Send it", "Mail_Send", {"requires_consent": False})])
        self.assertEqual(kept, [False])
        self.assertIn('No longer ask a person first: \\"Send it\\"', steps)
        self.assertNotIn("set requires_consent", steps)

    def test_a_step_change_keeps_an_approval_the_file_leaves_out(self):
        for more, expected in (({}, True), ({"requiresConsent": None}, True), ({"requiresConsent": False}, False)):
            tool = {"toolFunctionName": "Mail_Send", "toolName": "Mail", "inputParams": [], **more}
            for command in (["attach-tool", "agent", "graph", "node", self.file(tool, "tool.json")],
                            ["update-node", "agent", "graph", self.file({"id": "node", "objective": "o", "toolConfiguration": tool})]):
                for kept_by_beam in (True, False):
                    with self.subTest(command=command[0], more=more, kept_by_beam=kept_by_beam):
                        def saved():
                            wrote = [w[2]["node"] for w in self.writes if w[1] == "/agent-graphs/update-node"]
                            return wrote[-1] if wrote and kept_by_beam else {"id": "node", "toolConfiguration": {"toolFunctionName": "Mail_Send", "requiresConsent": not wrote or not expected}}
                        run, _ = self.local(*command, answers={"/agent-graphs/agent/nodes/node": saved, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": []}})
                        self.assertIs(self.writes[0][2]["node"]["toolConfiguration"].get("requiresConsent"), expected)
                        self.assertEqual(run.returncode, 0 if kept_by_beam else 2, run.stdout + run.stderr)
                        if kept_by_beam:
                            self.assertIs(json.loads(run.stdout)["requiresConsent"], expected)

    def spec(self, *steps, integrations=(), **entry):
        """A spec with an entry that leads to the first step, and each step to the next. steps: (key, name, objective, more)."""
        nodes = [{"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": steps[0][0]}], **entry}]
        for i, (key, name, objective, more) in enumerate(steps):
            nodes.append({"key": key, "name": name, "objective": objective, "edges": [{"target": steps[i + 1][0]}] if i + 1 < len(steps) else [], **more})
        return {"agentName": "A", "agentDescription": "d", "nodes": nodes, "integrations": list(integrations)}

    def test_a_new_step_never_changes_an_old_one(self):
        """The new step is found again by its objective. With one that a step already has, its tool would go to that step."""
        old = {"id": "old", "objective": "Send it ", "nodeType": "executionNode", "toolConfiguration": {"id": "t", "toolFunctionName": "Mail_Send", "requiresConsent": True}}
        tool = self.file({"tool_function_name": "Chat_Post", "tool_name": "T"}, "tool.json")
        graph = {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": [old]}}
        for objective, more in itertools.product(("Send it", "Send it ", " ", None), ([], ["--integration-file", tool])):
            with self.subTest(objective=objective, more=more):
                node = {"name": "Post", **({} if objective is None else {"objective": objective})}
                run, _ = self.local("add-node", "agent", self.file(node), *more, answers={"/agent-graphs/agent": graph})
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                self.assertIn("Nothing was changed", run.stdout)
        for name, listed in (("missing", [old]), ("twice", [old, {"id": "a", "objective": "Post it"}, {"id": "b", "objective": "Post it"}]),
                             ("only an old one", [{**old, "objective": "Post it"}])):
            with self.subTest(name):
                run, _ = self.local("add-node", "agent", self.file({"name": "Post", "objective": "Post it"}), "--integration-file", tool, answers={
                    "/agent-graphs/agent": graph, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": listed}, "/agent-graphs/agent/nodes/old": old})
                self.assertEqual([w[0] for w in self.writes], ["PUT"], run.stdout + run.stderr)
                answer = json.loads(run.stdout)
                self.assertEqual((run.returncode, answer["agentId"], answer["graphId"]), (1, "agent", "graph"))

    def test_a_new_step_is_saved_with_its_tool_and_approval(self):
        old = {"id": "old", "objective": "Send it", "nodeType": "executionNode", "toolConfiguration": {"id": "t", "toolFunctionName": "Mail_Send", "requiresConsent": True}}
        for lost in (False, True):
            def new():
                wrote = [w[2]["node"] for w in self.writes if w[1] == "/agent-graphs/update-node"]
                return {**(wrote[-1] if wrote and not lost else self.writes[0][2]["nodes"][-1]), "id": "new"}
            with self.subTest(lost=lost):
                run, _ = self.local("add-node", "agent", self.file({"name": "Post", "objective": "Post it"}), "--integration-file",
                                    self.file({"tool_function_name": "Chat_Post", "tool_name": "T", "requires_consent": True}, "tool.json"), answers={
                    "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"nodes": [old]}},
                    "/agent-graphs/agent/nodes/lite": lambda: {"graphId": "graph", "nodes": [old, new()] if self.writes else [old]},
                    "/agent-graphs/agent/nodes/old": old, "/agent-graphs/agent/nodes/new": new})
                self.assertEqual(run.returncode, 2 if lost else 0, run.stdout + run.stderr)
                self.assertEqual([w[2]["node"]["id"] for w in self.writes[1:]], ["new"])
                self.assertEqual(json.loads(run.stdout).get("nodeId" if lost else "newNodeId"), "new")

    def test_a_step_is_not_joined_to_one_that_does_not_exist(self):
        nodes = [{"id": "a", "objective": "A", "childEdges": [{"sourceAgentGraphNodeId": "a", "targetAgentGraphNodeId": "b"}]},
                 {"id": "b", "objective": "B", "parentEdges": [{"sourceAgentGraphNodeId": "a", "targetAgentGraphNodeId": "b"}]}]
        new = self.file({"name": "Post", "objective": "Post it"})
        for command in (["add-node", "agent", new, "--source-node-id", "gone"], ["add-node", "agent", new, "--target-node-id", "gone"],
                        ["remove-node", "agent", "b", "--rewire-to", "gone", "--confirm", "b"], ["remove-node", "agent", "b", "--rewire-to", "b", "--confirm", "b"]):
            with self.subTest(command):
                run, _ = self.local(*command, answers={"/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"nodes": nodes}}})
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)

    def test_an_integration_needs_one_step_of_its_own(self):
        """One without a step was skipped and counted as attached. Of two for one step, the last to arrive stayed."""
        good = {"node_key": "a", "tool_function_name": "Mail_Send", "tool_name": "T"}
        steps = (("a", "Send", "Send it", {}), ("wait", "Wait", "Wait a day", {"node_type": "waitingNode"}), ("end", "End", "End it", {"node_type": "exitNode"}))
        for name, integrations in (("unknown", [{**good, "node_key": "gone"}]), ("none", [{k: v for k, v in good.items() if k != "node_key"}]), ("empty", [good, None]),
                                   ("twice", [{**good, "requires_consent": True}, {**good, "tool_function_name": "Slack_Post", "requires_consent": False}]),
                                   ("entry", [{**good, "node_key": "entry"}]), ("wait", [{**good, "node_key": "wait"}]), ("end", [{**good, "node_key": "end"}]),
                                   ("no tool", [{"node_key": "a", "tool_name": "T"}]), ("no tool name", [{"node_key": "a", "tool_function_name": "Mail_Send"}])):
            for command in (["deploy"], ["deploy", "--agent-id", "agent", "--publish", "--confirm", "agent"], ["create"], ["deploy", "--dry-run"]):
                with self.subTest(name, command=command):
                    run, _ = self.local(command[0], self.file(self.spec(*steps, integrations=integrations)), *command[1:], answers={"/agent-graphs/agent": {"graph": {"nodes": []}}})
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                    self.assertIn("validation_error", run.stdout)

    def test_a_tool_whose_step_cannot_be_found_stops_before_publishing(self):
        run, _ = self.local("deploy", self.file(self.spec(("a", "Send", "Send it", {}), integrations=[{"node_key": "a", "tool_function_name": "Mail_Send", "tool_name": "T"}])),
                            "--publish", "--confirm", "publish", answers={"/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"},
                                                                          "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": [{"id": "x", "objective": "Something else"}]}})
        self.assertEqual([w[1] for w in self.writes], ["/agent-graphs/complete"], run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertEqual((run.returncode, answer["agentId"], answer["graphId"]), (1, "agent", "graph"))

    def test_an_update_gives_each_saved_step_to_one_step(self):
        def saved(name, objective, kind="executionNode", tool=None):
            return {"id": name, "objective": objective, "nodeType": kind, **({"toolConfiguration": {"id": "t" + name, "toolFunctionName": tool, "requiresConsent": False}} if tool else {})}
        rule = {"node_type": "conditionNode"}
        for name, nodes, steps, ids in (
                ("name and objective", [saved("old", "Old name", tool="GPTAction_Custom_Send")], [("s", "Send", "Send mail", {}), ("n", "New", "Old name", {})], None),
                ("the other way round", [saved("old", "Old name", tool="GPTAction_Custom_Send")], [("n", "New", "Old name", {}), ("s", "Send", "Send mail", {})], None),
                ("step and end", [saved("old", "Old name", tool="GPTAction_Custom_Send")], [("s", "Send", "Send mail", {}), ("n", "New", "Old name", {"node_type": "exitNode"})], None),
                ("swapped objectives", [saved("a", "A", tool="GPTAction_Custom_One"), saved("b", "B", tool="GPTAction_Custom_Two")], [("o", "One", "B", {}), ("t", "Two", "A", {})], ["a", "b"]),
                ("conditions", [saved("c", "Is it new?", "conditionNode"), saved("d", "Is it paid?", "conditionNode")],
                 [("x", "New", "Is it late?", rule), ("y", "Paid", "Is it new?", rule)], ["d", "c"]),
                ("a condition too many", [saved("c", "Is it new?", "conditionNode")], [("x", "New", "Is it late?", rule), ("y", "Paid", "Is it new?", rule)], [None, "c"])):
            for command in ("deploy", "create"):
                with self.subTest(name, command=command):
                    run, _ = self.local(command, self.file(self.spec(*steps)), "--agent-id", "agent", "--dry-run", answers={
                        "/agent-graphs/agent": {"graph": {"nodes": [{"id": "e", "objective": "Start", "isEntryNode": True}, *nodes]}}})
                    self.assertEqual((run.returncode, self.writes), (0 if ids else 2, []), run.stdout + run.stderr)
                    if ids is None:
                        self.assertIn("Nothing was changed", run.stdout)
                        continue
                    got = [n["id"] for n in json.loads(run.stdout)["payload"]["nodes"][1:]]
                    self.assertEqual(len(set(got)), len(got))
                    self.assertEqual([i if i in "abcd" else None for i in got], ids)

    def test_an_mcp_attachment_needs_real_ids(self):
        good = {"integrationId": "one", "tools": [{"toolId": "read", "isActive": True}]}
        for wrong in ({"integrationId": "a/b"}, {"integrationId": 7}, {"integrationProviderId": "a b"}, {"tools": [{"toolId": "a\nb"}]}, {"tools": [{"toolId": 7}]}, {"tools": ["read"]}, {"tools": {}}):
            with self.subTest(wrong):
                run, seen = self.local("attach-mcp-tools", "agent", "node", self.file([{**good, **wrong}]))
                self.assertEqual((run.returncode, seen), (2, []), run.stdout + run.stderr)
                self.assertIn("validation_error", run.stdout)

    def test_an_approval_is_not_lost_to_a_step_that_says_no(self):
        """A step with requires_consent false can't be the one that asks now. Its own no says nothing about the others."""
        now = [("Post the offer", "Chat_Post", True), ("Post in the log", "Chat_Post", False), ("Book a call", "Cal_Book", False)]
        answer = self.update(now, [("Send the offer", "Cal_Book", {}), ("Write in the log", "Chat_Post", {"requires_consent": False})], stops=True)
        self.assertEqual((answer["asksNow"], answer["setRequiresConsentOn"]), (["Post the offer"], ["k0"]))
        for spec in ([("Write in the log", "Chat_Post", {"requires_consent": False})], [("Post in the log", "Chat_Post", {"requires_consent": False})],
                     [("Write in the log", "Chat_Post", {"requires_consent": False}), ("Post in the log", "Chat_Post", {})]):
            with self.subTest(spec=spec):
                _, steps = self.update(now[:2], spec)
                self.assertRegex(steps, 'not in the spec: .*"Post the offer|No longer ask a person first: .*"Write in the log')

    def test_a_step_without_a_tool_or_that_now_waits_does_not_break_an_update(self):
        spec = self.spec(("k", "Send", "Send it", {}))
        for kind, tool in (("executionNode", None), ("waitingNode", {"id": "t", "toolFunctionName": "GPTAction_Custom_Send", "requiresConsent": True})):
            node = {"id": "n", "objective": "Send it", "nodeType": "executionNode", **({"toolConfiguration": tool} if tool else {})}
            spec["nodes"][1]["node_type"] = kind
            for command in ("deploy", "create"):
                with self.subTest(kind=kind, command=command):
                    run, _ = self.local(command, self.file(spec), "--agent-id", "agent", "--dry-run", answers={"/agent-graphs/agent": {"graph": {"nodes": [node]}}})
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    result = json.loads(run.stdout)
                    self.assertIs((result["payload"]["nodes"][1].get("toolConfiguration") or {}).get("requiresConsent"), tool and True)
                    self.assertEqual("Still ask a person first" in json.dumps(result["steps"]), bool(tool))

    STEP = {"id": "n", "objective": "Send it", "nodeType": "executionNode",
            "toolConfiguration": {"id": "t", "toolFunctionName": "GPTAction_Custom_Send", "requiresConsent": False, "inputParams": [], "outputParams": []}}

    def saved_agent(self, **more):
        step = self.STEP
        return {"/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": [step]}},
                "/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"}, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": [step]},
                "/agent-graphs/agent/nodes/n": step, **more}

    def test_a_change_without_an_answer_is_unknown(self):
        """Beam can have made it. So no command may say that it wasn't, or ask to try again."""
        prompt = self.home / "prompt.md"
        prompt.write_text("Do it.")
        spec, params = self.file(self.spec(("k", "Send", "Send it", {})), "spec.json"), self.file([], "params.json")
        tool = self.file({"toolFunctionName": "Mail_Send", "toolName": "T"}, "tool.json")
        for path, command in (("/agent-graphs/complete", ["deploy", spec]), ("/agent-graphs/complete", ["create", spec]), ("/agent-graphs/agent", ["deploy", spec, "--agent-id", "agent"]),
                              ("/agent-graphs/update-node", ["attach-tool", "agent", "graph", "n", tool]), ("/agent-graphs/update-node", ["update-node-prompt", "agent", "n", str(prompt)]),
                              ("/agent-graphs/agent/nodes/n/input-output-params", ["update-node-params", "agent", "n", "--input-params-file", params]),
                              ("/agent-trigger/one", ["delete-trigger", "one", "--confirm", "one"]), ("/agent-trigger/one/toggle-deactivation", ["toggle-trigger", "one", "--confirm", "one"]),
                              ("/agent/webhook", ["delete-webhook", "agent", "--confirm", "agent"]), ("/agents/agent/test-mode/stop", ["test-mode-stop", "agent"])):
            for name, kind in (("dropped", {"drop": [path]}), ("gateway", {"status": [(path, 502, "bad gateway", 2 if path == "/agent-graphs/agent" else 1)]}),
                               ("a page", {"status": [(path, 200, "<html>Sign in</html>", 2 if path == "/agent-graphs/agent" else 1)]})):
                with self.subTest(command=command[0], name=name):
                    run = self.answering(answers=self.saved_agent(**{"/agents/agent/test-mode/status": {"isTestModeEnabled": True, "currentTestRuns": 0, "maxTestRuns": 2}}), **kind)(*command)
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, answer.get("outcome"), len(self.writes)), (5, "unknown", 1), run.stdout + run.stderr)
                    self.assertIn("beam ", answer["next"])
                    self.assertNotRegex(run.stdout + run.stderr, r"(?i)\bretry\b|try again|nothing was|not published|not deleted")
                    if "trigger" not in command[0] and command[-1] != spec:
                        self.assertEqual(answer["agentId"], "agent")

    def test_a_failure_after_a_change_keeps_what_was_saved(self):
        """Without the ids and that it is live, the same command again makes a second agent."""
        spec = self.file(self.spec(("k", "Send", "Send it", {})), "spec.json")
        lite = "/agent-graphs/agent/nodes/lite"
        run = self.answering(status=[(lite, 400, "{}", 1)], answers=self.saved_agent())("deploy", spec)
        answer = json.loads(run.stdout)
        self.assertEqual((run.returncode, answer["saved"], answer["published"], answer["agentId"], answer["graphId"]), (5, True, False, "agent", "graph"))
        self.assertIn("--agent-id agent", answer["next"])
        self.assertNotRegex(run.stdout, r"(?i)\bretry\b")
        for command in (["deploy", spec], ["update-node-consent", "agent", "n", "false"]):
            with self.subTest(command):  # the last read only: the change itself went well
                counts = {"deploy": 2, "update-node-consent": 2}
                run = self.answering(status=[(lite, 400, "{}", counts[command[0]])], answers=self.saved_agent())(*command)
                answer = json.loads(run.stdout)
                self.assertEqual((run.returncode, answer["agentId"], answer["graphId"], answer["readiness"]["ready"]), (0, "agent", "graph", False), run.stdout)
                self.assertIn("readiness agent", answer["readiness"]["next"])
        trigger = self.file({"agentId": "11111111-1111-4111-8111-111111111111", "agentGraphNodeId": "22222222-2222-4222-8222-222222222222", "title": "t", "prompt": "p",
                             "userDefinedFrequency": "week", "userDefinedFrequencyValue": 1, "userDefinedFrequencyDateTime": "2027-01-01T00:00:00Z", "timezone": "UTC",
                             "configuration": {"beamAction": "Timer", "integrationIdentifier": "timer", "hasAttachment": False, "shouldTriggerOnReply": False}}, "trigger.json")
        run = self.answering(status=[("/agent-trigger/11111111-1111-4111-8111-111111111111", 500, "{}", 1)], answers={"/agent-trigger": {"id": "tr"}})(
            "create-trigger", trigger, "--confirm", "11111111-1111-4111-8111-111111111111")
        answer = json.loads(run.stdout)
        self.assertEqual((run.returncode, answer["saved"], answer["triggerId"]), (5, True, "tr"), run.stdout + run.stderr)

    def test_a_change_that_beam_refuses_or_never_got_was_not_made(self):
        run = self.answering(status=[("/agent-trigger/one", 400, '{"message":"It is locked"}', 1)])("delete-trigger", "one", "--confirm", "one")
        answer = json.loads(run.stdout)
        self.assertEqual((run.returncode, "outcome" in answer, "saved" in answer), (5, False, False))
        self.assertIn("It is locked", answer["error"])
        run = self.beam("test-mode-stop", "agent", BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL="http://127.0.0.1:9", BEAM_LOCAL_DEV="1")
        self.assertEqual((run.returncode, "outcome" in json.loads(run.stdout)), (5, False), run.stdout)

    def test_an_answer_without_steps_is_not_an_empty_agent(self):
        """The whole graph is sent back with the change in it, so without its steps they would all be gone."""
        new, spec = self.file({"name": "Post", "objective": "Post it"}), self.file(self.spec(("k", "Send", "Send it", {})), "spec.json")
        for body in ("", "{}", "<html></html>", '{"graph":{}}', '{"graph":{"nodes":{}}}', "[]"):
            for command in (["add-node", "agent", new], ["remove-node", "agent", "n", "--confirm", "n"], ["update-metadata", "agent", "--description", "x"],
                            ["deploy", spec, "--agent-id", "agent"], ["create", spec, "--agent-id", "agent"]):
                with self.subTest(body=body, command=command[0]):
                    run = self.answering(status=[("/agent-graphs/agent", 200, body, 1)])(*command)
                    self.assertEqual(self.writes, [], run.stdout)
                    self.assertEqual((run.returncode, json.loads(run.stdout)["ok"]), (5, False), run.stdout)

    def test_a_test_run_without_an_answer_is_not_called_not_started(self):
        path = ROOT / "beam/internal/agent-builder/scripts/beam.py"
        module = importlib.util.spec_from_file_location("beam_runs", path)
        beam = importlib.util.module_from_spec(module)
        module.loader.exec_module(beam)
        beam._connection_context, beam._require_test_connections = (lambda *a: ({"test": {}}, None, {})), lambda *a: None
        def post(path, body):
            if body["taskQuery"] == "two":
                raise beam.BeamError("lost", code="network_error", extra={"outcome": "unknown"})
            return {"id": body["taskQuery"]}
        with self.assertRaises(beam.BeamError) as stopped:
            beam._start_test_tasks(type("A", (), {"post": staticmethod(post)}), "agent", ["one", "two", "three"], lambda i, t: t["id"], "started", ["one", "two", "three"])
        self.assertEqual({k: stopped.exception.extra[k] for k in ("started", "unknown", "notStarted")}, {"started": ["one"], "unknown": "two", "notStarted": ["three"]})

    TIMER = {"agentId": "11111111-1111-4111-8111-111111111111", "agentGraphNodeId": "22222222-2222-4222-8222-222222222222", "title": "Daily", "prompt": "p",
             "userDefinedFrequency": "week", "userDefinedFrequencyValue": 1, "userDefinedFrequencyDateTime": "2027-01-01T00:00:00Z", "timezone": "UTC",
             "configuration": {"beamAction": "Timer", "integrationIdentifier": "timer", "hasAttachment": False, "shouldTriggerOnReply": False}}

    def test_a_trigger_or_webhook_needs_a_yes(self):
        """Each of them can make the agent start runs by itself."""
        agent, trigger = self.TIMER["agentId"], self.file(self.TIMER)
        for expected, write, command in ((agent, ("POST", "/agent-trigger"), ["create-trigger", trigger]), ("one", ("PATCH", "/agent-trigger/one"), ["update-trigger", "one", trigger]),
                                         ("agent", ("POST", "/agent/webhook"), ["create-webhook", "agent"])):
            for extra in ([], ["--confirm"], ["--confirm", "yes"]):
                with self.subTest(command[0], extra=extra):
                    run, _ = self.local(*command, *extra)
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                    self.assertEqual(json.loads(run.stdout)["code"], "confirmation_required")
                    self.assertIn("--confirm " + expected, run.stdout)
            run, _ = self.local(*command, "--confirm", expected)
            self.assertEqual((run.returncode, [w[:2] for w in self.writes]), (0, [write]), run.stdout + run.stderr)

    def graphs(self, live, draft, **more):
        """Answers for an agent with a live graph and a draft. Each is a list of steps."""
        return {"/agent-graphs/history/agent": {"graphs": [{"id": "live", "isActive": True}, {"id": "graph", "isDraft": True}]},
                "/agent-graphs/agent": lambda path: {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "live", "nodes": live} if "graphId=live" in path else {"id": "graph", "nodes": draft}},
                "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": draft}, **{"/agent-graphs/agent/nodes/" + n["id"]: n for n in draft}, **more}

    def test_publishing_names_every_step_that_goes_live(self):
        def step(name, objective, prompt, asks=False):
            return {"id": name, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {"id": "t" + name, "toolFunctionName": "Mail_Send", "requiresConsent": asks, "prompt": prompt}}
        live = [step("a", "Write it", "old"), step("b", "Send it", "p", True), step("c", "Log it", "p"), step("d", "Same", "p")]
        draft = [step("a2", "Write it", "old"), step("b2", "Send it", "p"), step("d2", "Same", "p"), step("e2", "Post it", "p")]
        text = self.home / "prompt.md"
        text.write_text("Do it.")
        answers = self.graphs(live, draft)
        for command, target in ((["update-node-prompt", "agent", "a2", str(text), "--publish"], "agent"), (["update-node-params", "agent", "a2", "--publish"], "agent"),
                                (["publish", "graph", "--agent-id", "agent"], "graph")):
            with self.subTest(command[0]):
                run, _ = self.local(*command, answers=answers)
                answer = json.loads(run.stdout)
                self.assertEqual((run.returncode, self.writes, answer["code"]), (2, [], "confirmation_required"))
                self.assertEqual(answer["alsoLive"], ["Send it (no longer asks a person first)", "Post it (new)", "Log it (removed)"])
                self.assertIn("whole draft", answer["error"])
                for name in ("Send it", "Post it", "Log it"):
                    self.assertIn(name, answer["error"])
                self.assertNotIn("Same", answer["error"])
        run, _ = self.local("update-node-prompt", "agent", "a2", str(text), "--publish", answers={**answers, "/agent-graphs/history/agent": {}})
        self.assertIn("could not be read", json.loads(run.stdout)["error"])

    def test_an_update_that_deletes_a_trigger_names_it_first(self):
        """Every one of these sends the whole graph again, and Beam then deletes the trigger."""
        nodes = [{"id": "e", "objective": "Start", "isEntryNode": True}, self.STEP]
        new, spec = self.file({"name": "Post", "objective": "Post it"}), self.file(self.spec(("k", "Send", "Send it", {})), "spec.json")
        for command, expected in ((["update-metadata", "agent", "--name", "x"], "agent"), (["add-node", "agent", new], "agent"), (["remove-node", "agent", "n"], "n"),
                                  (["deploy", spec, "--agent-id", "agent"], "agent"), (["create", spec, "--agent-id", "agent"], "agent")):
            for name, triggers in (("has one", {"triggers": [{"id": "t", "title": "Daily report"}]}), ("none", {"triggers": []}), ("unreadable", None)):
                with self.subTest(command=command[0], name=name):
                    beam = self.answering(status=[] if triggers else [("/agent-trigger/agent", 500, "no", 1)], answers={
                        "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": nodes}}, "/agent-trigger/agent": triggers})
                    run = beam(*command)
                    if name == "none" and command[0] != "remove-node":
                        self.assertEqual([w[0] for w in self.writes[:1]], ["PUT"], run.stdout)
                        continue
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                    self.assertIn("--confirm " + expected, run.stdout)
                    if name != "none":
                        self.assertIn("Daily report" if triggers else "could not be read", run.stdout)
                    run = beam(*command, "--confirm", expected)
                    self.assertEqual([w[0] for w in self.writes[:1]], ["PUT"], run.stdout)

    def test_a_live_graph_is_not_edited(self):
        node, live = self.STEP, {**self.STEP, "id": "old"}
        answers = self.graphs([{**live, "childEdges": [{"id": "live-edge"}]}], [{**node, "childEdges": [{"id": "edge"}]}])
        tool, prompt = self.file({"toolFunctionName": "Mail_Send", "toolName": "T"}, "tool.json"), self.file("x", "prompt.md")
        for command in (["attach-tool", "agent", "live", "old", tool], ["update-node", "agent", "live", self.file({"id": "old"})], ["update-node", "agent", "graph", self.file({"id": "old"}, "b.json")],
                        ["update-node-params", "agent", "old", "--input-params-file", self.file([], "p.json")], ["update-node-prompt", "agent", "old", prompt],
                        ["update-node-consent", "agent", "old", "true"], ["update-edge", "live-edge", "--agent-id", "agent"], ["attach-mcp-tools", "agent", "old", self.file([{"integrationId": "a", "tools": [{"toolId": "b"}]}], "m.json")]):
            with self.subTest(command):
                run, _ = self.local(*command, answers={**answers, "/agent-graphs/agent/nodes/old": live})
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
        run, _ = self.local("update-edge", "edge", "--agent-id", "agent", answers=answers)
        self.assertEqual([w[1] for w in self.writes], ["/agent-graphs/update-edge/edge"], run.stdout)

    def test_an_update_keeps_what_the_spec_does_not_mention(self):
        tool = {"id": "t", "toolFunctionName": "Mail_Send", "toolName": "Mail", "requiresConsent": False, "preferredModel": "CLAUDE", "fallbackModels": "GPT40", "integrationProviderId": "account",
                "description": "Sends", "inputParams": [{"paramName": "to", "fillType": "static", "staticValue": "a@example.com"}], "outputParams": [{"id": "o", "paramName": "done"}]}
        mail = {"id": "m", "objective": "Send it", "nodeType": "executionNode", "evaluationCriteria": ["Polite"], "toolConfiguration": tool}
        write = {**self.STEP, "id": "w", "objective": "Write it", "toolConfiguration": {**self.STEP["toolConfiguration"], "toolFunctionName": "GPTAction_Custom_Write", "prompt": "old", "preferredModel": "CLAUDE"}}
        nodes = [{"id": "e", "objective": "Start", "isEntryNode": True, "nodeType": "entryNode"}, write, mail, {**self.STEP, "id": "x", "objective": "Log it"}]
        spec = self.spec(("w", "Write", "Write it", {"prompt": "new", "model": "GPT40"}), ("m", "Mail", "Send it", {}), integrations=[{"node_key": "m", "tool_function_name": "Mail_Send", "tool_name": "Mail"}])
        del spec["agentDescription"]
        answers = {"/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": nodes}},
                   "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": nodes}, **{"/agent-graphs/agent/nodes/" + n["id"]: n for n in nodes}}
        run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", answers=answers)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        (_, _, sent), (_, _, attached) = self.writes[:2]
        self.assertEqual({k for k in sent if k != "nodes"}, {"agentName"})
        node = attached["node"]
        self.assertEqual(node["evaluationCriteria"], ["Polite"])
        self.assertEqual({k: node["toolConfiguration"].get(k) for k in tool}, tool)
        report = json.dumps([s for s in json.loads(run.stdout)["steps"] if s["step"] == "changes"])
        self.assertRegex(report, "removed.*Log it")
        self.assertRegex(report, "Write it.*prompt, model")
        run, _ = self.local("deploy", self.file(spec), "--agent-id", "agent", "--dry-run", answers=answers)
        self.assertEqual(json.dumps([s for s in json.loads(run.stdout)["steps"] if s["step"] == "changes"]), report)

        spec.update(personality="Kind", restrictions="")
        spec["integrations"][0].update(tool_function_name="Chat_Post", tool_name="Chat", preferred_model="GPT40")
        for command in ("deploy", "create"):
            run = self.playing(nodes)(command, self.file(spec), "--agent-id", "agent")
            self.assertEqual(self.writes[0][2]["settings"], {"agentPersonality": "Kind", "agentRestrictions": ""}, run.stdout)
            self.assertRegex(run.stdout, "personality, restrictions")
            if command == "deploy":
                new = self.writes[1][2]["node"]["toolConfiguration"]
                self.assertEqual([new.get(k) for k in ("toolFunctionName", "integrationProviderId", "preferredModel", "fallbackModels", "inputParams")], ["Chat_Post", None, "GPT40", "GPT40", []])
                self.assertRegex(run.stdout, "Send it.*Mail_Send.*Chat_Post")

    def test_attaching_a_tool_keeps_what_the_file_does_not_mention(self):
        tool = {"id": "t", "toolFunctionName": "Mail_Send", "toolName": "Mail", "requiresConsent": False, "preferredModel": "CLAUDE", "integrationProviderId": "account", "inputParams": [], "outputParams": []}
        node = {"id": "n", "objective": "Send it", "nodeType": "executionNode", "evaluationCriteria": ["Polite"], "toolConfiguration": tool}
        run, _ = self.local("attach-tool", "agent", "graph", "n", self.file({"toolFunctionName": "Mail_Send", "toolName": "Mail 2"}), answers={"/agent-graphs/agent/nodes/n": node})
        sent = self.writes[0][2]["node"]
        self.assertEqual((sent["objective"], sent["evaluationCriteria"], {k: sent["toolConfiguration"].get(k) for k in tool}), ("Send it", ["Polite"], {**tool, "toolName": "Mail 2"}), run.stdout)

    def test_a_removed_step_leaves_its_condition_on_the_route(self):
        """A branch goes on to the next step under the same condition as before."""
        def edge(a, b, condition=""):
            return {"id": a + b, "sourceAgentGraphNodeId": a, "targetAgentGraphNodeId": b, "condition": condition, "conditionGroups": [condition] if condition else None}
        nodes = [{"id": "c", "objective": "Is it paid?", "nodeType": "conditionNode", "childEdges": [edge("c", "a", "paid"), edge("c", "b", "not paid")], "parentEdges": []},
                 {"id": "a", "objective": "A", "parentEdges": [edge("c", "a", "paid")], "childEdges": [edge("a", "z")]},
                 {"id": "b", "objective": "B", "parentEdges": [edge("c", "b", "not paid")], "childEdges": []}, {"id": "z", "objective": "Z", "parentEdges": [edge("a", "z")], "childEdges": []}]
        for extra in ([], ["--rewire-to", "z"]):
            with self.subTest(extra=extra):
                self.local("remove-node", "agent", "a", "--confirm", "a", *extra, answers={"/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"nodes": json.loads(json.dumps(nodes))}}})
                sent = {n["id"]: n for n in self.writes[0][2]["nodes"]}
                self.assertEqual([(e["targetAgentGraphNodeId"], e["condition"], e.get("conditionGroups")) for e in sent["c"]["childEdges"]], [("z", "paid", ["paid"]), ("b", "not paid", ["not paid"])])
                self.assertEqual([e["condition"] for e in sent["z"]["parentEdges"]], ["paid"])

    @staticmethod
    def patched(node, sent, catalogue):
        """The step after an update-node. For another tool than before, Beam starts from its catalogue: the approval that was
        sent is not used, the account is the default one and the outputs get new ids."""
        tool, was = sent.get("toolConfiguration"), node.get("toolConfiguration") or {}
        if tool and tool.get("toolFunctionName") != was.get("toolFunctionName"):
            name = tool["toolFunctionName"]
            tool = {**{k: v for k, v in tool.items() if k not in ("id", "integrationProviderId")}, "id": "tool of " + node["id"], "requiresConsent": False,
                    "integrationProviderId": "default account", **catalogue.get(name, {}),
                    "inputParams": [{k: v for k, v in p.items() if k != "linkedOutputParamRulesData"} for p in tool.get("inputParams") or []],
                    "outputParams": [{**o, "id": f"{node['id']} {o.get('paramName')}"} for o in tool.get("outputParams") or []]}
        return {**node, **sent, **({"toolConfiguration": tool} if tool else {})}

    def playing(self, saved, live=(), catalogue={}, patched=None):
        """A server that keeps what it is sent like Beam does, so that what a command reads back is what was saved."""
        draft, applied, patched = [list(saved)], [], patched or self.patched
        def now(path):
            return {k: v(path) if callable(v) else v for k, v in self.graphs(list(live), draft[0]).items()}.get(path.split("?")[0], {})
        def answer(path):
            for method, where, body in self.writes[len(applied):]:
                applied.append(where)
                if (method, where) in (("PUT", "/agent-graphs/agent"), ("POST", "/agent-graphs/complete")):
                    draft[0] = body["nodes"]
                elif where == "/agent-graphs/update-node":
                    draft[0] = [patched(n, body["node"], catalogue) if n["id"] == body["node"]["id"] else n for n in draft[0]]
            return 200, {}, json.dumps({"idToken": "t"} if path == "/auth/access-token" else now("/agent-graphs/agent" if path == "/agent-graphs/complete" else path))
        self.saved.unlink(missing_ok=True)
        url, _ = self.serve(answer)
        def run(*args):
            self.same_in_every_order(args, now)
            return self.beam(*args, BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
        return run

    def test_a_yes_covers_every_field_that_differs(self):
        """Also on the step the command is about. A field that nobody here knows is named by its own name."""
        def step(version, tool=None, **more):
            return {"id": version + "n", "objective": "Send it", "nodeType": "executionNode", "createdAt": version, "yCoordinate": len(version), "agentGraphId": version, "childEdges": [
                        {"id": version + "e", "sourceAgentGraphNodeId": version + "n", "targetAgentGraphNodeId": version + "m", "condition": ""}],
                    "toolConfiguration": {"id": version + "t", "toolFunctionName": "Mail_Send", "requiresConsent": True, "prompt": "p", "agentGraphNodeId": version + "n",
                                          "inputParams": [{"id": version + "i", "paramName": "to", "fillType": "linked", "linkParamOutputId": version + "o"}], **(tool or {})}, **more}
        def last(version, outputs=("done", "text")):
            return {"id": version + "m", "objective": "Log it", "nodeType": "executionNode", "toolConfiguration": {"id": version + "u", "toolFunctionName": "Log", "outputParams": [
                {"id": version + ("o" if name == "done" else "p"), "paramName": name} for name in outputs]}}
        prompt = self.home / "prompt.md"
        prompt.write_text("Do it.")
        edge = step("draft")["childEdges"][0]
        for name, changed, says in (
                ("nothing", {}, None), ("approval", {"tool": {"requiresConsent": False}}, "no longer asks a person first"), ("account", {"tool": {"integrationProviderId": "other"}}, "account"),
                ("test account", {"tool": {"testIntegrationProviderId": "other"}}, "testIntegrationProviderId"), ("unknown", {"tool": {"newInBeam": {"deep": [1]}}}, "newInBeam"),
                ("mcp", {"agentGraphNodeMcpIntegrations": [{"id": "x", "integrationId": "mail", "tools": [{"toolId": "send", "isActive": True}]}]}, "MCP tools"),
                ("tools", {"agentGraphNodeTools": [{"id": "x", "toolFunctionName": "Search"}]}, "tools"), ("unknown on the step", {"newInBeam": 0}, "newInBeam"),
                ("where a value comes from", {"tool": {"inputParams": [{"id": "x", "paramName": "to", "fillType": "linked", "linkParamOutputId": "draftp"}]}}, "inputs"),
                ("route", {"childEdges": [{**edge, "conditionGroups": [{"rules": []}]}]}, "routes"), ("route end", {"childEdges": [{**edge, "targetAgentGraphNodeId": "draftn"}]}, "routes")):
            answers = self.graphs([step("live"), last("live")], [step("draft", **changed), last("draft")])
            for command in (["update-node-prompt", "agent", "draftn", str(prompt), "--publish"], ["publish", "graph", "--agent-id", "agent"]):
                with self.subTest(name=name, command=command[0]):
                    run, _ = self.local(*command, answers=answers)
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                    self.assertEqual(answer["alsoLive"], ["Send it (%s)" % says] if says else [])
                    self.assertEqual("same as in the live version" in answer["error"], not says)
            if says:
                run, _ = self.local("publish", "graph", "--agent-id", "agent", "--confirm", "graph", answers={**answers, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": []}})
                if run.returncode == 0:
                    self.assertEqual(json.loads(run.stdout)["wentLive"], ["Send it (%s)" % says])

    def test_the_order_of_the_branches_is_named(self):
        """The first branch that fits is taken, so the order decides. The order of inputs, outputs and tools decides nothing."""
        def graph(version, order=("review", "pay", "log"), turn=1, limit="1000"):
            def step(name, title, **more):
                return {"id": version + name, "objective": title, "nodeType": "executionNode", "childEdges": [], **more}
            def route(name):
                return {"id": version + "to" + name, "sourceAgentGraphNodeId": version + "r", "targetAgentGraphNodeId": version + name, "condition": "", "conditionGroups": [{"rules": [
                    {"sourceNodeId": version + "read", "operator": "greater_than", "comparisonValue": {"review": limit, "pay": "0", "log": "-1"}[name]}]}]}
            tool = {"toolFunctionName": "Invoice_Get", **{side: [{"id": version + side + name, "paramName": name} for name in ("amount", "date")][::turn] for side in ("inputParams", "outputParams")}}
            return [step("start", "Start", isEntryNode=True), step("read", "Get invoice", toolConfiguration=tool,
                         agentGraphNodeTools=[{"id": version + name, "toolFunctionName": name} for name in ("Search", "Find")][::turn],
                         agentGraphNodeMcpIntegrations=[{"id": version + name, "integrationId": name, "tools": [{"toolId": one} for one in ("send", "read")][::turn]} for name in ("mail", "files")][::turn]),
                    {**step("r", "Route payment"), "nodeType": "conditionNode", "childEdges": [route(name) for name in order]},
                    step("review", "Review payment"), step("pay", "Pay automatically"), step("log", "Log it")]
        for name, draft, says in (("same", {}, []), ("only lists without an order", {"turn": -1}, []),
                                  ("order", {"order": ("pay", "review", "log")}, ["Route payment (routes, now in this order: Pay automatically, Review payment, Log it)"]),
                                  ("order and rule", {"order": ("pay", "review", "log"), "limit": "5"}, ["Route payment (routes)"]), ("rule", {"limit": "5"}, ["Route payment (routes)"])):
            for command in (["publish", "graph", "--agent-id", "agent"], ["update-metadata", "agent", "--name", "x", "--publish"]):
                with self.subTest(name=name, command=command[0]):
                    run, _ = self.local(*command, answers=self.graphs(graph("live"), graph("draft", **draft)))
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, self.writes, answer["alsoLive"]), (2, [], says), run.stdout)
                    self.assertEqual("same as in the live version" in answer["error"], not says)
                    for one in says:
                        self.assertIn(one, answer["error"])

    def test_a_branch_keeps_its_place_when_its_step_is_removed(self):
        """The first branch that fits is taken. At the end of the list the same rule may never get its turn."""
        def step(name, *ends):
            return {"id": name, "objective": name, "nodeType": "executionNode", "parentEdges": [], "childEdges": [
                {"id": name + end, "sourceAgentGraphNodeId": name, "targetAgentGraphNodeId": end, "condition": "to " + end if name == "route" else ""} for end in ends]}
        for ends, more, expected in ((["check", "pay", "log"], [], ["review", "pay", "log"]), (["pay", "check", "log"], [], ["pay", "review", "log"]),
                                     (["pay", "log", "check"], [], ["pay", "log", "review"]), (["check", "log"], ["--rewire-to", "pay"], ["pay", "log"])):
            with self.subTest(ends=ends, more=more):
                nodes = [{**step("start", "route"), "isEntryNode": True}, step("route", *ends), step("check", "review"), step("review"), step("pay"), step("log")]
                for node in nodes:
                    node["parentEdges"] = [e for n in nodes for e in n["childEdges"] if e["targetAgentGraphNodeId"] == node["id"]]
                run, _ = self.local("remove-node", "agent", "check", *more, "--confirm", "check", answers={**self.graphs([], nodes), "/agent-trigger/agent": {"triggers": []}})
                self.assertEqual(run.returncode, 0, run.stdout)
                routes = next(n for n in self.writes[0][2]["nodes"] if n["id"] == "route")["childEdges"]
                self.assertEqual([e["targetAgentGraphNodeId"] for e in routes], expected)
                self.assertEqual(routes[expected.index((more or [0, "review"])[1])]["condition"], "to check")

    def test_two_steps_of_the_same_name_are_not_mixed_up(self):
        def steps(version, *prompts):
            return [{"id": version + str(i), "objective": "Send it", "nodeType": "executionNode", "toolConfiguration": {"toolFunctionName": "Mail", "prompt": p}} for i, p in enumerate(prompts)]
        run, _ = self.local("publish", "graph", "--agent-id", "agent", answers=self.graphs(steps("l", "a", "b"), steps("d", "a", "c", "d")))
        self.assertEqual(json.loads(run.stdout)["alsoLive"], ["Send it #2 (prompt)", "Send it #3 (new)"])

    def test_one_yes_names_everything_it_covers(self):
        """The change, the trigger that goes with it, and what goes live. One --confirm is the answer to all of it."""
        entry = {"objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        live = [{**entry, "id": "le"}, {**self.STEP, "id": "ln", "toolConfiguration": {**self.STEP["toolConfiguration"], "requiresConsent": True}}]
        draft = [{**entry, "id": "e"}, self.STEP]
        new = self.file({"name": "Post", "objective": "Post it"})
        spec = self.file(self.spec(("k", "Send", "Send it", {}), ("p", "Post", "Post it", {})), "spec.json")
        for command, expected, change in ((["update-metadata", "agent", "--name", "x"], "agent", None), (["add-node", "agent", new], "agent", "Post it (new)"),
                                          (["remove-node", "agent", "n"], "n", "Send it (removed)"), (["deploy", spec, "--agent-id", "agent"], "agent", "Post it (new)")):
            for triggers, says in (([{"id": "t", "title": "Daily report"}], "Daily report"), (None, "triggers could not be read"), ([], None)):
                with self.subTest(command=command[0], triggers=triggers):
                    beam = self.answering(status=[("/agent-trigger/agent", 500, "no", 1)] if triggers is None else [],
                                          answers={**self.graphs(live, draft), "/agent-trigger/agent": {"triggers": triggers}})
                    run = beam(*command, "--publish")
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, self.writes, answer["code"]), (2, [], "confirmation_required"), run.stdout)
                    self.assertIn("--confirm " + expected, answer["next"])
                    self.assertIn("live", answer["error"])
                    if says:
                        self.assertIn(says, answer["error"])
                    else:
                        self.assertNotIn("trigger", answer["error"].lower())
                    if command[0] != "remove-node":
                        self.assertRegex(" | ".join(answer["alsoLive"]), r"Send it \([^|]*no longer asks a person first\)")
                    if change:
                        self.assertIn(change, answer["alsoLive"])
                    for one in answer["alsoLive"]:
                        self.assertIn(one, answer["error"])

    def test_a_lost_answer_is_null_and_never_false(self):
        spec, prompt = self.file(self.spec(("k", "Send", "Send it", {})), "spec.json"), self.home / "prompt.md"
        prompt.write_text("Do it.")
        edge = {"sourceAgentGraphNodeId": "e", "targetAgentGraphNodeId": "n", "condition": ""}
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [edge]}
        step = {**self.STEP, "parentEdges": [edge], "toolConfiguration": {**self.STEP["toolConfiguration"], "toolFunctionName": "Mail_Send", "prompt": "Do it."}}
        answers = self.graphs([], [entry, step])
        answers["/agent-graphs/complete"] = {"agentId": "agent", "draftGraphId": "graph"}
        publish = "/agent-graphs/graph/publish"
        for command, first, saved in ((["deploy", spec, "--publish", "--confirm", "publish"], "/agent-graphs/complete", True), (["update-metadata", "agent", "--name", "x", "--publish", "--confirm", "agent"], "/agent-graphs/agent", True),
                                      (["update-node-prompt", "agent", "n", str(prompt), "--publish", "--confirm", "agent"], "/agent-graphs/update-node", True), (["publish", "graph", "--agent-id", "agent", "--confirm", "graph"], None, None)):
            for kind in ({"drop": [publish]}, {"status": [(publish, 503, "", 1)]}, {"status": [(publish, 200, "<html>", 1)]}):
                with self.subTest(command=command[0], kind=kind):
                    beam = self.answering(answers=answers, **kind)
                    run = beam(*command)
                    answer = json.loads(run.stdout)
                    self.assertEqual([w[1] for w in self.writes][-1:], [publish], run.stdout)
                    self.assertEqual((run.returncode, answer["outcome"], answer["saved"], answer["published"]), (5, "unknown", saved, None), run.stdout)
            if first:
                with self.subTest(command=command[0], lost="the first change"):
                    run = self.answering(answers=answers, drop=[first])(*command)
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, answer["outcome"], answer["saved"], answer["published"], len(self.writes)), (5, "unknown", None, False, 1), run.stdout)

    def test_only_the_tool_that_was_asked_for_goes_live(self):
        """Beam answers that it saved the tool, and the step still has another one."""
        for left in ("Mail_Send", "GPTAction_Custom_Send", None):
            tool = {"id": "t", **({"toolFunctionName": left} if left else {}), "toolName": "T", "requiresConsent": False, "inputParams": [], "outputParams": []}
            entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
            step = {"id": "n", "objective": "Send it", "nodeType": "executionNode", "toolConfiguration": tool}
            spec = self.file(self.spec(("k", "Send", "Send it", {}), integrations=[{"node_key": "k", "tool_function_name": "Chat_Post", "tool_name": "Chat"}]), "spec.json")
            answers = {**self.graphs([entry, step], [entry, step]), "/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"}}
            for command in (["deploy", spec, "--publish", "--confirm", "publish"], ["deploy", spec, "--agent-id", "agent", "--publish", "--confirm", "agent"],
                            ["attach-tool", "agent", "graph", "n", self.file({"toolFunctionName": "Chat_Post", "toolName": "Chat"}, "tool.json")]):
                with self.subTest(left=left, command=command):
                    run, _ = self.local(*command, answers=answers)
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, answer["saved"], answer["published"]), (2, True, False), run.stdout)
                    self.assertFalse([w for w in self.writes if w[1].endswith("/publish")])
                    self.assertIn("Chat_Post", answer["error"])
                    self.assertIn(str(left or "no tool"), answer["error"])
        node = self.file({"name": "Post", "objective": "Post it"}, "node.json")
        graph = {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": [entry]}}
        added = {**step, "id": "new", "objective": "Post it"}
        run, _ = self.local("add-node", "agent", node, "--integration-file", self.file({"tool_function_name": "Chat_Post", "tool_name": "Chat"}, "tool.json"), "--publish", "--confirm", "agent",
                            answers={"/agent-graphs/agent": graph, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": [added]}, "/agent-graphs/agent/nodes/new": added})
        self.assertEqual((run.returncode, [w[1] for w in self.writes if w[1].endswith("/publish")]), (2, []), run.stdout)
        self.assertIn("Chat_Post", json.loads(run.stdout)["error"])

    def test_a_prompt_only_tool_is_saved_under_another_name(self):
        """Beam makes a copy of such a tool for the step. It has to be known as prompt-only and has no account: anything else can be the tool from before."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [{"sourceAgentGraphNodeId": "e", "targetAgentGraphNodeId": "n", "condition": ""}]}
        prompt = "## Role:\nA\n## Task:\nB\n## Context:\n{text}\n## Rules:\nC"
        tools = [{"toolFunctionName": "GPTAction_Sum", "type": "gpt_tool"}, {"toolFunctionName": "My_Prompt", "type": "custom_gpt_tool"}, {"toolFunctionName": "Chat_Post", "type": "beam_tool"},
                 {"toolFunctionName": "Mail_Send", "type": "beam_tool"}, {"toolFunctionName": "GPTAction_Custom_Mine_x1y2", "type": "custom_gpt_tool"}]
        work, tried = {"integrationProviderId": "work"}, {"testIntegrationProviderId": "try"}
        for asked, left, kind, account, listed, fits in (
                ("GPTAction_Sum", "GPTAction_Custom_Sum", "custom_gpt_tool", {}, tools, True), ("My_Prompt", "GPTAction_Custom_Mine_x1y2", None, {}, tools, True),
                ("My_Prompt", "Chat_Post", "beam_tool", {}, tools, False), ("My_Prompt", None, None, {}, tools, False), ("My_Prompt", "GPTAction_Custom_Mine", None, {}, None, False),
                ("Chat_Post", "GPTAction_Custom_Sum", "custom_gpt_tool", {}, tools, False), ("Chat_Post", "Chat_Post_x1y2", "beam_tool", {}, tools, False),
                ("My_Prompt", "Mail_Send", None, work, tools, False), ("My_Prompt", "Mail_Send", None, {}, tools, False), ("My_Prompt", "Unknown", None, {}, tools, False),
                ("My_Prompt", "GPTAction_Custom_Mine_x1y2", "custom_gpt_tool", work, tools, False), ("My_Prompt", "GPTAction_Custom_Mine_x1y2", None, tried, tools, False)):
            tool = {"id": "t", "toolName": "T", "prompt": prompt, "requiresConsent": False, **account, "inputParams": [{"id": "i", "paramName": "text", "fillType": "static", "staticValue": "a", "dataType": "string"}],
                    "outputParams": [{"id": "o", "paramName": "sum", "dataType": "string"}], **({"toolFunctionName": left} if left else {}), **({"originalTool": {"type": kind}} if kind else {})}
            step = {"id": "n", "objective": "Sum it up", "nodeType": "executionNode", "toolConfiguration": tool}
            answers = {**self.graphs([], [entry, step]), "/agent-graphs/complete": {"agentId": "agent", "draftGraphId": "graph"}, "/tool/active-tools": {"tools": listed}}
            spec = self.file(self.spec(("k", "Sum", "Sum it up", {}), integrations=[{"node_key": "k", "tool_function_name": asked, "tool_name": "T"}]), "spec.json")
            new = {**answers, "/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": [entry]}}}
            for command, given in ((["deploy", spec, "--publish", "--confirm", "publish"], answers), (["attach-tool", "agent", "graph", "n", self.file({"toolFunctionName": asked, "toolName": "T"}, "tool.json")], answers),
                                   (["add-node", "agent", self.file({"name": "Sum", "objective": "Sum it up"}, "node.json"), "--integration-file", self.file({"tool_function_name": asked, "tool_name": "T"}, "integration.json")], new)):
                with self.subTest(asked=asked, left=left, kind=kind, account=account, listed=bool(listed), command=command[0]):
                    run, _ = self.local(*command, answers=given)
                    self.assertEqual(run.returncode, 0 if fits else 2, run.stdout)
                    self.assertEqual(any(w[1].endswith("/publish") for w in self.writes), fits and command[0] == "deploy")
                    if not fits:
                        self.assertIn("should have the tool " + asked, json.loads(run.stdout)["error"])

    def test_a_renamed_step_keeps_its_account_and_inputs(self):
        def mail(one, objective, **more):
            return {"id": one, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {
                "id": "t" + one, "toolFunctionName": "Mail_Send", "toolName": "Mail", "requiresConsent": True, "integrationProviderId": "work",
                "inputParams": [{"paramName": "to", "fillType": "static", "staticValue": "alice"}], "outputParams": [], **more}}
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        def update(saved, *steps, dry=()):
            spec = self.spec(*[(k, "Name " + k, objective, {}) for k, objective in steps], integrations=[{"node_key": k, "tool_function_name": "Mail_Send", "tool_name": "Mail"} for k, _ in steps])
            return self.playing([entry, *saved])("deploy", self.file(spec), "--agent-id", "agent", *dry)
        run = update([mail("m", "Notify")], ("a", "Notify again"))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        attached = self.writes[1][2]["node"]
        self.assertEqual((self.writes[0][2]["nodes"][1]["id"], attached["id"], attached["objective"]), ("m", "m", "Notify again"))
        tool = attached["toolConfiguration"]
        self.assertEqual((tool["integrationProviderId"], tool["inputParams"][0]["staticValue"], tool["requiresConsent"]), ("work", "alice", True))
        run = update([mail("m", "Notify")], ("a", "Notify again"), dry=["--dry-run", "--summary"])
        self.assertRegex(run.stdout, "Notify.*now called.*Notify again")
        self.assertNotIn("removed", run.stdout)

        run = update([mail("m", "Notify"), mail("o", "Remind")], ("a", "Remind"))
        self.assertEqual([n["id"] for n in self.writes[0][2]["nodes"]], ["e", "o"], run.stdout)
        run = update([mail("m", "Notify")], ("a", "Notify"), ("b", "Notify again"))
        self.assertEqual([n["id"] == "m" for n in self.writes[0][2]["nodes"][1:]], [True, False], run.stdout)
        for saved, steps in (([mail("m", "Notify"), mail("o", "Remind")], [("a", "Notify again")]), ([mail("m", "Notify")], [("a", "One"), ("b", "Two")])):
            with self.subTest(steps):
                run = update(saved, *steps)
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                self.assertIn("Notify", json.loads(run.stdout)["error"])

    def twins(self, *tools, turn=1, asks=True):
        """An agent whose branch leads to two steps with one objective. asks: the second one asks a person."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [{"id": "er", "sourceAgentGraphNodeId": "e", "targetAgentGraphNodeId": "r", "condition": ""}]}
        def rule(value):
            return [{"rules": [{"sourceNodeId": "e", "sourceOutputParamName": "amount", "operator": "less_than", "comparisonValueType": "static", "comparisonValue": value}], "nextGroupOperator": None}]
        route = {"id": "r", "objective": "Route by amount", "nodeType": "conditionNode", "nodeConfigurations": {"conditionType": "rule_based"}, "childEdges": [
            {"id": "r" + end, "sourceAgentGraphNodeId": "r", "targetAgentGraphNodeId": end, "condition": end, "conditionGroups": rule(value)} for end, value in (("small", "100"), ("large", "1000"))]}
        steps = [{"id": one, "objective": "Send email", "nodeType": "executionNode", "toolConfiguration": {
            "id": "t" + one, "toolFunctionName": tool, "toolName": "Mail", "requiresConsent": asked, "integrationProviderId": "account of " + one, "outputParams": [],
            "inputParams": [{"id": "i" + one, "paramName": "to", "fillType": "static", "staticValue": one + "@example.com", "dataType": "string"}]}}
            for one, tool, asked in (("small", tools[0], False), ("large", tools[-1], asks))]
        return [entry, route, *steps[::turn]]

    def twins_spec(self, small, large, *tools, **more):
        spec = self.spec(("route", "Route", "Route by amount", {"node_type": "conditionNode", "edges": [{"target": "small"}, {"target": "large"}]}), ("small", "Small", small, {"edges": []}), ("large", "Large", large, {}),
                         integrations=[{"node_key": key, "tool_function_name": tool, "tool_name": "Mail"} for key, tool in (("small", tools[0]), ("large", tools[-1]))] if tools else [])
        return {**spec, **more}

    def refuses_twins(self, saved, spec, *groups):
        """Deploy stops before anything is written, names every group and says what to do."""
        for turn in (1, -1):
            run = self.playing([saved[0], *saved[1:][::turn]])("deploy", self.file(spec), "--agent-id", "agent")
            answer = json.loads(run.stdout)
            self.assertEqual((run.returncode, self.writes, answer["code"]), (2, [], "validation_error"), run.stdout)
            self.assertEqual(answer["error"], "The agent has " + " and ".join(f"{n} steps with the objective {name!r}" for n, name in groups) + ", so it isn't clear which one this is. Nothing was changed.")
            self.assertIn("different objectives in Beam", answer["next"])
            self.assertRegex(answer["next"], "which step is which.*get-node --full.*the whole step with beam agent-builder update-node")

    def test_two_saved_steps_of_one_name_are_never_told_apart(self):
        """Neither the tool nor the order Beam lists them in says which one is meant."""
        mail, chat = "Mail_Send", "Chat_Post"
        two = (2, "Send email")
        names = (("Send email", "Send email to finance"), ("Send email to customer", "Send email"))
        for small, large in names:
            for name, has, wants in (("one tool", (mail,), (mail,)), ("two tools", (mail, chat), (mail, chat)), ("swapped tools", (mail, chat), (chat, mail)),
                                     ("both get the tool of one", (mail, chat), (chat,)), ("a tool neither has", (mail, chat), ("Text_Send",)), ("no tool", (mail, chat), ())):
                with self.subTest(name, small=small):
                    self.refuses_twins(self.twins(*has), self.twins_spec(small, large, *wants), two)
        with self.subTest("both renamed in the spec, swapped tools"):
            self.refuses_twins(self.twins(mail, chat), self.twins_spec("Send to customer", "Send to finance", chat, mail), two)
        with self.subTest("three"):
            saved = self.twins(mail, chat)
            third = {**saved[-1], "id": "third", "toolConfiguration": {**saved[-1]["toolConfiguration"], "id": "tthird", "toolFunctionName": "Text_Send"}}
            self.refuses_twins([*saved, third], self.twins_spec("Send email", "Send email to finance", mail, chat), (3, "Send email"))
        with self.subTest("one is known by its name"):
            self.refuses_twins(self.twins("GPTAction_Custom_Small", mail), self.twins_spec("Send email to customer", "Send email", "GPTAction_Custom_Small", mail), two)
        for small, large in (*names, ("Send to customer", "Send to finance")):
            with self.subTest("both have one function name", small=small):
                self.refuses_twins(self.twins("GPTAction_Custom_Small"), self.twins_spec(small, large), two)

    def test_a_name_counts_only_if_one_saved_step_has_it(self):
        """The same goes for a name with an ending of its own. Otherwise the objective decides, and if that doesn't, deploy stops."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        def saved(one, objective, tool):
            return {"id": one, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {"id": "t" + one, "toolFunctionName": "GPTAction_Custom_" + tool, "requiresConsent": False}}
        by_name = r'By its name, step \'r\' can be any of these: "Check", "Draft"'
        two_say = "Step 'r' has the name of %s but the objective of \"Draft for support\""
        for name, steps, objective, expected in (
                ("endings, the objective says which", [("a", "Draft", "Review_a1"), ("b", "Check", "Review_b2"), ("c", "Draft for support", "Review_c3")], "Draft for support", "c"),
                ("endings, equal objectives beside it", [("a", "Draft", "Review_a1"), ("b", "Draft", "Review_b2"), ("c", "Draft for support", "Review_c3")], "Draft for support", "c"),
                ("one ending, the objective is another step's", [("a", "Draft", "Review_a1"), ("c", "Draft for support", "Mail")], "Draft for support", two_say % '"Draft"'),
                ("endings, the objective is another step's", [("a", "Draft", "Review_a1"), ("b", "Check", "Review_b2"), ("c", "Draft for support", "Mail")], "Draft for support", two_say % '"Check", "Draft"'),
                ("the exact name, the objective is another step's", [("a", "Draft", "Review"), ("c", "Draft for support", "Mail")], "Draft for support", "a"),
                ("one name twice, the objective is an ending's", [("a", "Draft", "Review"), ("b", "Draft", "Review"), ("c", "Draft for support", "Review_c3")], "Draft for support", "c"),
                ("one ending, a new objective", [("a", "Draft", "Review_a1"), ("c", "Other", "Mail")], "New", "a"),
                ("endings, a new objective", [("a", "Draft", "Review_a1"), ("b", "Check", "Review_b2")], "New", by_name),
                ("one name twice, the objective says which", [("a", "Draft", "Review"), ("b", "Check", "Review")], "Check", "b"),
                ("one name twice, the objective is a third step's", [("a", "Draft", "Review"), ("b", "Check", "Review"), ("c", "Draft for support", "Mail")], "Draft for support", two_say % '"Check", "Draft"'),
                ("one name twice, a new objective", [("a", "Draft", "Review"), ("b", "Check", "Review")], "New", by_name),
                ("one name twice, equal objectives", [("a", "Draft", "Review"), ("b", "Draft", "Review")], "New", "2 steps with the objective 'Draft'"),
                ("the exact name beside an ending", [("a", "Draft", "Review"), ("b", "Check", "Review_b2")], "New", "a")):
            with self.subTest(name):
                run = self.playing([entry, *[saved(*step) for step in steps]])("deploy", self.file(self.spec(("r", "Review", objective, {}))), "--agent-id", "agent")
                if len(expected) == 1:
                    self.assertEqual(run.returncode, 0, run.stdout)
                    self.assertEqual([n["id"] for n in self.writes[0][2]["nodes"]], ["e", expected])
                else:
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                    self.assertRegex(json.loads(run.stdout)["error"], expected)
        with self.subTest("the way out it names"):
            steps = [entry, saved("a", "Draft", "Review_a1"), saved("b", "Check", "Review_b2")]
            answer = json.loads(self.playing(steps)("deploy", self.file(self.spec(("r", "Review", "New", {}))), "--agent-id", "agent").stdout)
            self.assertIn("give it the objective in the spec that this step has in Beam", answer["next"])
            self.playing(steps)("deploy", self.file(self.spec(("r", "Review", "Check", {}))), "--agent-id", "agent")
            self.assertEqual([n["id"] for n in self.writes[0][2]["nodes"]], ["e", "b"])
        with self.subTest("every reason in one answer"):
            steps = [entry, saved("a", "Draft", "Review_a1"), saved("b", "Check", "Review_b2"), saved("m", "Send", "M1"), saved("n", "Send", "M2"), saved("z", "Log", "Log")]
            spec = self.spec(("r", "Review", "New", {}), ("s", "Mail", "Send", {}), ("l", "Log", "Log it", {}), ("k", "Keep", "Log", {}))
            run = self.playing(steps)("deploy", self.file(spec), "--agent-id", "agent")
            self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
            for reason in (by_name, "2 steps with the objective 'Send'", "Steps 'k' and 'l' both look like the step 'Log'"):
                self.assertRegex(json.loads(run.stdout)["error"], reason)

    def test_a_prompt_never_takes_over_the_step_whose_objective_it_has(self):
        """A prompt that only drafts, and a step that sends. The spec has the name of one and the objective of the other."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        def saved(one, objective, tool, to, **more):
            return {"id": one, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {"id": "t" + one, "toolFunctionName": tool, "requiresConsent": False, "outputParams": [],
                    "inputParams": [{"id": "i" + one, "paramName": "to", "fillType": "static", "staticValue": to, "dataType": "string"}], **more}}
        sends = saved("send", "Reply to the customer", "Mail_Send", "customer@example.com", integrationProviderId="support")
        for name, tool in (("an ending", "GPTAction_Custom_Review_c3"), ("the exact name", "GPTAction_Custom_Review")):
            steps = [entry, saved("draft", "Draft reply", tool, "reviewer@example.com"), sends]
            for saved_turned, spec_turned in itertools.product((1, -1), repeat=2):
                def deploy(name, objective, *more):
                    spec = self.spec(("r", name, objective, {}))
                    return self.playing(steps[::saved_turned])("deploy", self.file({**spec, "nodes": spec["nodes"][::spec_turned]}), "--agent-id", "agent", *more)
                def kept():
                    return [(n["id"], n["toolConfiguration"]["toolFunctionName"], n["toolConfiguration"]["inputParams"][0]["staticValue"]) for n in self.writes[0][2]["nodes"] if n["id"] != "e"]
                with self.subTest(name, saved=saved_turned, spec=spec_turned):
                    run = deploy("Review", "Reply to the customer", *([] if tool.endswith("Review") else ["--publish", "--confirm", "agent"]))
                    if tool.endswith("Review"):
                        self.assertEqual((run.returncode, kept()), (0, [("draft", tool, "reviewer@example.com")]), run.stdout)
                        continue
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, self.writes, answer["code"]), (2, [], "validation_error"), run.stdout)
                    self.assertIn("""has the name of "Draft reply" but the objective of "Reply to the customer\"""", answer["error"])
                    self.assertRegex(answer["next"], "Ask the user.*the objective in the spec that this step has in Beam.*a name in the spec that no other saved step has")
                    run = deploy("Review", "Draft reply")
                    self.assertEqual((run.returncode, kept()), (0, [("draft", tool, "reviewer@example.com")]), run.stdout)
                    run = deploy("Answer", "Reply to the customer")
                    self.assertEqual((run.returncode, kept()), (0, [("send", "Mail_Send", "customer@example.com")]), run.stdout)

    def test_every_group_of_equal_names_is_in_one_refusal(self):
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        def saved(one, objective, kind, tool=None):
            return {"id": one, "objective": objective, "nodeType": kind, **({"toolConfiguration": {"id": "t" + one, "toolFunctionName": tool}} if tool else {"isExitNode": True})}
        mails = [saved("m1", "Send email", "executionNode", "Mail_Send"), saved("m2", "Send email", "executionNode", "Chat_Post")]
        waits = [saved("w1", "Wait a day", "waitingNode", "GPTAction_Custom_W1"), saved("w2", "Wait a day", "waitingNode", "GPTAction_Custom_W2")]
        ends = [saved("x1", "Done", "exitNode"), saved("x2", "Done", "exitNode")]
        mail, wait, end = ("m", "Mail", "Send email", {}), ("w", "Pause", "Wait a day", {"node_type": "waitingNode"}), ("x", "End", "Done", {"node_type": "exitNode"})
        for name, nodes, steps, groups in (("waiting", waits, [wait], [(2, "Wait a day")]), ("exit", ends, [end], [(2, "Done")]),
                                           ("a group the spec leaves out", [*mails, *ends], [end], [(2, "Done")])):
            with self.subTest(name):
                self.refuses_twins([entry, *nodes], self.spec(*steps), *groups)
        with self.subTest("all"):
            run = self.playing([entry, *mails, *waits, *ends])("deploy", self.file(self.spec(mail, wait, end)), "--agent-id", "agent")
            self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
            self.assertIn("2 steps with the objective 'Done' and 2 steps with the objective 'Send email' and 2 steps with the objective 'Wait a day'", json.loads(run.stdout)["error"])

    def rename(self, saved, one, objective):
        """What the refusal says to do: read the whole step, change its objective, send the whole step back."""
        answer = json.loads(self.playing(saved)("get-node", "agent", one, "--full").stdout)
        answer["node"]["objective"] = objective
        run = self.playing(saved)("update-node", "agent", "graph", self.file(answer, "node.json"))
        node = next(n for n in saved if n["id"] == one)
        self.assertEqual((run.returncode, [(w[1], w[2]["node"]) for w in self.writes]), (0, [("/agent-graphs/update-node", {**node, "objective": objective})]), run.stdout)
        node["objective"] = objective

    def test_renaming_steps_of_one_name_in_beam_lets_deploy_go_on(self):
        """After that the same spec keeps each step as it is."""
        for turn, tools in itertools.product((1, -1), (("Mail_Send",), ("Mail_Send", "Chat_Post"))):
            with self.subTest(tools, turn=turn):
                saved = self.twins(*tools, turn=turn)
                new = {"small": "Send email to customer", "large": "Send email to finance"}
                for one, objective in new.items():
                    self.rename(saved, one, objective)
                run = self.playing(saved)("deploy", self.file(self.twins_spec(new["small"], new["large"], *tools)), "--agent-id", "agent")
                self.assertEqual(run.returncode, 0, run.stdout)
                sent = {n["id"]: n for n in self.writes[0][2]["nodes"]}
                self.assertEqual({e["targetAgentGraphNodeId"]: e["conditionGroups"][0]["rules"][0]["comparisonValue"] for e in sent["r"]["childEdges"]}, {"small": "100", "large": "1000"})
                tools_sent = {w[2]["node"]["id"]: w[2]["node"]["toolConfiguration"] for w in self.writes if w[1] == "/agent-graphs/update-node"}
                self.assertEqual({one: (sent[one]["objective"], t["toolFunctionName"], t["requiresConsent"], t["integrationProviderId"], t["inputParams"][0]["staticValue"]) for one, t in tools_sent.items()},
                                 {"small": (new["small"], tools[0], False, "account of small", "small@example.com"), "large": (new["large"], tools[-1], True, "account of large", "large@example.com")})
        for turn in (1, -1):
            with self.subTest("exit steps", turn=turn):
                new = {"small": "Paid", "large": "Refused"}
                ends = [{"id": one, "objective": "Exit Node", "nodeType": "exitNode", "isExitNode": True, "xCoordinate": x} for one, x in (("small", 11), ("large", 22))][::turn]
                saved = [*self.twins("Mail_Send")[:2], *ends]
                spec = self.spec(("route", "Route", "Route by amount", {"node_type": "conditionNode", "edges": [{"target": "small"}, {"target": "large"}]}),
                                 ("small", "Small", new["small"], {"node_type": "exitNode", "edges": []}), ("large", "Large", new["large"], {"node_type": "exitNode"}))
                for one, objective in new.items():
                    self.rename(saved, one, objective)
                run = self.playing(saved)("deploy", self.file(spec), "--agent-id", "agent")
                self.assertEqual(run.returncode, 0, run.stdout)
                sent = {n["id"]: n for n in self.writes[0][2]["nodes"]}
                self.assertEqual({one: sent[one]["objective"] for one in new}, new)
                self.assertEqual({e["targetAgentGraphNodeId"]: e["conditionGroups"][0]["rules"][0]["comparisonValue"] for e in sent["r"]["childEdges"]}, {"small": "100", "large": "1000"})

    def test_two_steps_of_one_name_do_not_stop_other_changes(self):
        """Deploy goes on when it knows each of them by its own function name. A command for something else doesn't look at them."""
        mails, texts = ("Mail_Send",), ("GPTAction_Custom_Small", "GPTAction_Custom_Large")
        for turn, (name, tools, asks, command) in itertools.product((1, -1), (
                ("another field", mails, True, ["update-metadata", "agent", "--name", "x"]),
                ("another step", mails, True, ["add-node", "agent", self.file({"name": "Log", "objective": "Log it"}, "node.json"), "--source-node-id", "large"]),
                ("known by their names", texts, False, ["deploy", self.file(self.twins_spec("Send email", "Send email to finance", personality="Be kind"), "spec.json"), "--agent-id", "agent"]))):
            with self.subTest(name, turn=turn):
                run = self.playing(self.twins(*tools, turn=turn, asks=asks))(*command)
                self.assertEqual((run.returncode, [w[1] for w in self.writes][:1]), (0, ["/agent-graphs/agent"]), run.stdout)
                sent = {n["id"]: n for n in self.writes[0][2]["nodes"]}
                self.assertEqual({one: (sent[one]["toolConfiguration"]["requiresConsent"], sent[one]["toolConfiguration"]["integrationProviderId"]) for one in ("small", "large")},
                                 {"small": (False, "account of small"), "large": (asks, "account of large")})
                self.assertEqual({e["targetAgentGraphNodeId"]: e["conditionGroups"][0]["rules"][0]["comparisonValue"] for e in sent["r"]["childEdges"]}, {"small": "100", "large": "1000"})

    def checks(self, *conditions):
        """An agent with condition steps, each: (id, objective, its next steps with their conditions). They lead to x, y, z or each other."""
        def edge(one, end, says):
            return {"id": one + end, "sourceAgentGraphNodeId": one, "targetAgentGraphNodeId": end, "condition": says}
        ends = [{**self.STEP, "id": one, "objective": one, "childEdges": [], "toolConfiguration": {
            **self.STEP["toolConfiguration"], "id": "t" + one, "toolFunctionName": "GPTAction_Custom_" + one.upper()}} for one in "xyz"]
        return [{"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [edge("e", conditions[0][0], "")]},
                *[{"id": one, "objective": name, "nodeType": "conditionNode", "nodeConfigurations": {"conditionType": "llm_based", "llmModel": "model of " + one},
                   "childEdges": [edge(one, end, says) for end, says in routes.items()]} for one, name, routes in conditions], *ends]

    def checks_spec(self, *conditions):
        """The same as a spec, each: (objective, its next steps). A next step with None leaves its condition out."""
        def edges(routes):
            return [{"target": end, **({} if says is None else {"condition": says})} for end, says in routes.items()]
        return self.spec(*[(key, key, name, {"node_type": "conditionNode", "edges": edges(routes)}) for key, name, routes in conditions],
                         *[(one, one.upper(), one, {"edges": []}) for one in "xyz"])

    def test_renamed_conditions_are_never_told_apart_by_order(self):
        """With one next step for both and no condition in the spec, only the user knows which one is which."""
        def both(first, second, a="Check A", b="Check B"):
            return self.checks(("a", a, {"x": first, "y": "not " + first}), ("b", b, {"x": second, "y": "not " + second}))
        same = {"x": None, "y": None}
        renamed = self.checks_spec(("k", "First check", same), ("l", "Second check", same))
        saved = both("urgent", "paid")
        for name, agent, spec in (("both renamed", saved, renamed), ("one name for both", both("urgent", "paid", "Check", "Check"), self.checks_spec(("k", "Check", same), ("l", "Second check", same))),
                                  ("no name", both("urgent", "paid", "", ""), renamed), ("one condition for both", both("urgent", "urgent"), renamed),
                                  ("one renamed, one new", saved[:2] + saved[3:], renamed), ("one renamed, one gone", saved, self.checks_spec(("k", "First check", same))),
                                  ("another condition than before", saved, self.checks_spec(("k", "First check", {"x": "late", "y": None}), ("l", "Second check", same))),
                                  ("the condition of one, the way of the other", self.checks(("a", "Check A", {"x": "urgent", "y": "else"}), ("b", "Check B", {"x": "paid", "z": "else"})),
                                   self.checks_spec(("k", "First check", {"x": "paid", "y": None}), ("l", "Second check", {"x": "urgent", "z": None})))):
            for more in (["--publish", "--confirm", "agent"], *([["--dry-run"], ["--dry-run", "--summary"]] if agent is saved and spec is renamed else [])):
                with self.subTest(name, more=more):
                    run = self.playing(agent)("deploy", self.file(spec), "--agent-id", "agent", *more)
                    answer = json.loads(run.stdout)
                    self.assertEqual((run.returncode, self.writes, answer.get("code")), (2, [], "validation_error"), run.stdout)
                    self.assertRegex(answer["error"], "which condition step is which.*(First|Second) check.*Nothing was changed")
                    self.assertRegex(answer["next"], "Ask the user.*one step at a time.*condition")
        run = self.playing(saved)("create", self.file(renamed), "--agent-id", "agent")
        self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)

    def test_a_renamed_condition_is_known_by_what_it_says(self):
        """Its conditions and next steps can say which one it is, if they fit one saved step only."""
        a, b = ("a", "Check A", {"x": "urgent", "y": "else"}), ("b", "Check B", {"x": "paid", "y": "else"})
        far = ("b", "Check B", {"y": "paid", "z": "else"})
        for name, saved, spec, expected in (
                ("one renamed", (a, b), (("k", "Check A", {"x": None, "y": None}), ("l", "New", {"x": None, "y": None})), {"Check A": "a", "New": "b"}),
                ("one renamed, with another condition", (a, b), (("k", "Check A", {"x": None, "y": None}), ("l", "New", {"x": "late", "y": None})), {"Check A": "a", "New": "b"}),
                ("the conditions are in the spec", (a, b), (("k", "One", {"x": "paid", "y": None}), ("l", "Two", {"x": "urgent", "y": "else"})), {"One": "b", "Two": "a"}),
                ("other next steps", (a, far), (("k", "One", {"y": None, "z": None}), ("l", "Two", {"x": None, "y": None})), {"One": "b", "Two": "a"}),
                ("one name for both", (("a", "Check", a[2]), ("b", "Check", b[2])), (("k", "Check", b[2]), ("l", "New", a[2])), {"Check": "b", "New": "a"}),
                ("no name in Beam", (("a", "", a[2]), ("b", "", far[2])), (("k", "One", {"y": None, "z": None}), ("l", "Two", {"x": None, "y": None})), {"One": "b", "Two": "a"}),
                ("no name in either", (("a", "", a[2]), far), (("k", "", {"y": None, "z": None}), ("l", "New", {"x": None, "y": None})), {"": "b", "New": "a"}),
                ("one after the other", (("a", "Check A", {"b": "urgent", "x": "else"}), ("b", "Check B", {"x": "paid", "y": "else"})),
                 (("k", "One", {"l": None, "x": None}), ("l", "Two", {"x": None, "y": None})), {"One": "a", "Two": "b"}),
                ("one renamed and one new elsewhere", (a,), (("k", "One", {"x": None, "y": None}), ("l", "Two", {"z": "late"})), {"One": "a", "Two": None}),
                ("nothing in common", (a, b), (("k", "One", {"z": "late"}), ("l", "Two", {"z": "early"})), {"One": None, "Two": None})):
            with self.subTest(name):
                conditions = {one: routes for one, _, routes in saved}
                run = self.playing(self.checks(*saved))("deploy", self.file(self.checks_spec(*spec)), "--agent-id", "agent")
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                sent = [n for n in self.writes[0][2]["nodes"] if n["nodeType"] == "conditionNode"]
                self.assertEqual(len(sent), len(spec))
                for node, (_, objective, routes) in zip(sent, spec):
                    says = [e["condition"] for e in node["childEdges"]]
                    one = expected[objective]
                    self.assertEqual(node["id"] if node["id"] in conditions else None, one, objective)
                    self.assertEqual(node["nodeConfigurations"]["llmModel"], "model of " + one if one else "GPT40")
                    for end, now in zip(routes, says):
                        kept = list(conditions[one].values())[list(routes).index(end)] if one else None
                        self.assertEqual(now, routes[end] if routes[end] is not None else kept, (objective, end))
                    was = next((n for i, n, _ in saved if i == one), None)
                    if one and was != objective:
                        self.assertIn(f'"{was}": now called "{objective}"', [s["detail"] for s in json.loads(run.stdout)["steps"] if s["step"] == "changes"])

    def test_conditions_that_lead_to_conditions(self):
        """Where a condition leads counts only once it is known which saved step that is. Until then it says nothing."""
        def region(first, second, vat={"y": "has VAT", "z": "else"}):
            saved = self.checks(("r", "Region", {"a": "Europe", "b": "Asia"}), ("a", "EU gate", {"c": "paid", "x": "EU refund"}), ("b", "Asia gate", {"d": "approved", "x": "Asia refund"}),
                                ("c", "VAT", {"y": "has VAT", "z": "else"}), ("d", "GST", {"y": "has GST", "z": "else"}))
            return saved, self.checks_spec(("r", "Region", {"a": None, "b": None}), ("a", "European review", {"c": first, "x": None}), ("b", "Asian review", {"d": second, "x": None}),
                                           ("c", "VAT check", vat), ("d", "GST check", {"y": "has GST", "z": "else"}))
        for name, (saved, spec) in (("only new names", region(None, None)), ("with the conditions as they are", region("paid", "approved"))):
            for more in ([], ["--dry-run"]):
                with self.subTest(name, more=more):
                    run = self.playing(saved)("deploy", self.file(spec), "--agent-id", "agent", *more)
                    self.assertEqual(run.returncode, 0, run.stdout)
                    nodes = json.loads(run.stdout)["payload"]["nodes"] if more else self.writes[0][2]["nodes"]
                    routes = {n["objective"]: (n["id"], [(e["targetAgentGraphNodeId"], e["condition"]) for e in n["childEdges"]]) for n in nodes if n["nodeType"] == "conditionNode"}
                    self.assertEqual(routes, {"Region": ("r", [("a", "Europe"), ("b", "Asia")]), "European review": ("a", [("c", "paid"), ("x", "EU refund")]),
                                              "Asian review": ("b", [("d", "approved"), ("x", "Asia refund")]), "VAT check": ("c", [("y", "has VAT"), ("z", "else")]),
                                              "GST check": ("d", [("y", "has GST"), ("z", "else")])})
        chain = self.checks(("a", "Is it ours?", {"b": "yes", "z": "no"}), ("b", "Is it paid?", {"c": "yes", "z": "no"}), ("c", "Is it new?", {"x": "yes", "z": "no"}))
        for says in (("yes", "no"), (None, None)):
            with self.subTest("three in a row", says=says):
                yes, no = says
                run = self.playing(chain)("deploy", self.file(self.checks_spec(("k", "Ours?", {"l": yes, "z": no}), ("l", "Paid?", {"m": yes, "z": no}), ("m", "New?", {"x": yes, "z": no}))), "--agent-id", "agent")
                self.assertEqual(run.returncode, 0, run.stdout)
                self.assertEqual({n["objective"]: n["id"] for n in self.writes[0][2]["nodes"] if n["nodeType"] == "conditionNode"}, {"Ours?": "a", "Paid?": "b", "New?": "c"})
                self.assertEqual({e["condition"] for n in self.writes[0][2]["nodes"] if n["nodeType"] == "conditionNode" for e in n["childEdges"]}, {"yes", "no"})
        same = {"y": None, "z": None}
        two = self.checks(("a", "Is it urgent?", {"b": "urgent", "y": "not urgent"}), ("b", "Is it paid?", {"x": "paid", "y": "not paid"}))
        gate = self.checks(("a", "Gate", {"x": "yes", "y": "no"}))
        round_and_round = self.checks(("a", "One", {"b": "again", "x": "done"}), ("b", "Two", {"a": "again", "x": "done"}))
        for name, (saved, spec) in (("the conditions of the other one", region("approved", "paid")), ("the next steps aren't known", region(None, None, vat=same)),
                                    ("the last one would only be left over", (self.checks(("a", "Check a", {"x": "a1", "y": "a2"}), ("b", "Check b", {"x": "b1", "y": "b2"})),
                                                                              self.checks_spec(("k", "One", {"x": "b1", "y": None}), ("l", "Two", {"x": "a1", "y": "b2"})))),
                                    ("a new one says what a saved one had", (self.checks(("a", "Check a", {"x": "a1", "y": "yes"}), ("b", "Check b", {"z": "b1"}), ("c", "", {"x": "c1"})),
                                                                             self.checks_spec(("k", "One", {"y": None, "m": None}), ("l", "Two", {"z": "b1"}), ("m", "Three", {"x": "a1", "y": "yes"})))),
                                    ("one goes and one is renamed", (two, self.checks_spec(("k", "Is it urgent now?", {"x": None, "y": None})))),
                                    ("one goes with its branch and one is renamed", (two, self.checks_spec(("k", "Is it urgent now?", {"y": None})))),
                                    ("one is new and one is renamed", (gate, self.checks_spec(("k", "First gate", {"l": None, "y": None}), ("l", "Second gate", {"x": "yes", "y": "no"})))),
                                    ("each leads to the other", (round_and_round, self.checks_spec(("a", "First", {"b": None, "x": None}), ("b", "Second", {"a": None, "x": None}))))):
            for more in (["--publish", "--confirm", "agent"], ["--dry-run"]):
                with self.subTest(name, more=more):
                    run = self.playing(saved)("deploy", self.file(spec), "--agent-id", "agent", *more)
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                    self.assertIn("which condition step is which", run.stdout)

    def test_a_saved_condition_never_goes_without_a_word(self):
        """A route to another step than before has the condition in the spec, or the command asks for it."""
        saved = self.checks(("a", "Gate", {"x": "paid", "y": "else"}))
        loops = [{"id": one, "objective": "Each", "nodeType": "loopingNode", "childEdges": []} for one in ("l", "m")]
        between = {"key": "new", "name": "New", "objective": "Something new", "node_type": "conditionNode", "edges": [{"target": "x", "condition": "big"}, {"target": "y", "condition": "small"}]}
        for name, agent, end, node in (("a new step in between", saved, "new", between), ("a new step", saved, "new", {"key": "new", "name": "New", "objective": "Something new", "edges": []}),
                                       ("two loops nobody can tell apart", [*saved[:1], {**saved[1], "childEdges": [{**saved[1]["childEdges"][0], "targetAgentGraphNodeId": "l"}, saved[1]["childEdges"][1]]}, *saved[2:], *loops],
                                        "loop", {"key": "loop", "name": "Loop", "objective": "Each", "node_type": "loopingNode", "node_configurations": {"iterationCount": 1}, "edges": []})):
            for says in ({}, {"condition": ""}, {"condition": "  "}, {"condition": None}, {"condition": "paid"}):
                with self.subTest(name, says=says):
                    spec = self.checks_spec(("k", "Gate", {"y": None}))
                    spec["nodes"] = [n for n in spec["nodes"] if n["key"] != "z" and (n["key"] != "x" or node is between)] + [node]
                    spec["nodes"][1]["edges"].insert(0, {"target": end, **says})
                    run = self.playing(agent)("create", self.file(spec), "--agent-id", "agent")
                    self.assertEqual((run.returncode, len(self.writes)), (0, 1) if says.get("condition") == "paid" else (2, 0), run.stdout)
                    if says.get("condition") != "paid":
                        self.assertRegex(run.stdout, "has no condition in the spec.*Nothing was changed")
                        self.assertIn('\\"paid\\"', run.stdout)

        saved = self.checks(("r", "Region", {"a": "big", "b": "small"}), ("a", "Check a", {"x": "a1"}), ("b", "Check b", {"x": "b1"}))
        for says in (None, "big"):
            with self.subTest("two renamed ones that say each other's conditions", says=says):
                run = self.playing(saved)("create", self.file(self.checks_spec(("r", "Region", {"k": "small" if says else None, "l": "small"}), ("k", "One", {"x": "b1"}), ("l", "Two", {"x": "a1"}))), "--agent-id", "agent")
                self.assertEqual((run.returncode, len(self.writes)), (0, 1) if says else (2, 0), run.stdout)
        with self.subTest("a check in front of loops nobody can tell apart"):
            agent = self.checks(("a", "Check a", {"x": "a1"}), ("b", "Check b", {"x": "b1", "y": "b2"}), ("c", "Check c", {"y": "c1", "z": "c2"}))
            agent = [*({**n, "childEdges": [{**e, "targetAgentGraphNodeId": "l"} if e["targetAgentGraphNodeId"] == "x" else e for e in n["childEdges"]]} for n in agent if n["id"] != "x"), *loops]
            spec = self.checks_spec(("k", "One", {"x": "a1"}), ("m", "Three", {"y": "c1", "z": "c2"}))
            spec["nodes"] = [n if n["key"] != "x" else {**node, "key": "x"} for n in spec["nodes"]]
            run = self.playing(agent)("create", self.file(spec), "--agent-id", "agent")
            self.assertEqual((run.returncode, len(self.writes)), (2, 0), run.stdout)
            self.assertIn("isn't clear which condition step is which", run.stdout)

    def test_two_routes_to_one_next_step(self):
        """Beam can have several from one step to another, a spec one. Which of them it means has to be clear."""
        saved = self.checks(("a", "Check A", {"x": "urgent", "y": "else"}))
        route = saved[1]["childEdges"][0]
        for name, more, said, expected in (("two conditions", {"condition": "paid"}, {}, None), ("one of them", {"condition": "paid"}, {"condition": "paid"}, "paid"),
                                           ("a new one", {"condition": "paid"}, {"condition": "late"}, "late"), ("twice the same", {}, {}, "urgent"),
                                           ("the same, only not said", {"isAttachmentDataPulledIn": True, "conditionGroups": None}, {}, "urgent"),
                                           ("other attachments", {"isAttachmentDataPulledIn": False}, {}, None),
                                           ("other rules", {"condition": "paid", "conditionGroups": [{"rules": []}]}, {"condition": "late"}, None),
                                           ("the rules of one", {"condition": "paid", "conditionGroups": [{"rules": []}]}, {"condition": "paid"}, "paid")):
            with self.subTest(name):
                node = {**saved[1], "childEdges": [route, {**route, "id": "second", **more}, saved[1]["childEdges"][1]]}
                spec = self.checks_spec(("k", "Check A", {"x": None, "y": None}))
                spec["nodes"][1]["edges"][0].update(said)
                run = self.playing([saved[0], node, *saved[2:]])("deploy", self.file(spec), "--agent-id", "agent")
                if expected is None:
                    self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
                    self.assertRegex(json.loads(run.stdout)["error"], "2 routes.*Check A.*'x'.*Nothing was changed")
                    continue
                self.assertEqual(run.returncode, 0, run.stdout)
                self.assertEqual([e["condition"] for e in self.writes[0][2]["nodes"][1]["childEdges"]], [expected, "else"])
                self.assertEqual("conditionGroups" in self.writes[0][2]["nodes"][1]["childEdges"][0], name == "the rules of one")
        spec = self.checks_spec(("k", "Check A", {"x": "urgent", "y": "else"}))
        spec["nodes"][1]["edges"].append({"target": "x", "condition": "paid"})
        for more in (["--agent-id", "agent"], []):
            run = self.playing(saved)("deploy", self.file(spec), *more)
            self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
            self.assertRegex(json.loads(run.stdout)["error"], "two routes to 'x'")

    def test_an_approval_is_saved_with_the_tool(self):
        """Beam doesn't take the approval of a tool that is new on the step, so it is saved after it, on the step as Beam has it then."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [{"id": "ea", "sourceAgentGraphNodeId": "e", "targetAgentGraphNodeId": "s", "condition": ""}]}
        old = {**self.STEP, "id": "s", "objective": "Send it", "nodeType": "executionNode", "childEdges": [], "onError": "CONTINUE",
               "toolConfiguration": {"id": "t", "toolFunctionName": "Chat_Post", "toolName": "Chat", "requiresConsent": True, "inputParams": [], "outputParams": []}}
        rules = {"rules": [{"field": "sum"}]}
        inputs = [{"paramName": "to", "fillType": "static", "dataType": "string", "staticValue": "a@example.com", "linkedOutputParamRulesData": rules}]
        def deploy(**asks):
            return self.file(self.spec(("s", "Send", "Send it", {}), integrations=[{"node_key": "s", "tool_function_name": "Mail_Send", "tool_name": "Mail", "input_params": inputs,
                                                                                  "output_params": [{"paramName": "id", "dataType": "string"}], **asks}]))
        def tool(**asks):
            return self.file({"toolFunctionName": "Mail_Send", "toolName": "Mail", "inputParams": inputs, "outputParams": [{"paramName": "id", "dataType": "string"}], **asks}, "tool.json")
        def node(**asks):
            return self.file({**old, "toolConfiguration": {"toolFunctionName": "Mail_Send", "toolName": "Mail", "inputParams": inputs, "outputParams": [{"paramName": "id", "dataType": "string"}], **asks}}, "node.json")
        def added(**asks):
            return ["add-node", "agent", self.file({"name": "Send", "objective": "Send it"}), "--source-node-id", "e", "--integration-file",
                    self.file({"tool_function_name": "Mail_Send", "tool_name": "Mail", "input_params": inputs, "output_params": [{"paramName": "id", "dataType": "string"}], **asks}, "tool.json")]
        go = ["--publish", "--confirm"]
        commands = {
            "a new agent": ([], lambda **asks: ["deploy", deploy(**asks), *go, "publish"]), "another tool": ([entry, old], lambda **asks: ["deploy", deploy(**asks), "--agent-id", "agent", *go, "agent"]),
            "attach-tool": ([entry, old], lambda **asks: ["attach-tool", "agent", "graph", "s", tool(**{k.replace("requires_consent", "requiresConsent"): v for k, v in asks.items()})]),
            "update-node": ([entry, old], lambda **asks: ["update-node", "agent", "graph", node(**{k.replace("requires_consent", "requiresConsent"): v for k, v in asks.items()})]),
            "add-node": ([{**entry, "childEdges": []}], lambda **asks: [*added(**asks), *go, "agent"])}
        def now(sent=None):
            return next(n for n in self.beam_has if n["objective"] == "Send it")
        def keeping(node, sent, catalogue):
            self.beam_has = [self.patched(node, sent, catalogue)]
            return self.beam_has[0]
        def patches():
            return [w[2]["node"] for w in self.writes if w[1] == "/agent-graphs/update-node"]
        def published():
            return any("publish" in w[1] for w in self.writes)
        for name, (saved, command) in commands.items():
            with self.subTest(name, asks=True):
                run = self.playing(saved, patched=keeping)(*command(requires_consent=True))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                first, second = patches()
                has = now()["toolConfiguration"]
                self.assertEqual((has["requiresConsent"], has["integrationProviderId"], published()), (True, "default account", "publish" in " ".join(command(requires_consent=True))))
                self.assertEqual([o["id"] for o in second["toolConfiguration"]["outputParams"]], [now()["id"] + " id"])
                self.assertEqual(second["toolConfiguration"]["inputParams"][0]["linkedOutputParamRulesData"], rules)
                self.assertNotIn("agentGraph", second)
            with self.subTest(name, account="not there yet"):
                run = self.playing(saved, patched=keeping, catalogue={"Mail_Send": {"integrationProviderId": None}})(*command(requires_consent=True))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertNotIn("integrationProviderId", patches()[1]["toolConfiguration"])
            if saved != [entry, old]:
                for asks, catalogue in (({}, {"Mail_Send": {"requiresConsent": True}}), ({"requires_consent": False}, {})):
                    with self.subTest(name, asks=asks):
                        run = self.playing(saved, patched=keeping, catalogue=catalogue)(*command(**asks))
                        self.assertEqual((run.returncode, len(patches())), (0, 1), run.stdout + run.stderr)
            with self.subTest(name, asks=False):
                run = self.playing(saved, patched=keeping, catalogue={"Mail_Send": {"requiresConsent": True}})(*command(requires_consent=False))
                self.assertEqual((run.returncode, now()["toolConfiguration"]["requiresConsent"]), (0, False), run.stdout + run.stderr)
            with self.subTest(name, asks="Beam never keeps it"):
                def losing(node, sent, catalogue):
                    has = self.patched(node, sent, catalogue)
                    return {**has, "toolConfiguration": {**has["toolConfiguration"], "requiresConsent": False}}
                run = self.playing(saved, patched=losing)(*command(requires_consent=True))
                self.assertEqual((run.returncode, published()), (2, False), run.stdout + run.stderr)
                self.assertRegex(json.loads(run.stdout)["error"], "Approval setting .* did not persist")
            with self.subTest(name, asks="the other tool stays on the step"):
                run = self.playing(saved, patched=lambda node, sent, catalogue: node)(*command(requires_consent=True))
                self.assertEqual((run.returncode, published(), len(patches())), (2, False, 1), run.stdout + run.stderr)

    def failing(self, saved, at, how):
        """Beam, where the change or the read number at goes wrong: "refused", "lost" before it is saved, "saved" with a lost answer, or "read" for the read after it."""
        draft, applied, state = [json.loads(json.dumps(saved))], [], {"patches": 0, "read": False}
        def answer(path):
            for method, where, body in self.writes[len(applied):]:
                applied.append(where)
                if where != "/agent-graphs/update-node":
                    draft[0] = body["nodes"] if "nodes" in (body or {}) else draft[0]
                    continue
                state["patches"] += 1
                fails = how if state["patches"] == at else None
                if fails == "refused":
                    return 400, {}, "{}"
                if fails != "lost":
                    draft[0] = [self.patched(n, body["node"], {}) if n["id"] == body["node"]["id"] else n for n in draft[0]]
                if fails in ("lost", "saved"):
                    raise ConnectionAbortedError
                state["read"] = fails == "read"
            if state["read"] and "/nodes/" in path and not path.endswith("/lite"):
                state["read"] = False
                return 503, {}, "{}"
            now = self.graphs(saved, draft[0]).get("/agent-graphs/agent" if path == "/agent-graphs/complete" else path.split("?")[0], {})
            return 200, {}, json.dumps({"idToken": "t"} if path == "/auth/access-token" else now(path) if callable(now) else now)
        self.saved.unlink(missing_ok=True)
        url, _ = self.serve(answer)
        return lambda *args: self.beam(*args, BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1"), lambda: draft[0]

    def approvals_that_get_lost(self, wanted):
        """Every save and read that can go wrong while a step gets another tool. wanted: the approval the file gives it, the old tool and Beam's catalogue have the other one.

        What the error says has to be right whether the change arrived or not, so it is followed here to the word."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": [{"id": "ea", "sourceAgentGraphNodeId": "e", "targetAgentGraphNodeId": "s", "condition": ""}]}
        old = {**self.STEP, "id": "s", "objective": "Send it", "childEdges": [], "toolConfiguration": {"id": "t", "toolFunctionName": "Chat_Post", "toolName": "Chat", "requiresConsent": not wanted, "inputParams": [], "outputParams": []}}
        mail, tool = {"tool_function_name": "Mail_Send", "tool_name": "Mail"}, {"toolFunctionName": "Mail_Send", "toolName": "Mail"}
        def deploy(**asks):
            return self.file(self.spec(("s", "Send", "Send it", {}), integrations=[{"node_key": "s", **mail, **asks}]))
        def one(**asks):
            return {**tool, **{"requiresConsent": value for value in asks.values()}}
        go = ["--publish", "--confirm"]
        commands = {
            "a new agent": ([], lambda **asks: ["deploy", deploy(**asks), *go, "publish"]),
            "deploy": ([entry, old], lambda **asks: ["deploy", deploy(**asks), "--agent-id", "agent", *go, "agent"]),
            "attach-tool": ([entry, old], lambda **asks: ["attach-tool", "agent", "graph", "s", self.file(one(**asks), "tool.json")]),
            "update-node": ([entry, old], lambda **asks: ["update-node", "agent", "graph", self.file({**old, "toolConfiguration": one(**asks)}, "node.json")]),
            "add-node": ([{**entry, "childEdges": []}], lambda **asks: ["add-node", "agent", self.file({"name": "Send", "objective": "Send it"}, "new.json"), "--source-node-id", "e", "--integration-file",
                                                                        self.file({**mail, **asks}, "tool.json"), *go, "agent"])}
        plain = self.patched
        self.patched = lambda node, sent, _: plain(node, sent, {"Mail_Send": {"requiresConsent": not wanted}})
        self.addCleanup(setattr, self, "patched", plain)
        def published():
            return any("publish" in w[1] for w in self.writes)
        for name, (saved, command) in commands.items():
            for at, how in ((1, "read"), (1, "lost"), (1, "saved"), (2, "refused"), (2, "lost"), (2, "saved"), (2, "read")):
                with self.subTest(name, at=at, how=how, wanted=wanted):
                    run, now = self.failing(saved, at, how)
                    def has():
                        step = next(n for n in now() if n["objective"] == "Send it")
                        return step["id"], step["toolConfiguration"]["toolFunctionName"], step["toolConfiguration"]["requiresConsent"]
                    first = run(*command(requires_consent=wanted))
                    answer, (step, tool_now, asks) = json.loads(first.stdout), has()
                    self.assertNotEqual(first.returncode, 0, first.stdout)
                    self.assertFalse(published())
                    if tool_now == "Chat_Post" and not wanted:
                        self.assertIs(asks, True, "the old tool has to go on asking")
                    known = not wanted if how == "refused" else None
                    self.assertEqual(answer["approvals"], [{"nodeId": step, "step": "Send it", "expectedTool": "Mail_Send", "toolSaved": True if at == 2 else None, "expectedConsent": wanted, "savedConsent": known}])
                    self.assertIn('It isn\'t known if "Send it" has the new tool and its approval' if at == 1 else
                                  f'"Send it" {"has" if wanted else "is not"} to ask a person first, ' + (f"but the draft has that {'off' if wanted else 'on'} now" if how == "refused" else "and it isn't known if the draft has that"), answer["error"])
                    self.assertNotRegex(answer["next"], "update-node-consent [^ ]+ [^ ]+ false")
                    self.assertEqual("--agent-id agent" in answer["next"], name == "a new agent")
                    if at == 2 and wanted:
                        self.assertIn(f"beam agent-builder update-node-consent agent {step} true", answer["next"])
                        self.assertEqual((run("update-node-consent", "agent", step, "true").returncode, has()), (0, (step, "Mail_Send", True)))
                        continue
                    self.assertIn(f"beam agent-builder get-node agent {step} --full", answer["next"])
                    self.assertIn("run the same command again", answer["next"])
                    again = command(requires_consent=wanted)
                    again = run(*(["deploy", again[1], "--agent-id", "agent", *go, "agent"] if name == "a new agent" else again))
                    if name != "add-node":
                        self.assertEqual((again.returncode, has()), (0, (step, "Mail_Send", wanted)), again.stdout)
                        continue
                    self.assertEqual((again.returncode, published()), (2, False), again.stdout)
                    then = json.loads(again.stdout)["next"]
                    self.assertNotRegex(then, "update-node-consent [^ ]+ [^ ]+ false")
                    self.assertEqual((f"Put requiresConsent {str(wanted).lower()} in the tool file" in then, f"update-node-consent agent {step} true" in then, "still asks a person first" in then, "use it as it is" in then),
                                     (tool_now != "Mail_Send", tool_now == "Mail_Send" and wanted and not asks, tool_now == "Mail_Send" and asks and not wanted, tool_now == "Mail_Send" and asks is wanted), then)
            yield name, saved, command, [entry, old]

    def test_an_approval_that_is_off_is_never_turned_off_on_the_old_tool(self):
        for _ in self.approvals_that_get_lost(False):
            pass

    def test_a_lost_approval_is_never_silent(self):
        """The error says what isn't known and how to go on, and the same command again never goes on without the approval."""
        for name, _, command, saved in self.approvals_that_get_lost(True):
            if name in ("deploy", "attach-tool", "update-node"):
                saved[1]["toolConfiguration"]["requiresConsent"] = True
                with self.subTest(name, asks="nobody said"):
                    run, now = self.failing(saved, 0, None)
                    stopped = run(*command())
                    answer = json.loads(stopped.stdout)
                    self.assertEqual((stopped.returncode, self.writes, answer["code"]), (2, [], "validation_error"), stopped.stdout)
                    self.assertRegex(answer["error"], '"Send it".*a person is asked first now.*tool is new on the step.*Nothing was changed')
                    self.assertRegex(answer["next"], "Ask the user.*(requires_consent|requiresConsent).*true or false")
                    if name == "deploy":
                        self.assertEqual(answer["setRequiresConsentOn"], ["s"])
                        dry = run(*command()[:4], "--dry-run")
                        self.assertEqual((dry.returncode, "new on the step" in dry.stdout), (2, True))

    def test_every_missing_approval_is_named(self):
        """Tools are attached at the same time, so more than one approval can be missing."""
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": []}
        run, _ = self.failing([entry], 0, None)
        spec = self.spec(*[(k, k, "Send " + k, {}) for k in "ab"], integrations=[{"node_key": k, "tool_function_name": "Mail_Send", "tool_name": "Mail", "requires_consent": True} for k in "ab"])
        plain = self.patched
        self.patched = lambda node, sent, catalogue: {**plain(node, sent, catalogue), "toolConfiguration": {**plain(node, sent, catalogue)["toolConfiguration"], "requiresConsent": False}}
        answer = json.loads(run("deploy", self.file(spec)).stdout)
        self.assertEqual({one["toolSaved"] for one in answer["approvals"]}, {True})
        self.assertEqual(sorted(one["step"] for one in answer["approvals"]), ["Send a", "Send b"], answer)
        self.assertEqual(answer["next"].count("update-node-consent"), 2)

    def test_a_linked_step_has_its_own_objective(self):
        """After the update a step is found by its objective, also one that a value comes from or goes to."""
        def custom(one, name):
            return {**self.STEP, "id": one, "objective": name, "childEdges": [], "toolConfiguration": {**self.STEP["toolConfiguration"], "id": "t" + one, "toolFunctionName": "GPTAction_Custom_" + one, "outputParams": [
                {"id": "o" + one, "paramName": "text"}]}}
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True, "childEdges": []}
        for name, objectives in (("comes from", ("Read it", "Write it")), ("goes to", ("Read the mail", "Read it"))):
            with self.subTest(name):
                spec = self.spec(("check", "Check", "Read it", {"node_type": "conditionNode"}), ("first", "First", "Read the mail", {}),
                                 ("last", "Last", "Write it", {"input_params": [{"name": "in", "fill_type": "linked", "linked_node": "first", "linked_param": "text"}]}), ("m", "Mail", "Send it", {}),
                                 integrations=[{"node_key": "m", "tool_function_name": "Mail_Send", "tool_name": "Mail"}])
                run = self.playing([entry, custom("First", objectives[0]), custom("Last", objectives[1])])("deploy", self.file(spec), "--agent-id", "agent")
                self.assertEqual((run.returncode, self.writes), (2, []), run.stdout + run.stderr)
                self.assertRegex(run.stdout, "Step '(first|last)' has the same objective as another step: 'Read it'")

    def test_an_update_keeps_the_rules_of_a_branch(self):
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        def rules(source):
            return [{"rules": [{"sourceNodeId": source, "sourceOutputParamName": "sum", "operator": "greater_than", "comparisonValueType": "static", "comparisonValue": "80"}], "nextGroupOperator": None}]
        def custom(one, name):
            return {**self.STEP, "id": one, "objective": name, "toolConfiguration": {**self.STEP["toolConfiguration"], "id": "t" + one, "toolFunctionName": "GPTAction_Custom_" + name}}
        route = {"id": "r", "objective": "Route", "nodeType": "conditionNode", "nodeConfigurations": {"conditionType": "rule_based"}, "childEdges": [
            {"id": "e1", "sourceAgentGraphNodeId": "r", "targetAgentGraphNodeId": "big", "condition": "sum > 80", "conditionGroups": rules("sum"), "name": "Large", "isAttachmentDataPulledIn": False},
            {"id": "e2", "sourceAgentGraphNodeId": "r", "targetAgentGraphNodeId": "small", "condition": "else"}]}
        saved = [entry, custom("sum", "Sum"), route, custom("big", "Big"), custom("small", "Small")]
        def update(edges, *more, without=(), loop={}):
            nodes = [{"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True, "edges": [{"target": "sum" if "sum" not in without else "route"}]},
                     *([{"key": "sum", "name": "Sum", "objective": "Sum", "edges": [{"target": "route"}]}] if "sum" not in without else []),
                     {"key": "route", "name": "Route", "objective": "Route", "node_type": "conditionNode", "edges": edges},
                     {"key": "big", "name": "Big", "objective": "Big", "edges": [], **loop}, {"key": "small", "name": "Small", "objective": "Small", "edges": []},
                     *([{"key": "each", "name": "Each", "objective": "Each", "parent": "big", "edges": []}] if loop else [])]
            answers = {"/agent-graphs/agent": {"agentId": "agent", "draftGraphId": "graph", "graph": {"id": "graph", "nodes": saved}},
                       "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": saved}, **{"/agent-graphs/agent/nodes/" + n["id"]: n for n in saved}}
            run, _ = self.local("deploy", self.file({"agentName": "A", "nodes": nodes, "integrations": []}), "--agent-id", "agent", *more, answers=answers)
            put = next((w[2]["nodes"] for w in self.writes), [])
            return run, {e["targetAgentGraphNodeId"]: e for n in put if n["id"] == "r" for e in n["childEdges"]}, {n["id"]: n for n in put}
        run, edges, nodes = update([{"target": "big", "condition": "sum > 80"}, {"target": "small"}])
        self.assertEqual({k: edges["big"].get(k) for k in ("conditionGroups", "name", "isAttachmentDataPulledIn", "condition")},
                         {"conditionGroups": rules("sum"), "name": "Large", "isAttachmentDataPulledIn": False, "condition": "sum > 80"}, run.stdout)
        self.assertEqual((edges["small"]["condition"], "id" in edges["big"]), ("else", False))
        self.assertEqual(nodes["big"]["parentEdges"], [edges["big"]])
        self.assertEqual(update([{"target": "big", "condition": "x", "condition_groups": None}, {"target": "small"}])[1]["big"]["conditionGroups"], rules("sum"))
        run, edges, _ = update([{"target": "big", "condition": "x", "condition_groups": []}, {"target": "small"}])
        self.assertFalse(edges["big"].get("conditionGroups"))
        self.assertRegex(run.stdout, "rules.*Big")
        run, edges, _ = update([{"target": "small"}])
        self.assertRegex(run.stdout, "rules.*Big")
        self.assertNotIn("the saved rules", update([{"target": "big"}, {"target": "small"}])[0].stdout)

        # A loop is built again and gets a new id. A rule can lead to one, or read from one.
        big = saved[3]
        saved[3] = {"id": "big", "objective": "Big", "nodeType": "loopingNode", "nodeConfigurations": {"iterationCount": 1}}
        route["childEdges"][0]["conditionGroups"] = rules("big")
        run, edges, nodes = update([{"target": "big"}, {"target": "small"}], loop={"node_type": "loopingNode", "node_configurations": {"iterationCount": 1}})
        self.assertEqual(run.returncode, 0, run.stdout)
        new = next(n["id"] for n in nodes.values() if n["objective"] == "Big")
        self.assertNotEqual(new, "big", run.stdout)
        self.assertEqual(edges[new]["conditionGroups"], rules(new))
        self.assertNotIn("the saved rules", run.stdout)
        saved[3], route["childEdges"][0]["conditionGroups"] = big, rules("sum")
        run, _, _ = update([{"target": "big"}, {"target": "small"}], without=["sum"])
        self.assertEqual((run.returncode, self.writes), (2, []), run.stdout)
        self.assertIn("Sum", json.loads(run.stdout)["error"])
        run, _ = self.local("get-graph", "agent", answers={"/agent-graphs/agent": {"graph": {"nodes": saved}}, "/agent-graphs/agent/nodes/lite": {"graphId": "graph", "nodes": saved},
                                                           **{"/agent-graphs/agent/nodes/" + n["id"]: n for n in saved}})
        self.assertIn("greater_than", run.stdout)


    def test_an_approval_that_goes_is_not_hidden_by_a_new_one(self):
        def saved(one, objective, tool, asks=False, **more):
            return {"id": one, "objective": objective, "nodeType": "executionNode", "toolConfiguration": {"id": "t" + one, "toolFunctionName": tool, "requiresConsent": asks}, **more}
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        nodes = [entry, saved("a", "Post the offer to the customer", "Slack_Post", True), saved("b", "Send the team summary", "Gmail_Send"), saved("c", "Put the follow-up in the calendar", "Outlook_Add")]
        spec = self.spec(("offer", "Offer", "Email the offer to the customer", {}), ("team", "Team", "Send the team summary", {}), integrations=[
            {"node_key": "offer", "tool_function_name": "Gmail_Send", "tool_name": "Mail"}, {"node_key": "team", "tool_function_name": "Slack_Post", "tool_name": "Slack", "requires_consent": True}])
        run = self.playing(nodes)("deploy", self.file(spec), "--agent-id", "agent", "--dry-run", "--summary")
        said = " ".join(s["detail"] for s in json.loads(run.stdout)["steps"] if s["step"] == "approvals")
        self.assertIn('Ask a person first: "Send the team summary"', said, run.stdout)
        self.assertNotIn("Email the offer", said)

    def test_a_waiting_step_that_no_longer_asks_is_not_said_to_ask(self):
        entry = {"id": "e", "objective": "Start", "nodeType": "entryNode", "isEntryNode": True}
        wait = {**self.STEP, "id": "w", "objective": "Wait for a reply", "nodeType": "waitingNode", "toolConfiguration": {**self.STEP["toolConfiguration"], "toolFunctionName": "GPTAction_Custom_Wait", "requiresConsent": True}}
        for says, line in (({}, "Still ask"), ({"requires_consent": False}, "No longer ask")):
            run = self.playing([entry, wait])("deploy", self.file(self.spec(("w", "Wait", "Wait for a reply", says))), "--agent-id", "agent")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIs(self.writes[0][2]["nodes"][1]["toolConfiguration"]["requiresConsent"], not says)
            self.assertEqual([line in s["detail"] for s in json.loads(run.stdout)["steps"] if s["step"] == "approvals"], [True], run.stdout)


if __name__ == "__main__":
    unittest.main()
