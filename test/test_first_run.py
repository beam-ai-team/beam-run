"""Offline regression tests for draft setup. No real credentials or writes."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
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
        env = patch.dict(os.environ, {"BEAM_APP_URL": "https://app.example.org", "BEAM_LOCAL_DEV": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.api = Mock(base="https://api.example.org", workspace_id="workspace-full-id")
        self.nodes = [step("company", "hubspot"), step("meetings", "hubspot"), step("send", "slack", True)]
        self.api.get.return_value = {"graph": {"id": "draft", "nodes": self.nodes, "isDraft": True}}
        self.api.t_get.return_value = {"connectedIntegrations": []}

    def setup_report(self, valid=True):
        return beam._draft_setup(self.api, "agent", "draft", valid)

    def test_graph_passes_while_two_apps_are_missing(self):
        with patch.object(beam, "evaluate_agent_readiness", return_value={"ready": True, "graphId": "draft"}):
            report = beam.cmd_readiness(self.api, argparse.Namespace(agent_id="agent"))
        self.api.get.assert_called_once_with("/agent-graphs/agent", params={"graphId": "draft"})
        self.assertTrue(report["ready"])
        setup = report["firstRun"]
        self.assertFalse(setup["ready"])
        self.assertFalse(setup["connectionsReady"])
        self.assertEqual(len(setup["missing"]), 3)
        self.assertEqual(len({r["nextStep"] for r in setup["missing"]}), 2)
        self.assertEqual(setup["missing"][0]["nextStep"],
                         "https://app.example.org/workspace-full-id/integrations?activeTab=not_connected&integrationId=hubspot")
        self.assertTrue(setup["approvals"][-1]["requiresConsent"])

    def test_manual_setup_uses_only_active_draft_bindings(self):
        self.api.t_get.return_value = [{"id": "test-" + name, "integrationId": name, "secret": "never-print"}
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
        self.api.get.return_value = {"graph": {"id": "live", "nodes": self.nodes}}
        self.assertIsNone(self.setup_report()["connectionsReady"])
        self.api.get.return_value = {"graph": {"id": "draft", "nodes": self.nodes}}
        self.api.t_get.side_effect = beam.BeamError("forbidden")
        self.assertIsNone(self.setup_report()["connectionsReady"])
        self.assertFalse(self.setup_report()["ready"])

    def test_setup_link_escapes_ids_and_never_guesses_a_host(self):
        self.assertTrue(beam._integration_url(self.api, "a&b").endswith("integrationId=a%26b"))
        for origin in ("", "http://app.example.org", "https://a:b@app.example.org", "https://app.example.org/?token=x"):
            os.environ["BEAM_APP_URL"] = origin
            self.assertIsNone(beam._integration_url(self.api, "a"))

    def authorize(self, resume=None, launch=False):
        self.api.get.side_effect = lambda path, params=None: (
            {"graphs": [{"id": "draft", "isDraft": True}]} if path.endswith("history/agent")
            else {"graph": {"id": "draft", "nodes": self.nodes, "isDraft": True}})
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
            self.api.t_get.side_effect = [others, others + [account]]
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
        def change_approval(path):
            self.nodes[-1]["toolConfiguration"]["requiresConsent"] = False
            return [{"status": "active", "id": "conn", "integrationId": "hubspot"}]
        self.api.t_get.side_effect = change_approval
        with self.assertRaises(beam.BeamError):
            self.authorize(setup)

    def test_reuse_never_selects_a_default_or_offers_a_live_account(self):
        self.nodes[0]["toolConfiguration"]["integrationProviderId"] = "live"
        self.api.t_get.return_value = [{"id": c, "status": "active", "integrationId": "hubspot",
                                        "isDefault": c == "one"} for c in ("one", "two", "live")]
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
        self.nodes = self.nodes[2:]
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
