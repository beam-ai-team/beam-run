"""What every beam command does with its words, and what it says when Beam's answer is lost. Local servers, invented keys."""
import json
import os
from pathlib import Path
import re
import unittest

from stand_in import KEY, ROOT, StandIn

ACTIONS = [action for action in (dict(re.findall(r"^    (safety|cli): (.*)$", block, re.M))
                                 for block in re.split(r"^  (?=[a-z])", (ROOT / "beam/contracts/operations.yaml").read_text(), flags=re.M)) if "cli" in action]


class Commands(StandIn):
    ME = {"/v2/user/me": {"id": "u"}}

    def words(self, cli):
        """The words of a manifest line, with a value for each <name> and nothing for what is optional."""
        line = re.sub(r"\[[^\]]*\]", "", cli.split(" + ")[0].split(" | ")[0].replace("...", ""))
        def value(match):
            name = match.group(1)
            if name.endswith(("File", "file")):
                return self.file({"agentId": "a1"}, "in.json")
            return {"true|false": "true", "up|down": "up", "startDate": "2030-01-01", "endDate": "2030-01-02", "numericRecordId": "1"}.get(name, name.replace("Id", "") + "1")
        return re.sub(r"<([^>]+)>", value, line).split()[1:]

    def writes_in_the_shell(self):
        for action in ACTIONS:
            words = self.words(action["cli"])
            if action["safety"] != "read" and words[0] not in ("agent-builder", "agent", "test-mode", "connections") and words[:2] != ["tasks", "test"] and words[1] != "export":
                yield words

    @staticmethod
    def said(run):
        return json.loads(run.stderr.strip().split("\n")[-1])["error"]

    def lost(self, way):
        """Beam can have done it. The command says so, names how to look, and never asks to do it again."""
        checked = 0
        for words in self.writes_in_the_shell():
            with self.subTest(words):
                run = self.answering(answers=self.ME, **way)(*words[1:], program=words[0])
                self.assertEqual(len(self.writes), 1, run.stderr)
                said = self.said(run)
                self.assertEqual((run.returncode, said["code"], run.stdout), (5, "network_error", ""), said)
                self.assertIn("unknown", said["message"])
                self.assertRegex(said["message"], r"Look first.*: beam [a-z-]+ [a-z-]+")
                self.assertNotRegex(said["message"].lower(), r"\bretry\b|try again|not (deleted|published|saved|changed)")
                checked += 1
        self.assertGreater(checked, 40)

    def test_a_change_is_unknown_when_the_connection_drops(self):
        self.lost({"drop": ["any write"]})

    def test_a_change_is_unknown_when_a_gateway_answers(self):
        self.lost({"status": [("any write", 502, "", 1)]})

    def test_a_change_is_unknown_when_a_web_page_answers(self):
        self.lost({"status": [("any write", 200, "<html>Sign in</html>", 1)]})

    def test_a_change_is_sent_once_whatever_the_curl_settings_say(self):
        (self.home / ".curlrc").write_text("retry = 2\nretry-delay = 1\nretry-all-errors\n")
        self.lost({"status": [("any write", 503, "", 1)]})

    def refused(self, words, code, body, exits, says):
        with self.subTest(words, code=code):
            run = self.answering(answers=self.ME, status=[("any write", code, body, 1)])(*words[1:], program=words[0])
            self.assertEqual(run.returncode, exits, run.stderr)
            self.assertIn(says, self.said(run)["message"])
            self.assertNotIn("unknown", self.said(run)["message"])

    def test_a_refused_change_says_why(self):
        every = list(self.writes_in_the_shell())
        for words in every:
            self.refused(words, 400, '{"message":["name is too long","no such\\nagent"]}', 5, "name is too long; no such agent")
        for words in every[::9]:
            self.refused(words, 404, '{"message":"gone"}', 5, "gone")
            self.refused(words, 403, '{"message":"needs an admin"}', 3, "needs an admin")
            self.refused(words, 401, "{}", 3, "beam login")

    def test_a_change_that_never_left_says_so(self):
        for words in self.writes_in_the_shell():
            with self.subTest(words):
                self.saved.unlink(missing_ok=True)
                run = self.beam(*words[1:], program=words[0], BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL="http://127.0.0.1:9", BEAM_LOCAL_DEV="1")
                said = self.said(run)
                self.assertEqual((run.returncode, said["code"]), (5, "network_error"), said)
                self.assertNotIn("unknown", said["message"])

    def test_something_that_is_not_there_is_an_error(self):
        checked = 0
        for action in ACTIONS:
            words = self.words(action["cli"])
            if action["safety"] == "read" and words[0] in ("agents", "tasks", "integrations", "templates", "analytics", "views", "learning"):
                with self.subTest(words):
                    self.saved.unlink(missing_ok=True)
                    url, seen = self.serve(lambda path: (404, {}, '{"message":"no"}'))
                    run = self.beam(*words[1:], program=words[0], BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
                    self.assertTrue(seen, run.stderr)
                    self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                    self.assertIn("not_found", self.said(run)["code"])
                    checked += 1
        self.assertGreater(checked, 35)

    def test_a_file_is_sent_under_its_own_name(self):
        """curl reads a ; or , in the name as the end of it, and would send another file that is there."""
        (self.home / "report").write_text("another file")
        for name in ("report;final.txt", "report,final.txt", 'a "b" \\c.txt', "@x=y.txt"):
            with self.subTest(name):
                (self.home / name).write_text("the right file")
                run = self.answering()("upload-file", "a1", str(self.home / name), program="agents")
                self.assertEqual((run.returncode, len(self.writes)), (0, 1), run.stderr)
                self.assertIn(b"the right file", self.writes[0][2])
                self.assertNotIn(b"another file", self.writes[0][2])

    def test_a_table_comes_as_it_is(self):
        for words in (["views", "export", "v1"], ["analytics", "export", "a1", "2030-01-01", "2030-01-02"]):
            with self.subTest(words):
                run = self.answering(status=[("any write", 200, "name,total\nA,1\n", 1)])(*words[1:], program=words[0])
                self.assertEqual((run.returncode, run.stdout.strip()), (0, "name,total\nA,1"), run.stderr)

    def test_the_key_does_not_follow_a_redirect_that_curlrc_asks_for(self):
        (self.home / ".curlrc").write_text("location\nmax-redirs = 5\nlocation-trusted\n")
        other, seen = self.serve(lambda path: (200, {}, "{}"))
        for words in (["agents", "list"], ["tasks", "delete", "t1", "--confirm", "t1"], ["agents", "upload-file", "a1", self.file({})]):
            with self.subTest(words):
                url, _ = self.serve(lambda path: (307, {"Location": other + "/taken"}, ""))
                self.saved.unlink(missing_ok=True)
                run = self.beam(*words[1:], program=words[0], BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_LOCAL_DEV="1")
                self.assertEqual((run.returncode, seen), (5, []), run.stderr)

    def test_without_room_for_a_temporary_file_nothing_is_sent(self):
        (self.home / "mktemp").write_text("#!/bin/sh\nexit 1\n")
        (self.home / "mktemp").chmod(0o755)
        run = self.answering()("delete", "t1", "--confirm", "t1", program="tasks", PATH="%s:%s" % (self.home, os.environ["PATH"]))
        self.assertEqual((run.returncode, self.writes), (5, []), run.stderr)
        self.assertIn("temporary file", run.stderr)

    # What the action list doesn't have.
    OTHERS = ["setup", "doctor", "login", "login app", "logout", "logout app", "register", "uninstall", "manifest", "mcp", "mcp check", "instance", "instance list", "checkout",
              "checkout app", "workspace", "workspace w", "workspace list", "tasks test a1 q", "agents deploy", "agents publish g --agent-id a --confirm g",
              "agents", "tasks", "agent-builder", "learning"]

    def every_command(self, half):
        """All commands, each once. In two halves, because it takes a while."""
        lines = [self.words(action["cli"]) for action in ACTIONS] + [line.split() for line in self.OTHERS]
        return list({tuple(words[:2]): words for words in lines}.values())[half::2]

    def nothing_happens(self, words, code):
        """Run it signed in, with programs that only note that they were started. Gives the run."""
        log = self.home.parent / (self.home.name + ".log")
        log.unlink(missing_ok=True)
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        tools = self.home / "tools"
        tools.mkdir(exist_ok=True)
        for name in ("curl", "claude", "open", "xdg-open", "npm", "npx", "uvx"):
            (tools / name).write_text('#!/bin/sh\necho "$0 $*" >> "%s"\nexit 7\n' % log)
            (tools / name).chmod(0o755)
        url, seen = self.serve(lambda path: (200, {}, "{}"))
        self.sign_in("BEAM_API_KEY=" + KEY, "BEAM_API_URL=" + url, "BEAM_WORKSPACE_ID=w")
        def files():
            return {str(p): p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}
        before = files()
        run = self.beam(*words[1:], program=words[0], BEAM_LOCAL_DEV="1", BEAM_SESSION_ID="s", PATH="%s:%s" % (tools, os.environ["PATH"]))
        self.assertEqual((seen, log.read_text() if log.exists() else "", files() == before), ([], "", True), run.stdout + run.stderr)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return run

    def help_only(self, half):
        for at, words in enumerate(self.every_command(half)):
            for one in [words + ["--help"]] + ([words[:2] + ["-h"]] if at % 8 == 0 else []):
                with self.subTest(one):
                    self.assertRegex(self.nothing_happens(one, 0).stdout, r"usage: beam\.py|  beam " + words[0])

    def test_help_is_only_help(self):
        self.help_only(0)

    def test_help_is_only_help_too(self):
        self.help_only(1)

    def refuses(self, half):
        for words in self.every_command(half):
            with self.subTest(words):
                self.nothing_happens(words + ["--dry-rum"], 2)
                if words[0] not in ("agent-builder", "agent", "test-mode", "connections", "docs"):  # Python's own parser counts for those
                    self.nothing_happens(words + ["one", "two", "three", "four", "five", "six"], 2)

    def test_a_word_that_a_command_does_not_know_stops_it(self):
        self.refuses(0)

    def test_a_word_that_a_command_does_not_know_stops_it_too(self):
        self.refuses(1)

    def test_a_flag_without_its_value_stops_a_command(self):
        for line in ("tasks approve t1 --confirm --confirm", "tasks reject t1 n1 --confirm n1 --reason", "tasks abort t1 --reason --confirm t1", "tasks list --agent-id", "tasks wait t1 --timeout",
                     "tasks retry t1 --task-node-id n --feedback", "templates create-agent t1 --name", "views records v1 --page", "inbox list --type", "tasks delete --confirm t1",
                     "tasks wait --timeout 5 t1", "tasks wait t1 --timeout=5", "login app --app-url", "mcp check --tool", "setup --dry-run", "uninstall --dry-run", "logout --dry-run"):
            with self.subTest(line):
                run = self.nothing_happens(line.split(), 2)
                self.assertTrue(self.said(run)["message"])
        self.nothing_happens("agent-builder delete-webhook a1 --conf a1".split(), 2)
        run = self.nothing_happens(["login", "app", "--api-key=secret-key"], 2)
        self.assertNotIn("secret-key", run.stdout + run.stderr)
        run = self.nothing_happens(["login", "app", "secret-key"], 2)
        self.assertNotIn("secret-key", run.stdout + run.stderr)

    def misses_a_word(self, half):
        """A text or id that is missing is never taken from a flag behind it. This has every command that changes something."""
        checked = 0
        changing = [self.words(a["cli"]) for a in ACTIONS if a["safety"] != "read"] + [["tasks", "test", "a1", "q"]]
        for words in changing[half::2]:
            own = words[2:next((i for i, word in enumerate(words) if word.startswith("--")), len(words))]
            flags = words[2 + len(own):]
            for n in range(len(own)):
                python = words[0] in ("agent-builder", "agent", "test-mode", "connections")  # its own parser, so once is enough
                for more in ([], *([] if python else [["--draft"], ["--dry-run"]]), *([flags] if flags else [])):
                    with self.subTest(words, given=n, more=more):
                        run = self.nothing_happens(words[:2] + own[:n] + more, 2)
                        self.assertTrue(run.stderr.strip(), run.stdout)
                        checked += 1
        self.assertGreater(checked, 60)

    def test_a_missing_word_stops_every_change(self):
        self.misses_a_word(0)

    def test_a_missing_word_stops_every_change_too(self):
        self.misses_a_word(1)

    def test_a_flag_is_not_a_text(self):
        for line in ("tasks create a1 --draft", "tasks create a1 --draft --confirm-live x", "tasks test a1 --confirm-live x", "tasks create --draft a1 q", "tasks submit-input t1 n1 p --draft",
                     "tasks reject t1 n1 --confirm n1 --reason --dry-run", "tasks abort t1 --confirm t1 --reason -x", "tasks retry t1 --task-node-id n1 --feedback --dry-run", "tasks rate t1 --draft",
                     "tasks delete --confirm t1", "workspace create --domain x", "templates create-agent --name x", "learning reject-job j1 --confirm j1 --keep-feedbacks --dry-run"):
            with self.subTest(line):
                self.assertTrue(self.said(self.nothing_happens(line.split(), 2))["message"])

    def test_logout_signs_out_the_instance_it_names(self):
        url, seen = self.serve(lambda path: (self.refusal, {}, "{}") if self.refuses_to_delete else (200, {}, "{}"))
        folder = self.home / "config/instances"
        def run(*args, session="s", refuses=False, code=403):
            self.refuses_to_delete, self.refusal = refuses, code
            seen.clear()
            for name in ("app", "staging"):
                (folder / name).write_text("BEAM_INSTANCE_ID=%s\nBEAM_INSTANCE_NAME=Beam %s\nBEAM_API_KEY=key-%s\nBEAM_API_URL=%s\nBEAM_CONNECT=1\n" % (name, name.title(), name, url))
            (self.home / "config/sessions").mkdir(exist_ok=True)
            (self.home / "config/sessions/s").write_text("BEAM_INSTANCE_ID=app\nBEAM_WORKSPACE_ID=w\n")
            done = self.beam(*args, program="logout", BEAM_LOCAL_DEV="1", BEAM_SESSION_ID=session)
            keys = [{k.lower(): v for k, v in headers.items()}.get("x-api-key") for _, headers in seen]
            return done.returncode, sorted(p.name for p in folder.iterdir()), keys, done
        for name in ("staging", "Beam Staging", "beam staging"):
            self.assertEqual(run(name)[:3], (0, ["app"], ["key-staging"]))
            self.assertTrue((self.home / "config/sessions/s").exists())
        self.assertEqual(run()[:3], (0, ["staging"], ["key-app"]))
        self.assertFalse((self.home / "config/sessions/s").exists())
        self.assertEqual(run("nowhere")[:3], (2, ["app", "staging"], []))
        code, left, keys, done = run(session="new")
        self.assertEqual((code, left, keys), (2, ["app", "staging"], []))
        self.assertRegex(self.said(done)["message"], "app staging")
        done = run("staging", refuses=True)[3]
        self.assertIs(json.loads(done.stdout)["revoked"], False)
        self.assertIn("may still work", done.stderr)
        done = run("staging", refuses=True, code=503)[3]
        self.assertIsNone(json.loads(done.stdout)["revoked"])
        self.assertIn("may still work", done.stderr)

    def test_an_id_with_a_slash_calls_nothing(self):
        for line in ("agents get a/b", "agents tools a/tools", "tasks get a/b", "tasks delete a/b --confirm a/b", "tasks approve t a/b --confirm a/b", "views export a/b",
                     "learning discard a i/x --confirm i/x", "agents context-file-delete a/b k --confirm k", "agents upload-file a/b f", "templates get a&b=c"):
            with self.subTest(line):
                self.assertIn("is not an id", self.said(self.nothing_happens(line.split(), 2))["message"])

    def test_the_file_that_was_confirmed_is_the_one_deleted(self):
        for key, sent in (("x?..", "x%3F.."), ("folder/x.pdf", "folder/x.pdf"), ("a b#c", "a%20b%23c"), ("plain.pdf", "plain.pdf"), ("a%2Fb", "a%2Fb")):
            with self.subTest(key):
                run = self.answering()("context-file-delete", "a1", key, "--confirm", key, program="agents")
                self.assertEqual((run.returncode, [w[1] for w in self.writes]), (0, ["/context/agent/a1/file/" + sent]), run.stderr)

    def test_a_text_can_start_with_dashes(self):
        for text in ("--- Forwarded message ---", "- one\n- two", "-5", "--urgent please", "-"):
            with self.subTest(text):
                run = self.answering()("create", "a1", text, program="tasks")
                self.assertEqual((run.returncode, [w[2]["taskQuery"]["query"] for w in self.writes]), (0, [text]), run.stderr)

    def test_a_computer_that_cannot_run_ps(self):
        """A sandbox can forbid it, and a small Linux has none or a simpler one."""
        tools = Path(self.path_without_python())
        for name, script in (("forbidden", "echo 'ps: Operation not permitted' >&2; exit 1"), ("simpler", "echo 'ps: bad -o argument' >&2; exit 1"), ("missing", None)):
            with self.subTest(name):
                (tools / "ps").unlink()
                if script:
                    (tools / "ps").write_text("#!/bin/sh\n%s\n" % script)
                    (tools / "ps").chmod(0o755)
                run = self.beam(program="--version", PATH=str(tools))
                self.assertEqual((run.returncode, run.stdout[:5], run.stderr), (0, "beam ", ""))


if __name__ == "__main__":
    unittest.main()
