"""The MCP bridge between a coding agent and Beam: every request gets one answer, and it is the right one. Local servers, invented keys."""
import json
import unittest

from stand_in import KEY, ROOT, StandIn


def event(*messages):
    return "".join("event: message\ndata: %s\n\n" % json.dumps(m) for m in messages)


class Bridge(StandIn):
    PROGRESS = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
    ANSWER = {"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": "done"}]}}

    def ask(self, *messages, answer=None, url=None):
        """Send messages to the bridge. answer is (status, headers, body). Gives what the bridge wrote."""
        self.saved.unlink(missing_ok=True)
        url = url or self.serve(lambda path: answer)[0]
        lines = "".join(json.dumps(m) + "\n" for m in messages)
        run = self.beam(program="mcp", input=lines, BEAM_API_KEY=KEY, BEAM_WORKSPACE_ID="w", BEAM_API_URL=url, BEAM_MCP_URL=url + "/mcp", BEAM_LOCAL_DEV="1")
        return [json.loads(line) for line in run.stdout.splitlines()]

    def call(self, name="createAgentTask", number=7):
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {"name": name, "arguments": {}}}

    def test_the_answer_comes_after_a_progress_message(self):
        pretty = "data: " + json.dumps(self.ANSWER, indent=1).replace("\n", "\ndata: ") + "\n\n"
        for body in (event(self.PROGRESS, self.ANSWER), ": hello\n\n" + event(self.PROGRESS) + pretty, event(self.PROGRESS, self.ANSWER).replace("\n", "\r\n"), event(self.PROGRESS, self.ANSWER).rstrip()):
            with self.subTest(body):
                said = self.ask(self.call(), answer=(200, {"Content-Type": "text/event-stream"}, body))
                self.assertEqual(said[0], self.PROGRESS)
                self.assertEqual((len(said), said[1]["id"], said[1]["result"]["content"][0]["text"]), (2, 7, "done"))

    def test_every_request_gets_an_answer(self):
        """Without one the coding agent waits until it gives up. Beam can have done what it was asked, so the answer says unknown."""
        for status, headers, body in ((200, {}, ""), (200, {"Content-Type": "text/html"}, "<html>Sign in</html>"), (202, {}, ""), (502, {}, "bad gateway"),
                                      (200, {"Content-Type": "text/event-stream"}, event(self.PROGRESS)), (200, {"Content-Type": "text/event-stream"}, "data: {broken\n\n")):
            with self.subTest(status=status, body=body):
                said = [one for one in self.ask(self.call(), self.call(number=8), answer=(status, headers, body)) if "id" in one]
                self.assertEqual([one["id"] for one in said], [7, 8])
                for one in said:
                    self.assertIn("unknown", one["error"]["message"])
                    self.assertNotIn("retry", one["error"]["message"].lower())

    def test_a_request_that_never_left_is_not_unknown(self):
        said = self.ask(self.call(), url="http://127.0.0.1:9")
        self.assertIn("Could not reach", said[0]["error"]["message"])
        self.assertNotIn("unknown", said[0]["error"]["message"])

    def test_a_refusal_keeps_its_words(self):
        said = self.ask(self.call(), answer=(200, {}, json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "no such tool"}})))
        self.assertEqual((said[0]["id"], said[0]["error"]["message"]), (7, "no such tool"))

    def test_a_message_without_an_answer_gets_none(self):
        said = self.ask({"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 3, "result": {}}, [], {"jsonrpc": "2.0", "id": 4, "method": "ping"}, answer=(202, {}, ""))
        self.assertEqual([one["id"] for one in said], [None, 4])

    def test_it_names_its_own_version(self):
        run = self.beam(program="mcp", input='{"jsonrpc":"2.0","id":1,"method":"initialize"}\n', BEAM_CONFIG_DIR=str(self.home / "none"))
        self.assertEqual(json.loads(run.stdout)["result"]["serverInfo"]["version"], (ROOT / "beam/VERSION").read_text().strip())


if __name__ == "__main__":
    unittest.main()
