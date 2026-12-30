"""What every beam command does with its words, and what it says when Beam's answer is lost. Local servers, invented keys."""
import json
import os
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


if __name__ == "__main__":
    unittest.main()
