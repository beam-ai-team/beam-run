"""Offline regression tests for draft setup. No real credentials or writes."""
import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

BUILDER = Path(__file__).resolve().parents[1] / "beam/internal/agent-builder"
spec = importlib.util.spec_from_file_location("builder", BUILDER / "scripts/beam.py")
beam = importlib.util.module_from_spec(spec)
spec.loader.exec_module(beam)


def step(node_id, integration, approval=False):
    return {"id": node_id, "objective": node_id, "toolConfiguration": {
        "toolName": node_id, "requiresConsent": approval,
        "originalTool": {"integrationId": integration, "isIntegrationRequired": True,
                         "integration": {"systemIntegrationIdentifier": integration}}}}


class DraftSetup(unittest.TestCase):
    def setUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.config = Path(config.name)
        env = patch.dict(os.environ, {"BEAM_APP_URL": "https://app.example.org", "BEAM_LOCAL_DEV": "0",
                                     "BEAM_SESSION_ID": "session", "BEAM_CONFIG_DIR": config.name,
                                     "BEAM_MANAGED_CONTEXT": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.api = Mock(base="https://api.example.org", workspace_id="workspace-full-id", api_key="fixture-key")
        self.nodes = [step("company", "hubspot"), step("meetings", "hubspot"), step("send", "slack", True)]
        self.graphs = {"draft": {"id": "draft", "nodes": self.nodes, "isDraft": True}}
        self.connections = []
        self.triggers = []
        self.api.get.side_effect = self.get
        self.api.t_get.side_effect = self.t_get

    def get(self, path, params=None):
        if path == "/agent-graphs/history/agent":
            return {"graphs": list(self.graphs.values())}
        if path.startswith("/agent-tasks/"):
            return {"id": "old", "agentGraph": {"agentId": "agent"}, "originalTaskQuery": {"query": "retry"}}
        self.assertEqual(path, "/agent-graphs/agent")
        return {"graph": self.graphs.get(params["graphId"])}

    def t_get(self, path, params=None):
        if path == "/agent-trigger/agent":
            return self.triggers
        if path == "/agents/agent/test-mode/status":
            return {"isTestModeEnabled": True, "maxTestRuns": 5, "currentTestRuns": 0}
        self.assertEqual(path, "/integration-provider/connected-integrations")
        return {"connectedIntegrations": self.connections}

    def setup_report(self, valid=True):
        return beam._draft_setup(self.api, "agent", "draft", valid)

    def health(self, check_slack=False):
        args = argparse.Namespace(agent_id="agent", check_slack=check_slack)
        with patch.object(beam, "evaluate_agent_readiness", return_value={"ready": True, "graphId": "draft"}):
            report = beam.cmd_agent_health(self.api, args)
        self.assertNotIn("never-print", json.dumps(report))
        return report

    def test_agent_health_distinguishes_missing_inactive_and_live_accounts(self):
        self.nodes[1]["toolConfiguration"]["testIntegrationProviderId"] = "stale"
        self.nodes[2]["toolConfiguration"]["testIntegrationProviderId"] = "shared"
        self.triggers.append({"id": "trigger", "integrationProviderId": "shared"})
        self.connections = [{"id": "stale", "integrationId": "hubspot", "status": "inactive"},
                            {"id": "shared", "integrationId": "slack", "status": "active"}]
        with patch.object(beam.webbrowser, "open") as browser:
            report = self.health()
        self.assertEqual(report["status"], "blocked")
        rows = {r["nodeId"]: r for r in report["actions"]}
        self.assertEqual({key: r["health"] for key, r in rows.items()},
                         {"company": "missing", "meetings": "inactive", "send": "shared_live"})
        self.assertEqual(rows["meetings"]["setupUrl"], beam._integration_url(self.api, "hubspot"))
        browser.assert_not_called()
        self.api.patch_with_body.assert_not_called()

    def bind_for_test(self, *, slack=False):
        self.nodes[:] = [self.nodes[-1 if slack else 0]]
        tool = self.nodes[0]["toolConfiguration"]
        integration = tool["originalTool"]["integrationId"]
        self.connections = [{"id": "sandbox", "status": "active", "integrationId": integration,
                             "connectionName": "Test account", "credentials": {"secret": "never-print"}}]
        tool["testIntegrationProviderId"] = "sandbox"
        tool["toolFunctionName"] = "SlackAction_SendMessageToChannel" if slack else "HubSpot_GetCompany"
        if slack:
            tool["inputParams"] = [{"paramName": "channel", "fillType": "static", "staticValue": "#sales"}]
        return tool

    def test_agent_health_only_checks_exact_slack_channel_on_request(self):
        self.bind_for_test(slack=True)
        # The default stub rejects any request to the Slack channel picker.
        self.assertEqual(self.health()["actions"][0]["slack"]["visibility"], "unchecked")
        channels = [{"value": "C001", "label": "sales-emea"}]

        def lookup(path, params=None):
            if path == "/agent-trigger/agent/integration/actions/GetSlackChannelMessages/channelId":
                self.assertEqual(params, {"integrationProviderId": "sandbox", "search": "sales"})
                return {"dropDownData": channels}
            return self.t_get(path, params)

        self.api.t_get.side_effect = lookup
        miss = self.health(check_slack=True)["actions"][0]["slack"]
        self.assertEqual(miss["visibility"], "not_found")
        self.assertIsNot(miss["canPost"], True)
        channels.append({"value": "C002", "label": "sales"})
        match = self.health(check_slack=True)["actions"][0]["slack"]
        self.assertEqual(match["visibility"], "visible")
        self.assertIsNone(match["canPost"])
        self.api.post.assert_not_called()
        self.api.t_post.assert_not_called()

    def first_test(self, query=None, confirm=None):
        args = argparse.Namespace(agent_id="agent", input=query, confirm=confirm)
        with patch.object(beam, "evaluate_agent_readiness", return_value={"ready": True, "graphId": "draft"}):
            result = beam.cmd_agent_first_test(self.api, args)
        self.assertNotIn("never-print", json.dumps(result))
        return result

    def test_first_test_previews_sample_then_starts_one_approved_test_task(self):
        self.bind_for_test()
        self.api.post.return_value = {"id": "test-task", "status": "queued"}
        preview = self.first_test()
        self.assertEqual(preview["status"], "approval_required")
        self.assertTrue(preview["input"].strip())
        self.api.post.assert_not_called()
        self.api.t_post.assert_not_called()
        started = self.first_test(confirm=preview["confirmationToken"])
        self.assertEqual(started["status"], "started")
        self.assertEqual(started["taskId"], "test-task")
        self.api.post.assert_called_once_with("/agent-tasks", {"agentId": "agent", "isTestTask": True,
                                                             "taskQuery": {"query": preview["input"]}})

    def test_first_test_rejects_approval_after_input_tool_or_consent_change(self):
        tool = self.bind_for_test()
        for field, value in [(None, "different"), ("toolFunctionName", "HubSpot_UpdateCompany"),
                             ("requiresConsent", True)]:
            with self.subTest(field=field):
                token = self.first_test("sample")["confirmationToken"]
                if field:
                    tool[field] = value
                try:
                    result = self.first_test("sample" if field else value, token)
                    self.assertIn(result["status"], ("approval_required", "blocked"))
                except beam.BeamError as exc:
                    self.assertIn(exc.code, ("confirmation_required", "validation_error"))
                self.api.post.assert_not_called()
                self.api.t_post.assert_not_called()

    def test_first_test_blocks_slack_post_without_step_consent(self):
        self.bind_for_test(slack=True)["requiresConsent"] = False
        report = self.first_test()
        self.assertEqual(report["status"], "blocked")
        self.assertNotIn("confirmationToken", report)
        self.api.post.assert_not_called()
        self.api.t_post.assert_not_called()

    def test_slack_search_does_not_require_posting_permissions(self):
        tool = self.bind_for_test(slack=True)
        tool.update(toolFunctionName="SlackAction_SearchChannels", requiresConsent=False)
        self.connections[0]["grantedScopes"] = ["channels:read"]
        self.assertEqual(self.first_test()["status"], "approval_required")
        tool.update(toolFunctionName="slack_v2-post-message", requiresConsent=True)
        self.assertEqual(self.first_test()["status"], "blocked")

    def test_slack_id_uses_selected_account_and_suppresses_duplicate_probes(self):
        tool = self.bind_for_test(slack=True)
        tool["inputParams"][0]["staticValue"] = "C000123"
        tool["inputParams"].append({"paramName": "sendAsBot", "fillType": "static", "staticValue": "true"})
        self.nodes.append({"id": "second", "toolConfiguration": dict(tool)})
        count = []

        def lookup(path, params=None):
            if path.endswith("/channelId"):
                count.append(params)
                return {"dropDownData": [{"label": "sales", "value": "C000123"}]}
            return self.t_get(path, params)

        self.api.t_get.side_effect = lookup
        self.connections[0]["grantedScopes"] = ["chat:write"]
        report = self.health(check_slack=True)
        self.assertEqual(count, [{"integrationProviderId": "sandbox"}])
        self.assertEqual(report["status"], "review_required")
        for action in report["actions"]:
            self.assertEqual(action["slack"]["visibility"], "visible")
            self.assertIsNone(action["slack"]["canPost"])
            self.assertIs(action["slack"]["sendAsBot"], True)
            self.assertEqual(action["slack"]["postingPermission"], "unverified")

    def test_slack_probe_failure_stops_lookups_and_marks_account_unverified(self):
        tool = self.bind_for_test(slack=True)
        self.nodes.append({"id": "second", "toolConfiguration": dict(tool, inputParams=[
            {"paramName": "channel", "fillType": "static", "staticValue": "other"}])})
        calls = []

        def rejected(path, params=None):
            if path.endswith("/channelId"):
                calls.append(params)
                raise beam.BeamError("never-print", code="auth_error")
            return self.t_get(path, params)

        self.api.t_get.side_effect = rejected
        result = self.health(check_slack=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual({a["health"] for a in result["actions"]}, {"unverified"})

    def test_first_test_blocks_malformed_session_or_exhausted_budget(self):
        self.bind_for_test()
        for enabled, used, limit in [("false", 0, 2), (True, -1, 5), (True, None, 2),
                                     (True, 2, 2), (True, 0, True), (False, 0, 2)]:
            def session(path, params=None):
                if path.endswith("/test-mode/status"):
                    return {"isTestModeEnabled": enabled, "currentTestRuns": used, "maxTestRuns": limit}
                return self.t_get(path, params)
            self.api.t_get.side_effect = session
            with self.subTest(enabled=enabled, used=used, limit=limit):
                try:
                    self.assertEqual(self.first_test()["status"], "blocked")
                except beam.BeamError as exc:
                    self.assertEqual(exc.code, "api_error")
        self.api.post.assert_not_called()

    def test_first_test_ambiguous_dispatch_is_not_retried(self):
        self.bind_for_test()
        token = self.first_test()["confirmationToken"]
        self.api.post.side_effect = beam.BeamError("never-print", code="network_error", next_step="Retry")
        with self.assertRaises(beam.BeamError) as err:
            self.first_test(confirm=token)
        self.assertIn("beam tasks list", err.exception.next_step)
        self.assertNotIn("never-print", str(err.exception))
        with self.assertRaises(beam.BeamError):
            self.first_test(confirm=token)
        self.api.post.assert_called_once()

    def test_first_test_refuses_other_workspace_and_changed_account(self):
        self.bind_for_test()
        token = self.first_test()["confirmationToken"]
        self.connections[0]["workspace"] = "different"
        self.assertEqual(self.first_test(confirm=token)["status"], "blocked")
        self.connections[0]["workspace"] = self.api.workspace_id
        self.connections[0]["connectionName"] = "replacement"
        with self.assertRaises(beam.BeamError):
            self.first_test(confirm=token)
        self.api.post.assert_not_called()

    def test_graph_passes_while_two_apps_are_missing(self):
        with patch.object(beam, "evaluate_agent_readiness", return_value={"ready": True, "graphId": "draft"}):
            report = beam.cmd_readiness(self.api, argparse.Namespace(agent_id="agent"))
        self.api.get.assert_called_with("/agent-graphs/agent", params={"graphId": "draft"})
        self.assertTrue(report["ready"])
        setup = report["firstRun"]
        self.assertEqual(setup["mode"], "test-mode")
        self.assertFalse(setup["ready"])
        self.assertFalse(setup["connectionsReady"])
        self.assertEqual(len(setup["missing"]), 3)
        self.assertEqual(len({r["nextStep"] for r in setup["missing"]}), 2)
        self.assertEqual(setup["missing"][0]["nextStep"],
                         "https://app.example.org/workspace-full-id/integrations?activeTab=not_connected&integrationId=hubspot")
        self.assertTrue(setup["approvals"][-1]["requiresConsent"])

    def test_manual_setup_uses_only_active_draft_bindings(self):
        self.connections = [{"id": "test-" + name, "integrationId": name, "secret": "never-print"}
                            for name in ("hubspot", "slack")]
        for node in self.nodes:
            tc = node["toolConfiguration"]
            tc["testIntegrationProviderId"] = "test-" + tc["originalTool"]["integrationId"]
        self.assertTrue(self.setup_report()["ready"])
        self.assertFalse(self.setup_report(False)["ready"])
        tc["testIntegrationProviderId"] = "test-hubspot"
        self.assertFalse(self.setup_report()["ready"])
        tc.pop("testIntegrationProviderId")
        tc["integrationProviderId"] = "test-slack"
        report = self.setup_report()
        self.assertFalse(report["ready"])
        self.assertEqual([r["nodeId"] for r in report["missing"]], ["send"])
        self.assertNotIn("never-print", json.dumps(report))

    def test_live_fallback_is_flagged_even_without_missing_rows(self):
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeMcpIntegrations": [
            {"id": "tool", "integrationId": "crm", "integrationProviderId": "live"}]}]
        report = self.setup_report()
        self.assertEqual(report["missing"], [])
        self.assertTrue(report["usesLiveInTest"])
        self.assertFalse(report["ready"])

    def test_unavailable_or_changed_draft_is_unknown(self):
        self.graphs["draft"]["id"] = "live"
        self.assertIsNone(self.setup_report()["connectionsReady"])
        self.graphs["draft"]["id"] = "draft"
        self.api.t_get.side_effect = beam.BeamError("forbidden")
        self.assertIsNone(self.setup_report()["connectionsReady"])
        self.assertFalse(self.setup_report()["ready"])

    def test_live_accounts_are_excluded_across_graphs_nested_tools_and_triggers(self):
        self.connections = [{"id": name, "integrationId": "hubspot", "connectionName": name}
                            for name in ("a-draft", "b-published", "c-trigger", "d-test")]
        self.triggers = [{"id": "inbound", "integrationProviderId": "c-trigger"}]
        nested = step("find", "hubspot")["toolConfiguration"]
        nested.update(id="tool", integrationProviderId="a-draft", testIntegrationProviderId="b-published")
        self.nodes[:] = [step("company", "hubspot"), {"id": "assistant", "agentGraphNodeTools": [nested]}]
        published = step("archive", "hubspot")
        published["toolConfiguration"]["integrationProviderId"] = "b-published"
        self.graphs["live"] = {"id": "live", "isActive": True, "nodes": [published]}
        args = argparse.Namespace(agent_id="agent", mode="test", trigger=None, node="company", tool=None)
        for account in ("a-draft", "b-published", "c-trigger"):
            self.nodes[0]["toolConfiguration"]["testIntegrationProviderId"] = account
            report = self.setup_report()
            self.assertFalse(report["ready"])
            self.assertTrue(report["usesLiveInTest"])
            self.assertEqual(len(report["missing"]), 2)
            self.assertTrue(all(r["nextStep"].endswith("--connection d-test") for r in report["missing"]))
        options = beam.cmd_connections_options(self.api, args)
        self.assertEqual([c["isLive"] for c in options["candidates"]], [True, True, True, False])
        self.assertTrue(options["nextStep"].endswith("--connection d-test"))
        summary = beam.cmd_connections_summary(self.api, args)
        self.assertEqual(summary["missingCount"], 2)
        self.assertTrue(all(r["usesLiveInTest"] for r in summary["rows"]))
        args.connection = "b-published"
        with self.assertRaises(beam.BeamError):
            beam.cmd_connections_set(self.api, args)
        self.api.patch_with_body.assert_not_called()
        nested["testIntegrationProviderId"] = "d-test"
        self.nodes[0]["toolConfiguration"]["testIntegrationProviderId"] = "d-test"
        self.assertTrue(self.setup_report()["ready"])

    def test_missing_nested_identity_and_unreadable_published_graph_are_unknown(self):
        nested = step("find", None)["toolConfiguration"]
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeTools": [nested]}]
        self.assertIsNone(self.setup_report()["connectionsReady"])
        with self.assertRaises(beam.BeamError):
            self.check_draft()
        self.nodes[:] = [step("company", "hubspot")]
        self.graphs["live"] = {"id": "live", "isActive": True, "nodes": []}
        self.assertIsNone(self.setup_report()["connectionsReady"])

    def test_test_mode_run_and_replay_stop_before_live_fallback(self):
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeMcpIntegrations": [
            {"id": "tool", "integrationId": "crm", "integrationProviderId": "live"}]}]
        args = argparse.Namespace(agent_id="agent", input=["test"], inputs_file=None, dry_run=False,
                                  task=["old"], tasks_file=None)
        for command in (beam.cmd_test_mode_run, beam.cmd_test_mode_replay):
            with self.assertRaises(beam.BeamError) as err:
                command(self.api, args)
            self.assertEqual(err.exception.code, "connections_missing")
        self.api.post.assert_not_called()
        args.dry_run = True
        self.assertEqual(beam.cmd_test_mode_replay(self.api, args)["runsNeeded"], 1)

    def check_draft(self, token=None, query="private input"):
        args = argparse.Namespace(agent_id="agent", confirm_live=token)
        body = {"agentId": "agent", "isDraftTask": True, "taskQuery": {"query": query}}
        with patch("sys.stdin", io.StringIO(json.dumps(body))):
            return beam.cmd_draft_test_check(self.api, args)

    def require_confirmation(self, *args):
        with self.assertRaises(beam.BeamError) as err:
            self.check_draft(*args)
        self.assertEqual(err.exception.code, "confirmation_required")
        self.assertIn("Consent required", err.exception.next_step)
        self.assertNotIn("never-print", json.dumps(err.exception.extra))
        return err.exception.extra

    def bind_live(self):
        self.nodes[:] = [self.nodes[-1]]
        self.nodes[0]["toolConfiguration"].update(integrationProviderId="live", testIntegrationProviderId="safe")
        self.connections = [{"id": "live", "connectionName": "Team Slack", "integrationId": "slack",
                             "credentials": {"secret": "never-print"}}]

    def test_draft_test_uses_only_the_live_binding_and_consumes_approval_once(self):
        self.bind_live()
        preview = self.require_confirmation()
        action = preview["actions"][0]
        self.assertEqual(action["liveConnection"], {"id": "live", "name": "Team Slack"})
        self.assertTrue(action["requiresConsent"])
        token = preview["confirmationToken"]
        record, = (self.config / "test-confirmations").iterdir()
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertRegex(record.read_text(), "^[0-9a-f]{64}$")
        self.assertEqual(self.check_draft(token)["graphId"], "draft")
        self.assertFalse(record.exists())
        self.require_confirmation(token)
        self.api.post.assert_not_called()

    def test_confirmation_does_not_transfer_to_another_input_workspace_action_or_session(self):
        self.bind_live()
        token = self.require_confirmation()["confirmationToken"]
        token = self.require_confirmation(token, "changed input")["confirmationToken"]
        token = self.require_confirmation(token)["confirmationToken"]
        self.api.workspace_id = "different"
        token = self.require_confirmation(token)["confirmationToken"]
        self.nodes[0]["toolConfiguration"]["requiresConsent"] = False
        token = self.require_confirmation(token)["confirmationToken"]
        os.environ["BEAM_SESSION_ID"] = "different"
        token = self.require_confirmation(token)["confirmationToken"]
        with patch.object(beam.time, "time", return_value=beam.time.time() + 601):
            self.require_confirmation(token)

    def test_managed_confirmation_scoped_and_verifiable_without_local_files(self):
        self.bind_live()
        os.environ["BEAM_MANAGED_CONTEXT"] = "1"
        with patch.object(beam, "_config_dir", side_effect=AssertionError("managed read")):
            token = self.require_confirmation()["confirmationToken"]
            self.assertEqual(self.check_draft(token)["graphId"], "draft")
            self.require_confirmation(token, "different input")
            self.require_confirmation("invalid")
            with patch.dict(os.environ, {"BEAM_SESSION_ID": "other"}):
                self.require_confirmation(token)
            with patch.object(beam.time, "time", return_value=beam.time.time() + 601):
                self.require_confirmation(token)
        self.assertEqual(list(self.config.iterdir()), [])

    def test_unbound_inactive_or_wrong_account_blocks_the_draft(self):
        self.bind_live()
        for provider in (None, "unknown", "inactive", "wrong"):
            self.connections.extend([{"id": "inactive", "integrationId": "slack", "status": "disabled"},
                                     {"id": "wrong", "integrationId": "hubspot"}])
            self.nodes[0]["toolConfiguration"]["integrationProviderId"] = provider
            with self.assertRaises(beam.BeamError) as err:
                self.check_draft()
            self.assertEqual(err.exception.code, "connections_missing")
        self.api.post.assert_not_called()

    def test_tool_free_draft_and_node_need_no_confirmation(self):
        self.nodes[:] = [{"id": "plain", "toolConfiguration": {"toolFunctionName": "GPTAction_Answer"}}]
        self.assertEqual(self.check_draft()["graphId"], "draft")
        self.api.t_get.assert_not_called()
        self.nodes.append(step("send", "slack"))
        args = argparse.Namespace(agent_id="agent", graph_id="draft", node_id="plain", params="{}")
        beam.cmd_test_node(self.api, args)
        self.api.post.assert_called_once()

    def test_test_node_says_so_when_beam_has_no_such_route(self):
        self.nodes[:] = [{"id": "plain", "toolConfiguration": {"toolFunctionName": "GPTAction_Answer"}}]
        args = argparse.Namespace(agent_id="agent", graph_id="draft", node_id="plain", params="{}")
        for message, code in (("Cannot POST /agent-graphs/test-node", "not_supported"),
                              ("Node not found", "api_error")):
            self.api.post.side_effect = beam.BeamError("Beam API error", code="api_error", status=404,
                                                       api_message=message)
            with self.assertRaises(beam.BeamError) as err:
                beam.cmd_test_node(self.api, args)
            self.assertEqual(err.exception.code, code)

    def test_test_node_cannot_bypass_nested_tool_consent(self):
        self.bind_live()
        nested = self.nodes[0]["toolConfiguration"]
        nested["id"] = "tool"
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeTools": [nested]}]
        args = argparse.Namespace(agent_id="agent", graph_id="draft", node_id="assistant", params="{}")
        with self.assertRaises(beam.BeamError) as err:
            beam.cmd_test_node(self.api, args)
        self.assertEqual(err.exception.extra["actions"][0]["toolId"], "tool")
        args.confirm_live = err.exception.extra["confirmationToken"]
        args.params = '{"to":"changed"}'
        with self.assertRaises(beam.BeamError) as err:
            beam.cmd_test_node(self.api, args)
        self.api.post.assert_not_called()
        args.confirm_live = err.exception.extra["confirmationToken"]
        beam.cmd_test_node(self.api, args)
        self.api.post.assert_called_once()

    def test_unverified_external_actions_cannot_pass_as_tool_free(self):
        for tool in ({"originalTool": {"integration": {"systemIntegrationIdentifier": "slack"}}},
                     {"originalTool": {"type": "custom_integration_tool"}},
                     {"toolFunctionName": "CustomApiTool_Crm"},
                     {"toolFunctionName": "BeamSystemAction_TriggerAgent"}):
            self.nodes[:] = [{"id": "external", "toolConfiguration": tool}]
            with self.subTest(tool=tool):
                self.assertIsNone(self.setup_report()["connectionsReady"])
                with self.assertRaises(beam.BeamError):
                    self.check_draft()
        self.api.post.assert_not_called()

    def test_auto_start_checks_proposed_bindings_and_restart_checks_before_stop(self):
        self.bind_live()
        tool = self.nodes[0]["toolConfiguration"]
        tool.update(id="send-config", testIntegrationProviderId="live")
        self.triggers = [{"id": "trigger", "agentGraphNodeId": "entry", "integrationProviderId": "live",
                          "configuration": {"beamAction": "NewMessage", "integrationIdentifier": "slack"},
                          "integrationData": {"id": "slack"}}]
        self.connections.append({"id": "safe", "integrationId": "slack"})
        args = argparse.Namespace(agent_id="agent", max_runs=3, trigger_connection=["trigger=safe"],
                                  tool_connection=[])
        with patch.object(beam, "_test_mode_status", return_value={"testMode": "off"}):
            with self.assertRaises(beam.BeamError) as err:
                beam.cmd_test_mode_start(self.api, args)
            self.assertEqual(err.exception.code, "connections_missing")
            self.api.t_post.assert_not_called()
            args.tool_connection = ["send=safe"]
            result = beam.cmd_test_mode_start(self.api, args)
            self.assertEqual(result["toolOverrides"], [{"agentToolConfigurationId": "send-config",
                                                       "integrationProviderId": "safe"}])
        self.assertEqual(tool["testIntegrationProviderId"], "live")
        args = argparse.Namespace(agent_id="agent", trigger="trigger", connection="safe", mode="test",
                                  node=None, tool=None, confirm_restart=True)
        with self.assertRaises(beam.BeamError) as err:
            beam.cmd_connections_set(self.api, args)
        self.assertEqual(err.exception.code, "connections_missing")
        self.api.t_delete.assert_not_called()
        self.api.t_post.assert_called_once()

    def test_mcp_preview_lists_actions_without_credentials(self):
        self.bind_live()
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeMcpIntegrations": [
            {"id": "mcp", "integrationId": "slack", "integrationProviderId": "live",
             "integration": {"name": "Slack"}, "tools": [{"toolId": "post", "secret": "never-print"}]}]}]
        action = self.require_confirmation()["actions"][0]
        self.assertEqual(action["tools"], [{"toolId": "post"}])
        self.assertEqual(action["liveConnection"]["name"], "Team Slack")

    def test_setup_link_escapes_ids_and_never_guesses_a_host(self):
        self.assertTrue(beam._integration_url(self.api, "a&b").endswith("integrationId=a%26b"))
        for origin in ("", "http://app.example.org", "https://a:b@app.example.org", "https://app.example.org/?token=x"):
            os.environ["BEAM_APP_URL"] = origin
            self.assertIsNone(beam._integration_url(self.api, "a"))

    def run_setup(self, answers=(), *, tty=True, dry_run=False):
        args = argparse.Namespace(agent_id="agent", dry_run=dry_run)
        readiness = {"ready": True, "graphId": "draft"}
        with patch.object(beam, "evaluate_agent_readiness", return_value=readiness), \
                patch("sys.stdin.isatty", return_value=tty), patch("sys.stderr", new_callable=io.StringIO) as err, \
                patch.object(err, "isatty", return_value=tty), patch("builtins.input", side_effect=answers) as prompt:
            result = beam.cmd_agent_setup(self.api, args)
            self.assertNotIn("never-print", err.getvalue() + str(prompt.call_args_list) + json.dumps(result))
            return result

    def save_test_binding(self, path, body):
        node = next(n for n in self.nodes if path == f"/agent-graphs/agent/nodes/{n['id']}/connection")
        expected = "test-slack" if node["id"] == "send" else "test-hubspot"
        self.assertEqual(body, {"mode": "test", "connectionId": expected})
        node["toolConfiguration"]["testIntegrationProviderId"] = body["connectionId"]

    def test_agent_setup_groups_actions_and_resumes_after_browser_approval(self):
        self.api.patch_with_body.side_effect = self.save_test_binding
        self.connections = [{"id": "test-hubspot", "integrationId": "hubspot", "status": "active",
                             "connectionName": "CRM Sandbox", "credentials": {"secret": "never-print"}}]

        def approve(url, new):
            self.assertIn("workspace-full-id/integrations?activeTab=not_connected&integrationId=slack", url)
            self.connections.append({"id": "test-slack", "integrationId": "slack", "status": "active",
                                     "connectionName": "Team Sandbox"})
            return True

        with patch.object(beam.webbrowser, "open", side_effect=approve) as browser:
            result = self.run_setup(["1", "yes", "1", "yes"])
            browser.assert_called_once()
            self.assertEqual(result["status"], "ready")
            self.assertTrue(result["firstRun"]["ready"])
            self.assertEqual(len(result["updated"]), 3)
            self.assertTrue(self.nodes[-1]["toolConfiguration"]["requiresConsent"])
            self.assertEqual(self.run_setup()["updated"], [])
            self.assertEqual(self.api.patch_with_body.call_count, 3)
            self.api.post.assert_not_called()
            self.api.t_post.assert_not_called()

    def test_agent_setup_dry_run_and_nonterminal_have_no_side_effects(self):
        with patch.object(beam.webbrowser, "open") as browser:
            with patch.dict(os.environ, {"BEAM_MANAGED_CONTEXT": "1"}):
                managed = self.run_setup()
            for result in (self.run_setup(dry_run=True), self.run_setup(tty=False), managed):
                self.assertEqual(result["status"], "review_required")
                self.assertEqual(len(result["firstRun"]["missing"]), 3)
                self.assertEqual(result["updated"], [])
            browser.assert_not_called()
        self.api.patch_with_body.assert_not_called()

    def test_agent_setup_explains_blocked_graph_before_missing_connections(self):
        with patch.object(beam, "evaluate_agent_readiness", return_value={"ready": False, "graphId": "draft"}):
            plan = beam._setup_plan(self.api, "agent")
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(plan["nextStep"], "beam agent-builder readiness agent")
        self.assertIn("graph", plan["firstRun"]["summary"].lower())
        self.assertEqual(len(plan["groups"]), 2)

    def test_agent_setup_shows_underlying_function_and_another_account_link(self):
        self.nodes[0]["toolConfiguration"]["originalTool"]["toolFunctionName"] = "HubSpot_GetCompany"
        self.connections = [{"id": "test-hubspot", "integrationId": "hubspot", "status": "active"}]
        report = self.authorize()
        with patch("sys.stderr", new_callable=io.StringIO) as err, patch("builtins.input", return_value=""):
            self.assertIsNone(beam._choose_test_account(report))
            self.assertIn("HubSpot_GetCompany", err.getvalue())
            self.assertIn(report["setupUrl"], err.getvalue())

    def test_agent_setup_timeout_preserves_the_link_without_relaunching(self):
        ticks = iter(range(0, 1000, 31))
        with patch.object(beam.webbrowser, "open", return_value=False) as browser, \
                patch.object(beam.time, "monotonic", side_effect=ticks):
            result = self.run_setup()
        self.assertEqual(result["status"], "timed_out")
        browser.assert_called_once_with(result["firstRun"]["missing"][0]["nextStep"], new=2)
        self.api.patch_with_body.assert_not_called()

    def test_agent_setup_does_not_replace_an_existing_binding_or_apply_declined_group(self):
        self.api.patch_with_body.side_effect = self.save_test_binding
        self.connections = [{"id": "test-" + name, "integrationId": name, "status": "active"}
                            for name in ("hubspot", "slack")]
        self.nodes[0]["toolConfiguration"]["testIntegrationProviderId"] = "test-hubspot"
        result = self.run_setup(["1", "yes", "1", "no"])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(result["updated"]), 1)
        self.api.patch_with_body.assert_called_once_with("/agent-graphs/agent/nodes/meetings/connection",
                                                        {"mode": "test", "connectionId": "test-hubspot"})
        self.assertEqual([a["nodeId"] for a in result["firstRun"]["missing"]], ["send"])

    def test_agent_setup_rechecks_draft_after_user_confirms(self):
        self.connections = [{"id": "test-hubspot", "integrationId": "hubspot", "status": "active"}]

        def answers():
            yield "1"
            self.nodes[-1]["toolConfiguration"]["requiresConsent"] = False
            yield "yes"

        try:
            self.assertEqual(self.run_setup(answers())["status"], "blocked")
        except beam.BeamError as error:
            self.assertEqual(error.code, "validation_error")
        self.api.patch_with_body.assert_not_called()

    def test_agent_setup_binds_only_selected_nested_account(self):
        tool = dict(self.nodes[-1]["toolConfiguration"], id="tool-send")
        self.nodes[:] = [{"id": "assistant", "agentGraphNodeTools": [tool]}]
        self.connections = [{"id": key, "status": "active", "integrationId": "slack"}
                            for key in ("first", "second", "live")]
        self.triggers.append({"id": "trigger", "integrationProviderId": "live"})

        def save(path, body):
            self.assertEqual(path, "/agent-graphs/agent/nodes/assistant/connection")
            self.assertEqual(body, {"mode": "test", "connectionId": "second", "toolConfigurationId": "tool-send"})
            tool["testIntegrationProviderId"] = body["connectionId"]

        self.api.patch_with_body.side_effect = save
        self.assertEqual(self.run_setup(["3"])["status"], "cancelled")
        self.assertEqual(self.run_setup(["2", "yes"])["status"], "ready")
        self.api.patch_with_body.assert_called_once()

    def test_agent_setup_stops_mid_group_when_permissions_change(self):
        self.connections = [{"id": "test-hubspot", "integrationId": "hubspot", "status": "active",
                             "grantedScopes": ["read"]}]

        def save(path, body):
            self.save_test_binding(path, body)
            self.connections[0]["grantedScopes"] = ["read", "write"]

        self.api.patch_with_body.side_effect = save
        with self.assertRaises(beam.BeamError) as err:
            self.run_setup(["1", "yes"])
        self.assertEqual(err.exception.code, "validation_error")
        self.assertEqual([row["nodeId"] for row in err.exception.extra["updated"]], ["company"])
        self.api.patch_with_body.assert_called_once()

    def test_agent_setup_does_not_open_browser_for_a_replaced_draft(self):
        initial = beam._setup_plan
        def switch_after_plan(api, agent_id):
            report = initial(api, agent_id)
            draft = self.graphs.pop("draft")
            draft["id"] = "replacement"
            self.graphs["replacement"] = draft
            return report
        with patch.object(beam, "_setup_plan", side_effect=switch_after_plan), \
                patch.object(beam.webbrowser, "open") as browser, self.assertRaises(beam.BeamError):
            self.run_setup()
        browser.assert_not_called()
        self.api.patch_with_body.assert_not_called()

    def authorize(self, resume=None, launch=False):
        args = argparse.Namespace(agent_id="agent", integration_id="hubspot", open=launch, resume=resume)
        return beam.cmd_connections_authorize(self.api, args)

    def test_browser_return_groups_draft_actions_and_only_offers_matching_accounts(self):
        with patch.object(beam.webbrowser, "open", return_value=True) as browser:
            start = self.authorize(launch=True)
            self.assertEqual(start["status"], "authorization_required")
            self.assertTrue(start["browserOpened"])
            browser.assert_called_once_with(start["setupUrl"], new=2)
            self.assertIn("workspace-full-id/integrations?activeTab=not_connected&integrationId=hubspot",
                          start["setupUrl"])
            account = {"id": "account", "status": "active", "connectionName": "Sales",
                       "integrationId": "hubspot", "grantedScopes": ["companies.read"],
                       "credentials": {"token": "do-not-print"}}
            others = [dict(account, id="wrong", integrationId="hubspot-extended"),
                      dict(account, id="other", workspaceId="other-workspace"),
                      dict(account, id="waiting", status="pending"), dict(account, id="unknown", status=None)]
            polls = iter([others, others + [account]])
            self.api.t_get.side_effect = lambda path, params=None: (
                next(polls) if path == "/integration-provider/connected-integrations" else self.t_get(path, params))
            with patch.object(beam.time, "sleep") as sleep:
                result = self.authorize(start["setupId"])
            sleep.assert_called_once()
            self.assertEqual(browser.call_count, 1)
        self.assertEqual(result["status"], "review_account")
        self.assertEqual([a["nodeId"] for a in result["actions"]], ["company", "meetings"])
        self.assertEqual([c["id"] for c in result["accounts"]], ["account"])
        self.assertEqual(result["accounts"][0]["scopes"], ["companies.read"])
        self.assertNotIn("do-not-print", json.dumps(result))
        self.assertFalse(any(name not in ("get", "t_get") for name, _, _ in self.api.method_calls))

    def test_timeout_is_resumable_and_does_not_reopen_browser(self):
        with patch.object(beam.webbrowser, "open", side_effect=OSError) as browser:
            start = self.authorize(launch=True)
            self.assertFalse(start["browserOpened"])
            with patch.object(beam.time, "monotonic", side_effect=[0, 31]):
                pending = self.authorize(start["setupId"])
            self.assertEqual(pending["status"], "timed_out")
            self.assertEqual(pending["nextStep"], start["nextStep"])
            self.assertEqual(pending["setupUrl"], start["setupUrl"])
            browser.assert_called_once()

    def test_resume_rejects_workspace_draft_and_approval_drift(self):
        setup = self.authorize()["setupId"]
        self.api.workspace_id = "other"
        with self.assertRaises(beam.BeamError):
            self.authorize(setup)
        self.api.workspace_id = "workspace-full-id"
        self.nodes[0]["id"] = "replacement"
        with self.assertRaises(beam.BeamError):
            self.authorize(setup)
        self.nodes[0]["id"] = "company"

        def change_approval(path, params=None):
            if path != "/integration-provider/connected-integrations":
                return self.t_get(path, params)
            self.nodes[-1]["toolConfiguration"]["requiresConsent"] = False
            return [{"status": "active", "id": "conn", "integrationId": "hubspot"}]
        self.api.t_get.side_effect = change_approval
        with self.assertRaises(beam.BeamError):
            self.authorize(setup)

    def test_resume_rechecks_approval_on_another_steps_nested_tool(self):
        nested = step("post", "slack", True)["toolConfiguration"]
        nested["id"] = "slack-post"
        self.nodes.append({"id": "assistant", "agentGraphNodeTools": [nested]})
        setup = self.authorize()["setupId"]
        nested["requiresConsent"] = False
        with self.assertRaisesRegex(beam.BeamError, "draft actions changed"):
            self.authorize(setup)

    def test_reuse_never_selects_a_default_or_offers_a_live_account(self):
        self.nodes[0]["toolConfiguration"]["integrationProviderId"] = "live"
        self.triggers = [{"id": "inbound", "integrationProviderId": "trigger"}]
        published = step("published", "hubspot")
        published["toolConfiguration"]["integrationProviderId"] = "published"
        self.graphs["live"] = {"id": "live", "isActive": True, "nodes": [published]}
        self.connections = [{"id": c, "status": "active", "integrationId": "hubspot", "isDefault": c == "one"}
                            for c in ("one", "two", "live", "trigger", "published")]
        with patch.object(beam.webbrowser, "open") as browser:
            result = self.authorize(launch=True)
            browser.assert_not_called()
        self.assertEqual(result["status"], "review_account")
        self.assertEqual([c["id"] for c in result["accounts"]], ["one", "two"])
        self.assertIsNone(result["accounts"][0]["scopes"])
        for node in self.nodes[:2]:
            node["toolConfiguration"]["testIntegrationProviderId"] = "two"
        self.assertEqual(self.authorize()["status"], "already_bound")

    def test_reject_unrelated_connector_and_suppress_browser_on_managed_host(self):
        with patch.dict(os.environ, {"BEAM_MANAGED_CONTEXT": "1"}), patch.object(beam.webbrowser, "open") as browser:
            self.assertFalse(self.authorize(launch=True)["browserOpened"])
            browser.assert_not_called()
        self.nodes[:] = self.nodes[2:]
        with self.assertRaises(beam.BeamError):
            self.authorize()

    def test_lost_approval_stops_deploy_before_publish(self):
        spec = {"agentName": "Sales Call Register", "nodes": [
            {"key": "entry", "name": "Entry", "objective": "Start", "is_entry": True,
             "edges": [{"target": "send"}]},
            {"key": "send", "name": "Post", "objective": "send"}],
            "integrations": [{"node_key": "send", "tool_function_name": "slack_v2-post-message",
                              "tool_name": "Post", "requires_consent": True}]}
        args = argparse.Namespace(spec_file="unused", agent_id=None, dry_run=False, publish=True)
        self.api.post.return_value = {"agentId": "agent", "draftGraphId": "draft"}
        self.api.get.side_effect = [{"nodes": [self.nodes[-1]]}, step("send", "slack", False)]
        with patch.object(beam, "_read_json_file", return_value=spec), patch.object(beam, "_prepare_models"), \
                patch.object(beam, "_http") as save, self.assertRaises(beam.BeamError) as err:
            beam.cmd_deploy(self.api, args)
        self.assertTrue(save.call_args.kwargs["body"]["node"]["toolConfiguration"]["requiresConsent"])
        self.assertEqual(err.exception.extra["nodeId"], "send")
        self.assertIs(err.exception.extra["savedConsent"], False)
        self.api.patch.assert_not_called()

    def test_approval_edits_are_read_back(self):
        self.api.get.side_effect = None
        args = argparse.Namespace(node_file="unused", agent_id="agent", graph_id="draft")
        for expected in (True, False):
            node = step("send", "slack", expected)
            with patch.object(beam, "_read_json_file", return_value=node):
                self.api.get.return_value = node
                self.assertTrue(beam.cmd_update_node(self.api, args)["updated"])
                self.api.get.return_value = step("send", "slack", not expected)
                with self.assertRaises(beam.BeamError):
                    beam.cmd_update_node(self.api, args)


if __name__ == "__main__":
    unittest.main()
