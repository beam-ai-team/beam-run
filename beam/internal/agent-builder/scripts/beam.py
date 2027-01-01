#!/usr/bin/env python3
"""
beam.py - Beam Agent Builder CLI

A single, dependency-free command-line tool for building and deploying
Beam AI agents. It turns an agent spec (JSON) into a deployed Beam agent:
creating/updating the graph, attaching integration tools, re-linking
parameters, verifying links, configuring triggers/webhooks, and publishing.

Standard library only - no pip install, no node_modules. Runs anywhere
Python 3.8+ exists.

--------------------------------------------------------------------------
CREDENTIALS
--------------------------------------------------------------------------
Resolved automatically, first hit wins. There is no .env file:

  BEAM_API_KEY        env var; `beam` sets it from what `beam login` saved
  BEAM_WORKSPACE_ID   env var; `beam` sets it to the workspace of this session
  BEAM_API_URL        env var, else https://api.beamstudio.ai. Loopback URLs
                      require BEAM_LOCAL_DEV=1 so a developer shell cannot
                      redirect a production plugin installation.

So the normal invocation carries no credentials at all:

  beam agent-builder validate

NEVER ask the user to paste an API key into the chat. If the key is missing the
command exits 3 and says to run `beam login`; if the workspace is missing it
exits 2 and says to run `beam workspace list` / `beam workspace <id>`.

--------------------------------------------------------------------------
ERRORS
--------------------------------------------------------------------------
Failures print {"ok": false, "code", "error", "next"} to stdout and exit with a
categorical status matching the `beam` shell CLI: 1 internal, 2 validation,
3 auth, 5 network. "next" names the command to run. Human progress goes to
stderr - callers must not merge it into stdout with 2>&1 before parsing.

--------------------------------------------------------------------------
QUICK START
--------------------------------------------------------------------------
  python3 beam.py validate                         # check credentials
  python3 beam.py search-tools gmail               # find integration tools
  python3 beam.py models                           # live model catalog + default
  python3 beam.py docs "loop node"                 # search the live docs, read the page
  python3 beam.py deploy spec.json                 # create agent (DRAFT)
  python3 beam.py deploy spec.json --agent-id ID   # update existing agent
  python3 beam.py deploy spec.json --publish --confirm publish   # create + go live
  python3 beam.py get-nodes AGENT_ID               # inspect an agent

Run `python3 beam.py --help` or `python3 beam.py <command> --help` for the
full command list. Every command prints a JSON result to stdout; progress
and diagnostics go to stderr. A non-zero exit code means the command failed.

--------------------------------------------------------------------------
SPEC FORMAT
--------------------------------------------------------------------------
See references/spec-format.md in the skill folder for the full schema.
A minimal spec:

  {
    "agentName": "My Agent",
    "agentDescription": "What it does",
    "nodes": [
      { "key": "entry", "name": "Entry", "objective": "Entry Node",
        "is_entry": true, "edges": [{ "target": "do-work" }] },
      { "key": "do-work", "name": "Do Work", "objective": "Process input",
        "prompt": "## Role:\n...\n## Task:\n...\n## Context:\n```\n{input}\n```\n## Rules:\n1. ...",
        "input_params": [{ "name": "input", "description": "...",
                           "type": "string", "fill_type": "ai_fill", "position": 0 }],
        "output_params": [{ "name": "result", "description": "...",
                            "type": "string", "position": 0 }],
        "edges": [] }
    ],
    "integrations": []
  }
"""

import argparse
import concurrent.futures
import copy
import datetime as dt
import functools
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

try:  # Python 3.9+; keep the CLI usable on its documented Python 3.8 floor.
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - exercised only on Python 3.8
    ZoneInfo = None

# Offline fallback only. The live default comes from the workspace's model
# catalog (GET /custom-tool/preferred-models, the entry flagged ``isDefault``),
# resolved once per run by ``resolve_default_model``; node builders read
# ``default_node_model()``. Keep this constant in step with the catalog's
# current default so an offline dry-run shows the same token.
DEFAULT_NODE_MODEL = "GEMINI_3_FLASH"
_DEFAULT_MODEL = {"value": None, "source": "fallback", "note": None}
_MODEL_CATALOG = {"models": None}
_MODEL_CHECK = {"warnings": []}
DOCS_BASE_URL = os.environ.get("BEAM_DOCS_URL", "https://docs.beam.ai").rstrip("/")
HTTP_TIMEOUT = 120
MAX_PARALLEL = 8


class BeamError(Exception):
    """Any expected, user-facing failure (bad input, API error, missing creds).

    Carries a machine-branchable `code` and, wherever possible, the concrete
    `next_step` to take. Codes and the exit codes they map to match the `beam`
    shell CLI, so an agent can branch the same way against either tool.
    """

    def __init__(self, message, code="internal_error", next_step=None, status=None,
                 api_message=None, extra=None):
        super().__init__(message)
        self.code = code
        self.next_step = next_step
        self.status = status
        self.api_message = api_message
        self.extra = extra or {}


# code -> process exit status (mirrors bin/beam: 1 internal, 2 validation,
# 3 auth, 5 network). Anything unmapped is an internal error.
EXIT_CODES = {
    "internal_error": 1,
    "validation_error": 2,
    "bad_request": 2,
    "confirmation_required": 2,
    "auth_error": 3,
    "not_found": 4,
    "network_error": 5,
    "api_error": 5,
    "test_mode_active": 6,
    "test_mode_inactive": 7,
    "test_runs_exhausted": 8,
    "permission_denied": 9,
    "connections_missing": 10,
}


# ===========================================================================
# Credentials
# ===========================================================================

DEFAULT_API_URL = "https://api.beamstudio.ai"


def _is_loopback_url(url):
    """Return whether *url* targets localhost or a loopback address."""
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return False
    return host in {"localhost", "127.0.0.1", "::1"}


def _local_development_enabled():
    return os.environ.get("BEAM_LOCAL_DEV") == "1"


def _config_dir():
    """Resolve the shared CLI credentials directory without dev-shell leakage."""
    configured = os.environ.get("BEAM_CONFIG_DIR") or ""
    legacy_dev_dir = os.path.expanduser("~/.config/beam-local")
    if configured == legacy_dev_dir and not _local_development_enabled():
        return os.path.expanduser("~/.config/beam")
    return configured or os.path.expanduser("~/.config/beam")


def _base_url():
    candidate = os.environ.get("BEAM_API_URL", "").strip()
    if (os.environ.get("BEAM_MANAGED_CONTEXT") == "1"
            and (not candidate or _is_loopback_url(candidate) and not _local_development_enabled())):
        # A host's key is for the address it came with, so production never takes its place.
        raise BeamError("BEAM_API_URL is empty, or a localhost address without BEAM_LOCAL_DEV=1.",
                        code="validation_error", next_step="Correct BEAM_API_URL in the host.")
    if _is_loopback_url(candidate) and not _local_development_enabled():
        return DEFAULT_API_URL
    if candidate and not candidate.lower().startswith("https://") and not _is_loopback_url(candidate):
        raise BeamError("BEAM_API_URL must start with https://, or the API key would travel unencrypted.",
                        code="validation_error", next_step="Run `beam login` with your workspace's https:// address, or correct BEAM_API_URL where it is set.")
    return candidate or DEFAULT_API_URL


def resolve_creds():
    """Return (api_key, workspace_id, base_url).

    They come from the environment, where `beam` puts those of the instance and workspace
    this session uses. The URL defaults to the public Beam API.

    Never ask the user to paste an API key into the chat - if nothing resolves,
    the fix is `beam login`, which stores it once for the CLI and this script.
    """
    api_key = os.environ.get("BEAM_API_KEY", "").strip()
    workspace_id = os.environ.get("BEAM_WORKSPACE_ID", "").strip()
    base_url = _base_url()

    if not api_key:
        raise BeamError(
            "Not signed in to Beam.",
            code="auth_error",
            next_step="Run `beam login` and approve in the browser. Do not ask the user "
                      "for an API key.",
        )
    if not re.fullmatch("[!-~]+", api_key):  # a header holds printable characters only
        raise BeamError(
            "The Beam API key has a space, a line break or another character that no key has.",
            code="auth_error",
            next_step="Run `beam login --replace`, or correct BEAM_API_KEY where it is set.",
        )
    if not workspace_id:
        raise BeamError(
            "No Beam workspace selected.",
            code="validation_error",
            next_step="Run `beam workspace list <search>` to find the right one, then "
                      "`beam workspace <id>`. Do not guess - picking the wrong workspace "
                      "makes the agent list look empty.",
        )
    return api_key, workspace_id, base_url.rstrip("/")


# ===========================================================================
# HTTP layer (stdlib urllib)
# ===========================================================================

def _record_managed_http_status(status):
    """Latest numeric API response only; the host owns this ephemeral file."""
    path = os.environ.get("BEAM_MANAGED_HTTP_STATUS_FILE")
    if os.environ.get("BEAM_MANAGED_CONTEXT") == "1" and path and isinstance(status, int) and 100 <= status <= 599:
        with open(path, "w", encoding="ascii") as stream:
            stream.write(str(status))


class KeepCredentialsAtSameAddress(urllib.request.HTTPRedirectHandler):
    """urllib drops unredirected headers at every redirect. At the same address they are still needed."""

    def redirect_request(self, req, *args):
        new = super().redirect_request(req, *args)
        if new is not None and urllib.parse.urlsplit(new.full_url)[:2] == urllib.parse.urlsplit(req.full_url)[:2]:
            for name, value in req.unredirected_hdrs.items():
                if not name.lower().startswith("content-"):  # of a body the new request does not have
                    new.add_unredirected_header(name, value)
        return new


urllib.request.install_opener(urllib.request.build_opener(KeepCredentialsAtSameAddress))


_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
_ID_ARGUMENTS = ("agent_id", "graph_id", "node_id", "node_ids", "edge_id", "trigger_id", "entry_node_id", "source_node_id",
                 "target_node_id", "rewire_to", "integration_id", "node", "tool", "trigger", "connection", "task")


def _check_ids(args):
    """An id becomes part of an address, so one with a slash or a question mark would reach another operation."""
    for name in _ID_ARGUMENTS:
        value = getattr(args, name, None)
        for one in value if isinstance(value, list) else [value]:
            if one is not None and not _ID.fullmatch(one):
                raise BeamError(f"{one!r} is not an id.", code="validation_error",
                                next_step="Ids have only letters, digits, - and _. Copy it from the command that lists it.")


# What this command has changed in Beam so far. An error that comes later has to say so: to run the command again would do it twice.
# sending: the address of a change on its way. lost: of one whose answer never came. approvals: by step, what has to be saved and isn't surely yet.
_DONE = {"saved": False, "published": False, "sending": None, "lost": None, "ids": {}, "approvals": {}}
_NEVER_SENT = (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)


def _unknown(method, path, why):
    """A change whose answer is lost. Beam may have made it, so this never says that it didn't."""
    _DONE.update(sending=None, lost=path)
    return BeamError(f"{method} {path}: {why}. It is unknown if Beam made this change.", code="network_error", extra={"outcome": "unknown"})


def _publishes(path):
    return bool(re.fullmatch(r"/agent-graphs/[^/]+/publish", path or ""))


def _note_change(path, answer):
    _DONE["saved"] = True
    answer = answer if isinstance(answer, dict) else {}
    found = {"agentId": answer.get("agentId"), "graphId": answer.get("draftGraphId")}
    if path == "/agent-trigger":
        found["triggerId"] = answer.get("id")
    if _publishes(path):
        _DONE["published"] = True
        found["graphId"] = path.split("/")[2]
    _DONE["ids"].update({k: v for k, v in found.items() if v})


def _http(method, url, headers, body=None, params=None, timeout=HTTP_TIMEOUT):
    """Perform an HTTP request; return parsed JSON (or {} when the body is empty)."""
    changes = method != "GET"
    path = urllib.parse.urlsplit(url)
    if path.query or path.fragment or re.search(r"[^A-Za-z0-9_/.~-]|/\.{1,2}(/|$)", path.path):
        raise BeamError("An id in this request has characters that no id has. This request was not sent.", code="validation_error")
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        url = url + ("&" if "?" in url else "?") + query
    data = None
    headers = dict(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method)
    for name, value in headers.items():
        # urllib repeats ordinary headers, the key among them, at the address a redirect names.
        req.add_unredirected_header(name, value)
    path = path.path
    try:
        _DONE["sending"] = path if changes else None
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _record_managed_http_status(resp.status)
            text = resp.read().decode("utf-8", errors="replace")
        answer = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        if changes:
            raise _unknown(method, path, "the answer is not from Beam's API") from None
        raise BeamError(f"{method} {path}: the answer is not from Beam's API.", code="network_error",
                        next_step="A proxy or a sign-in page of your network may have answered. Run `beam doctor`.") from None
    except urllib.error.HTTPError as exc:
        _DONE["sending"] = None
        _record_managed_http_status(exc.code)
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        if changes and (exc.code >= 500 or exc.code == 408):
            raise _unknown(method, path, f"the server failed ({exc.code}) {detail[:300]}".rstrip()) from exc
        api_message = _api_error_message(detail)
        if exc.code in (401, 403):
            raise BeamError(
                f"Authentication failed ({exc.code}) on {path}. "
                f"Your Beam API key may be invalid or expired. {detail}",
                code="auth_error",
                next_step="Run `beam login` and approve in the browser, then retry.",
                status=exc.code, api_message=api_message,
            )
        raise BeamError(
            f"{method} {path} failed ({exc.code}): {detail}",
            code="api_error",
            next_step="Check the request payload against references/spec-format.md; "
                      "if it looks right, run `beam doctor`.",
            status=exc.code, api_message=api_message,
        )
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
        if changes and not isinstance(reason, _NEVER_SENT):
            raise _unknown(method, path, f"no answer came back ({reason})") from exc
        _DONE["sending"] = None
        raise BeamError(
            f"{method} {url} failed: cannot reach the Beam API ({reason})." + (" This change was not sent." if changes else ""),
            code="network_error",
            next_step="Check your connection and BEAM_API_URL, then run `beam doctor`.",
        ) from exc
    _DONE["sending"] = None
    if changes:
        _note_change(path, answer)
    return answer


def _api_error_message(detail):
    try:
        body = json.loads(detail)
    except (TypeError, ValueError):
        return (detail or "").strip() or None
    if not isinstance(body, dict):
        return None
    message = body.get("message") or body.get("error")
    if isinstance(message, list):
        message = "; ".join(str(item) for item in message)
    return str(message) if message else None


def _api_headers(api_key, workspace_id):
    return {"x-api-key": api_key, "current-workspace-id": workspace_id}


class Api:
    """Thin client carrying credentials so commands stay terse."""

    def __init__(self, api_key, workspace_id, base_url):
        self.api_key = api_key
        self.workspace_id = workspace_id
        self.base = base_url
        self._bearer = None
        self._bearer_expires = 0

    def _headers_for(self, path):
        """Return the auth headers accepted by the requested API surface.

        Most Beam APIs accept ``x-api-key`` directly.  The production
        ``/agent-graphs`` routes also require a short-lived Bearer token on
        newer deployments, even when the same key is accepted by ``/agent``.
        Send both for graph calls so the builder remains compatible with both
        server versions.
        """
        headers = _api_headers(self.api_key, self.workspace_id)
        if path.startswith("/agent-graphs"):
            headers["Authorization"] = "Bearer " + self._bearer_token()
        return headers

    # -- API-key endpoints, with Bearer added for agent-graph routes --------
    def get(self, path, params=None):
        return _http("GET", self.base + path,
                     self._headers_for(path), params=params)

    def post(self, path, body):
        return _http("POST", self.base + path,
                     self._headers_for(path), body=body)

    def put(self, path, body):
        return _http("PUT", self.base + path,
                     self._headers_for(path), body=body)

    def patch(self, path, body=None):
        return _http("PATCH", self.base + path,
                     self._headers_for(path), body=body)

    # -- Bearer-JWT endpoints (triggers, webhooks) --------------------------
    def _bearer_token(self):
        """Triggers/webhooks need a JWT; exchange the API key and cache it."""
        if self._bearer and time.time() < self._bearer_expires - 300:
            return self._bearer
        try:
            req = urllib.request.Request(
                self.base + "/auth/access-token",
                data=json.dumps({"apiKey": self.api_key}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                _record_managed_http_status(resp.status)
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            _record_managed_http_status(exc.code)
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            refused = exc.code in (400, 401, 403)
            raise BeamError(f"Beam did not accept the saved sign-in ({exc.code}): {detail[:300]}" if refused else f"Beam's sign-in service failed ({exc.code}): {detail[:300]}",
                            code="auth_error" if refused else "network_error", status=exc.code,
                            next_step="Run `beam login --replace` and approve in the browser." if refused else "Run `beam doctor`.")
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise BeamError(f"Could not reach {self.base}/auth/access-token: {getattr(exc, 'reason', None) or exc}", code="network_error",
                            next_step="Check your connection and BEAM_API_URL, then run `beam doctor`.")
        token = data.get("idToken") if isinstance(data, dict) else None
        if not token:
            raise BeamError("Beam's sign-in service gave no token.", code="network_error", next_step="Run `beam doctor`.")
        self._bearer = token
        self._bearer_expires = time.time() + 55 * 60
        return token

    def _bearer_headers(self):
        return {"Authorization": "Bearer " + self._bearer_token(),
                "current-workspace-id": self.workspace_id}

    def t_get(self, path, params=None):
        return _http("GET", self.base + path, self._bearer_headers(), params=params)

    def t_post(self, path, body):
        return _http("POST", self.base + path, self._bearer_headers(), body=body)

    def t_patch(self, path, body):
        return _http("PATCH", self.base + path, self._bearer_headers(), body=body)

    def t_delete(self, path):
        return _http("DELETE", self.base + path, self._bearer_headers())


def _parallel(fn, items):
    """Run fn over items concurrently, preserving order. Used for batch GETs."""
    items = list(items)
    if not items:
        return []
    if len(items) == 1:
        return [fn(items[0])]
    workers = min(MAX_PARALLEL, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


# ===========================================================================
# Helpers
# ===========================================================================

def _g():
    return str(uuid.uuid4())


def _to_camel(name):
    """'Send Email' -> 'SendEmail'. Mirrors the platform's toCamel exactly."""
    spaced = re.sub(r"[^a-zA-Z0-9]", " ", name or "")
    upped = re.sub(r"\b\w", lambda m: m.group(0).upper(), spaced)
    return upped.replace(" ", "")


def _tool_function_name(tool_name):
    return "GPTAction_Custom_" + _to_camel(tool_name or "")


def _provider_priority(provider):
    """Sort key for integration tools: nango first, then pipedream, then rest."""
    p = (provider or "").lower()
    if "nango" in p:
        return 0
    if "pipedream" in p:
        return 1
    return 2


def _coerce_fallback_models(value):
    """The API wants fallbackModels as a comma-separated string with no spaces
    (or null). Accept a spec value that is a list, a string, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if str(v).strip()]
        return ",".join(parts) or None
    return str(value).replace(" ", "") or None


def _read_json_file(path, label="file"):
    p = Path(path)
    if not p.is_file():
        raise BeamError(f"{label} not found: {path}")
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as exc:
        raise BeamError(f"{label} is not valid JSON ({path}): {exc}")


def _read_text_file(path, label="file"):
    p = Path(path)
    if not p.is_file():
        raise BeamError(f"{label} not found: {path}")
    return p.read_text()


def _resolve_condition_group_refs(groups, node_ids):
    """Resolve spec-key references inside rule_based condition_groups to UUIDs.

    sourceNodeKey -> sourceNodeId, comparisonNodeKey -> comparisonNodeId.
    A rule that already carries a UUID is left untouched.
    """
    if not isinstance(groups, list):
        return groups
    out = []
    for group in groups:
        if not isinstance(group, dict):
            out.append(group)
            continue
        new_group = dict(group)
        rules = group.get("rules")
        if isinstance(rules, list):
            new_rules = []
            for rule in rules:
                if not isinstance(rule, dict):
                    new_rules.append(rule)
                    continue
                r = dict(rule)
                if r.get("sourceNodeKey") and not r.get("sourceNodeId"):
                    key = r["sourceNodeKey"]
                    if key not in node_ids:
                        raise BeamError(
                            f"condition_groups: sourceNodeKey '{key}' is not a node key. "
                            f"Available: {sorted(node_ids)}"
                        )
                    r["sourceNodeId"] = node_ids[key]
                    r.pop("sourceNodeKey", None)
                if r.get("comparisonNodeKey") and not r.get("comparisonNodeId"):
                    key = r["comparisonNodeKey"]
                    if key not in node_ids:
                        raise BeamError(
                            f"condition_groups: comparisonNodeKey '{key}' is not a node key. "
                            f"Available: {sorted(node_ids)}"
                        )
                    r["comparisonNodeId"] = node_ids[key]
                    r.pop("comparisonNodeKey", None)
                new_rules.append(r)
            new_group["rules"] = new_rules
        out.append(new_group)
    return out


def _resolve_wait_node_refs(config, node_ids):
    """Resolve a waitingNode's linkedNodeKey (spec key) to linkedAgentGraphNodeId."""
    if not isinstance(config, dict) or not config.get("linkedNodeKey"):
        return config
    out = dict(config)
    if out.get("linkedAgentGraphNodeId"):
        out.pop("linkedNodeKey", None)
        return out
    key = out["linkedNodeKey"]
    if key not in node_ids:
        raise BeamError(
            f"waitingNode: linkedNodeKey '{key}' is not a node key. "
            f"Available: {sorted(node_ids)}"
        )
    out["linkedAgentGraphNodeId"] = node_ids[key]
    out.pop("linkedNodeKey", None)
    return out


def _resolve_loop_node_refs(config, node_ids):
    """Resolve a loopingNode's nodeConfigurations spec-key references to UUIDs.

    A variable-based loop supplies linkedVariableId as "<sourceNodeKey>:<param>";
    this resolves the key to a node UUID (producing "<uuid>:<param>") and fills
    linkedAgentGraphNodeId with the same UUID. A count-based loop (iterationCount
    only) is returned unchanged.
    """
    if not isinstance(config, dict):
        return config
    out = dict(config)
    # `alias` is backend-owned bookkeeping for loop execution children.  It is
    # not a user-facing iteration variable; the API assigns numeric aliases as
    # it persists the graph.  Never send a semantic alias from a builder spec.
    out.pop("alias", None)
    lvid = out.get("linkedVariableId")
    if isinstance(lvid, str) and ":" in lvid:
        src_key, _, param = lvid.partition(":")
        if src_key in node_ids:
            out["linkedVariableId"] = f"{node_ids[src_key]}:{param}"
            out.setdefault("linkedAgentGraphNodeId", node_ids[src_key])
    lagn = out.get("linkedAgentGraphNodeId")
    if isinstance(lagn, str) and lagn in node_ids:
        out["linkedAgentGraphNodeId"] = node_ids[lagn]
    return out


def _normalize_loop_edges(edges, nodes_spec, node_ids):
    """Compile authored loop edges into the product Builder's canonical form.

    Membership in a loop is represented solely by ``parentNodeId``.  Loop body
    nodes may have internal edges, but neither loop->body nor body->outside
    edges belong in the persisted subflow: the latter becomes loop->outside so
    the runtime resumes normal flow only after all iterations complete.
    """
    by_key = {node["key"]: node for node in nodes_spec}
    loop_bodies = {}
    for node in nodes_spec:
        parent = node.get("parent")
        if parent and by_key.get(parent, {}).get("node_type") == "loopingNode":
            loop_bodies.setdefault(parent, set()).add(node["key"])

    for loop_key, bodies in loop_bodies.items():
        for edge_key, edge in list(edges.items()):
            source_key, target_key = edge_key.split("->", 1)
            if source_key == loop_key and target_key in bodies:
                del edges[edge_key]
            elif source_key in bodies and target_key not in bodies:
                del edges[edge_key]
                edge["sourceAgentGraphNodeId"] = node_ids[loop_key]
                edges[f"{loop_key}->{target_key}"] = edge


# Graph layout spacing (pixels). Tunable; explicit spec coords override these.
_LAYOUT_Y_GAP = 200
_LAYOUT_X_GAP = 400
_LAYOUT_BASE_X = 100
# A loopingNode renders as a container box wrapping its body nodes. On the Beam
# Studio canvas (React Flow) a body node carries `parentId` + `extent:'parent'`,
# so its coordinates are read RELATIVE to the loop container, not as absolute
# canvas coordinates - body nodes therefore get small in-container offsets.
# These constants mirror studio-v2's LOOP_LAYOUT (FIT_GAP, CHILD_NODE_HEIGHT,
# INTERNAL_RANK_SPACING); keep them in sync with the frontend.
_LOOP_FIT_GAP = 50      # gap between a body node and the container border
_LOOP_CHILD_H = 88      # body-node height
_LOOP_CHILD_GAP = 62    # vertical gap between stacked body nodes


def compute_layout(nodes_spec):
    """Assign each node an (x, y) so the graph reads cleanly in the UI.

    Main-flow nodes are placed in rows by their longest distance from the entry
    node (one row per depth, top to bottom; siblings spread along x). A
    `loopingNode` is a container box: its body nodes (those whose `parent`
    points at it) get coordinates RELATIVE to that container - small offsets
    inside it, since the Studio canvas positions a child node relative to its
    parent - and the loop's main-flow row is made tall enough (matching the
    frontend's container-sizing) that the node after the loop clears the box.
    The Beam API keeps whatever coordinate it is given, so a spec that omits
    coordinates would otherwise stack every node on one point.

    Returns {nodeKey: (x, y)}. A node that supplies explicit x/y in the spec is
    handled by the caller, which prefers the spec values over this result.
    """
    keys = [n["key"] for n in nodes_spec]
    key_set = set(keys)
    by_key = {n["key"]: n for n in nodes_spec}
    children = {k: [] for k in keys}
    for ns in nodes_spec:
        for edge in ns.get("edges", []) or []:
            target = edge.get("target")
            if target in key_set:
                children[ns["key"]].append(target)

    # Loop body nodes: those whose `parent` points at a loopingNode. They are
    # laid out inside their loop's container, off the main flow.
    body_of, loop_bodies = {}, {}
    for ns in nodes_spec:
        parent = ns.get("parent")
        if parent in key_set and by_key[parent].get("node_type") == "loopingNode":
            body_of[ns["key"]] = parent
            loop_bodies.setdefault(parent, []).append(ns["key"])

    # Main-flow ("spine") children: tunnel through body nodes so the loop node
    # connects straight to whatever follows the loop, keeping bodies off the spine.
    def spine_children(src):
        out, seen, stack = [], set(), list(children[src])
        while stack:
            tgt = stack.pop(0)
            if tgt in seen:
                continue
            seen.add(tgt)
            if tgt in body_of:
                stack.extend(children[tgt])
            elif tgt not in out:
                out.append(tgt)
        return out

    spine = [k for k in keys if k not in body_of]
    spine_kids = {k: spine_children(k) for k in spine}

    # Longest-path depth on the spine (capped against a malformed cyclic spec).
    depth = {k: 0 for k in spine}
    for _ in range(len(spine)):
        changed = False
        for k in spine:
            for tgt in spine_kids[k]:
                if tgt in depth and depth[tgt] < depth[k] + 1:
                    depth[tgt] = depth[k] + 1
                    changed = True
        if not changed:
            break

    rows = {}
    for ns in nodes_spec:  # spec order keeps sibling placement stable
        if ns["key"] in depth:
            rows.setdefault(depth[ns["key"]], []).append(ns["key"])

    coords = {}
    cursor_y = 0
    for row_depth in sorted(rows):
        row_keys = rows[row_depth]
        for index, key in enumerate(row_keys):
            coords[key] = (_LAYOUT_BASE_X + index * _LAYOUT_X_GAP, cursor_y)
        # Row height: a loopingNode's row must fit its whole container box so
        # the next main-flow node does not overlap it.
        row_height = _LAYOUT_Y_GAP
        for key in row_keys:
            bodies = loop_bodies.get(key)
            if not bodies:
                continue
            # Body nodes sit inside the loop container; their coordinates are
            # read relative to it, so use small in-container offsets - the
            # same ones the frontend's own loop layout would produce.
            for j, body_key in enumerate(bodies):
                coords[body_key] = (
                    _LOOP_FIT_GAP,
                    _LOOP_FIT_GAP + j * (_LOOP_CHILD_H + _LOOP_CHILD_GAP))
            # Container height = FIT_GAP + stacked bodies + FIT_GAP. Pad the
            # row by a normal node-to-node gap so the next node clears the box.
            container_h = (2 * _LOOP_FIT_GAP + len(bodies) * _LOOP_CHILD_H
                           + (len(bodies) - 1) * _LOOP_CHILD_GAP)
            row_height = max(
                row_height, container_h + _LAYOUT_Y_GAP - _LOOP_CHILD_H)
        cursor_y += row_height
    return coords


def _param_name(param):
    """Every param needs a name; say which one is wrong instead of KeyError-ing."""
    name = (param or {}).get("name")
    if not name:
        raise BeamError(
            "A parameter is missing its 'name': " + json.dumps(param)[:200],
            code="validation_error",
            next_step="Give every input/output param a 'name'. See "
                      "references/spec-format.md for the param shape.",
        )
    return name


def _payload_summary(payload):
    """One compact line per node — the full dry-run payload runs to ~5k tokens."""
    out = []
    for n in payload.get("nodes", []) or []:
        # Tools are not in the create payload by design — see integrationsToAttach.
        out.append({
            "objective": n.get("objective"),
            "nodeType": n.get("nodeType"),
            "entry": bool(n.get("isEntryNode")),
            "exit": bool(n.get("isExitNode")),
            "outgoingEdges": len(n.get("childEdges") or []),
        })
    return out


_PROMPT_HEADERS = ("## Role:", "## Task:", "## Context:", "## Rules:")
_PROMPT_PLACEHOLDER_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")
_PARAM_FILL_TYPES = {"static", "linked", "ai_fill", "user_fill"}


def _readiness_report(nodes, graph_id=None):
    """Return deterministic publish-readiness criteria for live graph nodes.

    Beam's ``evaluationCriteria`` field grades model output. It is not a schema
    validator, so publishing must use a separate deterministic readiness gate.
    This deliberately reports every failure in one pass so a draft can be fixed
    without a retry-by-retry loop.
    """
    nodes = nodes or []
    criteria = []

    def check(name, ok, detail, node_id=None, node_name=None):
        criteria.append({
            "name": name,
            "status": "passed" if ok else "failed",
            "detail": detail,
            **({"nodeId": node_id} if node_id else {}),
            **({"nodeName": node_name} if node_name else {}),
        })

    node_ids = {n.get("id") for n in nodes if n.get("id")}
    output_ids = {
        op.get("id")
        for n in nodes
        for op in ((n.get("toolConfiguration") or {}).get("outputParams") or [])
        if op.get("id")
    }
    entries = [n for n in nodes if n.get("isEntryNode")]
    check("one_entry_node", len(entries) == 1,
          "Exactly one entry node is required." if len(entries) != 1
          else "Exactly one entry node is configured.")

    for node in nodes:
        node_id = node.get("id")
        name = node.get("objective") or node_id or "unnamed node"
        node_type = node.get("nodeType") or "executionNode"
        is_entry = bool(node.get("isEntryNode"))
        is_exit = bool(node.get("isExitNode")) or node_type == "exitNode"
        children = node.get("childEdges") or []
        tc = node.get("toolConfiguration") or {}

        check("node_objective", bool(node.get("objective")),
              "Node has an objective." if node.get("objective") else "Node is missing an objective.",
              node_id, name)

        bad_targets = [e.get("targetAgentGraphNodeId") for e in children
                       if e.get("targetAgentGraphNodeId") not in node_ids]
        check("edge_targets_exist", not bad_targets,
              "All outgoing edges target existing nodes." if not bad_targets
              else "Outgoing edge targets are missing from the graph: " + ", ".join(str(x) for x in bad_targets),
              node_id, name)

        if is_exit:
            check("exit_has_no_outgoing_edges", not children,
                  "Exit node has no outgoing edges." if not children
                  else "Exit node must not have outgoing edges.", node_id, name)
        elif node_type == "conditionNode":
            check("condition_has_branches", len(children) >= 2,
                  "Condition node has explicit branches." if len(children) >= 2
                  else "Condition node needs at least two outgoing branches.", node_id, name)
            blank = [e for e in children if not str(e.get("condition") or "").strip()]
            check("condition_branches_are_explicit", not blank,
                  "Every condition branch has an explicit condition." if not blank
                  else "Every condition branch needs a non-empty condition.", node_id, name)
            config = node.get("nodeConfigurations") or {}
            condition_type = config.get("conditionType")
            check("condition_type_valid", condition_type in {"llm_based", "rule_based"},
                  "Condition type is valid." if condition_type in {"llm_based", "rule_based"}
                  else "Condition node must set conditionType to llm_based or rule_based.", node_id, name)
        elif is_entry:
            check("entry_has_one_outgoing_edge", len(children) == 1,
                  "Entry node has one outgoing edge." if len(children) == 1
                  else f"Entry node must have exactly one outgoing edge; found {len(children)}.",
                  node_id, name)
        else:
            # Action nodes can be a valid terminal path (for example, a Slack
            # notification).  They must never fork implicitly, however.
            check("node_has_at_most_one_outgoing_edge", len(children) <= 1,
                  "Node has at most one outgoing edge." if len(children) <= 1
                  else f"Node must have at most one outgoing edge; found {len(children)}.",
                  node_id, name)

        requires_tool = not is_entry and not is_exit and node_type not in {"conditionNode", "loopingNode"}
        if requires_tool:
            check("tool_configuration_present", bool(tc),
                  "Node has a tool configuration." if tc else "Execution node is missing toolConfiguration.",
                  node_id, name)
            check("tool_function_present", bool(tc.get("toolFunctionName")),
                  "Node has a tool function." if tc.get("toolFunctionName")
                  else "Execution node is missing toolFunctionName.", node_id, name)

        input_params = tc.get("inputParams") or []
        input_names = []
        for param in input_params:
            param_name = param.get("paramName")
            input_names.append(param_name)
            label = f"{name}.{param_name or '<unnamed>'}"
            check("input_param_name", bool(param_name),
                  "Input parameter has a name." if param_name else "Input parameter is missing paramName.",
                  node_id, label)
            check("input_param_type", bool(param.get("dataType")),
                  "Input parameter has a data type." if param.get("dataType")
                  else "Input parameter is missing dataType.", node_id, label)
            fill_type = param.get("fillType")
            check("input_param_fill_type", fill_type in _PARAM_FILL_TYPES,
                  "Input parameter has a supported fill type." if fill_type in _PARAM_FILL_TYPES
                  else "Input parameter must set fillType to static, linked, ai_fill, or user_fill.",
                  node_id, label)
            if fill_type == "static":
                value = param.get("staticValue")
                check("static_input_value", value is not None and value != "",
                      "Static input has a value." if value is not None and value != ""
                      else "Static input is missing staticValue.", node_id, label)
            elif fill_type == "linked":
                link_id = param.get("linkParamOutputId")
                check("linked_input_source", link_id in output_ids,
                      "Linked input resolves to a graph output." if link_id in output_ids
                      else "Linked input has no valid source output.", node_id, label)

        named_inputs = [n for n in input_names if n]
        check("input_param_names_unique", len(named_inputs) == len(set(named_inputs)),
              "Input parameter names are unique." if len(named_inputs) == len(set(named_inputs))
              else "Input parameter names must be unique within a node.", node_id, name)

        output_params = tc.get("outputParams") or []
        output_names = []
        for param in output_params:
            param_name = param.get("paramName")
            output_names.append(param_name)
            label = f"{name}.{param_name or '<unnamed>'}"
            check("output_param_name", bool(param_name),
                  "Output parameter has a name." if param_name else "Output parameter is missing paramName.",
                  node_id, label)
            check("output_param_type", bool(param.get("dataType")),
                  "Output parameter has a data type." if param.get("dataType")
                  else "Output parameter is missing dataType.", node_id, label)
        named_outputs = [n for n in output_names if n]
        check("output_param_names_unique", len(named_outputs) == len(set(named_outputs)),
              "Output parameter names are unique." if len(named_outputs) == len(set(named_outputs))
              else "Output parameter names must be unique within a node.", node_id, name)

        # Custom GPT nodes have a stricter, documented contract. Their prompt
        # must declare every input so the runtime can inject it predictably.
        # Beam saves the entry node with a GPTAction tool but no prompt or
        # params; it only receives the task input, so the contract skips it.
        # A loop container is saved the same way and has no prompt either.
        is_custom_gpt = (str(tc.get("toolFunctionName") or "").startswith("GPTAction_")
                         and not is_entry and node_type != "loopingNode")
        if is_custom_gpt:
            prompt = str(tc.get("prompt") or "")
            check("gpt_prompt_present", bool(prompt.strip()),
                  "Custom GPT node has a prompt." if prompt.strip()
                  else "Custom GPT node is missing a prompt.", node_id, name)
            missing_headers = [h for h in _PROMPT_HEADERS if h not in prompt]
            check("gpt_prompt_structure", not missing_headers,
                  "Custom GPT prompt has Role, Task, Context, and Rules sections."
                  if not missing_headers else "Custom GPT prompt is missing: " + ", ".join(missing_headers),
                  node_id, name)
            check("gpt_has_input_variable", bool(named_inputs),
                  "Custom GPT node has at least one input variable." if named_inputs
                  else "Custom GPT node requires at least one input variable.", node_id, name)
            placeholders = set(_PROMPT_PLACEHOLDER_RE.findall(prompt))
            missing_placeholders = sorted(set(named_inputs) - placeholders)
            unknown_placeholders = sorted(placeholders - set(named_inputs))
            check("gpt_inputs_are_referenced", not missing_placeholders,
                  "Every GPT input variable is referenced in the prompt."
                  if not missing_placeholders else "Prompt is missing placeholders for: " + ", ".join(missing_placeholders),
                  node_id, name)
            check("gpt_placeholders_are_declared", not unknown_placeholders,
                  "Every prompt placeholder has a declared input variable."
                  if not unknown_placeholders else "Prompt references undeclared variables: " + ", ".join(unknown_placeholders),
                  node_id, name)
            check("gpt_has_output_variable", bool(output_params),
                  "Custom GPT node has an output variable." if output_params
                  else "Custom GPT node requires at least one output variable.", node_id, name)

        function_name = tc.get("toolFunctionName") or ""
        if function_name == "BeamSystemAction_TriggerAgent":
            required_trigger_inputs = {
                "agentName": ("static", "string"),
                "urls": ("ai_fill", "string[]"),
                "payload": ("linked", "object"),
            }
            actual_trigger_inputs = {
                p.get("paramName"): (p.get("fillType"), p.get("dataType"))
                for p in input_params
            }
            check("trigger_agent_input_contract",
                  actual_trigger_inputs == required_trigger_inputs,
                  "TriggerAgent inputs match the required agentName, urls, and payload contract."
                  if actual_trigger_inputs == required_trigger_inputs else
                  "TriggerAgent requires exactly agentName (static string), urls (ai_fill string[]), and payload (linked object).",
                  node_id, name)

        if function_name == "StandAloneAction_CodeExecutor":
            code_language = tc.get("codeLanguage") or tc.get("code_language")
            code = tc.get("code")
            check("code_executor_complete", bool(code_language) and bool(str(code or "").strip()),
                  "CodeExecutor has a language and non-empty code."
                  if bool(code_language) and bool(str(code or "").strip()) else
                  "CodeExecutor requires codeLanguage and non-empty code.", node_id, name)

        for attachment in node.get("agentGraphNodeMcpIntegrations") or []:
            attachment_name = attachment.get("integrationId") or "MCP integration"
            tools = attachment.get("tools") or []
            check("mcp_attachment_complete", bool(attachment.get("integrationId")) and bool(tools),
                  "MCP integration has an ID and at least one tool."
                  if attachment.get("integrationId") and tools
                  else "MCP integration needs an integrationId and at least one tool.", node_id, str(attachment_name))
            inactive = [t for t in tools if not t.get("isActive")]
            check("mcp_tool_active", not inactive,
                  "All attached MCP tools are active." if not inactive
                  else "Attached MCP integration has inactive tools.", node_id, str(attachment_name))

    failures = [c for c in criteria if c["status"] == "failed"]
    return {
        "ready": not failures,
        "graphId": graph_id,
        "criteria": criteria,
        "failures": failures,
        "summary": f"{len(criteria) - len(failures)}/{len(criteria)} publish-readiness criteria passed.",
    }


def evaluate_agent_readiness(api, agent_id):
    """Fetch the draft graph and evaluate all publish-readiness criteria."""
    data = api.get(f"/agent-graphs/{agent_id}/nodes/lite")
    nodes = data.get("nodes", []) or []
    details = _parallel(
        lambda n: api.get(f'/agent-graphs/{agent_id}/nodes/{n["id"]}'), nodes)
    report = _readiness_report(details, data.get("graphId"))
    # Advisory only: a model token the workspace catalog does not list is
    # reported here but never blocks a publish, because catalogs differ per
    # tenant.
    try:
        fetch_model_catalog(api)
        used = [m for n in details for m in _live_node_models(n)]
        report["modelWarnings"] = model_warnings_for(used)
    except BeamError:
        report["modelWarnings"] = []
    return report


def _require_publish_ready(api, agent_id, graph_id=None):
    report = evaluate_agent_readiness(api, agent_id)
    if graph_id and report.get("graphId") and report["graphId"] != graph_id:
        raise BeamError(
            f"Draft graph changed while preparing to publish ({graph_id} -> {report['graphId']}).",
            code="validation_error",
            next_step="Re-run the requested update, then run agent-builder readiness before publishing.",
        )
    if not report["ready"]:
        details = "; ".join(
            f"{f.get('nodeName', 'graph')}: {f['detail']}" for f in report["failures"][:5])
        raise BeamError(
            "Publish readiness failed. " + details,
            code="validation_error",
            next_step=f"Run: beam agent-builder readiness {agent_id}",
        )
    return report


# Studio's loop limits. Beam's API stores out-of-range values without
# complaint, so the builder is the only place they get caught.
LOOP_MAX_CONCURRENCY = 10
LOOP_FAILURE_MODES = ("stop", "continue")


def _check_loop_run_settings(name, config):
    """Reject a loop's maxConcurrency / failureMode outside what Studio allows."""
    conc = config.get("maxConcurrency")
    if conc is not None and (isinstance(conc, bool) or not isinstance(conc, int)
                             or not 1 <= conc <= LOOP_MAX_CONCURRENCY):
        raise BeamError(
            f"Looping node '{name}' has invalid maxConcurrency; use a whole number "
            f"from 1 to {LOOP_MAX_CONCURRENCY}.", code="validation_error")
    mode = config.get("failureMode")
    if mode is not None and mode not in LOOP_FAILURE_MODES:
        raise BeamError(
            f"Looping node '{name}' has invalid failureMode '{mode}'; use "
            "'stop' or 'continue'.", code="validation_error")


def _check_step_consent(node, integration):
    if "requires_consent" not in node:
        return
    name = node.get("key") or node.get("name")
    if not isinstance(node["requires_consent"], bool) or (node.get("node_type") or "executionNode") != "executionNode" or node.get("is_entry"):
        raise BeamError(f"Step {name!r}: requires_consent must be true or false, on a step that runs a tool or a prompt. Nothing was changed.",
                        code="validation_error")
    if (integration or {}).get("requires_consent", node["requires_consent"]) != node["requires_consent"]:
        raise BeamError(f"Step {name!r} and its integration say different things in requires_consent. Nothing was changed.", code="validation_error")


def _validate_spec(spec, also_ask=()):
    """Catch the most common spec mistakes before any UUIDs are generated. also_ask: steps that ask a person first, though the spec doesn't say so."""
    if not isinstance(spec, dict):
        raise BeamError("Spec must be a JSON object.", code="validation_error")
    if not spec.get("agentName"):
        raise BeamError("Spec is missing 'agentName'.", code="validation_error")
    nodes = spec.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise BeamError("Spec must contain a non-empty 'nodes' array.", code="validation_error")
    keys = [n.get("key") for n in nodes]
    if any(not k for k in keys):
        raise BeamError("Every node must have a non-empty 'key'.", code="validation_error")
    dupes = {k for k in keys if keys.count(k) > 1}
    if dupes:
        raise BeamError(f"Duplicate node keys: {sorted(dupes)}. Keys must be unique.", code="validation_error")
    key_set = set(keys)
    attached = {}
    can_have_a_tool = {n["key"] for n in nodes if not n.get("is_entry") and (n.get("node_type") or "executionNode") == "executionNode"}
    for integ in spec.get("integrations") or []:
        key = integ.get("node_key") if isinstance(integ, dict) else None
        if key not in can_have_a_tool:
            raise BeamError(f"An integration has the node_key {key!r}, which is not a step that can have a tool. Nothing was changed.", code="validation_error",
                            next_step=f"Use the key of one of these steps: {sorted(can_have_a_tool)}")
        if key in attached:
            raise BeamError(f"Step {key!r} has more than one integration. Nothing was changed.", code="validation_error", next_step="Keep one integration for each step.")
        if "requires_consent" in integ and not isinstance(integ["requires_consent"], bool):
            raise BeamError("requires_consent must be a boolean.", code="validation_error")
        for field in ("tool_function_name", "tool_name"):
            if not isinstance(integ.get(field), str) or not integ[field].strip():
                raise BeamError(f"The integration of step {key!r} has no {field}. Nothing was changed.", code="validation_error")
        attached[key] = integ
    for node in nodes:
        _check_step_consent(node, attached.get(node["key"]))
    entries = [n for n in nodes if n.get("is_entry")]
    if len(entries) != 1:
        raise BeamError(f"Spec must have exactly one entry node (is_entry: true); found {len(entries)}.", code="validation_error")
    for node in nodes:
        for edge in node.get("edges", []) or []:
            target = edge.get("target")
            if target not in key_set:
                raise BeamError(
                    f"Node '{node.get('key')}' has an edge to unknown node '{target}'."
                , code="validation_error")
        targets = [edge.get("target") for edge in node.get("edges", []) or []]
        twice = next((target for target in targets if targets.count(target) > 1), None)
        if twice:
            raise BeamError(f"Node {node.get('key')!r} has two routes to {twice!r}. Only one of them would be saved.", code="validation_error",
                            next_step="Write one route to it, with both conditions in one.")
    by_key = {n.get("key"): n for n in nodes}
    for node in nodes:
        parent = node.get("parent")
        if parent is not None:
            if parent not in key_set:
                raise BeamError(
                    f"Node '{node.get('key')}' has parent '{parent}', which is not a node key."
                , code="validation_error")
            if by_key[parent].get("node_type") != "loopingNode":
                raise BeamError(
                    f"Node '{node.get('key')}' has parent '{parent}', but '{parent}' is "
                    f"not a loopingNode. Only a loopingNode can be a parent."
                , code="validation_error")
        if node.get("node_type") == "loopingNode":
            if node.get("is_entry"):
                raise BeamError(f"Looping node '{node.get('key')}' cannot be the entry node.", code="validation_error")
            if parent is not None:
                raise BeamError(
                    f"Looping node '{node.get('key')}' cannot itself sit inside another "
                    f"loop — loops cannot be nested."
                , code="validation_error")
            config = node.get("node_configurations") or {}
            count = config.get("iterationCount")
            variable = config.get("linkedVariableId")
            has_count = count is not None
            has_variable = isinstance(variable, str) and bool(variable.strip())
            if has_count == has_variable:
                raise BeamError(
                    f"Looping node '{node.get('key')}' must set exactly one of "
                    "iterationCount or linkedVariableId.", code="validation_error")
            if has_count and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
                raise BeamError(
                    f"Looping node '{node.get('key')}' has invalid iterationCount; "
                    "use an integer of at least 1.", code="validation_error")
            if has_variable:
                source_key, separator, param_name = variable.partition(":")
                source = by_key.get(source_key)
                if not separator or not source or not param_name:
                    raise BeamError(
                        f"Looping node '{node.get('key')}' linkedVariableId must be "
                        "'<sourceNodeKey>:<arrayParamName>'.", code="validation_error")
                source_param = next(
                    (op for op in source.get("output_params", []) or []
                     if _param_name(op) == param_name), None)
                if not source_param or not source_param.get("is_array"):
                    raise BeamError(
                        f"Looping node '{node.get('key')}' must reference an array "
                        f"output; '{variable}' is not one.", code="validation_error")
            _check_loop_run_settings(node.get("key"), config)
            if (config.get("maxConcurrency") or 1) > 1:
                consent_keys = {i.get("node_key") for i in spec.get("integrations") or []
                                if i.get("requires_consent")} | {n["key"] for n in nodes if n.get("requires_consent")} | set(also_ask)
                serial = [n.get("key") for n in nodes if n.get("parent") == node.get("key")
                          and (n.get("node_type") == "waitingNode" or n.get("key") in consent_keys)]
                if serial:
                    raise BeamError(
                        f"Looping node '{node.get('key')}' sets maxConcurrency above 1, but "
                        f"its body has a wait or consent step ({', '.join(serial)}). Beam runs "
                        "such loops one item at a time; set maxConcurrency to 1 or remove it.",
                        code="validation_error")

    # Integrations are matched to nodes by exact 'objective' string, so a
    # duplicate silently attaches the tool to the wrong node.
    objectives = [n.get("objective") for n in nodes if n.get("objective")]
    dupe_obj = sorted({o for o in objectives if objectives.count(o) > 1})
    if dupe_obj:
        raise BeamError(
            "Duplicate node 'objective' values: " + repr(dupe_obj) + ". Integrations are "
            "matched to nodes by exact objective text, so duplicates attach the tool to "
            "the wrong node.",
            code="validation_error",
            next_step="Give each node a distinct objective, then re-run deploy.",
        )

    # Node identity on re-deploy is the DERIVED toolFunctionName; two nodes that
    # derive the same name collide and one silently replaces the other.
    derived = {}
    for node in nodes:
        fn = _tool_function_name(node.get("tool_name") or node.get("name") or "")
        derived.setdefault(fn, []).append(node.get("key"))
    collisions = {fn: ks for fn, ks in derived.items() if len(ks) > 1}
    if collisions:
        detail = "; ".join(f"{fn} <- {ks}" for fn, ks in sorted(collisions.items()))
        raise BeamError(
            "Nodes derive the same toolFunctionName: " + detail + ". Re-deploy matches "
            "nodes by this name, so they would collide.",
            code="validation_error",
            next_step="Give the colliding nodes distinct 'name' (or 'tool_name') values.",
        )


# ===========================================================================
# Payload builder - CREATE (port of buildPayload)
# ===========================================================================

def build_payload(spec, integ_outputs=None):
    """Build the POST /agent-graphs/complete payload from a fresh spec.

    `integ_outputs` maps an integration node key to the output-param names
    declared for it in the spec's `integrations` array, letting a downstream
    node `link` to an integration output (the node itself carries none).
    """
    nodes_spec = spec["nodes"]
    node_keys = [n["key"] for n in nodes_spec]

    NODE = {k: _g() for k in node_keys}
    TC = {k: _g() for k in node_keys}
    OP = {}
    for ns in nodes_spec:
        for i, op in enumerate(ns.get("output_params", []) or []):
            OP[f'{ns["key"]}.{_param_name(op)}'] = _g()
    # An integration node carries its output params in the `integrations` array,
    # not on the node. Register them (value None) so a downstream `linked` param
    # builds cleanly; the integration is not attached yet, so deploy's
    # post-attach relink step fills in the real output-param UUID. A wrong name
    # stays unresolved and `verify` flags it BROKEN.
    for nk, names in (integ_outputs or {}).items():
        for nm in names or []:
            if nm:
                OP.setdefault(f"{nk}.{nm}", None)

    layout = compute_layout(nodes_spec)

    EDGES = {}
    for ns in nodes_spec:
        for e in ns.get("edges", []) or []:
            edge = {
                "sourceAgentGraphNodeId": NODE[ns["key"]],
                "targetAgentGraphNodeId": NODE[e["target"]],
                "condition": e.get("condition", ""),
                "isAttachmentDataPulledIn": True,
            }
            if e.get("condition_groups"):
                edge["conditionGroups"] = _resolve_condition_group_refs(
                    e["condition_groups"], NODE)
            EDGES[f'{ns["key"]}->{e["target"]}'] = edge
    _normalize_loop_edges(EDGES, nodes_spec, NODE)

    def child_edges(src):
        return [v for k, v in EDGES.items() if k.startswith(src + "->")]

    def parent_edges(tgt):
        return [v for k, v in EDGES.items() if k.endswith("->" + tgt)]

    def build_input_param(ip, idx=0):
        ft = ip.get("fill_type", "user_fill")
        base = {
            "position": ip.get("position", idx),
            "paramName": _param_name(ip),
            "paramDescription": ip.get("description", ""),
            "fillType": ft,
            "required": ip.get("required", True),
            "dataType": ip.get("type", "string"),
            "isArray": ip.get("is_array", False),
            "outputExample": ip.get("output_example"),
            "reloadProps": False,
            "remoteOptions": False,
            "question": None,
            "options": None,
            "paramTip": None,
            "staticValue": None,
            "linkParamOutputId": None,
            "linkedOutputParamNodeId": None,
            "linkedOutputParamName": None,
        }
        if ft == "static":
            base["staticValue"] = ip.get("static_value", "")
        elif ft == "linked":
            linked_node = ip.get("linked_node")
            linked_param = ip.get("linked_param")
            op_key = f"{linked_node}.{linked_param}"
            if op_key not in OP:
                raise BeamError(
                    f"Linked param '{op_key}' not found. "
                    f"Available output params: {sorted(OP)}"
                )
            # The graph service resolves the link from the source node id +
            # output param name. linkParamOutputId is kept for the read model
            # but is NOT read by POST /agent-graphs/complete or PUT.
            base["linkParamOutputId"] = OP[op_key]
            base["linkedOutputParamNodeId"] = NODE[linked_node]
            base["linkedOutputParamName"] = linked_param
        return base

    def build_output_param(op, node_key, idx=0):
        return {
            "id": OP[f'{node_key}.{_param_name(op)}'],
            "position": op.get("position", idx),
            "paramName": _param_name(op),
            "paramDescription": op.get("description", ""),
            "dataType": op.get("type", "string"),
            "isArray": op.get("is_array", False),
            "outputExample": op.get("output_example"),
            "agentToolConfigurationId": TC[node_key],
            "parentId": None,
            "paramPath": None,
            "typeOptions": None,
        }

    def build_tool_config(ns):
        fn = _tool_function_name(ns.get("tool_name") or ns.get("name"))
        return {
            "id": TC[ns["key"]],
            "toolFunctionName": fn,
            "toolName": ns.get("tool_name") or ns.get("name"),
            "iconSrc": None,
            "description": ns.get("tool_description", ""),
            "prompt": ns.get("prompt", ""),
            "preferredModel": (ns.get("model") or default_node_model()),
            "fallbackModels": _coerce_fallback_models(ns.get("fallback_models")),
            "accuracyScore": None,
            "requiresConsent": ns.get("requires_consent") is True,
            "isMemoryTool": False,
            "memoryLookupInstruction": "",
            "isBackgroundTool": False,
            "isBatchExecutionEnabled": False,
            "isCodeExecutionEnabled": False,
            "isAvailableToWorkspace": False,
            "dynamicPropsId": None,
            "integrationProviderId": None,
            "inputParams": [build_input_param(ip, i) for i, ip in enumerate(ns.get("input_params", []) or [])],
            "outputParams": [build_output_param(op, ns["key"], i) for i, op in enumerate(ns.get("output_params", []) or [])],
        }

    def build_node(ns):
        is_entry = ns.get("is_entry", False)
        node_type = ns.get("node_type")
        criteria = ns.get("evaluation_criteria", []) or []
        if not node_type:
            node_type = "entryNode" if is_entry else "executionNode"
        is_exit = node_type == "exitNode"

        node = {
            "id": NODE[ns["key"]],
            "objective": ns["objective"],
            "evaluationCriteria": criteria,
            "isEntryNode": is_entry,
            "isExitNode": is_exit,
            "nodeType": node_type,
            "parentNodeId": NODE[ns["parent"]] if ns.get("parent") else None,
            "xCoordinate": ns["x"] if "x" in ns else layout[ns["key"]][0],
            "yCoordinate": ns["y"] if "y" in ns else layout[ns["key"]][1],
            "isEvaluationEnabled": bool(criteria),
            "isAttachmentDataPulledIn": True,
            "onError": ns.get("on_error", "STOP"),
            "enableAutoRetryWhenFailure": ns.get("enable_retry", False),
            "autoRetryCountWhenFailure": ns.get("retry_count", 1),
            "autoRetryWaitTimeWhenFailureInMs": ns.get("retry_wait_ms", 1000),
            "autoRetryWhenAccuracyLessThan": 80,
            "autoRetryLimitWhenAccuracyIsLow": 1,
            "enableAutoRetryWhenAccuracyIsLow": False,
            "autoRetryDescription": None,
            "enableAutoRetryDescription": False,
            "isEdited": False,
            "childEdges": child_edges(ns["key"]),
            "parentEdges": parent_edges(ns["key"]),
        }
        if node_type == "conditionNode":
            node["nodeConfigurations"] = ns.get("node_configurations") or {
                "conditionType": "llm_based", "llmModel": "GPT40", "fallbackModels": None}
        if node_type == "waitingNode":
            node["nodeConfigurations"] = _resolve_wait_node_refs(
                ns.get("node_configurations") or {
                    "waitType": "time_based", "timeToWaitValue": 1,
                    "timeToWaitUnit": "hours", "timeoutType": "no_timeout"},
                NODE)
        if node_type == "loopingNode":
            node["nodeConfigurations"] = _resolve_loop_node_refs(
                ns.get("node_configurations") or {"iterationCount": 1}, NODE)
        if node_type in ("executionNode", "waitingNode"):
            node["toolConfiguration"] = build_tool_config(ns)
        return node

    return {
        "agentName": spec["agentName"],
        "agentDescription": spec.get("agentDescription", ""),
        "settings": {
            "prompts": spec.get("prompts", []) or [],
            "agentPersonality": spec.get("personality", ""),
            "agentRestrictions": spec.get("restrictions", ""),
        },
        "nodes": [build_node(ns) for ns in nodes_spec],
    }


# ===========================================================================
# Payload builder - UPDATE (port of buildPayloadUpdate)
# ===========================================================================

def build_payload_update(spec, existing_graph_resp, integ_outputs=None, integrations=None):
    """Merge a spec onto an existing graph for PUT /agent-graphs/{agentId}.

    Existing nodes are matched by toolFunctionName: matched nodes keep their
    UUIDs and manual edits (only edges are rewired); unmatched spec nodes are
    built fresh; existing nodes absent from the spec are dropped.
    """
    nodes_spec = spec["nodes"]
    existing_nodes = (existing_graph_resp.get("graph") or {}).get("nodes", [])

    def get_fn(node):
        return (node.get("toolConfiguration") or {}).get("toolFunctionName") or ""

    existing_entry = next((n for n in existing_nodes if n.get("isEntryNode")), None)
    existing_conditions = [n for n in existing_nodes if n.get("nodeType") == "conditionNode"]

    # Objective is the only identity that survives tool attachment: once a node
    # has an integration, its live toolFunctionName becomes e.g.
    # GmailAction_SendEmail, which never matches the derived
    # GPTAction_Custom_<Name>. Without this fallback every integration node is
    # dropped and recreated on each re-deploy (new UUIDs, triggers cascade off).
    steps = [n for n in existing_nodes if not n.get("isEntryNode") and n.get("nodeType") not in ("conditionNode", "loopingNode")]
    by_objective = {}
    for n in steps:
        by_objective.setdefault(_objective(n), []).append(n)
    by_objective.pop("", None)

    spec_fn = {
        ns["key"]: _tool_function_name(ns.get("tool_name") or ns.get("name") or "")
        for ns in nodes_spec
        if not ns.get("is_entry") and ns.get("node_type") not in ("conditionNode", "loopingNode", "exitNode")
    }

    # The saved step each spec step is. A saved step is never two spec steps.
    matched, owner, new_names = {}, {}, set()
    ask_which = "Ask the user which of them is that step. Give any other one a name and an objective that no saved step has."

    def same_step(keys, saved):
        return f"Steps {' and '.join(repr(key) for key in sorted(keys))} {'both' if len(keys) == 2 else 'all'} look like the step {_objective(saved)!r} that the agent has now."

    def match(ns, saved):
        if ns["key"] in matched or not saved:
            return
        if saved["id"] in owner:
            raise BeamError(same_step([owner[saved["id"]], ns["key"]], saved) + " Nothing was changed.", code="validation_error", next_step=ask_which)
        matched[ns["key"]], owner[saved["id"]] = saved, ns["key"]

    tools = {i.get("node_key"): i.get("tool_function_name") for i in integrations or []}
    working = [n for n in steps if n.get("nodeType") != "exitNode"]

    def meant(ns, left=None):
        """Every saved step this spec step can be. Only a list of one is a match: with more it isn't clear, and which one
        Beam or the spec lists first says nothing. left: the steps no spec step means by name or objective, to compare the tool with."""
        if left is not None:
            return [n for n in left if tools.get(ns["key"]) and get_fn(n) == tools[ns["key"]]]
        fn = spec_fn.get(ns["key"])
        named = [n for n in working if fn and get_fn(n) == fn]
        if len(named) == 1:
            return named
        ending = [n for n in working if fn and get_fn(n).startswith(fn + "_")]
        aim = by_objective.get(_objective(ns), [])
        # The name and the objective have to agree. If they say different steps, either can be the one.
        if len(aim) == 1 and (named or ending) and not any(n["id"] == aim[0]["id"] for n in named + ending):
            return aim + named + ending
        return aim or named or ending

    # All candidates first, then what they say together. Nothing is matched until every step is clear.
    found = {ns["key"]: meant(ns) for ns in nodes_spec if not ns.get("is_entry") and (ns["key"] in spec_fn or ns.get("node_type") == "exitNode")}
    known = {n["id"] for some in found.values() for n in some}
    left = [n for n in working if n["id"] not in known]
    by_tool = {ns["key"]: meant(ns, left) for ns in nodes_spec if found.get(ns["key"]) == []}
    objectives = {ns["key"]: _objective(ns) for ns in nodes_spec}
    same_objective, unclear, next_steps = {}, [], []

    def share_objective(some):
        groups = {_objective(n): len(by_objective[_objective(n)]) for n in some if len(by_objective.get(_objective(n), [])) > 1}
        same_objective.update(groups)
        return groups

    for key, some in sorted(found.items()):
        aim = [n for n in some if len(some) > 1 and _objective(n) == objectives[key]]
        if len(aim) == 1:
            unclear.append(f"Step {key!r} has the name of {_quoted(sorted((n for n in some if n not in aim), key=_objective))} but the objective of {_quoted(aim)}, so it isn't clear which one it is.")
            next_steps.append("Ask the user which one it is. If it is the one with the name, give it the objective in the spec that this step has in Beam. "
                              "If it is the one with the objective, give it a name in the spec that no other saved step has.")
        elif len(some) > 1 and (not share_objective(some) or len({_objective(n) for n in some}) > 1):
            unclear.append(f"By its name, step {key!r} can be any of these: {_quoted(sorted(some, key=_objective))}.")
            next_steps.append("Ask the user which one it is, and give it the objective in the spec that this step has in Beam.")
        rivals = [other for other, others in found.items() if len(some) == len(others) == 1 and some[0]["id"] == others[0]["id"]]
        if len(rivals) > 1 and key == min(rivals):
            unclear.append(same_step(rivals, some[0]))
            next_steps.append(ask_which)
    # A step with a new name and the same tool as before, if only one can be meant.
    for tool in sorted({tools[key] for key, some in by_tool.items() if some}):
        renamed = [ns for ns in nodes_spec if by_tool.get(ns["key"]) and tools[ns["key"]] == tool]
        some = by_tool[renamed[0]["key"]]
        if share_objective(some):
            continue
        if len(renamed) == len(some) == 1:
            found[renamed[0]["key"]] = some
            new_names.add(renamed[0]["key"])
            continue
        unsaid = any(i.get("tool_function_name") == tool and "input_params" not in i for i in integrations or [])
        if any((n["toolConfiguration"].get("integrationProviderId") or unsaid and n["toolConfiguration"].get("inputParams")) for n in some):
            unclear.append(f"These steps use {tool} now and are not in the spec under their names: {_quoted(sorted(some, key=_objective))}. "
                           f"The spec has these as new, with the same tool: {_quoted(sorted(renamed, key=_objective))}. "
                           "It isn't clear which of them is the same step and keeps its account and inputs.")
            next_steps.append("Ask the user. Give a step that goes on its old objective in the spec. Take one that is to go out first, with beam agent-builder remove-node.")
    if same_objective:
        unclear.insert(0, "The agent has " + " and ".join(f"{count} steps with the objective {objective!r}" for objective, count in sorted(same_objective.items()))
                       + ", so it isn't clear which one this is.")
        next_steps.insert(0, "Ask the user to give these steps different objectives in Beam first. Once they have said which step is which, "
                             "you can do it for them: read each step with beam agent-builder get-node --full, change only its objective and save the whole step "
                             "with beam agent-builder update-node. Then use the new objectives in the spec.")
    if unclear:
        raise BeamError(" ".join([*unclear, "Nothing was changed."]), code="validation_error", next_step=" ".join(dict.fromkeys(next_steps)))
    for ns in nodes_spec:
        match(ns, existing_entry if ns.get("is_entry") else next(iter(found.get(ns["key"], [])), None))
    # A loop is built again, so it isn't matched, only known by an objective that no other loop has.
    loops = {}
    for ns in nodes_spec:
        alike = [n for n in nodes_spec if n.get("node_type") == "loopingNode" and _objective(n) == _objective(ns)]
        saved = [n for n in existing_nodes if n.get("nodeType") == "loopingNode" and _objective(n) == _objective(ns)]
        if ns.get("node_type") == "loopingNode" and len(alike) == len(saved) == 1:
            loops[ns["key"]] = saved[0]["id"]
    # Conditions come last: where one leads says which one it is, and that is known now.
    conditions = [ns for ns in nodes_spec if ns.get("node_type") == "conditionNode" and not ns.get("is_entry")]
    for ns in conditions:
        same = [n for n in existing_conditions if _objective(n) and _objective(n) == _objective(ns)]
        match(ns, same[0] if len(same) == 1 else None)
    known = set(matched)
    _match_conditions([ns for ns in conditions if ns["key"] not in matched], [n for n in existing_conditions if n["id"] not in owner],
                      {**{key: n["id"] for key, n in matched.items()}, **loops}, match,
                      {ns["key"] for ns in nodes_spec if ns.get("node_type") == "loopingNode"} - set(loops),
                      {n["id"] for n in existing_nodes if n.get("nodeType") == "loopingNode"} - set(loops.values()))
    by_fit = set(matched) - known
    NODE = {ns["key"]: matched[ns["key"]]["id"] if ns["key"] in matched else _g() for ns in nodes_spec}

    # For new (unmatched) execution/waiting nodes: generate TC + OP UUIDs.
    # For matched nodes: reuse the API's existing TC id and output param ids.
    TC, OP = {}, {}
    for ns in nodes_spec:
        if ns.get("is_entry") or ns.get("node_type") in ("conditionNode", "loopingNode", "exitNode"):
            continue
        k = ns["key"]
        ex = matched.get(k)
        if ex:
            ex_tc = ex.get("toolConfiguration") or {}
            TC[k] = ex_tc.get("id") or _g()
            for op in ex_tc.get("outputParams", []) or []:
                OP[f'{k}.{op["paramName"]}'] = op["id"]
        else:
            TC[k] = _g()
            for op in ns.get("output_params", []) or []:
                OP[f'{k}.{_param_name(op)}'] = _g()
    # Register integration-node output params (see build_payload) so a
    # downstream node may `link` to them. `setdefault` keeps a reused
    # integration node's real output ids intact.
    for nk, names in (integ_outputs or {}).items():
        for nm in names or []:
            if nm:
                OP.setdefault(f"{nk}.{nm}", None)

    EDGES = {}
    # The id each saved step has after this. Only a loop gets a new one, because it is built again.
    now_id = {one: NODE[key] for one, key in owner.items()}
    now_id.update({one: NODE[key] for key, one in loops.items()})
    gone = {n["id"]: n for n in existing_nodes if n["id"] not in now_id}

    def with_new_ids(value):
        if isinstance(value, dict):
            return {k: with_new_ids(v) for k, v in value.items()}
        return [with_new_ids(v) for v in value] if isinstance(value, list) else now_id.get(value, value) if isinstance(value, str) else value

    for ns in nodes_spec:
        for e in ns.get("edges", []) or []:
            # A route the agent has already keeps what the spec leaves out.
            routes = [r for r in matched.get(ns["key"], {}).get("childEdges") or [] if now_id.get(r.get("targetAgentGraphNodeId")) == NODE[e["target"]]]
            routes = [r for r in routes if "condition" in e and _says(r) == _says(e)] or routes
            said = {"id", "createdAt", "updatedAt", *(["condition"] if "condition" in e else []), *(["conditionGroups"] if e.get("condition_groups") is not None else [])}
            kept = [{k: with_new_ids(v) for k, v in r.items() if k not in said} for r in routes]
            if len(kept) > 1:  # what Beam leaves out is the same as empty, only attachments are on then
                kept = [{"isAttachmentDataPulledIn": one.get("isAttachmentDataPulledIn") is not False, **{k: v for k, v in one.items() if v}} for one in kept]
            if any(one != kept[0] for one in kept):
                raise BeamError(f"In Beam, {len(routes)} routes lead from {_objective(ns)!r} to {e['target']!r}, and the spec has one. It isn't clear what it keeps. Nothing was changed.",
                                code="validation_error", next_step="Ask the user which condition the route gets now. Write it in the spec exactly as Beam has it to keep that route, or "
                                                                   "write one that covers them all, with condition_groups (an empty list if it has no rules).")
            edge = {
                "isAttachmentDataPulledIn": True,
                **(kept[0] if kept else {}),
                "sourceAgentGraphNodeId": NODE[ns["key"]],
                "targetAgentGraphNodeId": NODE[e["target"]],
            }
            edge["condition"] = e["condition"] if "condition" in e else edge.get("condition") or ""
            if ns.get("node_type") == "conditionNode" and not _says(e) and not e.get("condition_groups"):
                # A saved condition this step has no route for any more can be the one of this route, if this route is new or its step was only known by what it says.
                lost, there = [], {NODE[other["target"]]: other for other in ns["edges"]}
                for r in matched.get(ns["key"], {}).get("childEdges") or []:
                    other = there.get(now_id.get(r.get("targetAgentGraphNodeId")))
                    replaced = other and "condition" not in e and "condition" in other and _says(other) != _says(r) and {e["target"], other["target"]} <= by_fit
                    if (_says(r) or r.get("conditionGroups")) and (replaced or not other and not routes):
                        lost.append(r)
            else:
                lost = []
            if lost:
                raise BeamError(f"The route from {_objective(ns)!r} to {e['target']!r} has no condition in the spec, and it isn't clear which saved one it had. Nothing was changed.",
                                code="validation_error", next_step="Ask the user which condition the route gets, and write it in the spec. In Beam, these have no route now: "
                                                                   + ", ".join(json.dumps(_says(r) or "a route with rules", ensure_ascii=False) for r in sorted(lost, key=_says)) + ".")
            if e.get("condition_groups") == []:
                edge.pop("conditionGroups", None)
            elif not e.get("condition_groups"):
                lost = [n for one, n in gone.items() if json.dumps(one) in json.dumps(edge.get("conditionGroups"))]
                if lost:
                    raise BeamError(
                        f"The route from {_objective(ns)!r} to {e['target']!r} has saved rules that use {_quoted(lost)}, and that step is not in the spec. Nothing was changed.",
                        code="validation_error", next_step="Ask the user which rules the route gets now, and write them as condition_groups. An empty list takes them away.")
            if e.get("condition_groups"):
                edge["conditionGroups"] = _resolve_condition_group_refs(
                    e["condition_groups"], NODE)
            EDGES[f'{ns["key"]}->{e["target"]}'] = edge
    _normalize_loop_edges(EDGES, nodes_spec, NODE)

    def child_edges(src):
        return [v for k, v in EDGES.items() if k.startswith(src + "->")]

    def parent_edges(tgt):
        return [v for k, v in EDGES.items() if k.endswith("->" + tgt)]

    def build_ip(ip, idx=0):
        ft = ip.get("fill_type", "user_fill")
        base = {
            "position": ip.get("position", idx),
            "paramName": _param_name(ip),
            "paramDescription": ip.get("description", ""),
            "fillType": ft,
            "required": ip.get("required", True),
            "dataType": ip.get("type", "string"),
            "isArray": ip.get("is_array", False),
            "outputExample": ip.get("output_example"),
            "reloadProps": False,
            "remoteOptions": False,
            "question": None,
            "options": None,
            "paramTip": None,
            "staticValue": None,
            "linkParamOutputId": None,
            "linkedOutputParamNodeId": None,
            "linkedOutputParamName": None,
        }
        if ft == "static":
            base["staticValue"] = ip.get("static_value", "")
        elif ft == "linked":
            ln, lp = ip.get("linked_node"), ip.get("linked_param")
            op_key = f"{ln}.{lp}"
            if op_key not in OP:
                raise BeamError(
                    f"Linked param '{op_key}' not found. Available: {sorted(OP)}")
            base["linkParamOutputId"] = OP[op_key]
            base["linkedOutputParamNodeId"] = NODE.get(ln)
            base["linkedOutputParamName"] = lp
        return base

    def build_op(op, nk, idx=0):
        return {
            "id": OP[f'{nk}.{_param_name(op)}'],
            "position": op.get("position", idx),
            "paramName": _param_name(op),
            "paramDescription": op.get("description", ""),
            "dataType": op.get("type", "string"),
            "isArray": op.get("is_array", False),
            "outputExample": op.get("output_example"),
            "agentToolConfigurationId": TC[nk],
            "parentId": None,
            "paramPath": None,
            "typeOptions": None,
        }

    def build_new_condition_node(ns):
        return {
            "id": NODE[ns["key"]],
            "objective": ns.get("objective", ""),
            "evaluationCriteria": [],
            "isEntryNode": False,
            "isExitNode": False,
            "nodeType": "conditionNode",
            "nodeConfigurations": ns.get("node_configurations") or {
                "conditionType": "llm_based", "llmModel": "GPT40", "fallbackModels": None},
            "xCoordinate": ns.get("x", 0),
            "yCoordinate": ns.get("y", 300),
            "isEvaluationEnabled": False,
            "isAttachmentDataPulledIn": True,
            "onError": "STOP",
            "autoRetryWhenAccuracyLessThan": 80,
            "autoRetryLimitWhenAccuracyIsLow": 1,
            "autoRetryCountWhenFailure": 1,
            "autoRetryWaitTimeWhenFailureInMs": 1000,
            "enableAutoRetryWhenAccuracyIsLow": False,
            "enableAutoRetryWhenFailure": False,
            "isEdited": False,
            "childEdges": child_edges(ns["key"]),
            "parentEdges": parent_edges(ns["key"]),
        }

    def build_new_node(ns):
        node_type = ns.get("node_type") or "executionNode"
        criteria = ns.get("evaluation_criteria", []) or []
        node = {
            "id": NODE[ns["key"]],
            "objective": ns["objective"],
            "evaluationCriteria": criteria,
            "isEntryNode": False,
            "isExitNode": node_type == "exitNode",
            "nodeType": node_type,
            "xCoordinate": ns.get("x", 250),
            "yCoordinate": ns.get("y", 150),
            "isEvaluationEnabled": bool(criteria),
            "isAttachmentDataPulledIn": True,
            "onError": ns.get("on_error", "STOP"),
            "enableAutoRetryWhenFailure": ns.get("enable_retry", False),
            "autoRetryCountWhenFailure": ns.get("retry_count", 1),
            "autoRetryWaitTimeWhenFailureInMs": ns.get("retry_wait_ms", 1000),
            "autoRetryWhenAccuracyLessThan": 80,
            "autoRetryLimitWhenAccuracyIsLow": 1,
            "enableAutoRetryWhenAccuracyIsLow": False,
            "autoRetryDescription": None,
            "enableAutoRetryDescription": False,
            "isEdited": False,
            "childEdges": child_edges(ns["key"]),
            "parentEdges": parent_edges(ns["key"]),
        }
        if node_type == "conditionNode":
            node["nodeConfigurations"] = ns.get("node_configurations") or {
                "conditionType": "llm_based", "llmModel": "GPT40", "fallbackModels": None}
        if node_type == "waitingNode":
            node["nodeConfigurations"] = _resolve_wait_node_refs(
                ns.get("node_configurations") or {
                    "waitType": "time_based", "timeToWaitValue": 1,
                    "timeToWaitUnit": "hours", "timeoutType": "no_timeout"},
                NODE)
        if node_type == "loopingNode":
            node["nodeConfigurations"] = _resolve_loop_node_refs(
                ns.get("node_configurations") or {"iterationCount": 1}, NODE)
        if node_type in ("executionNode", "waitingNode"):
            node["toolConfiguration"] = {
                "id": TC[ns["key"]],
                "toolFunctionName": spec_fn[ns["key"]],
                "toolName": ns.get("tool_name") or ns.get("name"),
                "iconSrc": None,
                "description": ns.get("tool_description", ""),
                "prompt": ns.get("prompt", ""),
                "preferredModel": (ns.get("model") or default_node_model()),
                "fallbackModels": _coerce_fallback_models(ns.get("fallback_models")),
                "accuracyScore": None,
                "requiresConsent": ns.get("requires_consent") is True,
                "isMemoryTool": False,
                "memoryLookupInstruction": "",
                "isBackgroundTool": False,
                "isBatchExecutionEnabled": False,
                "isCodeExecutionEnabled": False,
                "isAvailableToWorkspace": False,
                "dynamicPropsId": None,
                "integrationProviderId": None,
                "inputParams": [build_ip(ip, i) for i, ip in enumerate(ns.get("input_params", []) or [])],
                "outputParams": [build_op(op, ns["key"], i) for i, op in enumerate(ns.get("output_params", []) or [])],
            }
        return node

    def rebuild_linked_params(node, spec_node):
        """Reused node: re-point its linked params at the (re-resolved) UUIDs."""
        tc = node.get("toolConfiguration")
        if not tc:
            return
        spec_ips = {_param_name(ip): ip for ip in spec_node.get("input_params", []) or []}
        for collection in (tc.get("inputParams", []),
                           (tc.get("originalTool") or {}).get("inputParams", [])):
            for ip in collection or []:
                spec_ip = spec_ips.get(ip.get("paramName"))
                if spec_ip and spec_ip.get("fill_type") == "linked":
                    ln, lp = spec_ip.get("linked_node"), spec_ip.get("linked_param")
                    ip["linkParamOutputId"] = OP.get(f"{ln}.{lp}")
                    ip["linkedOutputParamNodeId"] = NODE.get(ln)
                    ip["linkedOutputParamName"] = lp
                    ip["fillType"] = "linked"

    final_nodes = []
    reused_condition_ids = set()
    for ns in nodes_spec:
        k = ns["key"]
        ce, pe = child_edges(k), parent_edges(k)
        if ns.get("is_entry"):
            if existing_entry:
                node = copy.deepcopy(existing_entry)
            else:
                node = {
                    "id": NODE[k], "objective": "Entry Node", "evaluationCriteria": [],
                    "isEntryNode": True, "isExitNode": False, "nodeType": "entryNode",
                    "xCoordinate": ns.get("x", 250), "yCoordinate": ns.get("y", 0),
                    "isEvaluationEnabled": False, "isAttachmentDataPulledIn": True,
                    "onError": "STOP", "enableAutoRetryWhenFailure": False,
                    "autoRetryCountWhenFailure": 1, "autoRetryWaitTimeWhenFailureInMs": 1000,
                    "autoRetryWhenAccuracyLessThan": 80, "autoRetryLimitWhenAccuracyIsLow": 1,
                    "enableAutoRetryWhenAccuracyIsLow": False, "autoRetryDescription": None,
                    "enableAutoRetryDescription": False, "isEdited": False,
                }
            node["childEdges"], node["parentEdges"] = ce, pe
            final_nodes.append(node)
        elif ns.get("node_type") == "conditionNode":
            node_id = NODE[k]
            existing_cond = next(
                (n for n in existing_conditions if n["id"] == node_id), None)
            if existing_cond and node_id not in reused_condition_ids:
                node = copy.deepcopy(existing_cond)
                node["objective"] = ns.get("objective", "")
                node["childEdges"], node["parentEdges"] = ce, pe
                if ns.get("node_configurations"):
                    node["nodeConfigurations"] = ns["node_configurations"]
                reused_condition_ids.add(node_id)
                final_nodes.append(node)
            else:
                final_nodes.append(build_new_condition_node(ns))
        elif ns.get("node_type") == "loopingNode":
            final_nodes.append(build_new_node(ns))
        elif ns.get("node_type") == "exitNode":
            ex = matched.get(k)
            node = copy.deepcopy(ex) if ex else build_new_node(ns)
            node["isEntryNode"] = False
            node["isExitNode"] = True
            node["nodeType"] = "exitNode"
            node.pop("toolConfiguration", None)
            node.pop("nodeConfigurations", None)
            node["childEdges"], node["parentEdges"] = ce, pe
            final_nodes.append(node)
        else:
            ex = matched.get(k)
            if ex:
                node = copy.deepcopy(ex)
                node["childEdges"], node["parentEdges"] = ce, pe
                rebuild_linked_params(node, ns)
                if k in new_names:  # at once, so that the step is found again by the name it has now
                    node["objective"] = ns["objective"]
                final_nodes.append(node)
            else:
                final_nodes.append(build_new_node(ns))

    # Lay nodes out by graph depth so the UI does not stack them on one spot.
    # A spec node that supplies explicit x and y keeps them; this also re-tidies
    # reused nodes on a full redeploy.
    layout = compute_layout(nodes_spec)
    for ns, node in zip(nodes_spec, final_nodes):
        if "x" in ns and "y" in ns:
            node["xCoordinate"], node["yCoordinate"] = ns["x"], ns["y"]
        else:
            node["xCoordinate"], node["yCoordinate"] = layout[ns["key"]]
        node["parentNodeId"] = NODE[ns["parent"]] if ns.get("parent") else None

    # Beam keeps what is left out here. An empty text would erase what the agent has.
    settings = {name: spec[key] if spec[key] is not None else empty for key, name, empty in (
        ("prompts", "prompts", []), ("personality", "agentPersonality", ""), ("restrictions", "agentRestrictions", "")) if key in spec}
    return {
        "agentName": spec["agentName"],
        **({"agentDescription": spec["agentDescription"]} if "agentDescription" in spec else {}),
        **({"settings": settings} if settings else {}),
        "nodes": final_nodes,
    }


def _says(route):
    return (route.get("condition") or "").strip()


def _match_conditions(new, old, ends, match, loops, old_loops):
    """Match the condition steps of a spec whose objective doesn't say which saved one they are.

    What such a step leaves out, it keeps from Beam. With the wrong one it would run on another step's conditions. So one
    is matched only if its next steps and conditions are exactly those of a saved one, and no other pair of the two can
    be meant. Each match can settle another, until nothing changes. The rest is for the user to say, never for a guess.
    ends: the saved step each other step of the spec is, by key. loops, old_loops: the ones nobody can tell apart."""
    ends, only_one = dict(ends), len(new) == len(old) == 1

    def ways(edges, field, known, still_open):
        """Each route as (where, route): a saved step, "open" for one of these that will be known, None for one that is new, gone or in doubt."""
        return [(known.get(e.get(field)) or ("open" if e.get(field) in still_open else None), e) for e in edges or []]

    def spec_ways(ns):
        # With more here than Beam has, any of them can be new. With fewer, any saved one can be gone.
        return ways(ns.get("edges"), "target", ends, {other["key"] for other in new} if len(new) <= len(old) else ())

    def saved_ways(saved):
        return ways(saved.get("childEdges"), "targetAgentGraphNodeId", {one: one for one in ends.values()}, {n["id"] for n in old} if len(old) <= len(new) else ())

    def can_be(ns, saved):
        """Whether the two can be the same: a route to a step that is new or gone can have led anywhere, or not have been there."""
        pairs = [[(None in (here, there) or here == there) and ("condition" not in e or _says(e) == _says(r)) for there, r in saved_ways(saved)] for here, e in spec_ways(ns)]
        return (_one_each([[j for j, fit in enumerate(row) if fit] for row, (here, _) in zip(pairs, spec_ways(ns)) if here])
                and _one_each([[i for i, row in enumerate(pairs) if row[j]] for j, (there, _) in enumerate(saved_ways(saved)) if there]))

    def known(ns, saved):
        return len(ns.get("edges") or []) == len(saved.get("childEdges") or []) and not {None, "open"} & {way for way, _ in spec_ways(ns) + saved_ways(saved)}

    def named(ns):
        return [n for n in old if _objective(n) and _objective(n) == _objective(ns)]

    while True:
        maybe = {ns["key"]: [n for n in named(ns) or old if can_be(ns, n)] for ns in new}
        clear = {ns["key"]: some[0] for ns in new for some in [maybe[ns["key"]]]
                 if len(some) == 1 and known(ns, some[0]) and sum(some[0] in others for others in maybe.values()) == 1}
        if new and only_one:
            clear = {new[0]["key"]: old[0]}
        if not clear:
            break
        for key, saved in clear.items():
            match({"key": key}, saved)
            ends[key] = saved["id"]
        new, old = [ns for ns in new if ns["key"] not in clear], [n for n in old if n["id"] not in ends.values()]

    def related(ns, saved):
        """Whether it can be the saved one after all. If not, it is a new step: it takes nothing over, and says all its conditions."""
        here, there = ({way for way, _ in some} for some in (spec_ways(ns), saved_ways(saved)))
        in_doubt = any(e["target"] in doubt for e in ns.get("edges") or []) and any(r.get("targetAgentGraphNodeId") in old_doubt for r in saved.get("childEdges") or [])
        return in_doubt or saved in named(ns) or bool(here & there - {None}) or any(not _says(e) and not e.get("condition_groups") for e in ns.get("edges") or [])

    doubt, old_doubt = {ns["key"] for ns in new} | loops, {n["id"] for n in old} | old_loops
    unclear = [ns for ns in new if any(related(ns, n) for n in old)]
    if unclear:
        names = [_objective(n) for n in old]
        raise BeamError(
            f"It isn't clear which condition step is which. In the spec: {_quoted(sorted(unclear, key=_objective))}. In Beam: {_quoted(sorted(old, key=_objective))}. Nothing was changed.",
            code="validation_error", next_step="Ask the user which one is which. This way always works: keep the objectives Beam has and rename one step at a time, with an update for each. "
            "If their next steps stay the same, you can also write the condition of every route in the spec exactly as Beam has it, if that tells them apart. If one is new and takes the place of an old one, first take out the old one with beam agent-builder remove-node."
            + (" Steps with the same objective or none need different ones in Beam first: read each step with beam agent-builder get-node --full, change only its objective "
               "and save the whole step with beam agent-builder update-node." if "" in names or len(set(names)) < len(names) else ""))


def _with_tool(saved, tool, criteria=None):
    """A step with this tool, on top of what is saved. tool has only what the user's file says.

    The account and the values belong to the tool, so they stay only if it is the same one. The model belongs to the step.
    """
    was = saved.get("toolConfiguration") or {}
    base = was if was.get("toolFunctionName") == tool["toolFunctionName"] else {k: was[k] for k in ("preferredModel", "fallbackModels") if k in was}
    description = tool.get("description", base.get("description") or "")
    return {
        "isAttachmentDataPulledIn": saved.get("isAttachmentDataPulledIn", True),
        "evaluationCriteria": criteria if criteria is not None else saved.get("evaluationCriteria") or [],
        "toolConfiguration": {
            "iconSrc": None, "preferredModel": None, "requiresConsent": False, "isMemoryTool": False, "isBackgroundTool": False,
            "isBatchExecutionEnabled": False, "inputParams": [], "outputParams": [], **base,
            "shortDescription": description, "description": description, **{k: v for k, v in tool.items() if v is not None},
        },
    }


def _integration_tool(integ, step=None):
    """What an integration in a spec says about its tool, in Beam's names. What it leaves out isn't here."""
    tool = {name: integ[key] for key, name in (("tool_function_name", "toolFunctionName"), ("tool_name", "toolName"), ("description", "description"),
                                               ("icon_src", "iconSrc"), ("requires_consent", "requiresConsent"), ("output_params", "outputParams")) if key in integ}
    if "input_params" in integ:
        tool["inputParams"] = [_clean_integration_param(ip) for ip in integ["input_params"] or []]
    tool["preferredModel"] = integ.get("preferred_model") or (step or {}).get("model")
    if (step or {}).get("fallback_models"):
        tool["fallbackModels"] = _coerce_fallback_models(step["fallback_models"])
    return tool


def _update_changes(spec, integrations, existing, payload):
    """What an update does to the agent, for the dry run and the result."""
    lines, attached = [], {i["node_key"]: i for i in integrations}
    saved = {n["id"]: n for n in existing["graph"]["nodes"]}
    said = [k for k in ("agentDescription", "prompts", "personality", "restrictions") if k in spec]
    if said:
        lines.append(("ok", "Set to what the spec says: " + ", ".join(said)))
    gone = [n for n in saved.values() if n["id"] not in {b["id"] for b in payload["nodes"]} and not n.get("isEntryNode")]
    if gone:
        lines.append(("warning", f"Not in the spec, so removed: {_quoted(gone)}"))
    ends = {n["id"]: _objective(n) for n in [*saved.values(), *payload["nodes"]]}
    for node, built in zip(spec["nodes"], payload["nodes"]):
        for old_route in (saved.get(built["id"]) or {}).get("childEdges") or []:
            end = old_route.get("targetAgentGraphNodeId")
            routes = built.get("childEdges") or []
            now = next((r.get("conditionGroups") for r in [r for r in routes if r["targetAgentGraphNodeId"] == end] or [r for r in routes if ends.get(end) == ends.get(r["targetAgentGraphNodeId"])]), None)
            replaced = now != old_route.get("conditionGroups") and any(e.get("condition_groups") for e in node.get("edges") or [])
            if old_route.get("conditionGroups") and (replaced or not now):
                lines.append(("warning", f"{_quoted([built])}: the saved rules of its route to {json.dumps(ends.get(end), ensure_ascii=False)} {'are replaced' if now else 'go'}"))
        was, name = saved.get(built["id"]), json.dumps(_objective(built), ensure_ascii=False)
        if node.get("is_entry"):
            continue
        if was is None:
            lines.append(("ok", f"New step: {name}"))
            continue
        old = was.get("toolConfiguration") or {}
        if node["key"] in attached:
            new = _with_tool(was, _integration_tool(attached[node["key"]], node))["toolConfiguration"]
            if _tool(was) != new["toolFunctionName"]:
                lines.append(("warning", f"{name}: the tool changes from {_tool(was)} to {new['toolFunctionName']}. The old one's account and values go with it"))
            else:
                different = [k for k in new if k != "shortDescription" and (new[k] or None) != (old.get(k) or None)]
                lines += [("ok", f"{name}: changes {', '.join(different)}")] if different else []
            if _objective(node) != _objective(was):
                lines.append(("ok", f"{_quoted([was])}: now called {json.dumps(_objective(node), ensure_ascii=False)}"))
            continue
        if _objective(built) != _objective(was):
            lines.append(("ok", f"{_quoted([was])}: now called {name}"))
        if built.get("nodeType") not in ("executionNode", "waitingNode"):
            continue
        ignored = [key for key, value, now in (("prompt", node.get("prompt"), old.get("prompt")), ("model", node.get("model"), old.get("preferredModel")),
                                                ("fallback_models", _coerce_fallback_models(node.get("fallback_models")), old.get("fallbackModels")),
                                                ("objective", node.get("objective"), was.get("objective")), ("node_type", node.get("node_type"), was.get("nodeType")),
                                                ("evaluation_criteria", node.get("evaluation_criteria"), was.get("evaluationCriteria")), ("on_error", node.get("on_error"), was.get("onError")),
                                                ("input_params", [_param_name(p) for p in node.get("input_params") or []], [p.get("paramName") for p in old.get("inputParams") or []]),
                                                ("output_params", [_param_name(p) for p in node.get("output_params") or []], [p.get("paramName") for p in old.get("outputParams") or []]))
                   if value and value != now]
        if ignored:
            lines.append(("warning", f"{name} keeps what Beam has, so the spec's {', '.join(ignored)} is not used. Change it with update-node-prompt, update-node-params or update-node"))
    return [{"step": "changes", "status": status, "detail": text} for status, text in lines]


# ===========================================================================
# Shared API operations
# ===========================================================================

def _clean_integration_param(ip):
    """Normalize an integration tool input param for the update-node payload.

    Drops the spec-only `linked_from_*` keys, and accepts the snake_case forms
    (`static_value`, `fill_type`) by mapping them to the camelCase the API
    expects (`staticValue`, `fillType`). This makes a static integration param
    work whether the spec author used snake_case (as on custom-node params) or
    camelCase - the API silently drops an unrecognized key, which previously
    lost static values.
    """
    p = dict(ip)
    p.pop("linked_from_key", None)
    p.pop("linked_from_param", None)
    if p.get("fill_type") is not None and not p.get("fillType"):
        p["fillType"] = p["fill_type"]
    p.pop("fill_type", None)
    if p.get("static_value") is not None and p.get("staticValue") is None:
        p["staticValue"] = p["static_value"]
    p.pop("static_value", None)
    return p


def _check_consent(agent_id, graph_id, node_id, expected, saved_node):
    saved = (saved_node.get("toolConfiguration") or {}).get("requiresConsent")
    if saved is not expected:
        raise BeamError(
            f"Approval setting for node {node_id} did not persist. Stop before testing or publishing.",
            code="validation_error",
            extra={"agentId": agent_id, "graphId": graph_id, "nodeId": node_id,
                   "expectedConsent": expected, "savedConsent": saved},
            next_step=f"Review the saved draft and correct the setting with beam agent-builder update-node-consent {agent_id} {node_id} true. Verify before continuing." if expected else
                      f"The step still asks a person first. Look at it with beam agent-builder get-node {agent_id} {node_id} --full, and ask the user if that has to go off.")


def _save_step(api, agent_id, graph_id, node, asks=None):
    """Save one step and read it back. asks: whether it has to ask a person first, None if nobody said.

    For a tool that is new on the step Beam doesn't take the approval from what is sent. It does for the tool the step
    has, so the approval is saved after it, on the step as Beam has it then. Returns Beam's answer and the saved step.
    Until the approval is known to be saved it stays in _DONE, so that any error after this names it. toolSaved: None
    until the step is read back, because an approval is only right on the tool it is meant for."""
    expected = (node.get("toolConfiguration") or {}).get("toolFunctionName")
    path, wanted = f"/agent-graphs/{agent_id}/nodes/{node['id']}", _DONE["approvals"]

    def save(one, before):
        """before: whether the step asks, if this change is surely not made. None for the first change, which has the tool."""
        if isinstance(asks, bool):
            wanted[node["id"]] = {"nodeId": node["id"], "step": _objective(node), "expectedTool": expected, "toolSaved": None if before is None else True,
                                  "expectedConsent": asks, "savedConsent": None}
        try:
            return api.patch_with_body("/agent-graphs/update-node", {"agentId": agent_id, "graphId": graph_id, "node": one})
        except BeamError as exc:
            if isinstance(asks, bool) and exc.extra.get("outcome") != "unknown":
                if before is None:
                    del wanted[node["id"]]
                else:
                    wanted[node["id"]]["savedConsent"] = before
            raise

    def read():
        now = api.get(path)
        if isinstance(asks, bool):
            wanted[node["id"]].update(savedConsent=_asks(now), toolSaved=not expected or _tool(now) == expected or _is_copy_of(api, expected, now))
            if _asks(now) is asks:
                del wanted[node["id"]]
        return now

    data = save(node, None)
    now = read()
    if not isinstance(asks, bool) or _asks(now) is asks or not _tool(now):
        return data, now
    if not wanted[node["id"]]["toolSaved"]:
        _check_tool(api, agent_id, graph_id, node["id"], expected, now)
    # Beam sets the account of a new tool after its answer, so one that isn't there yet is left out, not cleared.
    tool = {k: v for k, v in now["toolConfiguration"].items() if k != "integrationProviderId" or v}
    rules = {p.get("paramName"): p["linkedOutputParamRulesData"] for p in node["toolConfiguration"].get("inputParams") or [] if p.get("linkedOutputParamRulesData")}
    data = save({**{k: v for k, v in now.items() if k != "agentGraph"}, "toolConfiguration": {**tool, "requiresConsent": asks, "inputParams": [
        {**p, **({"linkedOutputParamRulesData": rules[p["paramName"]]} if p.get("paramName") in rules else {})} for p in tool.get("inputParams") or []]}}, _asks(now))
    return data, read()


def _check_approval_said(steps, field):
    """An approval that nobody wrote down goes only as far as this command. If it stopped after the new tool and before
    the approval, the same command again would find a step that doesn't ask, and go on without it."""
    if steps:
        raise BeamError(f"{_quoted(steps)}: a person is asked first now, and the tool is new on the step. Beam doesn't take the approval over to it. Nothing was changed.", code="validation_error",
                        next_step=f"Ask the user if each of these steps still has to ask a person first, and set {field} to true or false on it.",
                        extra={"setRequiresConsentOn": [step["key"] for step in steps]} if all("key" in step for step in steps) else None)


_PROMPT_ONLY = ("custom_gpt_tool", "gpt_tool")


def _is_prompt_only(api, name):
    try:
        found = (api.get("/tool/active-tools", params={"type": "custom_integration_tool", "searchKeyword": name}) or {}).get("tools") or []
    except BeamError:
        return False
    return any(t.get("toolFunctionName") == name and t.get("type") in _PROMPT_ONLY for t in found)


def _is_copy_of(api, asked, saved_node):
    """Beam saves a prompt-only tool as a copy with a name of its own. An integration keeps its name.

    The saved tool has to be known as prompt-only too, and has no account. If not, it can be the one from before the change."""
    tool = saved_node.get("toolConfiguration") or {}
    name, kind = _tool(saved_node), (tool.get("originalTool") or {}).get("type")
    if not name or tool.get("integrationProviderId") or tool.get("testIntegrationProviderId"):
        return False
    return (kind in _PROMPT_ONLY if kind else _is_prompt_only(api, name)) and _is_prompt_only(api, asked)


def _check_tool(api, agent_id, graph_id, node_id, expected, saved_node):
    """Beam can answer that it saved a tool while the step still has another one, which would then run."""
    if _tool(saved_node) != expected and not _is_copy_of(api, expected, saved_node):
        raise BeamError(
            f"Step {_objective(saved_node) or node_id!r} should have the tool {expected}, but Beam has {_tool(saved_node) or 'no tool'} on it. Stop before testing or publishing.",
            code="validation_error", extra={"agentId": agent_id, "graphId": graph_id, "nodeId": node_id, "expectedTool": expected, "savedTool": _tool(saved_node)},
            next_step=f"Look at the step with beam agent-builder get-node {agent_id} {node_id}. Attach the tool with beam agent-builder attach-tool.")


def _objective(node):
    return (node.get("objective") or "").strip()


def _tool(node):
    return (node.get("toolConfiguration") or {}).get("toolFunctionName")


def _asks(node):
    return (node.get("toolConfiguration") or {}).get("requiresConsent") is True


def _reused_approvals(integrations, spec, payload):
    """The steps that have no integration in the spec, and that ask a person first."""
    attached = {i.get("node_key") for i in integrations}
    return {n["key"]: built for n, built in zip(spec["nodes"], payload["nodes"]) if n["key"] not in attached and _asks(built)}


def _check_one_step_each(keys, spec, payload, text=_objective):
    """After the update, a step is found again by its objective, so a second step with the same one could be taken for it."""
    objectives = [text(built) for built in payload["nodes"]]
    for node, objective in sorted(zip(spec["nodes"], objectives), key=lambda pair: pair[0]["key"]):
        if node["key"] in keys and objectives.count(objective) > 1:
            raise BeamError(f"Step {node['key']!r} has the same objective as another step: {objective!r}. Nothing was changed.",
                            code="validation_error", next_step="Give each step its own objective. A step that exists already keeps "
                                                               "the one it has in Beam, so change it there or rename the step in the spec.")


def _integrations(spec):
    """The integrations of a spec. One without requires_consent takes it from its step."""
    steps = {n["key"]: n for n in spec["nodes"]}
    integrations = spec.get("integrations") or []
    for integ in integrations:
        node = steps.get(integ.get("node_key"), {})
        if "requires_consent" in node:
            integ.setdefault("requires_consent", node["requires_consent"])
    return integrations


def _one_each(fits):
    """Whether everyone can have one to themselves. fits: for each, the ones that fit."""
    owner = {}

    def place(index, tried):
        for other in fits[index]:
            if other not in tried:
                tried.add(other)
                if other not in owner or place(owner[other], tried):
                    owner[other] = index
                    return True
        return False

    return all(place(index, set()) for index in range(len(fits)))


def _keep_approvals(integrations, spec, existing, payload):
    """An update that leaves requires_consent out keeps the approval its step has now, or stops.

    The same objective and tool together make it the same step. Only one of the two, or an existing step that the
    update reuses, is a hint: another step can have taken it over. Hints decide only when they leave no step that
    asks without an owner and no changed step unexplained. Otherwise only the user knows, so this stops before
    anything is written. Returns what was kept, what the spec turns off and what the spec no longer has.
    """
    old = [n for n in (existing.get("graph") or {}).get("nodes") or [] if n.get("toolConfiguration")]
    attached = {i.get("node_key"): i for i in integrations}
    kept, turned_off, new = [], [], []
    for node, built in zip(spec["nodes"], payload["nodes"]):
        says = attached.get(node["key"], node)
        custom = not node.get("is_entry") and (node.get("node_type") or "executionNode") == built.get("nodeType") == "executionNode" and built.get("toolConfiguration")
        if node["key"] not in attached and not custom:
            if built.get("toolConfiguration"):  # goes on as it is
                old = [n for n in old if n.get("id") != built.get("id")]
                if _asks(built) and not node.get("is_entry"):
                    (turned_off if says.get("requires_consent") is False else kept).append(node)
            continue
        tool = says.get("tool_function_name") if says is not node else _tool_function_name(node.get("tool_name") or node.get("name") or "")
        new.append({"node": node, "built": built, "says": says, "tool": tool})

    def settle(step, asks):
        says = step["says"]
        if asks and says.get("requires_consent") is False:
            turned_off.append(step["node"])
        elif asks and "requires_consent" not in says:
            says["requires_consent"] = True
            kept.append(step["node"])
        elif not asks and says is step["node"] and "requires_consent" not in says:
            step["built"]["toolConfiguration"]["requiresConsent"] = False

    for text in (lambda n: n.get("objective") or "", _objective):
        for step in list(new):
            same = [n for n in old if text(n) == text(step["node"]) and _tool(n) == step["tool"]]
            if same and len({_asks(n) for n in same}) == 1:
                settle(step, _asks(same[0]))
                new.remove(step)
                old = [n for n in old if n is not same[0]]

    asking, silent = [n for n in old if _asks(n)], [n for n in old if not _asks(n)]
    if asking:
        def hints(step, nodes):
            return [i for i, n in enumerate(nodes) if _tool(n) == step["tool"] or n.get("id") == step["built"].get("id")
                    or (_objective(n) and _objective(n) == _objective(step["node"]))]
        for step in new:
            step["asking"], step["silent"] = hints(step, asking), hints(step, silent)
        unsaid = [step for step in new if "requires_consent" not in step["says"]]
        quiet = [step for step in unsaid if not step["asking"]]
        owners = [[i for i, step in enumerate(new) if place in step["asking"] and step["says"].get("requires_consent") is not False] for place in range(len(asking))]
        clear = not any(step["asking"] and step["silent"] for step in unsaid) and _one_each([step["asking"] for step in unsaid if step["asking"]])
        if quiet:  # one of these could be a step that asks, unless each step that asks and each of these has its own
            clear = clear and _one_each(owners) and _one_each([step["silent"] for step in quiet])
        if unsaid and not clear:
            raise BeamError(
                f"These steps ask a person first now: {_quoted(asking)}. In the spec, these steps are new or changed: {_quoted(s['node'] for s in new)}. "
                "It isn't clear which of them is the same step, so nothing was changed.", code="validation_error",
                next_step=f"Ask the user which steps have to ask a person first. Then set requires_consent to true or false on: {_quoted(s['node'] for s in unsaid)}",
                extra={"asksNow": [_objective(n) for n in asking], "setRequiresConsentOn": [s["node"]["key"] for s in unsaid]})
        for step in new:
            settle(step, bool(step["asking"]) and not step["silent"])
        found = [[i for i, step in enumerate(new) if place in step["asking"] and (step["says"].get("requires_consent") is True or step["node"] in turned_off)]
                 for place in range(len(asking))]
        gone = [n for n, fits in zip(asking, found) if not fits] if _one_each([f for f in found if f]) else asking
    else:
        for step in new:
            settle(step, False)
        gone = []
    # A new approval can look like an old one that moved. With all that will ask in the list, one that is gone can be missed there.
    if any(_asks(n) for n in (existing.get("graph") or {}).get("nodes") or []):
        said = [node for node in spec["nodes"] if attached.get(node["key"], node).get("requires_consent") is True and node not in kept]
    else:
        said = []
    return {"kept": kept, "said": said, "turnedOff": turned_off, "gone": gone}


def _quoted(nodes):
    """Objectives in a list. An objective can have any punctuation in it."""
    return ", ".join(json.dumps(_objective(n), ensure_ascii=False) for n in nodes)


def _write_approvals(spec, integrations, payload):
    """Put what is known about approvals in the update itself, so that no saved draft lacks one.

    The step has its old tool until the new one is attached. An approval that is off for the new one stays on until then."""
    attached = {i.get("node_key"): i for i in integrations}
    for node, built in zip(spec["nodes"], payload["nodes"]):
        says = attached.get(node["key"], node)
        other_tool = says is not node and says.get("tool_function_name") != _tool(built)
        if built.get("toolConfiguration") and "requires_consent" in says and not (_asks(built) and other_tool):
            built["toolConfiguration"]["requiresConsent"] = says["requires_consent"]


def _approval_steps(approvals):
    return [{"step": "approvals", "status": status, "detail": f"{text}: {_quoted(approvals[name])}"} for name, status, text in (
        ("kept", "ok", "Still ask a person first"),
        ("said", "ok", "The spec says requires_consent true. Ask a person first"),
        ("turnedOff", "warning", "The spec says requires_consent false. No longer ask a person first"),
        ("gone", "warning", "These steps asked a person first and are not in the spec")) if approvals[name]]


def do_verify(api, agent_id, node_list=None, *, consent=None, tools=None, graph_id=None):
    """Verify every input param across the graph is wired: linked params have a
    source, and static params have a non-empty value.

    `node_list` is an optional pre-fetched `/nodes/lite` node array. The deploy
    pipeline already holds one, so passing it skips a redundant fetch.
    """
    if node_list is None:
        node_list = api.get(f"/agent-graphs/{agent_id}/nodes/lite").get("nodes", []) or []
    details = _parallel(
        lambda n: api.get(f'/agent-graphs/{agent_id}/nodes/{n["id"]}'), node_list)
    # Reuse the post-relink reads so a later patch cannot silently undo a tool or an approval.
    saved = {node["id"]: node for node in details if node.get("id")}
    for node_id, expected in (tools or {}).items():
        _check_tool(api, agent_id, graph_id, node_id, expected, saved.get(node_id, {}))
    for node_id, expected in (consent or {}).items():
        _check_consent(agent_id, graph_id, node_id, expected, saved.get(node_id, {}))
    all_ok = True
    links = []
    outputs = {op.get("id") for detail in details for op in (detail.get("toolConfiguration") or {}).get("outputParams") or []}
    for detail in details:
        tc = detail.get("toolConfiguration") or {}
        for ip in tc.get("inputParams", []) or []:
            ft = ip.get("fillType")
            if ft == "linked":
                link_id = ip.get("linkParamOutputId")
                ok = bool(link_id) and link_id in outputs
                links.append({
                    "status": "OK" if ok else "BROKEN", "fillType": "linked",
                    "nodeName": detail.get("objective", "?"),
                    "paramName": ip.get("paramName"),
                    "detail": link_id if ok else f"linked param leads to {link_id}, and no step of this graph has that output" if link_id
                    else "linked param has no source (linkParamOutputId is null)",
                })
            elif ft == "static":
                val = ip.get("staticValue")
                ok = val is not None and val != ""
                links.append({
                    "status": "OK" if ok else "BROKEN", "fillType": "static",
                    "nodeName": detail.get("objective", "?"),
                    "paramName": ip.get("paramName"),
                    "detail": "static value set" if ok
                    else "static param has an empty staticValue - the value was dropped",
                })
            else:
                continue
            if not ok:
                all_ok = False
    return all_ok, links


# ===========================================================================
# Commands - read / inspect
# ===========================================================================


# ===========================================================================
# Live knowledge: the workspace model catalog and the product docs
# ===========================================================================

def fetch_model_catalog(api):
    """GET /custom-tool/preferred-models, normalised and cached for this run.

    The catalog is the only source of truth for which model tokens a workspace
    accepts, which one is the default, and what each costs per node run. The
    vendored references deliberately carry no model table any more.
    """
    if _MODEL_CATALOG["models"] is None:
        data = api.get("/custom-tool/preferred-models")
        raw = data if isinstance(data, list) else (data.get("data") or data.get("models") or [])
        models = []
        for m in raw or []:
            value = m.get("modelValue") or m.get("value")
            if not value:
                continue
            models.append({
                "modelValue": value,
                "modelName": m.get("modelName") or m.get("name") or value,
                "isDefault": bool(m.get("isDefault")),
                "creditsCost": m.get("creditsCost"),
                "supportsReasoning": bool(m.get("supportsReasoning")),
                "isPremium": bool(m.get("isPremium")),
            })
        models.sort(key=lambda m: (not m["isDefault"],
                                   m["creditsCost"] if isinstance(m["creditsCost"], (int, float)) else 999,
                                   m["modelValue"]))
        _MODEL_CATALOG["models"] = models
    return _MODEL_CATALOG["models"]


def resolve_default_model(api):
    """Set this run's default node model from the catalog; fall back quietly.

    Called before any payload is built. An offline dry-run (no credentials)
    keeps the fallback constant and says so in ``defaultModelSource``.
    """
    if _DEFAULT_MODEL["value"]:
        return _DEFAULT_MODEL
    default = None
    if getattr(api, "api_key", ""):
        try:
            default = next((m["modelValue"] for m in fetch_model_catalog(api) if m["isDefault"]), None)
            if not default:
                _DEFAULT_MODEL["note"] = "the model catalog names no default; using the offline fallback"
        except BeamError as exc:
            _DEFAULT_MODEL["note"] = f"model catalog unavailable ({exc.code}); using the offline fallback"
    else:
        _DEFAULT_MODEL["note"] = "offline: the live default is read from the catalog when credentials resolve"
    if default:
        _DEFAULT_MODEL.update(value=default, source="catalog", note=None)
    else:
        _DEFAULT_MODEL.update(value=DEFAULT_NODE_MODEL, source="fallback")
    return _DEFAULT_MODEL


def default_node_model():
    return _DEFAULT_MODEL["value"] or DEFAULT_NODE_MODEL


def _split_models(value):
    """Fallback models arrive as a list, a comma-separated string, or None."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value).split(",") if v.strip()]


def model_warnings_for(models_in_use):
    """Name the model tokens in use that the workspace catalog does not list.

    ``models_in_use`` is a list of (node, field, token) covering a node's
    primary model, each fallback model, and a condition node's routing model
    and its fallbacks. A warning, never a failure: catalogs differ per tenant
    and a token missing here may be valid elsewhere. Empty when the catalog
    was not fetched.
    """
    models = _MODEL_CATALOG["models"]
    if not models:
        return []
    known = {m["modelValue"] for m in models}
    return [f"Node '{node}' {field} {token}, which is not in this workspace's "
            f"model catalog (run: beam agent-builder models)."
            for node, field, token in models_in_use if token and token not in known]


def _spec_models(spec):
    """Every model token a spec names: (node key, field, token)."""
    found = []
    for n in spec.get("nodes") or []:
        key = n.get("key")
        if n.get("model"):
            found.append((key, "uses model", n["model"]))
        for fb in _split_models(n.get("fallback_models")):
            found.append((key, "uses fallback model", fb))
        cfg = n.get("node_configurations") or {}
        if n.get("node_type") == "conditionNode" or cfg.get("conditionType"):
            if cfg.get("llmModel"):
                found.append((key, "routes with condition model", cfg["llmModel"]))
            for fb in _split_models(cfg.get("fallbackModels")):
                found.append((key, "uses condition fallback model", fb))
    return found


def _live_node_models(node):
    """Every model token a saved node carries: (node name, field, token)."""
    name = node.get("objective") or node.get("id")
    tc = node.get("toolConfiguration") or {}
    cfg = node.get("nodeConfigurations") or {}
    found = []
    if tc.get("preferredModel"):
        found.append((name, "uses model", tc["preferredModel"]))
    for fb in _split_models(tc.get("fallbackModels")):
        found.append((name, "uses fallback model", fb))
    if cfg.get("llmModel"):
        found.append((name, "routes with condition model", cfg["llmModel"]))
    for fb in _split_models(cfg.get("fallbackModels")):
        found.append((name, "uses condition fallback model", fb))
    return found


def _prepare_models(api, spec):
    """Resolve the default and check the spec's explicit models, once per run."""
    resolve_default_model(api)
    _MODEL_CHECK["warnings"] = model_warnings_for(_spec_models(spec))


def _model_report():
    return {"defaultModel": default_node_model(),
            "defaultModelSource": _DEFAULT_MODEL["source"],
            **({"defaultModelNote": _DEFAULT_MODEL["note"]} if _DEFAULT_MODEL["note"] else {}),
            "modelWarnings": list(_MODEL_CHECK["warnings"])}


def cmd_models(api, args):
    """List the workspace's live model catalog."""
    models = fetch_model_catalog(api)
    default = next((m["modelValue"] for m in models if m["isDefault"]), None)
    return {"models": models, "default": default, "total": len(models),
            "source": api.base + "/custom-tool/preferred-models",
            "hint": ("Pick the cheapest listed model that does the node's task; creditsCost is "
                     "per node run. A node without an explicit model gets 'default'. A token "
                     "that is not in this list is not valid for this workspace.")}


def _docs_url(ref):
    """The address of a page on the docs site, or None when *ref* leads anywhere else.

    *ref* can come from a text an agent read, so it must not choose a file or another host.
    """
    try:
        base = urllib.parse.urlsplit(DOCS_BASE_URL + "/")
        url = urllib.parse.urlsplit(urllib.parse.urljoin(DOCS_BASE_URL + "/", ref.strip()))
    except ValueError:
        return None
    if url[:2] != base[:2] or not (base.scheme == "https" or (base.scheme == "http" and _is_loopback_url(DOCS_BASE_URL))):
        return None
    return urllib.parse.urlunsplit(url[:3] + ("", ""))


class _StayOnDocs(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _docs_url(newurl):
            raise BeamError(f"GET {req.full_url} redirects to another site.", code="api_error",
                            next_step="Open the page in a browser.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_text(ref, timeout=HTTP_TIMEOUT):
    """GET a page of the docs site (no Beam credentials)."""
    url = _docs_url(ref)
    if not url:
        raise BeamError(f"{ref} is not a page on {DOCS_BASE_URL}.", code="validation_error",
                        next_step="Find the page with: beam agent-builder docs <query>.")
    req = urllib.request.Request(url, headers={"User-Agent": "beam-run/agent-builder"})
    try:
        with urllib.request.build_opener(_StayOnDocs).open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise BeamError(f"GET {url} failed ({exc.code}).", code="api_error",
                        next_step="Check the page against the index: beam agent-builder docs <query>.")
    except urllib.error.URLError as exc:
        raise BeamError(f"GET {url} failed: cannot reach the docs ({exc.reason}).",
                        code="network_error",
                        next_step="Check your connection (and BEAM_DOCS_URL if set), then retry.")
    except (TimeoutError, OSError) as exc:
        raise BeamError(f"GET {url} failed: {exc}", code="network_error", next_step="Retry.")


_DOCS_LINE = re.compile(r"^-\s*\[(?P<title>[^\]]+)\]\((?P<url>[^)]+)\)(?::\s*(?P<desc>.*))?$")


def _docs_index():
    """Parse llms.txt into [{title, url, description}]."""
    text = _fetch_text(DOCS_BASE_URL + "/llms.txt")
    pages = []
    for line in text.splitlines():
        m = _DOCS_LINE.match(line.strip())
        if m:
            url = _docs_url(m.group("url"))
            if not url:
                continue
            pages.append({"title": m.group("title").strip(), "url": url,
                          "description": (m.group("desc") or "").strip()})
    if not pages:
        raise BeamError(f"{DOCS_BASE_URL}/llms.txt returned no page entries.", code="api_error",
                        next_step="Check BEAM_DOCS_URL, or open https://docs.beam.ai/llms.txt in a browser.")
    return pages


def cmd_docs(api, args):
    """Search the live product docs and read one page.

    Needs no Beam credentials. The index is llms.txt; page bodies are the
    per-page Markdown the docs site publishes beside every page.
    """
    query = (args.query or "").strip()
    page_ref = (getattr(args, "page", None) or "").strip()
    if not query and not page_ref:
        raise BeamError("Give a query, or --page <url>.", code="validation_error",
                        next_step='Example: beam agent-builder docs "loop node"')
    pages = _docs_index()
    matches = []
    if query:
        terms = [t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 1]
        for page in pages:
            title, desc, url = page["title"].lower(), page["description"].lower(), page["url"].lower()
            score = sum((3 if t in title else 0) + (2 if t in url else 0) + (1 if t in desc else 0)
                        for t in terms)
            if score:
                matches.append({**page, "score": score})
        matches.sort(key=lambda m: (-m["score"], m["title"]))
        matches = matches[: max(1, args.limit)]
    result = {"index": DOCS_BASE_URL + "/llms.txt", "query": query or None,
              "pageCount": len(pages), "matches": matches}
    target = None
    if page_ref:
        target = _docs_url(page_ref) or page_ref  # _fetch_text says no to anything else
    elif matches and (len(matches) == 1 or matches[0]["score"] > matches[1]["score"]):
        target = matches[0]["url"]
    if target:
        url = target if target.endswith(".md") else target.rstrip("/") + ".md"
        text = _fetch_text(url)
        limit = max(500, args.max_chars)
        result["page"] = {"url": url, "chars": len(text), "truncated": len(text) > limit,
                          "text": text[:limit]}
    result["hint"] = ("Matches come from the live docs index. The top page is fetched when it "
                      "leads clearly; pass --page <url> to read a specific one and --max-chars "
                      "to read more of it.")
    return result


def cmd_validate(api, args):
    # Must FAIL loudly: this previously returned {"valid": false} wrapped in
    # {"ok": true} with exit 0, so an agent branching on $? treated bad
    # credentials as success and carried on into the build.
    api.get("/agent", params={"searchKeyword": "_validate_"})
    return {"valid": True, "baseUrl": api.base, "workspaceId": api.workspace_id}


def cmd_search_tools(api, args):
    params = {"type": "custom_integration_tool", "searchKeyword": args.keyword}
    if args.wait_only:
        params["allowWaiting"] = "true"
    data = api.get("/tool/active-tools", params=params)
    raw = data.get("tools", []) or []
    raw.sort(key=lambda t: _provider_priority(t.get("integrationProvider")))
    tools = []
    for t in raw:
        meta = t.get("meta") or {}
        if args.wait_only and not t.get("allowWaiting"):
            continue
        # --managed-only drops prompt-only tools (custom_gpt_tool / gpt_tool),
        # keeping every real beam_tool - including Beam-native tools like web
        # search that carry no integrationProvider. Filtering on the provider
        # instead would wrongly hide those real tools.
        if args.managed_only and t.get("type") in _PROMPT_ONLY:
            continue
        # Only the fields the agent needs to pick and configure a tool. The
        # tool's own preferredModel / iconSrc are intentionally omitted - the
        # node should use a current model (see node-authoring.md) and the
        # integration's icon_src is left null.
        tools.append({
            "toolFunctionName": t.get("toolFunctionName", ""),
            "toolName": t.get("toolName", ""),
            "description": meta.get("description", ""),
            "requiredArgs": meta.get("required_extracted_args", []),
            "optionalArgs": meta.get("optional_extracted_args", []),
            "requiresConsent": meta.get("requires_consent", t.get("requiresConsent")),
            "integrationProvider": t.get("integrationProvider"),
            "integrationIdentifier": t.get("integrationIdentifier"),
            "isIntegrationConnected": t.get("isIntegrationConnected", False),
            "toolType": t.get("type", ""),
            "allowWaiting": t.get("allowWaiting", False),
        })
    hint = ("Prefer integrationProvider=nango_cloud, then pipedream. A beam_tool "
            "with no integrationProvider (e.g. web search) is still a real tool. "
            "If only custom_gpt_tools match, ask the user before using one.")
    if args.managed_only and not tools:
        hint = ("No real (beam_tool) tool matched this keyword. Try a different "
                "keyword, or ask the user before using a prompt-only "
                "custom_gpt_tool - re-run without --managed-only to see them.")
    return {"tools": tools, "total": len(tools), "hint": hint}


def cmd_search_agents(api, args):
    data = api.get("/agent", params={"searchKeyword": args.keyword})
    raw = data.get("data") or data.get("agents") or []
    agents = [{"id": a.get("id"), "name": a.get("name")} for a in raw]
    result = {"agents": agents, "total": len(agents),
              "workspaceId": api.workspace_id}
    if not agents:
        result["hint"] = ("No agents matched in the current workspace. Ask the user "
                          "whether to create one here or switch with `beam workspace "
                          "list <search>` then `beam workspace <id>`. Never switch silently.")
    return result


def cmd_get_nodes(api, args):
    data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    return {
        "agentName": data.get("agentName"),
        "graphId": data.get("graphId"),
        "nodes": [{"id": n["id"], "objective": n.get("objective")}
                  for n in data.get("nodes", []) or []],
    }


def _node_summary(detail):
    """Compact, link-focused view of a node - the fields needed to wire a graph."""
    tc = detail.get("toolConfiguration") or {}
    summary = {
        "id": detail.get("id"),
        "objective": detail.get("objective"),
        "nodeType": detail.get("nodeType"),
        "isEntryNode": detail.get("isEntryNode", False),
        "tool": {
            "toolFunctionName": tc.get("toolFunctionName"),
            "toolName": tc.get("toolName"),
            "preferredModel": tc.get("preferredModel"),
        },
        "inputParams": [
            {"paramName": ip.get("paramName"), "fillType": ip.get("fillType"),
             "dataType": ip.get("dataType"), "required": ip.get("required"),
             "linkParamOutputId": ip.get("linkParamOutputId"),
             "staticValue": ip.get("staticValue")}
            for ip in tc.get("inputParams", []) or []
        ],
        "outputParams": [
            {"paramName": op.get("paramName"), "id": op.get("id"),
             "dataType": op.get("dataType")}
            for op in tc.get("outputParams", []) or []
        ],
        "childEdges": [
            {"id": e.get("id"), "target": e.get("targetAgentGraphNodeId"),
             "condition": e.get("condition", ""), **({"conditionGroups": e["conditionGroups"]} if e.get("conditionGroups") else {})}
            for e in detail.get("childEdges", []) or []
        ],
        "parentEdges": [
            {"id": e.get("id"), "source": e.get("sourceAgentGraphNodeId")}
            for e in detail.get("parentEdges", []) or []
        ],
    }
    if detail.get("nodeConfigurations"):
        summary["nodeConfigurations"] = detail["nodeConfigurations"]
    if detail.get("parentNodeId"):
        summary["parentNodeId"] = detail["parentNodeId"]
    if tc.get("originalTool", {}).get("allowWaiting") is not None:
        summary["tool"]["allowWaiting"] = tc["originalTool"]["allowWaiting"]
    return summary


def cmd_get_node(api, args):
    ids = args.node_ids
    details = _parallel(
        lambda nid: api.get(f"/agent-graphs/{args.agent_id}/nodes/{nid}"), ids)
    if args.full:
        return {"nodes": details} if len(ids) > 1 else {"node": details[0]}
    summaries = [_node_summary(d) for d in details]
    return {"nodes": summaries} if len(ids) > 1 else {"node": summaries[0]}


def cmd_get_graph(api, args):
    data = api.get(f"/agent-graphs/{args.agent_id}")
    if args.full:
        return {"graph": data}
    graph = data.get("graph") or {}
    agent = graph.get("agent") or {}
    return {
        "agentId": graph.get("agentId") or agent.get("id"),
        "agentName": agent.get("name"),
        "graphId": graph.get("id"),
        "isDraft": graph.get("isDraft"),
        "isPublished": graph.get("isPublished"),
        "nodes": [_node_summary(n) for n in graph.get("nodes", []) or []],
    }


def cmd_verify_links(api, args):
    all_ok, links = do_verify(api, args.agent_id)
    return {"allOk": all_ok, "links": links}


def _draft_readiness(api, agent_id):
    report = evaluate_agent_readiness(api, agent_id)
    report["firstRun"] = _draft_setup(api, agent_id, report["graphId"], report["ready"])
    return report


def cmd_readiness(api, args):
    """Evaluate the saved draft against deterministic publish requirements."""
    return _draft_readiness(api, args.agent_id)


# ===========================================================================
# Commands - create / deploy
# ===========================================================================

def _whole_graph(api, agent_id):
    """The agent's draft. An update sends all steps back, so an answer without them must not count as an agent without steps."""
    data = api.get(f"/agent-graphs/{agent_id}")
    graph = data.get("graph") if isinstance(data, dict) else None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    if not isinstance(nodes, list) or any(not isinstance(n, dict) or not n.get("id") for n in nodes):
        raise BeamError("Beam's answer doesn't have the steps of this agent. Nothing was changed.", code="api_error",
                        next_step=f"Check the agent with beam agent-builder get-graph {agent_id}")
    return data


def cmd_create(api, args):
    spec = _read_json_file(args.spec_file, "Spec file")
    _validate_spec(spec)
    _prepare_models(api, spec)
    if args.agent_id:
        existing = _whole_graph(api, args.agent_id)
        payload = build_payload_update(spec, existing, integrations=_integrations(spec))
        integrations = _integrations(spec)
        steps = _approval_steps(_keep_approvals(integrations, spec, existing, payload))
        _write_approvals(spec, integrations, payload)
        steps += _update_changes(spec, integrations, existing, payload)
    else:
        payload = build_payload(spec)
        steps = []
    if args.dry_run and getattr(args, "summary", False):
        return {"dryRun": True, "summary": True, "nodeCount": len(payload["nodes"]),
                "nodes": _payload_summary(payload), "steps": steps}
    if args.dry_run:
        return {"dryRun": True, "nodeCount": len(payload["nodes"]), "payload": payload, "steps": steps}
    if args.agent_id:
        result = _send_graph(api, args, payload, existing["graph"]["nodes"], steps=steps)
    else:
        result = api.post("/agent-graphs/complete", payload)
    return {
        "agentId": result.get("agentId"),
        "agentName": result.get("agentName"),
        "draftGraphId": result.get("draftGraphId"),
        "activeGraphId": result.get("activeGraphId"),
        "steps": steps,
        "note": "Saved as a DRAFT. Not live until published.",
    }


def cmd_deploy(api, args):
    """Full pipeline: create/update -> attach integrations -> relink -> verify -> publish."""
    spec = _read_json_file(args.spec_file, "Spec file")
    _validate_spec(spec)
    _prepare_models(api, spec)
    integrations = _integrations(spec)
    # Output-param names each integration declares - lets a downstream node
    # `link` to an integration output (resolved by the relink step post-attach).
    integ_outputs = {
        integ["node_key"]: [op.get("paramName") or op.get("name")
                            for op in (integ.get("output_params") or [])]
        for integ in integrations if integ.get("node_key")
    }
    spec_no_integ = {k: v for k, v in spec.items() if k != "integrations"}
    spec_no_integ["integrations"] = []
    steps = []

    def progress(msg):
        print(f"[beam.deploy] {msg}", file=sys.stderr)

    def tool_step(integ, sources):
        """The step with its tool. sources: by key, the steps whose outputs it can use."""
        step, built = next((sn, built) for sn, built in zip(spec["nodes"], payload["nodes"]) if sn["key"] == integ["node_key"])
        tool = _integration_tool(integ, step)
        for ip, p in zip(integ.get("input_params") or [], tool.get("inputParams") or []):
            if (ip.get("fillType") or ip.get("fill_type")) == "linked" and ip.get("linked_from_key"):
                for op in ((sources.get(ip["linked_from_key"]) or {}).get("toolConfiguration") or {}).get("outputParams", []) or []:
                    if op.get("paramName") == ip.get("linked_from_param"):
                        p["linkParamOutputId"] = op["id"]
                        break
        return {"objective": step["objective"], **_with_tool(built, tool, step.get("evaluation_criteria"))}

    # Step 1 - create or update --------------------------------------------
    if args.agent_id:
        existing = _whole_graph(api, args.agent_id)
        payload = build_payload_update(spec_no_integ, existing, integ_outputs, integrations)
        approvals, tools = _keep_approvals(integrations, spec, existing, payload), {i.get("node_key"): i.get("tool_function_name") for i in integrations}
        _check_approval_said([sn for sn, built in zip(spec["nodes"], payload["nodes"]) if sn in approvals["kept"] and tools.get(sn["key"], _tool(built)) != _tool(built)], "requires_consent")
        steps += _approval_steps(approvals)
        _write_approvals(spec, integrations, payload)
        steps += _update_changes(spec, integrations, existing, payload)
    else:
        payload = build_payload(spec_no_integ, integ_outputs)
    reused = _reused_approvals(integrations, spec, payload)
    # A parallel loop can't hold a step that asks, also when the spec leaves out that it does.
    _validate_spec({**spec, "integrations": integrations}, also_ask=reused)
    # With an integration, the values that go from step to step are linked again after its tool is on.
    linked = [(n["key"], ip.get("linked_node")) for n in spec["nodes"] for ip in n.get("input_params") or [] if ip.get("fill_type") == "linked"]
    linked += [(i.get("node_key"), ip.get("linked_from_key")) for i in integrations for ip in i.get("input_params") or [] if ip.get("linked_from_key")]
    _check_one_step_each({i.get("node_key") for i in integrations} | set(reused), spec, payload)
    if integrations:
        _check_one_step_each({key for pair in linked for key in pair}, spec, payload, text=lambda n: n.get("objective") or "")

    if args.dry_run and getattr(args, "summary", False):
        return {"dryRun": True, "summary": True,
                "nodeCount": len(payload["nodes"]),
                "integrationCount": len(integrations),
                "nodes": _payload_summary(payload),
                "integrationsToAttach": [i.get("node_key") for i in integrations],
                "steps": steps,
                "note": "Counts only. Re-run without --summary for the full payload."}
    if args.dry_run:
        return {"dryRun": True, "nodeCount": len(payload["nodes"]),
                "integrationCount": len(integrations), "payload": payload,
                "integrationsToAttach": integrations, "steps": steps,
                "note": (f"'payload' is {'PUT to update' if args.agent_id else 'POSTed to create'} the agent. Integration "
                         "tool configs are NOT inside it by design - after "
                         f"the {'update' if args.agent_id else 'creation'} each 'integrationsToAttach' entry is PATCHed "
                         "onto its node_key and links are re-resolved.")}

    if args.agent_id:
        by_key = {sn["key"]: built for sn, built in zip(spec["nodes"], payload["nodes"])}
        after = {i["node_key"]: tool_step(i, by_key) for i in integrations}
        result = _send_graph(api, args, payload, existing["graph"]["nodes"], [{**built, **after.get(key, {})} for key, built in by_key.items()], steps)
    else:
        result = api.post("/agent-graphs/complete", payload)
    agent_id = result.get("agentId")
    graph_id = result.get("draftGraphId")
    if not agent_id or not graph_id:
        raise BeamError(f"Beam's answer to the {'update' if args.agent_id else 'new agent'} has no agentId or draftGraphId, so the rest was not done. Answer: {json.dumps(result)[:300]}",
                        code="network_error", extra={"outcome": "unknown"})
    verb = "Updated" if args.agent_id else "Created"
    progress(f"{verb} agent {agent_id} ({len(payload['nodes'])} nodes), draft graph {graph_id}")
    steps.append({"step": "create_or_update", "status": "ok",
                  "detail": f"{verb} agent with {len(payload['nodes'])} nodes."})

    def map_nodes(node_list):
        # By the objective that was sent. A reused step can keep another one than the spec has. Two can differ
        # in a space only, so the exact text goes first.
        ids = {}
        for text in (lambda n: n.get("objective") or "", _objective):
            for sn, built in zip(spec["nodes"], payload["nodes"]):
                found = next((nn["id"] for nn in node_list if nn["id"] not in ids.values() and text(nn) == text(built)), None)
                if sn["key"] not in ids and found:
                    ids[sn["key"]] = found
        return ids

    def approvals_to_verify(ids):
        expected = {**{i["node_key"]: i["requires_consent"] for i in integrations if "requires_consent" in i}, **dict.fromkeys(reused, True)}
        for key in expected:
            if key not in ids:
                raise BeamError(f"Cannot verify approval for unmapped step {key}.",
                                code="validation_error", extra={"agentId": agent_id, "graphId": graph_id})
        return {ids[key]: value for key, value in expected.items()}

    # No integrations - verify, optionally publish, done.
    if not integrations:
        node_list = api.get(f"/agent-graphs/{agent_id}/nodes/lite").get("nodes", []) or []
        all_ok, links = do_verify(api, agent_id, node_list, consent=approvals_to_verify(map_nodes(node_list)), graph_id=graph_id)
        steps.append({"step": "verify", "status": "ok" if all_ok else "warning",
                      "detail": "All links OK" if all_ok else "Some linked params are broken."})
        published = False
        if args.publish:
            readiness, _ = _publish(api, agent_id, graph_id)
            steps.append({"step": "readiness", "status": "ok",
                          "detail": readiness["summary"]})
            published = True
            steps.append({"step": "publish", "status": "ok", "detail": f"Published {graph_id}"})
            progress("Published.")
        return _deploy_result(agent_id, graph_id, published, all_ok, steps)

    # Step 2 - map spec node keys to created node IDs (matched by objective).
    nodes_data = api.get(f"/agent-graphs/{agent_id}/nodes/lite")
    key_to_id = map_nodes(nodes_data.get("nodes", []) or [])
    steps.append({"step": "map_nodes", "status": "ok",
                  "detail": f"Mapped {len(key_to_id)} node keys to IDs."})
    progress(f"Mapped {len(key_to_id)} nodes.")

    lost = [i["node_key"] for i in integrations if i["node_key"] not in key_to_id]
    if lost:
        raise BeamError(f"The draft was saved, but these steps could not be found in it: {lost}. No tool was attached and nothing was published.",
                        extra={"agentId": agent_id, "graphId": graph_id})
    consent = approvals_to_verify(key_to_id)

    # Step 3 - attach integration tools (parallel) -------------------------
    integ_source_ids = set()
    for integ in integrations:
        for ip in integ.get("input_params", []) or []:
            if ip.get("fillType") == "linked" and ip.get("linked_from_key"):
                sid = key_to_id.get(ip["linked_from_key"])
                if sid:
                    integ_source_ids.add(sid)
    source_details = {}
    for sid, detail in zip(
            integ_source_ids,
            _parallel(lambda s: api.get(f"/agent-graphs/{agent_id}/nodes/{s}"),
                      integ_source_ids)):
        source_details[sid] = detail

    def attach(integ):
        node_key = integ["node_key"]
        node_payload = {"id": key_to_id[node_key], **tool_step(integ, {key: source_details.get(sid) for key, sid in key_to_id.items()})}
        _save_step(api, agent_id, graph_id, node_payload, integ.get("requires_consent"))
        return {"step": "attach_tool", "status": "ok",
                "detail": f"Attached {integ['tool_function_name']} to '{node_key}'."}

    steps.extend(_parallel(attach, integrations))
    progress(f"Attached {len(integrations)} integration tool(s).")

    # Step 4 - re-link every node with linked params (parallel) ------------
    # The API regenerates output-param UUIDs on attach, so all linked inputs
    # must be re-pointed at the live UUIDs.
    relink_targets = []
    needed_ids = set()
    for sn in spec["nodes"]:
        if sn.get("is_entry"):
            continue
        linked = [ip for ip in sn.get("input_params", []) or []
                  if ip.get("fill_type") == "linked" and ip.get("linked_node")]
        if not linked:
            continue
        nid = key_to_id.get(sn["key"])
        if not nid:
            continue
        relink_targets.append((sn, nid))
        needed_ids.add(nid)
        for ip in linked:
            sid = key_to_id.get(ip["linked_node"])
            if sid:
                needed_ids.add(sid)

    detail_cache = {}
    for nid, detail in zip(
            needed_ids,
            _parallel(lambda n: api.get(f"/agent-graphs/{agent_id}/nodes/{n}"), needed_ids)):
        detail_cache[nid] = detail

    relink_ops = []
    for sn, node_id in relink_targets:
        detail = detail_cache.get(node_id, {})
        tc = detail.get("toolConfiguration") or {}
        changed = False
        updated_params = []
        for ip in tc.get("inputParams", []) or []:
            spec_ip = next((s for s in sn.get("input_params", []) or []
                            if _param_name(s) == ip.get("paramName")), None)
            if spec_ip and spec_ip.get("fill_type") == "linked" and spec_ip.get("linked_node"):
                src = detail_cache.get(key_to_id.get(spec_ip["linked_node"]))
                if src:
                    for op in (src.get("toolConfiguration") or {}).get("outputParams", []) or []:
                        if op.get("paramName") == spec_ip.get("linked_param"):
                            if ip.get("linkParamOutputId") != op["id"]:
                                ip["linkParamOutputId"] = op["id"]
                                changed = True
                            break
            updated_params.append(ip)
        if changed:
            relink_ops.append((sn["key"], {
                "id": node_id, "objective": detail.get("objective", ""),
                "isAttachmentDataPulledIn": True,
                "evaluationCriteria": detail.get("evaluationCriteria", []),
                "toolConfiguration": {**tc, "inputParams": updated_params},
            }))

    def relink(op):
        key, node_payload = op
        _http("PATCH", api.base + "/agent-graphs/update-node",
              api._headers_for("/agent-graphs/update-node"),
              body={"agentId": agent_id, "graphId": graph_id, "node": node_payload})
        return {"step": "relink", "status": "ok", "detail": f"Re-linked '{key}'."}

    steps.extend(_parallel(relink, relink_ops))
    if relink_ops:
        progress(f"Re-linked {len(relink_ops)} downstream node(s).")

    # Step 5 - verify (reuse the node list fetched in step 2) --------------
    all_ok, links = do_verify(api, agent_id, nodes_data.get("nodes", []) or [],
                              consent=consent, graph_id=graph_id,
                              tools={key_to_id[i["node_key"]]: i["tool_function_name"] for i in integrations})
    if consent:
        steps.append({"step": "verify_consent", "status": "ok",
                      "detail": f"Verified {len(consent)} saved approval setting(s)."})
    broken = [f'{l["nodeName"]}.{l["paramName"]}' for l in links if l["status"] == "BROKEN"]
    steps.append({"step": "verify", "status": "ok" if all_ok else "warning",
                  "detail": "All links OK" if all_ok else f"Broken links: {', '.join(broken)}"})
    progress("Verified links: " + ("all OK" if all_ok else f"{len(broken)} broken"))

    # Step 6 - publish -----------------------------------------------------
    published = False
    if args.publish:
        readiness, _ = _publish(api, agent_id, graph_id)
        steps.append({"step": "readiness", "status": "ok",
                      "detail": readiness["summary"]})
        published = True
        steps.append({"step": "publish", "status": "ok", "detail": f"Published {graph_id}"})
        progress("Published.")

    return _deploy_result(agent_id, graph_id, published, all_ok, steps)


def _deploy_result(agent_id, graph_id, published, verified, steps):
    note = ("Agent is LIVE (published)." if published else
            "Agent saved as a DRAFT - it is NOT live. "
            "Ask the user before publishing; publish with: beam agent-builder publish "
            f"{graph_id} --agent-id {agent_id} --confirm {graph_id}")
    return {"agentId": agent_id, "graphId": graph_id, "published": published,
            "verificationPassed": verified, "steps": steps, "note": note}


# ===========================================================================
# Commands - graph mutation
# ===========================================================================

def _check_is_draft(api, agent_id, graph_id=None, node_id=None, edge_id=None):
    """Refuse an id that belongs to the live version. If that can't be read, Beam itself has to decide."""
    try:
        live, draft = _agent_graph_ids(api, agent_id)
        if not live or live == draft:
            return
        wrong = graph_id == live
        if not wrong and (node_id or edge_id):
            def ids(graph):
                nodes = (_load_graph(api, agent_id, graph) or {}).get("nodes") or []
                return {n["id"] for n in nodes} if node_id else {e.get("id") for n in nodes for e in (n.get("childEdges") or []) + (n.get("parentEdges") or [])}
            wrong = (node_id or edge_id) in ids(live) - ids(draft)
    except BeamError:
        return
    if wrong:
        raise BeamError(f"{graph_id if graph_id == live else node_id or edge_id} belongs to the live version of the agent. Edits go to the draft. Nothing was changed.",
                        code="validation_error", extra={"liveGraphId": live, "draftGraphId": draft},
                        next_step=f"Take the ids of the draft from beam agent-builder get-nodes {agent_id}")


# Beam's bookkeeping, which is another one in each version. parentEdges repeats the childEdges of the step before.
_BOOKKEEPING = {"createdAt", "updatedAt", "xCoordinate", "yCoordinate", "isEdited", "agentGraph", "agentGraphId", "parentEdges"}
# What gets a new id in each version, and the field that says what it is. Any other id, such as an account's, is compared.
_OWN_IDS = {"inputParams": "paramName", "outputParams": "paramName", "childEdges": "targetAgentGraphNodeId", "toolConfiguration": "toolFunctionName",
            "agentGraphNodeTools": "toolFunctionName", "agentGraphNodeMcpIntegrations": "integrationId", "tools": "toolId"}
# Lists whose order says nothing. Every other one is compared in the order Beam returned it: of a step's routes, the first that fits is taken.
_ANY_ORDER = {"inputParams", "outputParams", "agentGraphNodeTools", "agentGraphNodeMcpIntegrations", "tools"}
_FIELD_NAMES = {"childEdges": "routes", "agentGraphNodeMcpIntegrations": "MCP tools", "agentGraphNodeTools": "tools", "toolFunctionName": "tool",
                "integrationProviderId": "account", "inputParams": "inputs", "outputParams": "outputs"}


def _as_text(value):
    return json.dumps(value, sort_keys=True)


def _comparable(nodes):
    """Each step under its name, with all its fields. Ids differ between versions, so a link has the name of what it leads to."""
    steps, names, count = {}, {}, {}
    for node in nodes:
        name = _objective(node) or str(node.get("nodeType") or "step")
        count[name] = count.get(name, 0) + 1
        steps[name if count[name] == 1 else f"{name} #{count[name]}"] = node
    for name, node in steps.items():
        names[node["id"]] = name
        tool = node.get("toolConfiguration") or {}
        if isinstance(tool.get("id"), str):
            names.setdefault(tool["id"], name + "/tool")
        for side in ("inputParams", "outputParams"):
            for place, param in enumerate(tool.get(side) or []):
                if isinstance(param.get("id"), str):
                    same = [p for p in (tool.get(side) or [])[:place] if p.get("paramName") == param.get("paramName")]
                    names.setdefault(param["id"], f"{name}/{side}/{param.get('paramName')}/{len(same)}")

    def plain(value, key=""):
        if isinstance(value, dict):
            fields = {k: plain(v, k) for k, v in value.items() if k not in _BOOKKEEPING and not (k == "id" and value.get(_OWN_IDS.get(key)))}
            return {k: v for k, v in fields.items() if v not in (None, "", [], {})}
        if isinstance(value, list):
            values = [plain(v, key) for v in value]
            return sorted(values, key=_as_text) if key in _ANY_ORDER else values
        return names.get(value, value) if isinstance(value, str) and (key.endswith(("Id", "Ids")) or _is_uuid(value)) else value

    return {name: plain({k: v for k, v in node.items() if k != "id"}) for name, node in steps.items()}


def _changes(live, nodes):
    """How these steps differ from the live ones: each step that does, with every field that does. There is no list of
    fields that count, so one that is new in Beam is named too. The one comparison for all previews and results."""
    def different(was, now):
        fields = []
        for key in sorted({*was, *now}):
            old, new = was.get(key), now.get(key)
            if old == new:
                continue
            if key in ("toolConfiguration", "nodeConfigurations") and isinstance(old or {}, dict) and isinstance(new or {}, dict):
                fields += different(old or {}, new or {})
            elif key == "requiresConsent":
                fields += [] if bool(old) == bool(new) else ["asks a person first now" if new else "no longer asks a person first"]
            elif key == "childEdges" and sorted(old or [], key=_as_text) == sorted(new or [], key=_as_text):
                fields.append("routes, now in this order: " + ", ".join(str(route.get("targetAgentGraphNodeId")) for route in new))
            else:
                fields.append(_FIELD_NAMES.get(key, key))
        return fields

    live, nodes = _comparable(live), _comparable(nodes)
    said = [(name, "new" if name not in live else ", ".join(different(live[name], now))) for name, now in nodes.items()]
    return [f"{name} ({what})" for name, what in said if what] + [f"{name} (removed)" for name in live if name not in nodes]


def _draft_changes(api, agent_id, nodes=None):
    """What differs from the live version in the draft, or in the steps it is about to get. None if that can't be read."""
    try:
        live, draft = _agent_graph_ids(api, agent_id)
        live = (_load_graph(api, agent_id, live) or {}).get("nodes") or []
        return _changes(live, nodes if nodes is not None else (_load_graph(api, agent_id, draft) or {}).get("nodes") or [])
    except (BeamError, AttributeError, KeyError, TypeError):  # also an answer in another form than expected
        return None


def _publish(api, agent_id, graph_id):
    """The one way to make a draft live. Returns the readiness report and what went live."""
    readiness = _require_publish_ready(api, agent_id, graph_id)
    changes = _draft_changes(api, agent_id)
    api.patch(f"/agent-graphs/{graph_id}/publish")
    return readiness, changes


def _need_yes(given, expected, effect, extra=None):
    if given != expected:
        raise BeamError(f"{effect}. Nothing was changed.", code="confirmation_required", extra=extra,
                        next_step="Show the user what will change and get an explicit yes. "
                                  f"Then repeat the command with --confirm {expected}")


def _triggers_at_stake(api, agent_id, nodes):
    """The titles of the agent's triggers, which Beam deletes when the whole graph is sent. None if they can't be read."""
    entry = next((n for n in nodes if n.get("isEntryNode")), None)
    try:
        data = api.t_get(f"/agent-trigger/{agent_id}", params={"agentGraphNodeId": entry["id"]} if entry else None)
    except BeamError as exc:
        return [] if exc.status == 404 else None
    found = data if isinstance(data, list) else (data or {}).get("triggers", [data])
    return [str(t.get("title") or t["id"]) for t in found if isinstance(t, dict) and t.get("id")]


def _trigger_loss(titles):
    if titles is None:
        return "The agent's triggers could not be read, and Beam deletes a trigger when the whole graph is sent again, as this does"
    return "This sends the whole graph again, and Beam then deletes the agent's trigger, which has to be made again after it: " + ", ".join(json.dumps(t, ensure_ascii=False) for t in titles)


def _goes_live(changes, edited):
    """edited: the changes include the ones of this command."""
    if changes is None:
        return "The whole draft goes live with it, and what else is in it could not be read"
    if not changes:
        return "The whole draft goes live with it. " + ("All its steps are the same as in the live version" if edited else "Apart from this change its steps are the same as in the live version")
    return ("The whole draft goes live. " if edited else "The whole draft goes live with it. ") + "Different from the live version: " + ", ".join(
        json.dumps(one, ensure_ascii=False) for one in changes)


def _send_graph(api, args, payload, saved, after=None, steps=None):
    """The one way to send the whole graph of an agent. Its question names everything the yes is for: the removed
    step, the triggers that go with it, and with --publish all that goes live. after: the steps once all is done."""
    expected = args.node_id if args.command == "remove-node" else args.agent_id
    if args.confirm != expected:
        effects, told = [], {}
        if args.command == "remove-node":
            effects.append("This removes the step " + _quoted([n for n in saved if n["id"] == args.node_id]))
        titles = _triggers_at_stake(api, args.agent_id, saved)
        if titles != []:
            effects.append(_trigger_loss(titles))
            told["triggers"] = titles
        if getattr(args, "publish", False):
            told["alsoLive"] = _draft_changes(api, args.agent_id, after if after is not None else payload["nodes"])
            effects.append("--publish makes this live at once. " + _goes_live(told["alsoLive"], True))
        if effects:
            _need_yes(args.confirm, expected, ". ".join(effects), {**told, **({"steps": steps} if steps else {})})
    return api.put(f"/agent-graphs/{args.agent_id}", payload)


def cmd_publish(api, args):
    readiness, changes = _publish(api, args.agent_id, args.graph_id)
    return {"published": True, "agentId": args.agent_id, "graphId": args.graph_id, "wentLive": changes, "readiness": readiness}


def _validate_tool_file(tool, *fields):
    for field in fields:
        if not isinstance(tool, dict) or not isinstance(tool.get(field), str) or not tool[field].strip():
            raise BeamError(f"The tool file has no {field}. Nothing was changed.", code="validation_error")


def cmd_attach_tool(api, args):
    tc = _read_json_file(args.toolconfig_file, "Tool-config file")
    _validate_tool_file(tc, "toolFunctionName", "toolName")
    _check_is_draft(api, args.agent_id, args.graph_id, args.node_id)
    saved = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    if tc.get("requiresConsent") is None and _asks(saved):
        _check_approval_said([saved] if _tool(saved) != tc["toolFunctionName"] else [], "requiresConsent")
        tc["requiresConsent"] = True
    tool = {k: tc[k] for k in ("toolFunctionName", "toolName", "description", "iconSrc", "preferredModel", "requiresConsent", "outputParams") if k in tc}
    if "inputParams" in tc:
        tool["inputParams"] = [_clean_integration_param(ip) for ip in tc["inputParams"] or []]
    node_payload = {"id": args.node_id, "objective": args.objective or saved.get("objective") or "", **_with_tool(saved, tool)}
    data, now = _save_step(api, args.agent_id, args.graph_id, node_payload, tc.get("requiresConsent"))
    _check_tool(api, args.agent_id, args.graph_id, args.node_id, tc["toolFunctionName"], now)
    if "requiresConsent" in tc:
        _check_consent(args.agent_id, args.graph_id, args.node_id, tc["requiresConsent"], now)
    return {"attached": True, "agentId": args.agent_id, "requiresConsent": _asks(now), "node": data}


def cmd_attach_mcp_tools(api, args):
    """Attach MCP tools while preserving the node's complete tool configuration.

    The graph API rejects an MCP-only node patch for an execution node. Fetching
    the complete current node first avoids dropping the GPT prompt, parameters,
    outputs, or existing node settings while the MCP attachment is updated.
    """
    attachments = _read_json_file(args.attachments_file, "MCP attachments file")
    if not isinstance(attachments, list) or not attachments:
        raise BeamError(
            "MCP attachments file must be a non-empty JSON array.",
            code="validation_error",
            next_step="Provide [{integrationId, integrationProviderId?, tools:[{toolId,isActive}]}].",
        )
    for attachment in attachments:
        if not isinstance(attachment, dict) or not attachment.get("integrationId"):
            raise BeamError("Each MCP attachment requires integrationId.", code="validation_error")
        for field in ("integrationId", "integrationProviderId"):
            if attachment.get(field) is not None and not (isinstance(attachment[field], str) and _ID.fullmatch(attachment[field])):
                raise BeamError(f"{attachment[field]!r} is not an id ({field}). Nothing was changed.", code="validation_error")
        tools = attachment.get("tools")
        if not isinstance(tools, list) or not tools or any(
                not isinstance(t, dict) or not isinstance(t.get("toolId"), str) or not re.fullmatch(r"[!-~]+", t["toolId"]) for t in tools):
            raise BeamError(
                "Each MCP attachment requires at least one tools[].toolId, without spaces.",
                code="validation_error",
            )
    _check_is_draft(api, args.agent_id, node_id=args.node_id)
    node = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    node.pop("agentGraph", None)
    if not node.get("toolConfiguration"):
        raise BeamError(
            f"Node {args.node_id} has no toolConfiguration; MCP tools can only be attached to a tool node.",
            code="validation_error",
        )
    node["agentGraphNodeMcpIntegrations"] = attachments
    nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    graph_id = nodes_data.get("graphId")
    if not graph_id:
        raise BeamError("Could not resolve the draft graph id for this agent.")
    data = api.patch_with_body("/agent-graphs/update-node", {
        "agentId": args.agent_id, "graphId": graph_id, "node": node,
    })
    return {"attached": True, "agentId": args.agent_id, "nodeId": args.node_id,
            "graphId": graph_id, "attachments": attachments, "node": data}


def cmd_update_node(api, args):
    payload = _read_json_file(args.node_file, "Node file")
    node_obj = payload.get("node", payload) if isinstance(payload, dict) else payload
    node_id = node_obj.get("id") if isinstance(node_obj, dict) else None
    if not isinstance(node_id, str) or not _ID.fullmatch(node_id):
        raise BeamError("The node file needs the id of the step. Nothing was changed.", code="validation_error",
                        next_step="Copy the id from beam agent-builder get-nodes.")
    if node_obj.get("nodeType") == "loopingNode":
        _check_loop_run_settings(node_obj.get("objective") or node_id, node_obj.get("nodeConfigurations") or {})
    _check_is_draft(api, args.agent_id, args.graph_id, node_id)
    tc = node_obj.get("toolConfiguration") or {}
    if tc and tc.get("requiresConsent") is None:
        saved = api.get(f"/agent-graphs/{args.agent_id}/nodes/{node_id}")
        if _asks(saved):
            _check_approval_said([saved] if tc.get("toolFunctionName", _tool(saved)) != _tool(saved) else [], "requiresConsent")
            tc["requiresConsent"] = True
    _DONE["ids"]["nodeId"] = node_id
    data, now = _save_step(api, args.agent_id, args.graph_id, node_obj, tc.get("requiresConsent"))
    if tc.get("toolFunctionName") and now.get("nodeType") not in ("waitingNode", "loopingNode"):  # Beam gives those a tool of its own
        _check_tool(api, args.agent_id, args.graph_id, node_id, tc["toolFunctionName"], now)
    result = {"updated": True, "agentId": args.agent_id, "node": data}
    if "requiresConsent" in tc:
        _check_consent(args.agent_id, args.graph_id, node_id, tc["requiresConsent"], now)
        result["requiresConsent"] = tc["requiresConsent"]
    return result


def cmd_update_node_prompt(api, args):
    """Set the prompt the step runs with, which is the one in its toolConfiguration, and read it back."""
    prompt = _read_text_file(args.prompt_file, "Prompt file")
    _check_is_draft(api, args.agent_id, node_id=args.node_id)
    node = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    node.pop("agentGraph", None)
    tc = node.get("toolConfiguration")
    if not tc:
        raise BeamError(
            f"Node {args.node_id} has no toolConfiguration - it has no prompt to "
            f"update (entry, condition, and looping nodes have no prompt)."
        )
    tc["prompt"] = prompt
    original = tc.get("originalTool")
    if isinstance(original, dict):
        original["prompt"] = prompt
        if isinstance(original.get("meta"), dict):
            original["meta"]["prompt"] = prompt
    nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    graph_id = nodes_data.get("graphId")
    if not graph_id:
        raise BeamError("Could not resolve the draft graph id for this agent.")
    api.patch_with_body("/agent-graphs/update-node", {
        "agentId": args.agent_id, "graphId": graph_id, "node": node})
    check = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    saved = (check.get("toolConfiguration") or {}).get("prompt")
    if saved != prompt:
        raise BeamError(
            "The prompt in Beam is not the one that was sent, so check it before anything else."
        )
    published = False
    if args.publish:
        _publish(api, args.agent_id, graph_id)
        published = True
    return {"updated": True, "verified": True, "nodeId": args.node_id,
            "agentId": args.agent_id, "graphId": graph_id, "published": published}


def cmd_update_node_consent(api, args):
    """Set an integration node's runtime-consent setting and verify it persisted.

    Consent belongs to toolConfiguration on the existing integration node.  It
    does not add a graph node, edge, branch, or separate approval step.
    """
    requires_consent = args.requires_consent == "true"
    _check_is_draft(api, args.agent_id, node_id=args.node_id)
    node = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    node.pop("agentGraph", None)
    tc = node.get("toolConfiguration")
    if not tc:
        raise BeamError(
            f"Node {args.node_id} has no toolConfiguration, so it cannot have "
            "a consent setting. Select an integration node instead.")
    if not tc.get("toolFunctionName"):
        raise BeamError(
            f"Node {args.node_id} is not an integration node. Consent applies "
            "only to an integration tool configuration.")
    tc["requiresConsent"] = requires_consent
    nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    graph_id = nodes_data.get("graphId")
    if not graph_id:
        raise BeamError("Could not resolve the draft graph id for this agent.")
    api.patch_with_body("/agent-graphs/update-node", {
        "agentId": args.agent_id, "graphId": graph_id, "node": node})
    check = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}")
    _check_consent(args.agent_id, graph_id, args.node_id, requires_consent, check)
    return {"updated": True, "verified": True, "nodeId": args.node_id,
            "agentId": args.agent_id, "graphId": graph_id, "requiresConsent": requires_consent}


def cmd_update_node_params(api, args):
    body = {}
    if args.input_params_file:
        body["inputParams"] = _read_json_file(args.input_params_file, "Input-params file")
    if args.output_params_file:
        body["outputParams"] = _read_json_file(args.output_params_file, "Output-params file")
    if not body:
        raise BeamError("Provide --input-params-file and/or --output-params-file.")
    _check_is_draft(api, args.agent_id, node_id=args.node_id)
    api.patch(f"/agent-graphs/{args.agent_id}/nodes/{args.node_id}/input-output-params",
              body=body)
    graph_id = _maybe_publish(api, args)
    return {"updated": True, "nodeId": args.node_id, "published": bool(args.publish),
            "agentId": args.agent_id, "graphId": graph_id}


def cmd_update_edge(api, args):
    body = {"isAttachmentDataPulledIn": True}
    if args.condition is not None:
        body["condition"] = args.condition
    if args.condition_groups_file:
        body["conditionGroups"] = _read_json_file(
            args.condition_groups_file, "Condition-groups file")
    _check_is_draft(api, args.agent_id, edge_id=args.edge_id)
    api.put(f"/agent-graphs/update-edge/{args.edge_id}", body)
    return {"updated": True, "agentId": args.agent_id, "edgeId": args.edge_id}


def cmd_update_metadata(api, args):
    data = _whole_graph(api, args.agent_id)
    graph = data.get("graph") or {}
    agent = graph.get("agent") or {}
    # Only send the metadata fields being changed; nodes are required by the
    # update DTO. agentName must carry the real existing name (the GET nests it
    # at graph.agent.name) or a rename to it would blank the agent.
    payload = {"nodes": graph.get("nodes", []) or []}
    payload["agentName"] = args.name or agent.get("name")
    if args.description is not None:
        payload["agentDescription"] = args.description
    if args.prompts_file or args.personality is not None or args.restrictions is not None:
        settings = {}
        if args.prompts_file:
            settings["prompts"] = _read_json_file(args.prompts_file, "Prompts file")
        if args.personality is not None:
            settings["agentPersonality"] = args.personality
        if args.restrictions is not None:
            settings["agentRestrictions"] = args.restrictions
        payload["settings"] = settings
    result = _send_graph(api, args, payload, payload["nodes"])
    graph_id = result.get("draftGraphId")
    # Beam may materialize a fresh draft-node set for a whole-graph update.
    # Return the authoritative IDs so a CLI caller can safely issue its next
    # node/edge command without relying on IDs read before this mutation.
    nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    current_nodes = [{"id": n.get("id"), "objective": n.get("objective")}
                     for n in nodes_data.get("nodes", []) or []]
    published = False
    if args.publish and graph_id:
        _publish(api, args.agent_id, graph_id)
        published = True
    return {"updated": True, "agentId": args.agent_id, "agentName": payload["agentName"],
            "graphId": graph_id, "nodes": current_nodes, "published": published}


def _check_steps_exist(nodes, *ids):
    for one in ids:
        if one and one not in {n["id"] for n in nodes}:
            raise BeamError(f"The agent has no step with the id {one}. Nothing was changed.", code="validation_error",
                            next_step="Copy the id from beam agent-builder get-nodes.")


def cmd_add_node(api, args):
    ns = _read_json_file(args.node_file, "Node file")
    _prepare_models(api, {"nodes": [ns]})
    integration = (_read_json_file(args.integration_file, "Integration file")
                   if args.integration_file else None)
    _check_step_consent(ns, integration)
    if integration:
        _validate_tool_file(integration, "tool_function_name", "tool_name")
    if integration and "requires_consent" in ns:
        integration.setdefault("requires_consent", ns["requires_consent"])
    existing = _whole_graph(api, args.agent_id)
    existing_nodes = (existing.get("graph") or {}).get("nodes", []) or []
    if not isinstance(ns, dict) or not _objective(ns):
        raise BeamError("The new step needs an objective. Nothing was changed.", code="validation_error")
    there = [n for n in existing_nodes if _objective(n) == _objective(ns)]
    if there:
        wanted, asks, finish = (integration or {}).get("tool_function_name", _tool(there[0])), (integration or ns).get("requires_consent"), None
        if _tool(there[0]) != wanted and not _is_copy_of(api, wanted, there[0]):
            finish = f"attach its tool with beam agent-builder attach-tool, because it has {_tool(there[0]) or 'none'} and not {wanted}"
            finish += f". Put requiresConsent {str(asks).lower()} in the tool file" if isinstance(asks, bool) else ""
        elif isinstance(asks, bool) and _asks(there[0]) is not asks:
            finish = f"set its approval with beam agent-builder update-node-consent {args.agent_id} {there[0]['id']} true" if asks else "it still asks a person first. Ask the user if that has to go off"
        raise BeamError(f"The agent already has a step with the objective {_objective(ns)!r}. Nothing was changed.", code="validation_error",
                        next_step="If an earlier try added the step, " + (f"it isn't finished: {finish}." if finish else "use it as it is.") + " Otherwise give the new step its own objective.")
    _check_steps_exist(existing_nodes, args.source_node_id, args.target_node_id)
    before = {n["id"] for n in existing_nodes}

    new_node_id, new_tc_id = _g(), _g()
    new_ops = {_param_name(op): _g() for op in ns.get("output_params", []) or []}
    node_type = ns.get("node_type") or "executionNode"

    # Place the new node relative to its source (or target) so it does not
    # land on top of an existing node in the UI.
    new_x, new_y = ns.get("x", 250), ns.get("y", 150)
    if "x" not in ns or "y" not in ns:
        anchor = next((n for n in existing_nodes if n["id"] == args.source_node_id), None)
        if anchor:
            new_x = anchor.get("xCoordinate", 250)
            new_y = anchor.get("yCoordinate", 150) + _LAYOUT_Y_GAP
        elif args.target_node_id:
            anchor = next((n for n in existing_nodes if n["id"] == args.target_node_id), None)
            if anchor:
                new_x = anchor.get("xCoordinate", 250)
                new_y = anchor.get("yCoordinate", 150) - _LAYOUT_Y_GAP

    new_node = {
        "id": new_node_id, "objective": ns["objective"],
        "evaluationCriteria": ns.get("evaluation_criteria", []) or [],
        "isEntryNode": False, "isExitNode": node_type == "exitNode", "nodeType": node_type,
        "parentNodeId": ns.get("parentNodeId"),
        "xCoordinate": new_x, "yCoordinate": new_y,
        "isEvaluationEnabled": bool(ns.get("evaluation_criteria")),
        "isAttachmentDataPulledIn": True, "onError": ns.get("on_error", "STOP"),
        "enableAutoRetryWhenFailure": ns.get("enable_retry", False),
        "autoRetryCountWhenFailure": ns.get("retry_count", 1),
        "autoRetryWaitTimeWhenFailureInMs": ns.get("retry_wait_ms", 1000),
        "autoRetryWhenAccuracyLessThan": 80, "autoRetryLimitWhenAccuracyIsLow": 1,
        "enableAutoRetryWhenAccuracyIsLow": False, "autoRetryDescription": None,
        "enableAutoRetryDescription": False, "isEdited": False,
        "childEdges": [], "parentEdges": [],
    }
    if node_type == "conditionNode":
        new_node["nodeConfigurations"] = ns.get("node_configurations") or {
            "conditionType": "llm_based", "llmModel": "GPT40", "fallbackModels": None}
    elif node_type == "waitingNode":
        new_node["nodeConfigurations"] = ns.get("node_configurations") or {
            "waitType": "time_based", "timeToWaitValue": 1,
            "timeToWaitUnit": "hours", "timeoutType": "no_timeout"}
    elif node_type == "loopingNode":
        new_node["nodeConfigurations"] = ns.get("node_configurations") or {"iterationCount": 1}
    if node_type in ("executionNode", "waitingNode"):
        fn = _tool_function_name(ns.get("tool_name") or ns.get("name"))
        new_node["toolConfiguration"] = {
            "id": new_tc_id, "toolFunctionName": fn,
            "toolName": ns.get("tool_name") or ns.get("name"), "iconSrc": None,
            "description": ns.get("tool_description", ""), "prompt": ns.get("prompt", ""),
            "preferredModel": (ns.get("model") or default_node_model()),
            "fallbackModels": _coerce_fallback_models(ns.get("fallback_models")), "accuracyScore": None,
            "requiresConsent": ns.get("requires_consent") is True, "isMemoryTool": False,
            "memoryLookupInstruction": "", "isBackgroundTool": False,
            "isBatchExecutionEnabled": False, "isCodeExecutionEnabled": False,
            "isAvailableToWorkspace": False, "dynamicPropsId": None,
            "integrationProviderId": None,
            "inputParams": [
                {"position": ip.get("position", i), "paramName": _param_name(ip),
                 "paramDescription": ip.get("description", ""),
                 "fillType": ip.get("fill_type", "ai_fill"),
                 "required": ip.get("required", True),
                 "dataType": ip.get("type", "string"),
                 "isArray": ip.get("is_array", False),
                 "outputExample": ip.get("output_example"),
                 "reloadProps": False, "remoteOptions": False, "question": None,
                 "options": None, "paramTip": None,
                 "staticValue": ip.get("static_value") if ip.get("fill_type") == "static" else None,
                 "linkParamOutputId": None}
                for i, ip in enumerate(ns.get("input_params", []) or [])
            ],
            "outputParams": [
                {"id": new_ops[_param_name(op)], "position": op.get("position", i),
                 "paramName": _param_name(op), "paramDescription": op.get("description", ""),
                 "dataType": op.get("type", "string"), "isArray": op.get("is_array", False),
                 "outputExample": op.get("output_example"),
                 "agentToolConfigurationId": new_tc_id, "parentId": None,
                 "paramPath": None, "typeOptions": None}
                for i, op in enumerate(ns.get("output_params", []) or [])
            ],
        }

    if args.source_node_id:
        edge = {"sourceAgentGraphNodeId": args.source_node_id,
                "targetAgentGraphNodeId": new_node_id, "condition": "",
                "isAttachmentDataPulledIn": True}
        new_node["parentEdges"].append(edge)
        for n in existing_nodes:
            if n["id"] == args.source_node_id:
                n.setdefault("childEdges", []).append(edge)
                break
    if args.target_node_id:
        edge = {"sourceAgentGraphNodeId": new_node_id,
                "targetAgentGraphNodeId": args.target_node_id, "condition": "",
                "isAttachmentDataPulledIn": True}
        new_node["childEdges"].append(edge)
        for n in existing_nodes:
            if n["id"] == args.target_node_id:
                n.setdefault("parentEdges", []).append(edge)
                break

    existing_nodes.append(new_node)
    # PUT only the nodes; agentName/description/settings are optional on the
    # update DTO, so omitting them keeps the agent's existing metadata (the GET
    # response nests agentName under graph.agent.name, so sending the top-level
    # value would send null and blank the agent).
    result = _send_graph(api, args, {"nodes": existing_nodes}, existing_nodes)
    graph_id = result.get("draftGraphId")
    # Do not report the client-generated ID as authoritative: Beam can replace
    # IDs when it writes a draft graph. Resolve the node we just added by its
    # distinctive objective from the active draft.
    current_nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    added = [n["id"] for n in current_nodes_data.get("nodes", []) or [] if _objective(n) == _objective(ns)]
    if len(added) != 1 or not graph_id or added[0] in before:
        raise BeamError("The draft was saved, but the new step could not be found in it. No tool was attached and nothing was published.",
                        extra={"agentId": args.agent_id, "graphId": graph_id or current_nodes_data.get("graphId")})
    actual_new_node_id = added[0]
    steps = [{"step": "add_node", "status": "ok", "detail": f"Added node '{ns['objective']}'."}]

    if integration:
        _save_step(api, args.agent_id, graph_id,
                   {"id": actual_new_node_id, "objective": ns["objective"],
                     "isAttachmentDataPulledIn": True, "evaluationCriteria": ns.get("evaluation_criteria", []) or [],
                     "toolConfiguration": {
                         "toolFunctionName": integration["tool_function_name"],
                         "toolName": integration["tool_name"],
                         "shortDescription": integration.get("description", ""),
                         "description": integration.get("description", ""),
                         "iconSrc": integration.get("icon_src"),
                         "preferredModel": integration.get("preferred_model") or ns.get("model") or default_node_model(),
                         "requiresConsent": integration.get("requires_consent", False),
                         "isMemoryTool": False, "isBackgroundTool": False,
                         "isBatchExecutionEnabled": False,
                         "inputParams": [_clean_integration_param(ip) for ip in integration.get("input_params", []) or []],
                         "outputParams": integration.get("output_params", []) or []}}, integration.get("requires_consent"))
        steps.append({"step": "attach_integration", "status": "ok",
                      "detail": f"Attached {integration['tool_function_name']}."})

    says = integration or ns
    consent = {actual_new_node_id: says["requires_consent"]} if "requires_consent" in says else None
    all_ok, _ = do_verify(api, args.agent_id, consent=consent, graph_id=graph_id,
                          tools={actual_new_node_id: integration["tool_function_name"]} if integration else None)
    steps.append({"step": "verify", "status": "ok" if all_ok else "warning"})
    published = False
    if args.publish and graph_id:
        _publish(api, args.agent_id, graph_id)
        published = True
    return {"added": True, "agentId": args.agent_id, "graphId": graph_id,
            "newNodeId": actual_new_node_id, "verificationPassed": all_ok,
            "published": published, "steps": steps}


def cmd_remove_node(api, args):
    existing = _whole_graph(api, args.agent_id)
    existing_nodes = (existing.get("graph") or {}).get("nodes", []) or []
    removed = next((n for n in existing_nodes if n["id"] == args.node_id), None)
    if not removed:
        raise BeamError(f"Node {args.node_id} not found in this agent.")
    # The rule of a branch is on the route into the removed step, so it goes on to the next one.
    rules = {e["sourceAgentGraphNodeId"]: {k: e[k] for k in ("condition", "conditionGroups") if e.get(k)} for e in removed.get("parentEdges") or []}
    parent_ids = [e["sourceAgentGraphNodeId"] for e in removed.get("parentEdges", []) or []]
    child_ids = [e["targetAgentGraphNodeId"] for e in removed.get("childEdges", []) or []]

    nodes = [n for n in existing_nodes if n["id"] != args.node_id]
    _check_steps_exist(nodes, args.rewire_to)
    # The first route that fits is taken, so the new route takes the place of the old one.
    place = {n["id"]: i for n in nodes for i, e in enumerate(n.get("childEdges") or []) if e["targetAgentGraphNodeId"] == args.node_id}
    for n in nodes:
        n["childEdges"] = [e for e in n.get("childEdges", []) or []
                           if e["targetAgentGraphNodeId"] != args.node_id]
        n["parentEdges"] = [e for e in n.get("parentEdges", []) or []
                            if e["sourceAgentGraphNodeId"] != args.node_id]

    def link(src, tgt):
        # A temporary node may have been inserted alongside an existing direct
        # edge. Restoring its parent -> child route must not create a duplicate
        # edge: duplicate unconditional edges can leave a task unable to choose
        # a unique next node.
        for n in nodes:
            if n["id"] == src and any(
                e.get("sourceAgentGraphNodeId") == src
                and e.get("targetAgentGraphNodeId") == tgt
                for e in n.get("childEdges", []) or []
            ):
                return
        edge = {"sourceAgentGraphNodeId": src, "targetAgentGraphNodeId": tgt,
                "condition": "", "isAttachmentDataPulledIn": True, **rules.get(src, {})}
        for n in nodes:
            if n["id"] == src:
                n["childEdges"].insert(place.get(src, len(n["childEdges"])), edge)
                place[src] = place.get(src, len(n["childEdges"])) + 1
            if n["id"] == tgt:
                n.setdefault("parentEdges", []).append(edge)

    if args.rewire_to:
        for pid in parent_ids:
            link(pid, args.rewire_to)
    else:
        for pid in parent_ids:
            for cid in child_ids:
                link(pid, cid)

    # PUT only the nodes - keeps the agent's existing metadata (see cmd_add_node).
    result = _send_graph(api, args, {"nodes": nodes}, existing_nodes)
    graph_id = result.get("draftGraphId")
    published = False
    if args.publish and graph_id:
        _publish(api, args.agent_id, graph_id)
        published = True
    return {"removed": True, "agentId": args.agent_id, "graphId": graph_id,
            "removedNodeId": args.node_id, "published": published}


# ===========================================================================
# Commands - triggers / webhooks (Bearer-JWT auth)
# ===========================================================================

_TIMER_FREQUENCIES = {"minute", "hour", "week", "month"}


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _schedule_timestamp_ms(value):
    """Parse Beam's timer start instant as epoch milliseconds or ISO 8601."""
    if value is None or str(value).strip() == "":
        return None, "A timer needs userDefinedFrequencyDateTime."
    text = str(value).strip()
    if re.fullmatch(r"\d+", text):
        parsed = int(text)
        if parsed < 100000000000:
            return None, "Timer timestamps must be epoch milliseconds, not seconds."
        return parsed, None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "Timer start time must be epoch milliseconds or ISO 8601 with an offset."
    if parsed.tzinfo is None:
        return None, "Timer ISO start times must include a UTC offset."
    return int(parsed.timestamp() * 1000), None


def _valid_timezone(value):
    if not isinstance(value, str) or not value.strip():
        return False
    if ZoneInfo is None:
        return True
    try:
        ZoneInfo(value)
        return True
    except Exception:
        return False


def _trigger_readiness_report(trigger, entry_node=None, action_catalog=None, saved=False):
    """Validate one trigger payload against Beam's documented contract.

    This intentionally validates the persisted payload as well as the proposed
    one. The API accepts some incomplete shapes, which otherwise look saved in
    the UI but will not schedule or receive events at runtime.
    """
    trigger = trigger or {}
    criteria, warnings = [], []

    def check(name, ok, detail):
        criteria.append({"name": name, "status": "passed" if ok else "failed",
                         "detail": detail})

    def warn(name, detail):
        criteria.append({"name": name, "status": "warning", "detail": detail})
        warnings.append(detail)

    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    check("trigger_agent_id", _is_uuid(trigger.get("agentId")),
          "Trigger has a valid agentId." if _is_uuid(trigger.get("agentId"))
          else "Trigger requires a valid UUID agentId.")
    check("trigger_entry_node_id", _is_uuid(trigger.get("agentGraphNodeId")),
          "Trigger has a valid entry-node ID." if _is_uuid(trigger.get("agentGraphNodeId"))
          else "Trigger requires a valid UUID agentGraphNodeId.")
    check("trigger_title", nonempty(trigger.get("title")),
          "Trigger has a title." if nonempty(trigger.get("title"))
          else "Trigger requires a non-empty title.")
    check("trigger_prompt", nonempty(trigger.get("prompt")),
          "Trigger has a run prompt." if nonempty(trigger.get("prompt"))
          else "Trigger requires a non-empty prompt describing the run.")

    if entry_node is not None:
        actual_id = entry_node.get("id")
        is_entry = bool(entry_node.get("isEntryNode"))
        matches = actual_id == trigger.get("agentGraphNodeId") and is_entry
        check("trigger_targets_entry_node", matches,
              "Trigger targets the graph entry node." if matches
              else "Trigger must target this agent's actual entry node.")

    config = trigger.get("configuration")
    check("trigger_configuration", isinstance(config, dict),
          "Trigger has a configuration object." if isinstance(config, dict)
          else "Trigger requires a configuration object.")
    config = config if isinstance(config, dict) else {}
    action = config.get("beamAction")
    identifier = config.get("integrationIdentifier")
    check("trigger_action", nonempty(action),
          "Trigger declares a Beam action." if nonempty(action)
          else "Trigger configuration requires beamAction.")
    check("trigger_integration_identifier", nonempty(identifier),
          "Trigger declares an integration identifier." if nonempty(identifier)
          else "Trigger configuration requires integrationIdentifier.")
    for field in ("hasAttachment", "shouldTriggerOnReply"):
        check(f"trigger_{field}", isinstance(config.get(field), bool),
              f"{field} is boolean." if isinstance(config.get(field), bool)
              else f"Trigger configuration requires boolean {field}.")

    is_timer = action == "Timer" or identifier == "timer"
    trigger_type = "timer" if is_timer else "integration"
    if is_timer:
        check("timer_action_and_identifier", action == "Timer" and identifier == "timer",
              "Timer action and identifier agree." if action == "Timer" and identifier == "timer"
              else "Timer triggers must use beamAction 'Timer' and integrationIdentifier 'timer'.")
        check("timer_has_no_provider", not trigger.get("integrationProviderId"),
              "Timer has no integration provider." if not trigger.get("integrationProviderId")
              else "Timer triggers must not include integrationProviderId.")
        frequency = trigger.get("userDefinedFrequency")
        value = trigger.get("userDefinedFrequencyValue")
        check("timer_frequency", frequency in _TIMER_FREQUENCIES,
              "Timer frequency is supported." if frequency in _TIMER_FREQUENCIES
              else "Timer frequency must be minute, hour, week, or month.")
        check("timer_frequency_value", isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0,
              "Timer frequency value is positive." if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
              else "Timer frequency value must be a positive number.")
        timezone = trigger.get("timezone")
        check("timer_timezone", _valid_timezone(timezone),
              "Timer has a valid IANA timezone." if _valid_timezone(timezone)
              else "Timer requires an IANA timezone, for example Asia/Karachi.")
        start_ms, start_error = _schedule_timestamp_ms(trigger.get("userDefinedFrequencyDateTime"))
        check("timer_start_time", start_error is None,
              "Timer has a concrete start instant." if start_error is None else start_error)
        if saved:
            next_ms, next_error = _schedule_timestamp_ms(trigger.get("toBeExecutedAt"))
            check("timer_next_execution", next_error is None,
                  "Timer has a concrete next execution time." if next_error is None
                  else "Saved timer has no usable next execution time: " + next_error)
            if start_ms is not None and next_ms is not None and frequency != "month":
                unit_ms = {"minute": 60_000, "hour": 3_600_000,
                           "week": 604_800_000}.get(frequency)
                interval_ms = int(unit_ms * value) if unit_ms and isinstance(value, (int, float)) else None
                aligned = interval_ms is not None and next_ms >= start_ms and (next_ms - start_ms) % interval_ms == 0
                check("timer_next_execution_aligned", aligned,
                      "Next execution aligns with the timer cadence." if aligned
                      else "Saved next execution does not align with the configured start time and cadence.")
    else:
        provider_id = trigger.get("integrationProviderId")
        check("integration_provider", _is_uuid(provider_id),
              "Integration trigger has a provider ID." if _is_uuid(provider_id)
              else "Integration triggers require a valid integrationProviderId.")
        check("integration_not_timer", identifier != "timer" and action != "Timer",
              "Integration trigger is not configured as a timer." if identifier != "timer" and action != "Timer"
              else "Non-timer triggers must use an integration action and identifier.")
        if action_catalog is not None:
            candidates = [item for item in action_catalog
                          if item.get("integration") == identifier and item.get("action") == action]
            check("integration_action_supported", bool(candidates),
                  "Configured action is available for this integration." if candidates
                  else "Configured beamAction is not available for this integration in the current workspace.")
            provider_ids = {
                provider.get("id")
                for item in candidates
                for provider in [((item.get("integrationData") or {}).get("provider") or {})]
                if provider.get("status") == "active"
            }
            check("integration_provider_connected", provider_id in provider_ids,
                  "Configured provider is connected and active." if provider_id in provider_ids
                  else "Configured integration provider is not an active connection for this trigger action.")
            selected = candidates[0] if candidates else {}
            capabilities = selected.get("configuration") or {}
            supported = {
                item.get("key"): item
                for item in (capabilities.get("filters") or []) + (capabilities.get("globalFilters") or [])
                if item.get("key")
            }
            for filter_key in ("filters", "globalFilters"):
                groups = config.get(filter_key)
                if groups is None:
                    continue
                group_list = isinstance(groups, list)
                check(f"integration_{filter_key}_shape", group_list,
                      f"{filter_key} use condition groups." if group_list
                      else f"{filter_key} must be an array of condition groups.")
                for group in groups if group_list else []:
                    conditions = group.get("conditions") if isinstance(group, dict) else None
                    check(f"integration_{filter_key}_group", isinstance(group, dict) and group.get("operator") in {"AND", "OR"} and isinstance(conditions, list),
                          "Filter group is valid." if isinstance(group, dict) and group.get("operator") in {"AND", "OR"} and isinstance(conditions, list)
                          else "Each filter group needs AND/OR and a conditions array.")
                    for condition in conditions if isinstance(conditions, list) else []:
                        prop = condition.get("property") if isinstance(condition, dict) else None
                        capability = supported.get(prop) or {}
                        allowed = capability.get("conditions") or []
                        valid = isinstance(condition, dict) and prop in supported and condition.get("condition") in allowed and nonempty(str(condition.get("value", "")))
                        check(f"integration_{filter_key}_condition", valid,
                              "Filter condition is supported." if valid
                              else "Filter condition uses an unsupported property, operator, or empty value.")

    if saved:
        check("trigger_not_deactivated", trigger.get("isDeactivated") is False,
              "Trigger is enabled." if trigger.get("isDeactivated") is False
              else "Trigger is deactivated and will not run.")
        if trigger.get("isActive") is False:
            warn("trigger_activation_state",
                 "Trigger configuration is saved but inactive until its draft graph is published.")

    failures = [criterion for criterion in criteria if criterion["status"] == "failed"]
    return {
        "ready": not failures,
        "triggerType": trigger_type,
        "criteria": criteria,
        "failures": failures,
        "warnings": warnings,
    }


def _require_trigger_preflight(spec):
    report = _trigger_readiness_report(spec, saved=False)
    if report["ready"]:
        return
    detail = "; ".join(item["detail"] for item in report["failures"])
    raise BeamError("Trigger payload is incomplete: " + detail,
                    code="validation_error",
                    next_step="Fix the reported trigger fields, then retry the create request.")


def _trigger_actions(api, identifier):
    data = api.t_get("/agent-trigger/integration/actions",
                     params={"systemIntegrationIdentifier": identifier})
    return data if isinstance(data, list) else data.get("actions", [data])


def _find_saved_trigger(api, agent_id, entry_node_id, trigger_id=None):
    data = api.t_get(f"/agent-trigger/{agent_id}",
                     params={"agentGraphNodeId": entry_node_id})
    triggers = data if isinstance(data, list) else data.get("triggers", [data])
    triggers = [item for item in triggers if isinstance(item, dict) and item.get("id")]
    if trigger_id:
        triggers = [item for item in triggers if item.get("id") == trigger_id]
    return triggers[0] if len(triggers) == 1 else None


def _validate_saved_trigger(api, agent_id, entry_node_id, trigger_id=None):
    trigger = _find_saved_trigger(api, agent_id, entry_node_id, trigger_id)
    if trigger is None:
        return {
            "ready": False,
            "triggerType": "unknown",
            "criteria": [{"name": "trigger_saved", "status": "failed",
                          "detail": "Could not find exactly one saved trigger for the requested entry node."}],
            "failures": [{"name": "trigger_saved", "status": "failed",
                          "detail": "Could not find exactly one saved trigger for the requested entry node."}],
            "warnings": [],
        }
    entry_node = api.get(f"/agent-graphs/{agent_id}/nodes/{entry_node_id}")
    entry_node = entry_node.get("node", entry_node) if isinstance(entry_node, dict) else {}
    config = trigger.get("configuration") or {}
    actions = None if config.get("beamAction") == "Timer" else _trigger_actions(
        api, config.get("integrationIdentifier", ""))
    report = _trigger_readiness_report(trigger, entry_node=entry_node,
                                       action_catalog=actions, saved=True)
    report["triggerId"] = trigger.get("id")
    report["trigger"] = trigger
    return report


def _webhook_readiness_report(agent_id, webhook, entry_node=None, base_url=None):
    criteria, warnings = [], []

    def check(name, ok, detail):
        criteria.append({"name": name, "status": "passed" if ok else "failed",
                         "detail": detail})

    check("webhook_payload", isinstance(webhook, dict) and bool(webhook),
          "Webhook is persisted." if isinstance(webhook, dict) and bool(webhook)
          else "Webhook endpoint has no persisted payload.")
    webhook = webhook if isinstance(webhook, dict) else {}
    expected_url = f"{str(base_url or '').rstrip('/')}/{agent_id}/webhook"
    check("webhook_url", expected_url.startswith("https://") and agent_id in expected_url,
          "Webhook URL is HTTPS and scoped to this agent." if expected_url.startswith("https://") and agent_id in expected_url
          else "Webhook URL must be HTTPS and scoped to the requested agent.")
    if webhook:
        check("webhook_triggered", webhook.get("triggered") is True,
              "Webhook is configured to trigger the agent." if webhook.get("triggered") is True
              else "Webhook requires triggered: true.")
        if webhook.get("agentId") is not None:
            check("webhook_agent_id", webhook.get("agentId") == agent_id,
                  "Webhook belongs to this agent." if webhook.get("agentId") == agent_id
                  else "Saved webhook belongs to a different agent.")
        if entry_node is not None:
            expected_node = entry_node.get("id")
            saved_node = webhook.get("agentGraphNodeId")
            valid_node = bool(entry_node.get("isEntryNode")) and (saved_node is None or saved_node == expected_node)
            check("webhook_entry_node", valid_node,
                  "Webhook targets the entry node." if valid_node
                  else "Webhook must target the graph entry node.")
    failures = [criterion for criterion in criteria if criterion["status"] == "failed"]
    return {"ready": not failures, "criteria": criteria, "failures": failures,
            "warnings": warnings, "webhookUrl": expected_url}

def cmd_trigger_actions(api, args):
    data = api.t_get("/agent-trigger/integration/actions",
                     params={"systemIntegrationIdentifier": args.integration})
    actions = data if isinstance(data, list) else data.get("actions", [data])
    return {"actions": actions}


def cmd_create_trigger(api, args):
    spec = _read_json_file(args.trigger_file, "Trigger file")
    for field in ("agentId", "agentGraphNodeId", "title", "prompt", "configuration"):
        if field not in spec:
            raise BeamError(f"Trigger file is missing required field '{field}'.")
    _require_trigger_preflight(spec)
    _need_yes(args.confirm, spec["agentId"], "This adds a trigger. Once active, the agent starts runs by itself")
    body = {
        "title": spec["title"],
        "prompt": spec["prompt"],
        "agentId": spec["agentId"],
        "agentGraphNodeId": spec["agentGraphNodeId"],
        "integrationProviderId": spec.get("integrationProviderId"),
        "configuration": spec["configuration"],
        "timezone": spec.get("timezone", "UTC"),
        "onlyOnce": spec.get("onlyOnce", False),
    }
    for opt in ("prompt", "userDefinedFrequency", "userDefinedFrequencyValue",
                "userDefinedFrequencyDateTime"):
        if spec.get(opt) is not None:
            body[opt] = spec[opt]
    data = api.t_post("/agent-trigger", body)
    verification = _validate_saved_trigger(api, spec["agentId"],
                                            spec["agentGraphNodeId"], data.get("id"))
    return {"created": True, "triggerId": data.get("id"), "trigger": data,
            "verificationPassed": verification["ready"], "triggerReadiness": verification}


def cmd_get_triggers(api, args):
    data = api.t_get(f"/agent-trigger/{args.agent_id}",
                     params={"agentGraphNodeId": args.entry_node_id})
    triggers = data if isinstance(data, list) else data.get("triggers", [data])
    return {"triggers": triggers}


def cmd_update_trigger(api, args):
    spec = _read_json_file(args.trigger_file, "Trigger file")
    if not _is_uuid(spec.get("agentId")):
        raise BeamError("Trigger update requires a valid agentId.", code="validation_error",
                        next_step="Include the trigger's owning agentId in the update file.")
    if not isinstance(spec.get("title"), str) or not spec["title"].strip():
        raise BeamError("Trigger update requires a non-empty title.", code="validation_error",
                        next_step="Include the existing trigger title in the update file.")
    body = {"agentId": spec.get("agentId")}
    for field in ("title", "prompt", "configuration", "timezone",
                  "userDefinedFrequency", "userDefinedFrequencyValue",
                  "userDefinedFrequencyDateTime", "isActive", "onlyOnce"):
        if spec.get(field) is not None:
            body[field] = spec[field]
    data = api.t_patch(f"/agent-trigger/{args.trigger_id}", body)
    entry_node_id = data.get("agentGraphNodeId") or spec.get("agentGraphNodeId")
    verification = _validate_saved_trigger(api, spec["agentId"], entry_node_id,
                                            args.trigger_id) if _is_uuid(entry_node_id) else {
        "ready": False,
        "triggerType": "unknown",
        "criteria": [{"name": "trigger_entry_node_id", "status": "failed",
                      "detail": "Saved trigger did not expose agentGraphNodeId for verification."}],
        "failures": [{"name": "trigger_entry_node_id", "status": "failed",
                      "detail": "Saved trigger did not expose agentGraphNodeId for verification."}],
        "warnings": [],
    }
    return {"updated": True, "trigger": data,
            "verificationPassed": verification["ready"], "triggerReadiness": verification}


def cmd_validate_trigger(api, args):
    """Read the persisted trigger and verify it against its concrete type."""
    return _validate_saved_trigger(api, args.agent_id, args.entry_node_id,
                                   getattr(args, "trigger_id", None))


def cmd_delete_trigger(api, args):
    api.t_delete(f"/agent-trigger/{args.trigger_id}")
    return {"deleted": True, "triggerId": args.trigger_id}


def cmd_toggle_trigger(api, args):
    data = api.t_patch(f"/agent-trigger/{args.trigger_id}/toggle-deactivation", {})
    return {"toggled": True, "trigger": data}


def cmd_create_webhook(api, args):
    # The webhook create endpoint requires a boolean `triggered`; omitting it
    # is rejected with 400 "triggered must be a boolean value".
    body = {"triggered": True}
    if args.entry_node_id:
        body["agentGraphNodeId"] = args.entry_node_id
    data = api.t_post(f"/{args.agent_id}/webhook", body)
    webhook = api.t_get(f"/{args.agent_id}/webhook")
    entry_node = None
    if args.entry_node_id:
        entry_node = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.entry_node_id}")
        entry_node = entry_node.get("node", entry_node) if isinstance(entry_node, dict) else {}
    verification = _webhook_readiness_report(args.agent_id, webhook, entry_node,
                                             api.base)
    return {"created": True, "webhook": data,
            "webhookUrl": f"{api.base}/{args.agent_id}/webhook",
            "verificationPassed": verification["ready"], "webhookReadiness": verification}


def cmd_get_webhook(api, args):
    data = api.t_get(f"/{args.agent_id}/webhook")
    return {"webhook": data, "webhookUrl": f"{api.base}/{args.agent_id}/webhook"}


def cmd_validate_webhook(api, args):
    """Read the persisted webhook and verify its endpoint and target node."""
    webhook = api.t_get(f"/{args.agent_id}/webhook")
    entry_node = None
    if args.entry_node_id:
        entry_node = api.get(f"/agent-graphs/{args.agent_id}/nodes/{args.entry_node_id}")
        entry_node = entry_node.get("node", entry_node) if isinstance(entry_node, dict) else {}
    return _webhook_readiness_report(args.agent_id, webhook, entry_node, api.base)


def cmd_delete_webhook(api, args):
    api.t_delete(f"/{args.agent_id}/webhook")
    return {"deleted": True, "agentId": args.agent_id}


MIN_TEST_RUNS = 2
MAX_TEST_RUNS = 200
DEFAULT_TEST_RUNS = 2
MCP_TEST_NOTE = "not settable yet"
TEST_MODE_WARNING = ("Test runs can still reach real integrations until Beam enforces "
                     "test-only connections; a step whose test connection is missing may use its live one.")


def _translate_api_error(exc, agent_id):
    status = getattr(exc, "status", None)
    if status is None or exc.code not in ("api_error", "auth_error"):
        return exc
    message = getattr(exc, "api_message", None) or str(exc)
    lowered = message.lower()
    if status == 403:
        return BeamError(
            f"Beam refused this action for your role: {message}",
            code="permission_denied", status=status, api_message=message,
            next_step="Ask a workspace admin for the agent edit and run permissions, or for access to this agent.")
    if status == 401:
        return exc
    if "already active" in lowered:
        return BeamError(
            f"Test mode is already on for agent {agent_id}.", code="test_mode_active",
            status=status, api_message=message,
            next_step=f"Check it with `beam test-mode status {agent_id}`; to change its options run "
                      f"`beam test-mode stop {agent_id}` first.")
    if "exhausted" in lowered:
        return BeamError(
            message, code="test_runs_exhausted",
            status=status, api_message=message,
            next_step=f"Start a new session with `beam test-mode start {agent_id} --max-runs <2-200>`.")
    if "not active" in lowered or "no active test session" in lowered:
        return BeamError(
            f"Test mode is off for agent {agent_id}.", code="test_mode_inactive",
            status=status, api_message=message,
            next_step=f"Turn it on with `beam test-mode start {agent_id}`.")
    if status == 404:
        return BeamError(f"Not found: {message}", code="not_found", status=status, api_message=message,
                         next_step="Check the agent, node and connection ids with `beam connections summary <agentId>`.")
    if status in (400, 422):
        return BeamError(f"Beam rejected the request: {message}", code="bad_request",
                         status=status, api_message=message,
                         next_step="Fix the value named in the error and retry.")
    return exc


def _with_api_errors(handler):
    def run(api, args):
        try:
            return handler(api, args)
        except BeamError as exc:
            raise _translate_api_error(exc, getattr(args, "agent_id", None)) from exc
    return run


def _test_mode_status(api, agent_id):
    raw = api.t_get(f"/agents/{agent_id}/test-mode/status")
    if not isinstance(raw, dict):
        raise BeamError("Could not verify Test Mode.", code="api_error")
    used = raw.get("currentTestRuns")
    max_runs = raw.get("maxTestRuns")
    enabled = raw.get("isTestModeEnabled")
    if (type(enabled) is not bool or type(used) is not int or used < 0
            or (max_runs is not None and (type(max_runs) is not int or max_runs < 0))
            or (enabled and max_runs is None)):
        raise BeamError("Could not verify Test Mode and the remaining runs.", code="api_error")
    remaining = max(max_runs - used, 0) if isinstance(max_runs, int) else None
    return {
        "agentId": agent_id,
        "testMode": "on" if enabled else "off",
        "runsUsed": used,
        "maxRuns": max_runs,
        "runsRemaining": remaining if enabled else 0,
        "startedAt": raw.get("testStartedAt"),
        "exhausted": (not enabled) and isinstance(max_runs, int) and used >= max_runs,
    }


def _require_test_mode_on(status):
    agent_id = status["agentId"]
    if status["testMode"] == "on":
        return
    if status["exhausted"]:
        raise BeamError(
            f"All {status['maxRuns']} test runs for agent {agent_id} are used, so test mode switched off.",
            code="test_runs_exhausted", extra={"testMode": status},
            next_step=f"Start a new session with `beam test-mode start {agent_id} --max-runs <2-200>`.")
    raise BeamError(f"Test mode is off for agent {agent_id}.", code="test_mode_inactive",
                    extra={"testMode": status},
                    next_step=f"Turn it on with `beam test-mode start {agent_id}`.")


def _agent_graph_ids(api, agent_id):
    history = api.get(f"/agent-graphs/history/{agent_id}")
    graphs = history.get("graphs") if isinstance(history, dict) else history
    if not isinstance(graphs, list) or any(not isinstance(g, dict) or not g.get("id") for g in graphs):
        raise BeamError("Could not verify the agent's graph history.", code="api_error")
    live = [g["id"] for g in graphs if g.get("isActive") is True]
    draft = [g["id"] for g in graphs if g.get("isDraft") is True]
    if len(live) > 1 or len(draft) > 1:
        raise BeamError("The agent's graph history is ambiguous.", code="api_error")
    return (live[0] if live else None), (draft[0] if draft else None)


def _load_graph(api, agent_id, graph_id):
    if not graph_id:
        return None
    data = api.get(f"/agent-graphs/{agent_id}", params={"graphId": graph_id})
    graph = data.get("graph") if isinstance(data, dict) else None
    if (not isinstance(graph, dict) or graph.get("id") != graph_id
            or (graph.get("agentId") and str(graph["agentId"]).lower() != agent_id.lower())
            or not isinstance(graph.get("nodes"), list) or not graph["nodes"]
            or any(not isinstance(n, dict) or not n.get("id") for n in graph["nodes"])):
        raise BeamError("Could not verify the requested graph and its steps.", code="api_error")
    return graph


def _active_connections(api, *, for_authorization=False):
    data = api.t_get("/integration-provider/connected-integrations")
    rows = data.get("connectedIntegrations") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise BeamError("Beam returned an invalid connection list.")
    connections = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if row.get("status") and str(row.get("status")).lower() != "active":
            continue
        if for_authorization and (str(row.get("status")).lower() != "active"
                                  or row.get("workspaceId", api.workspace_id) != api.workspace_id
                                  or row.get("workspace", api.workspace_id) != api.workspace_id):
            continue
        name = row.get("connectionName") or row.get("integration")
        connections[row["id"]] = {
            "id": row["id"],
            "name": name if isinstance(name, str) else None,
            "integrationId": row.get("integrationId"),
            "isDefault": bool(row.get("isDefault")),
        }
        if for_authorization:
            connections[row["id"]]["scopes"] = row.get("grantedScopes", row.get("scopes"))
    return connections


ONLY_LIVE_NOTE = "All available connections are used live. Add a separate test connection in Beam."


def _candidates(connections, integration_id):
    found = [c for c in connections.values() if integration_id and c["integrationId"] == integration_id]
    found.sort(key=lambda c: (not c["isDefault"], (c["name"] or "").lower()))
    return [{"id": c["id"], "name": c["name"], "isDefault": c["isDefault"], "isLive": c.get("isLive", False)}
            for c in found]


def _suggest(candidates, mode):
    if mode == "test":
        return next((c["id"] for c in candidates if not c["isLive"]), None)
    return candidates[0]["id"] if candidates else None


def _connection_ref(connections, provider_id):
    if not provider_id:
        return None
    known = connections.get(provider_id)
    if known:
        return {"id": provider_id, "name": known["name"]}
    return {"id": provider_id, "name": None, "inactive": True}


def _tool_integration(tool_config):
    original = tool_config.get("originalTool") or {}
    if not isinstance(original, dict):
        raise BeamError("Invalid tool metadata.", code="api_error")
    integration = original.get("integration") or tool_config.get("integration") or {}
    if not isinstance(integration, dict):
        raise BeamError("Invalid integration metadata.", code="api_error")
    integration_id = original.get("integrationId") or tool_config.get("integrationId")
    name = (integration.get("systemIntegrationIdentifier") or original.get("integrationIdentifier")
            or tool_config.get("integrationIdentifier"))
    required = original.get("isIntegrationRequired", tool_config.get("isIntegrationRequired"))
    if not isinstance(required, bool):
        required = bool(integration.get("systemIntegrationProvider"))
    return integration_id, name, required


def _tool_kind(tool_config, default):
    original = tool_config.get("originalTool") or {}
    name = tool_config.get("toolFunctionName") or original.get("toolFunctionName") or ""
    if (name.startswith("CustomApiTool_") or original.get("type") == "custom_integration_tool"
            or tool_config.get("type") == "custom_integration_tool"):
        return "custom_api"
    return default


def _set_command(agent_id, mode, connection_id, node_id=None, tool_id=None, trigger_id=None):
    target = f"--trigger {trigger_id}" if trigger_id else f"--node {node_id}"
    if tool_id:
        target += f" --tool {tool_id}"
    return f"beam connections set {agent_id} {target} --mode {mode} --connection {connection_id}"


def _integration_url(api, integration_id):
    """Use the selected instance's app origin. Never guess a custom tenant's host."""
    origin = os.environ.get("BEAM_APP_URL", "").rstrip("/")
    if not origin and api.base.rstrip("/") == DEFAULT_API_URL.rstrip("/"):
        origin = "https://app.beam.ai"
    try:
        parts = urllib.parse.urlsplit(origin)
    except ValueError:
        return None
    local = _local_development_enabled() and _is_loopback_url(origin)
    if (not parts.hostname or parts.username is not None or parts.path or parts.query or parts.fragment
            or (parts.scheme != "https" and not (local and parts.scheme == "http"))
            or (_is_loopback_url(origin) and not local)
            or not api.workspace_id or api.workspace_id in (".", "..") or not integration_id):
        return None
    workspace = urllib.parse.quote(api.workspace_id, safe="")
    query = urllib.parse.urlencode({"activeTab": "not_connected", "integrationId": integration_id})
    return f"{origin}/{workspace}/integrations?{query}"


def _add_setup_links(api, rows):
    for row in rows:
        if row["missing"] and not row["nextStep"]:
            row["nextStep"] = _integration_url(api, row["integrationId"]) or (
                "Open Integrations in the selected Beam workspace and connect this integration.")


def _finish_row(row, agent_id, mode, connections, missing, reason=None, test_on=False):
    candidates = _candidates(connections, row["integrationId"])
    test = row.get("testConnection")
    if mode == "test" and test and connections.get(test["id"], {}).get("isLive"):
        missing = row["usesLiveInTest"] = True
        reason = "test connection is also used live"
    row["candidates"] = candidates
    row["missing"] = missing
    if reason:
        row["reason"] = reason
    suggested = _suggest(candidates, mode)
    if not missing or suggested is None:
        row["nextStep"] = None
        if missing and candidates:
            row["note"] = ONLY_LIVE_NOTE
    elif row["kind"] == "trigger" and mode == "test" and test_on:
        row["nextStep"] = _set_command(agent_id, "test", suggested, trigger_id=row["triggerId"])
    elif row["kind"] == "trigger" and mode == "test":
        row["nextStep"] = f"beam test-mode start {agent_id} --trigger-connection {row['triggerId']}={suggested}"
    elif row["kind"] == "trigger":
        row["nextStep"] = f"beam://agent.flow?agentId={agent_id}"
    else:
        row["nextStep"] = _set_command(agent_id, mode, suggested, node_id=row["nodeId"],
                                       tool_id=row.get("toolId"))
    return row


def _tool_row(agent_id, mode, node, tool_config, kind, connections, tool_id=None):
    integration_id, integration_name, required = _tool_integration(tool_config)
    live = _connection_ref(connections, tool_config.get("integrationProviderId"))
    test = _connection_ref(connections, tool_config.get("testIntegrationProviderId"))
    if test and connections.get(test["id"], {}).get("integrationId") != integration_id:
        test["inactive"] = True
    row = {
        "nodeId": node.get("id"),
        "stepName": node.get("objective") or node.get("customId") or node.get("id"),
        "kind": kind,
        "toolId": tool_id,
        "toolName": tool_config.get("toolName") or tool_config.get("toolFunctionName"),
        "requiresConsent": tool_config.get("requiresConsent"),
        "toolFunctionName": tool_config.get("toolFunctionName"),
        "integrationId": integration_id,
        "integrationName": integration_name,
        "mode": mode,
        "liveConnection": live,
        "testConnection": test,
        "usesLiveInTest": False,
        "required": required,
    }
    if tool_id is None:
        row.pop("toolId")
    if mode == "live":
        missing = required and (live is None or live.get("inactive", False))
        reason = None if not missing else ("connection is inactive or removed" if live else "no live connection")
    else:
        missing = test is None or test.get("inactive", False)
        reason = None if not missing else ("test connection is inactive or removed" if test
                                           else "no test connection set")
        if missing and (live or kind == "llm_tool"):
            row["usesLiveInTest"] = True
            reason = "falls back to live for now"
    return _finish_row(row, agent_id, mode, connections, missing, reason)


def _mcp_row(agent_id, mode, node, mcp, connections):
    integration = mcp.get("integration") or {}
    row = {
        "nodeId": node.get("id"),
        "stepName": node.get("objective") or node.get("customId") or node.get("id"),
        "kind": "mcp_integration",
        "toolId": mcp.get("id"),
        "integrationId": mcp.get("integrationId"),
        "integrationName": integration.get("name"),
        "mode": mode,
        "liveConnection": _connection_ref(connections, mcp.get("integrationProviderId")),
        "testConnection": MCP_TEST_NOTE,
        "usesLiveInTest": True,
        "required": False,
        "candidates": _candidates(connections, mcp.get("integrationId")),
        "requiresConsent": mcp.get("requiresConsent"),
        "toolName": mcp.get("toolName") or integration.get("name") or "MCP integration",
        "tools": [{k: t[k] for k in ("toolId", "toolName", "toolFunctionName", "requiresConsent") if k in t}
                  for t in mcp.get("tools") or [] if t.get("isActive") is not False],
        "missing": False,
        "nextStep": None,
    }
    return row


def _graph_tools(graph):
    for node in (graph or {}).get("nodes", []):
        for field, kind in (("toolConfiguration", "step_tool"), ("agentGraphNodeTools", "llm_tool"),
                            ("agentGraphNodeMcpIntegrations", "mcp_integration")):
            tools = node.get(field)
            if tools is None:
                continue
            if kind == "step_tool":
                tools = [tools]
            if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
                raise BeamError("Could not verify the step's tools.", code="api_error")
            for tool in tools:
                integration_id, name, required = _tool_integration(tool)
                original = tool.get("originalTool") or {}
                function = tool.get("toolFunctionName") or original.get("toolFunctionName")
                if function == "BeamSystemAction_TriggerAgent":
                    raise BeamError("Cannot verify the accounts or actions of the agent called by step " + node["id"],
                                    code="validation_error")
                if not integration_id:
                    provider = original.get("integrationProvider") or tool.get("integrationProvider")
                    if (required or name or kind == "mcp_integration" or _tool_kind(tool, kind) == "custom_api"
                            or tool.get("integrationProviderId") or tool.get("testIntegrationProviderId")
                            or (provider and provider != "none")):
                        raise BeamError("Missing integration metadata on step " + node["id"], code="api_error")
                    continue
                if kind == "llm_tool" and not tool.get("id"):
                    raise BeamError("Missing nested tool ID on step " + node["id"], code="api_error")
                yield node, tool, kind


def _graph_rows(agent_id, mode, graph, connections):
    rows = []
    for node, tool, kind in _graph_tools(graph):
        if kind == "mcp_integration":
            rows.append(_mcp_row(agent_id, mode, node, tool, connections))
        else:
            rows.append(_tool_row(agent_id, mode, node, tool, _tool_kind(tool, kind), connections,
                                  tool_id=tool.get("id") if kind == "llm_tool" else None))
    return rows


def _list_triggers(api, agent_id, test=False):
    data = api.t_get(f"/agent-trigger/{agent_id}", params={"isTestTrigger": "true"} if test else None)
    triggers = data.get("triggers") if isinstance(data, dict) else data
    if not isinstance(triggers, list) or any(not isinstance(t, dict) or not t.get("id") for t in triggers):
        raise BeamError("Could not verify the agent's triggers.", code="api_error")
    return triggers


def _is_integration_trigger(trigger):
    config = trigger.get("configuration") or {}
    return config.get("beamAction") != "Timer" and bool(config.get("integrationIdentifier"))


def _trigger_integration(trigger):
    data = trigger.get("integrationData") or {}
    provider = trigger.get("integrationProvider") or {}
    integration_id = data.get("id") or provider.get("integrationId")
    name = (data.get("name") or (trigger.get("configuration") or {}).get("integrationIdentifier"))
    return integration_id, name


def _match_test_trigger(live, test_triggers):
    config = live.get("configuration") or {}
    for test in test_triggers:
        test_config = test.get("configuration") or {}
        if (test.get("agentGraphNodeId") == live.get("agentGraphNodeId")
                and test_config.get("beamAction") == config.get("beamAction")
                and test_config.get("integrationIdentifier") == config.get("integrationIdentifier")):
            return test
    return None


def _trigger_rows(agent_id, live_triggers, test_triggers, test_on, connections, modes):
    rows = []
    for trigger in live_triggers:
        if not _is_integration_trigger(trigger):
            continue
        integration_id, integration_name = _trigger_integration(trigger)
        identifier = (trigger.get("configuration") or {}).get("integrationIdentifier") or integration_name
        test_trigger = _match_test_trigger(trigger, test_triggers)
        live = _connection_ref(connections, trigger.get("integrationProviderId"))
        test = _connection_ref(connections, (test_trigger or {}).get("integrationProviderId"))
        for mode in modes:
            row = {
                "nodeId": trigger.get("agentGraphNodeId"),
                "stepName": trigger.get("title") or (trigger.get("configuration") or {}).get("beamActionTitle"),
                "kind": "trigger",
                "triggerId": trigger["id"],
                "integrationId": integration_id,
                "integrationName": integration_name,
                "mode": mode,
                "liveConnection": live,
                "testConnection": test,
                "usesLiveInTest": False,
                "required": True,
            }
            if mode == "live":
                missing = live is None or live.get("inactive", False)
                reason = "no live connection" if missing else None
            else:
                missing = test is None or test.get("inactive", False)
                reason = None if not missing else (
                    "no test connection for this trigger in the running test session" if test_on
                    else "test mode is off; a trigger's test connection is set when test mode starts")
            rows.append(_finish_row(row, agent_id, mode, connections, missing, reason, test_on))
    return rows


def _connection_sources(api, agent_id):
    live_id, draft_id = _agent_graph_ids(api, agent_id)
    live = _load_graph(api, agent_id, live_id)
    draft = _load_graph(api, agent_id, draft_id)
    if draft and draft.get("isDraft") is False:
        raise BeamError("The draft changed. Check the current graph again.", code="api_error")
    triggers = _list_triggers(api, agent_id)
    live_ids = {t.get("integrationProviderId") for t in triggers}
    for graph in (live, draft):
        live_ids.update(tool.get("integrationProviderId") for _, tool, _ in _graph_tools(graph))
    return {"live": live, "test": draft}, triggers, live_ids


def _connection_context(api, agent_id, *, strict=False):
    graphs, triggers, live_ids = _connection_sources(api, agent_id)
    connections = _active_connections(api, for_authorization=strict)
    for connection in connections.values():
        connection["isLive"] = connection["id"] in live_ids
    return graphs, triggers, connections


def _test_rows(agent_id, draft, connections, graph_id=None):
    if draft is None or (graph_id and draft["id"] != graph_id):
        raise BeamError("The draft is unavailable or changed. Check the current graph again.", code="api_error")
    return _graph_rows(agent_id, "test", draft, connections)


def _draft_setup(api, agent_id, graph_id, graph_ready, *, strict=False):
    """Test-mode prerequisites for manual inputs. Trigger bindings belong to automatic runs."""
    setup = {"mode": "test-mode", "graphId": graph_id, "graphReady": graph_ready,
             "connectionsReady": None, "ready": False, "missing": []}
    try:
        if not graph_id:
            raise BeamError("Draft unavailable")
        graphs, _, connections = _connection_context(api, agent_id, strict=strict)
        rows = _test_rows(agent_id, graphs["test"], connections, graph_id)
        if strict:
            setup["setupIds"] = {key: _authorization_snapshot(api, agent_id, key, graphs)[0]
                                 for key in {r["integrationId"] for r in rows if r["missing"]}}
        setup["approvals"] = [{k: row[k] for k in ("nodeId", "toolId", "toolName", "requiresConsent") if k in row}
                              for row in rows]
    except BeamError:
        # A failed advisory read must never look like a clean bill of health or
        # encourage a caller to repeat an already successful draft write.
        setup["summary"] = "Could not verify test-mode connections. Recheck before testing."
        setup["nextStep"] = f"beam agent-builder readiness {agent_id}"
        return setup

    _add_setup_links(api, rows)
    missing = [r for r in rows if r["missing"]]
    fields = ("nodeId", "stepName", "toolId", "toolName", "integrationId",
              "integrationName", "reason", "nextStep")
    setup["missing"] = [{k: row[k] for k in fields if k in row} for row in missing]
    setup["usesLiveInTest"] = any(row.get("usesLiveInTest") for row in rows)
    setup["connectionsReady"] = not missing and not setup["usesLiveInTest"]
    setup["ready"] = graph_ready and setup["connectionsReady"]
    if missing:
        names = dict.fromkeys(row["integrationName"] or row["integrationId"] for row in missing)
        setup["summary"] = "Set up separate test-mode connections for " + ", ".join(names) + "."
    elif setup["usesLiveInTest"]:
        setup["summary"] = "Review live connections used in test mode before continuing."
    elif not graph_ready:
        setup["summary"] = "Fix graph validation failures before testing."
    else:
        setup["summary"] = "Graph and connection checks passed for test mode only."
    return setup


def _connection_report(api, agent_id, modes):
    graphs, live_triggers, connections = _connection_context(api, agent_id)
    notes = []
    rows = []
    for mode in modes:
        if not graphs[mode]:
            notes.append("The agent has no published version, so there are no live connections to check."
                         if mode == "live" else "The agent has no draft, so test mode has nothing to run.")
        rows += _graph_rows(agent_id, mode, graphs[mode], connections)
    status = _test_mode_status(api, agent_id)
    test_triggers = _list_triggers(api, agent_id, test=True) if status["testMode"] == "on" else []
    rows += _trigger_rows(agent_id, live_triggers, test_triggers, status["testMode"] == "on",
                          connections, [m for m in ("live", "test") if m in modes])
    if any(r["kind"] == "mcp_integration" for r in rows):
        notes.append("MCP integrations on LLM steps have no test connection yet; "
                     "test runs use their live connection and they are not counted as missing.")
    notes.append("Use separate test connections. Accounts used live are flagged across the agent.")
    _add_setup_links(api, rows)
    missing = [r for r in rows if r["missing"]]
    return {
        "agentId": agent_id,
        "liveGraphId": (graphs["live"] or {}).get("id"),
        "testGraphId": (graphs["test"] or {}).get("id"),
        "testMode": status,
        "missingCount": len(missing),
        "rows": rows,
        "notes": notes,
    }


def _modes(value):
    return ["live", "test"] if value in (None, "all") else [value]


def _authorization_target(api, agent_id, integration_id):
    """Pin the original test actions without saving credentials or browser state."""
    graphs, _, live_ids = _connection_sources(api, agent_id)
    return (*_authorization_snapshot(api, agent_id, integration_id, graphs), live_ids)


def _authorization_snapshot(api, agent_id, integration_id, graphs, *, binding=None):
    graph = graphs["test"]
    if not graph or graph.get("isActive") or graph["id"] == (graphs["live"] or {}).get("id"):
        raise BeamError("Could not verify the current draft.", code="validation_error")
    draft_id = graph["id"]
    rows = _graph_rows(agent_id, "test", graph, {})
    targets = [r for r in rows if r["integrationId"] == integration_id and r["kind"] != "mcp_integration"]
    if not targets:
        raise BeamError("This draft has no test actions for that integration.", code="validation_error")
    actions = []
    for row in targets:
        tool = _tool_in(graph, row["nodeId"], row.get("toolId"))
        if not row["nodeId"] or not tool:
            raise BeamError("Could not identify a draft action.", code="validation_error")
        actions.append({"nodeId": row["nodeId"], "toolId": row.get("toolId"),
                        "toolName": row["toolName"],
                        "function": tool.get("toolFunctionName") or (tool.get("originalTool") or {}).get("toolFunctionName"),
                        "requiresConsent": tool.get("requiresConsent"),
                        "liveId": tool.get("integrationProviderId"),
                        "testId": tool.get("testIntegrationProviderId")})
    if binding:
        node, tool, account = binding
        for action in actions:
            if (action["nodeId"], action["toolId"]) == (node, tool):
                action["testId"] = account
    actions.sort(key=lambda a: (a["nodeId"], a["toolId"] or ""))
    # A downstream approval (e.g. Slack posting) must also survive the handoff.
    approvals = sorted((n.get("id"), (n.get("toolConfiguration") or {}).get("requiresConsent"))
                       for n in graph["nodes"] if n.get("id"))
    approvals.extend(sorted((r["nodeId"], r["toolId"], r["requiresConsent"])
                            for r in rows if r.get("toolId")))
    context = [api.base, api.workspace_id, agent_id, draft_id, "test", integration_id, actions, approvals]
    setup_id = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    return setup_id, draft_id, actions


def _review_accounts(eligible, integration):
    choices = _candidates(eligible, integration)
    for choice in choices:
        raw = eligible[choice["id"]]["scopes"]
        # Only return an explicit list of scope names, never credential metadata.
        choice["scopes"] = (raw if isinstance(raw, list)
                            and all(isinstance(s, str) for s in raw) else None)
    return choices


def cmd_connections_authorize(api, args):
    """A bounded, read-only browser handoff. Only connection.set may bind a tool."""
    agent, integration = args.agent_id, args.integration_id
    if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", v) for v in (agent, integration)):
        raise BeamError("Use the exact agent and integration IDs.", code="validation_error")
    setup_id, draft_id, actions, live_ids = _authorization_target(api, agent, integration)
    expected = args.resume if args.resume is not None else getattr(args, "expected_setup_id", None)
    if expected is not None and expected != setup_id:
        raise BeamError("The workspace or draft actions changed. Start setup again.",
                        code="validation_error")
    url = _integration_url(api, integration)
    report = {"agentId": agent, "workspaceId": api.workspace_id, "graphId": draft_id,
              "mode": "test", "integrationId": integration, "setupId": setup_id,
              "setupUrl": url, "browserOpened": False}
    # One short poll window per invocation works with hosts that cap command time.
    deadline = time.monotonic() + (30 if args.resume else 0)
    while True:
        connections = _active_connections(api, for_authorization=True)
        eligible = {k: v for k, v in connections.items()
                    if k not in live_ids and v["integrationId"] == integration}
        if eligible or time.monotonic() >= deadline:
            break
        time.sleep(min(3, max(0, deadline - time.monotonic())))

    if args.resume:
        current, _, _, current_live = _authorization_target(api, agent, integration)
        if current != setup_id or live_ids != current_live:
            raise BeamError("The draft or live connections changed during setup. Check readiness again.",
                            code="validation_error")
    report["actions"] = [a for a in actions if a["testId"] not in eligible]
    if not report["actions"]:
        return {**report, "status": "already_bound", "nextStep": f"beam agent-builder readiness {agent}"}
    if eligible:
        choices = _review_accounts(eligible, integration)
        return {**report, "status": "review_account", "accounts": choices,
                "nextStep": "Confirm the account, permissions and draft actions before binding in test mode."}
    if not url:
        raise BeamError("No verified app URL. Open Integrations in the selected workspace.",
                        code="validation_error")
    if args.open and not args.resume and os.environ.get("BEAM_MANAGED_CONTEXT") != "1":
        key = os.environ.pop("BEAM_API_KEY", None)  # The browser would inherit it.
        try:
            report["browserOpened"] = bool(webbrowser.open(url, new=2))
        except (OSError, webbrowser.Error):
            pass  # The copyable link is also the fallback on a headless machine.
        finally:
            if key is not None:
                os.environ["BEAM_API_KEY"] = key
    return {**report, "status": "timed_out" if args.resume else "authorization_required",
            "nextStep": f"beam connections authorize {agent} {integration} --resume {setup_id}"}


def _setup_plan(api, agent):
    report = evaluate_agent_readiness(api, agent)
    first = _draft_setup(api, agent, report["graphId"], report["ready"], strict=True)
    groups = {}
    setup_ids = first.pop("setupIds", {})
    for row in first["missing"]:
        key = row["integrationId"]
        group = groups.setdefault(key, {"integrationId": key, "setupId": setup_ids[key], "name": row["integrationName"],
                                        "setupUrl": _integration_url(api, key), "actions": []})
        group["actions"].append({k: row[k] for k in ("nodeId", "toolId", "toolName") if k in row})
    result = {"agentId": agent, "workspaceId": api.workspace_id, "firstRun": first,
              "groups": list(groups.values()), "status": "blocked"}
    if not first["graphReady"]:
        first["summary"] = "Fix graph validation failures before setting up test connections."
        result["nextStep"] = f"beam agent-builder readiness {agent}"
    elif first["ready"]:
        result["status"] = "ready"
    elif groups:
        result["status"] = "review_required"
    return result


def _choose_test_account(report):
    """Prompts belong on stderr so stdout stays a single JSON document."""
    def ask(text):
        print(text, file=sys.stderr, end="", flush=True)
        return input().strip()

    for action in report["actions"]:
        name = action["toolName"] or action["function"] or action["nodeId"]
        target = action["nodeId"] + ("/" + action["toolId"] if action["toolId"] else "")
        label = ascii(name)
        if action["function"] and action["function"] != name:
            label += " / " + ascii(action["function"])
        print(f"  {label} ({ascii(target)})  requiresConsent={action['requiresConsent']!r}",
              file=sys.stderr)
    for i, account in enumerate(report["accounts"], 1):
        scopes = ascii(account["scopes"]) if account["scopes"] else "unknown, check access in Beam"
        print(f"  {i}. {ascii(account['name'] or 'Unnamed')} ({ascii(account['id'])})  Permissions: {scopes}",
              file=sys.stderr)
    if report["setupUrl"]:
        print("Need a different account? Cancel, connect it here and rerun setup:", report["setupUrl"], file=sys.stderr)
    choice = ask("Choose a test account by number, or press Enter to cancel: ")
    if choice not in {str(n) for n in range(1, len(report["accounts"]) + 1)}:
        return None
    account = report["accounts"][int(choice) - 1]
    if ask(f"Bind {ascii(account['id'])} to the listed draft actions in Test Mode? Type yes to confirm: ") == "yes":
        return account


def _bind_setup_group(api, report, account, updated):
    """Check the reviewed snapshot before each PATCH, allowing only our own prior edits."""
    agent, integration = report["agentId"], report["integrationId"]
    expected = report["setupId"]
    for action in report["actions"]:
        graphs, _, live_ids = _connection_sources(api, agent)
        current, _, _ = _authorization_snapshot(api, agent, integration, graphs)
        connections = _active_connections(api, for_authorization=True)
        eligible = {k: v for k, v in connections.items()
                    if k not in live_ids and v["integrationId"] == integration}
        if (current != expected or account not in _review_accounts(eligible, integration)
                or action["testId"] in eligible):
            raise BeamError("The draft or account changed. Review setup again.", code="validation_error")
        node, tool = action["nodeId"], action["toolId"]
        args = argparse.Namespace(agent_id=agent, node=node, tool=tool, mode="test", connection=account["id"])
        # Predict the next snapshot before the API can mutate the saved draft.
        expected = _authorization_snapshot(api, agent, integration, graphs,
                                           binding=(node, tool, account["id"]))[0]
        _set_tool_connection(api, args, graphs, eligible)
        updated.append({"nodeId": node, "toolId": tool, "connectionId": account["id"]})
    if _authorization_target(api, agent, integration)[0] != expected:
        raise BeamError("The draft changed while saving. Check actions and approvals.", code="validation_error")


def cmd_agent_setup(api, args):
    """Guide a local user through missing test connections only. Never run the draft."""
    agent = args.agent_id
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", agent):
        raise BeamError("Use the exact agent ID.", code="validation_error")
    plan = _setup_plan(api, agent)
    updated = []
    interactive = (not args.dry_run and os.environ.get("BEAM_MANAGED_CONTEXT") != "1"
                   and sys.stdin.isatty() and sys.stderr.isatty())
    if not interactive or plan["status"] != "review_required":
        return {**plan, "updated": updated}

    print(f"Test connections for draft {ascii(agent)} in workspace {ascii(api.workspace_id)}", file=sys.stderr)
    status = None
    try:
        for i, group in enumerate(plan["groups"], 1):
            integration = group["integrationId"]
            print(f"\n[{i}/{len(plan['groups'])}] {ascii(group['name'] or integration)} ({ascii(integration)})",
                  file=sys.stderr)
            request = argparse.Namespace(agent_id=agent, integration_id=integration, open=True,
                                         resume=None, expected_setup_id=group["setupId"])
            report = cmd_connections_authorize(api, request)
            if report["status"] == "authorization_required":
                print("Connect in Beam. Waiting up to 90 seconds.\n" + report["setupUrl"], file=sys.stderr)
                request.open, request.resume = False, report["setupId"]
                for _ in range(3):
                    report = cmd_connections_authorize(api, request)
                    if report["status"] != "timed_out":
                        break
            if report["status"] == "already_bound":
                continue
            if report["status"] != "review_account":
                status = report["status"]
                break
            account = _choose_test_account(report)
            if not account:
                status = "cancelled"
                break
            _bind_setup_group(api, report, account, updated)
    except (EOFError, KeyboardInterrupt):
        status = "cancelled"
    except BeamError as exc:
        exc.extra["updated"] = updated
        exc.next_step = f"Check saved connections with beam agent setup {agent} --dry-run before retrying."
        raise
    try:
        final = _setup_plan(api, agent)
    except BeamError as exc:
        exc.extra["updated"] = updated
        raise
    if (final["workspaceId"], final["firstRun"]["graphId"]) != (plan["workspaceId"], plan["firstRun"]["graphId"]):
        raise BeamError("Draft changed. Check setup again.", code="validation_error", extra={"updated": updated})
    if status:
        final.update(status=status, nextStep=f"beam agent setup {agent}")
    return {**final, "updated": updated}


def _slack_destination(tool):
    for param in tool.get("inputParams") or []:
        if param.get("paramName") not in ("channel", "channel_id", "channelId"):
            continue
        value = param.get("staticValue")
        if param.get("fillType") == "static" and isinstance(value, str):
            name = value.strip().lstrip("#")
            if re.fullmatch(r"[\w.-]{1,100}", name):
                return name
    return None


def _slack_visibility(api, agent, account_id, channel):
    """Beam's picker searches names by substring. Only accept one exact result."""
    params = {"integrationProviderId": account_id}
    by_id = bool(re.fullmatch(r"[CG][A-Z0-9]{3,}", channel))
    if not by_id:
        params["search"] = channel
    try:
        data = api.t_get(f"/agent-trigger/{agent}/integration/actions/GetSlackChannelMessages/channelId",
                         params=params)
    except BeamError:
        # A provider rejection can invalidate this connection. Do not retry.
        return "failed"
    rows = data.get("dropDownData") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("value"), str)
                                             and isinstance(r.get("label"), str) for r in rows):
        return "unknown"
    matches = {r["value"] for r in rows if r["value"] and
               (r["value"] == channel if by_id else r["label"].lstrip("#").casefold() == channel.casefold())}
    return "visible" if len(matches) == 1 else "unknown" if matches else "not_found"


def _slack_check(api, agent, tool, account, probe, cache):
    channel = _slack_destination(tool)
    visibility = "unchecked" if channel else "unknown"
    if probe and channel and account:
        key = (account["id"], channel)
        if account["id"] not in cache["failed"] and key not in cache["channels"]:
            outcome = _slack_visibility(api, agent, *key)
            if outcome == "failed":
                cache["failed"].add(account["id"])
            else:
                cache["channels"][key] = outcome
        visibility = cache["channels"].get(key, "unknown")
    scopes = (account or {}).get("scopes")
    known = isinstance(scopes, list) and bool(scopes) and all(isinstance(s, str) for s in scopes)
    write = "chat:write" in scopes if known else None
    # Channel picker results are not membership evidence. Even a visible channel
    # and chat:write together don't guarantee the bot can deliver a message.
    sender = next((p.get("staticValue") for p in tool.get("inputParams") or []
                   if p.get("paramName") == "sendAsBot" and p.get("fillType") == "static"), None)
    result = {"channel": channel, "visibility": visibility, "chatWrite": write,
              "sendAsBot": {"true": True, "false": False}.get(str(sender).lower()),
              "botMembership": "unverified", "canPost": False if write is False else None,
              "postingPermission": "missing_scope" if write is False else "unverified"}
    if not account:
        result["nextStep"] = "Connect a separate Slack test account first."
    elif write is False:
        result["nextStep"] = "Reconnect Slack with chat:write and select the new test account."
    elif not channel:
        result["nextStep"] = "Verify the resolved destination at the Slack approval step."
    elif visibility == "unchecked":
        result["nextStep"] = f"beam agent health {agent} --check-slack"
    elif visibility == "not_found":
        result["nextStep"] = "Check the exact channel, Slack workspace and app invitation."
    elif visibility == "unknown":
        result["nextStep"] = "Channel access is unverified. Recheck the connection and Slack app access."
    else:
        result["nextStep"] = "Verify the Slack app's membership and posting permissions in Slack."
    return result


def _health_action(api, agent, graph, row, connections, probe, cache):
    action = {key: row[key] for key in ("nodeId", "toolId", "toolName", "integrationId",
                                        "integrationName", "requiresConsent") if key in row}
    integration = row["integrationId"]
    action["setupUrl"] = _integration_url(api, integration)
    if row["kind"] == "mcp_integration":
        return {**action, "health": "unsupported",
                "nextStep": "This MCP action uses its live connection. Remove it from the test draft."}
    tool = _tool_in(graph, row["nodeId"], row.get("toolId"))
    function = tool.get("toolFunctionName") or (tool.get("originalTool") or {}).get("toolFunctionName")
    action["function"] = function
    account_id = tool.get("testIntegrationProviderId")
    account = connections.get(account_id)
    if not account_id:
        health = "missing"
    elif not account:
        health = "inactive"
    elif account["integrationId"] != integration:
        health = "wrong_integration"
    elif account["isLive"]:
        health = "shared_live"
    else:
        health = "active"
    action["health"] = health
    if health != "active":
        account = None
        action["nextStep"] = f"beam agent setup {agent}"
        if health == "inactive":
            action["reason"] = "The saved account is absent from Beam's active workspace connections."
    else:
        action["account"] = {"id": account_id, "name": account["name"]}
    identifier = (row["integrationName"] or "").lower()
    # Identify actions by function, never by a user-editable label.
    slack_read = function in {"SlackAction_SearchChannels", "SlackAction_GetChannelMessages",
                              "SlackAction_SearchMessages", "slack_v2-list-channels", "slack_v2-search-messages"}
    if not slack_read and (identifier in ("slack", "slack_v2", "slack-v2")
                           or (function or "").lower().startswith("slack")):
        action["slack"] = _slack_check(api, agent, tool, account, probe, cache)
        if row["requiresConsent"] is not True:
            action["approvalMissing"] = True
            action["nextStep"] = "Enable Consent required on this Slack step before testing."
    return action


def _agent_health(api, agent, *, probe=False):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", agent):
        raise BeamError("Use the exact agent ID.", code="validation_error")
    readiness = evaluate_agent_readiness(api, agent)
    graphs, _, connections = _connection_context(api, agent, strict=True)
    draft = graphs["test"]
    if (not draft or draft.get("isActive") or draft["id"] == (graphs["live"] or {}).get("id")
            or readiness.get("graphId") != draft["id"]):
        raise BeamError("Could not verify the current draft. Recheck readiness.", code="validation_error")
    rows = _test_rows(agent, draft, connections)
    cache = {"channels": {}, "failed": set()}
    actions = [_health_action(api, agent, draft, row, connections, probe, cache) for row in rows]
    for action in actions:
        if action.get("account", {}).get("id") in cache["failed"]:
            action.update(health="unverified", nextStep=f"Recheck accounts with beam agent health {agent}")
    issues = []
    if not readiness["ready"]:
        issues.append(f"Check draft validation with beam agent-builder readiness {agent}")
    if any(a["health"] == "unsupported" for a in actions):
        issues.append("MCP actions would use live connections.")
    if cache["failed"]:
        issues.append(f"Slack lookup failed. Recheck accounts with beam agent health {agent}")
    if any(a["health"] not in ("active", "unsupported", "unverified") for a in actions):
        issues.append(f"Repair test connections with beam agent setup {agent}")
    if any(a.get("approvalMissing") for a in actions):
        issues.append("Enable Consent required for Slack writes.")
    if any(a.get("slack", {}).get("canPost") is False for a in actions):
        issues.append("Check Slack write permissions before testing.")
    slack = any("slack" in a for a in actions)
    status = "blocked" if issues else "review_required" if slack else "ready"
    report = {"agentId": agent, "workspaceId": api.workspace_id, "graphId": draft["id"],
              "status": status, "actions": actions, "blockers": issues,
              "summary": "Account status comes from Beam. Active does not guarantee provider access."}
    if issues:
        report["nextStep"] = issues[0]
    elif slack:
        report["nextStep"] = "Review the Slack destination and verify app permissions before approving a test."
    else:
        report["nextStep"] = f"beam agent first-test {agent}"
    return report, draft


def cmd_agent_health(api, args):
    return _agent_health(api, args.agent_id, probe=args.check_slack)[0]


def cmd_agent_first_test(api, args):
    """Preview a single Test Mode task. Only a matching approval can start it."""
    agent = args.agent_id
    plan, draft = _agent_health(api, agent)
    session = _test_mode_status(api, agent)
    query = args.input
    if query is None:
        query = "Synthetic test for Example Co. Review the sample and summarize the next step."
        if any((a["integrationName"] or "").lower().startswith("hubspot") for a in plan["actions"]):
            query = ("Synthetic sales call for Example Co. The buyer requested a demo next week. "
                     "Summarize the call and flag any missing CRM identifiers.")
    if not query.strip():
        raise BeamError("Provide non-empty sample text.", code="validation_error")
    plan.update(input=query, testMode=session, runsRequested=1,
                warning="One test run can access real services and change data. Slack sends require separate approval.")
    if session["testMode"] != "on":
        plan["blockers"].append(f"After approval, start Test Mode with beam test-mode start {agent}")
    elif not session["runsRemaining"] or session["runsRemaining"] < 1:
        plan["blockers"].append("Check the Test Mode run budget before starting a task.")
    if plan["blockers"]:
        return {**plan, "status": "blocked", "nextStep": plan["blockers"][0]}

    scope = ["guided-first-test", api.base, plan, draft]
    token = _test_confirmation(api, scope, args.confirm, namespace="first-test")
    if token:
        if args.confirm is not None:
            raise BeamError("The approval expired, was used or no longer matches. Preview the test again.",
                            code="validation_error")
        return {**plan, "status": "approval_required", "confirmationToken": token,
                "nextStep": "Review the exact input, actions and accounts. After approval, repeat the same "
                            "command with --confirm <confirmationToken> within ten minutes."}

    # The approval is consumed before dispatch. Do not retry an ambiguous write.
    reconcile = f"Check beam tasks list --agent-id {agent} before retrying. Do not retry automatically."
    try:
        task = api.post("/agent-tasks", {"agentId": agent, "taskQuery": {"query": query}, "isTestTask": True})
    except (BeamError, OSError) as exc:
        raise BeamError("Could not verify submission. The test may already have started.",
                        code=getattr(exc, "code", "network_error"), next_step=reconcile, extra=getattr(exc, "extra", None)) from exc
    if not isinstance(task, dict) or not task.get("id"):
        raise BeamError("Could not verify task creation.", code="api_error", next_step=reconcile, extra={"outcome": "unknown"})
    return {"agentId": agent, "graphId": draft["id"], "status": "started", "taskId": task["id"],
            "taskStatus": task.get("status"), "nextStep": f"beam tasks get {task['id']}"}


def cmd_connections_summary(api, args):
    return _connection_report(api, args.agent_id, _modes(args.mode))


def cmd_connections_missing(api, args):
    report = _connection_report(api, args.agent_id, _modes(args.mode))
    report["rows"] = [r for r in report["rows"] if r["missing"]]
    if report["missingCount"]:
        raise BeamError(
            f"{report['missingCount']} connection(s) missing for agent {args.agent_id}.",
            code="connections_missing", extra=report,
            next_step="Run each row's nextStep: a connection command or the workspace setup link "
                      "when the workspace has no connection for that integration yet.")
    return report


def _find_node(graph, node_id):
    return next((n for n in (graph or {}).get("nodes") or [] if n.get("id") == node_id), None)


def _resolve_target(graphs, agent_id, mode, node_id, tool_id):
    graph = graphs[mode]
    if graph is None:
        raise BeamError(
            f"Agent {agent_id} has no {'published' if mode == 'live' else 'draft'} graph.",
            code="not_found",
            next_step="Live connections are read from the published graph and test connections from the draft.")
    node = _find_node(graph, node_id)
    if node is None:
        other = graphs["test" if mode == "live" else "live"]
        where = ("neither graph" if not _find_node(other, node_id)
                 else "the draft (test) graph" if mode == "live" else "the published (live) graph")
        raise BeamError(
            f"Node {node_id} is not in the {'published (live)' if mode == 'live' else 'draft (test)'} graph; "
            f"it is in {where}.",
            code="validation_error",
            next_step=f"Use node ids from `beam connections summary {agent_id} --mode {mode}`; "
                      "node ids differ between the draft and the published graph.")
    if tool_id:
        tool = next((t for t in node.get("agentGraphNodeTools") or [] if t.get("id") == tool_id), None)
        if tool is None:
            if any(m.get("id") == tool_id for m in node.get("agentGraphNodeMcpIntegrations") or []):
                raise BeamError("MCP integrations have no test connection yet, and their live "
                                "connection is not set through this command.", code="validation_error",
                                next_step=f"Open beam://agent.flow?agentId={agent_id} to change it.")
            raise BeamError(f"Tool {tool_id} is not attached to node {node_id}.", code="validation_error",
                            next_step=f"Use tool ids from `beam connections summary {agent_id}`.")
        tool_config = tool
    else:
        tool_config = node.get("toolConfiguration")
    if not isinstance(tool_config, dict) or not _tool_integration(tool_config)[0]:
        raise BeamError(f"Node {node_id} has no integration tool{' ' + tool_id if tool_id else ''} to connect.",
                        code="validation_error",
                        next_step=f"Pick a row from `beam connections summary {agent_id}`; LLM-step tools need --tool.")
    return graph, node, tool_config


def _check_connection(connections, connection_id, integration_id, agent_id, mode="test"):
    connection = connections.get(connection_id)
    if connection is None:
        raise BeamError(f"Connection {connection_id} is not an active connection in this workspace.",
                        code="validation_error",
                        next_step=f"List the choices with `beam connections options {agent_id} --node <nodeId>`.")
    if not integration_id or connection["integrationId"] != integration_id:
        raise BeamError(
            f"Connection {connection_id} ({connection['name']}) belongs to another integration.",
            code="validation_error",
            next_step=f"List the matching choices with `beam connections options {agent_id} --node <nodeId>`.")
    if mode == "test" and connection.get("isLive"):
        raise BeamError("This connection is used live. Choose a separate test connection.",
                        code="validation_error", next_step=f"beam connections summary {agent_id} --mode test")
    return connection


def cmd_connections_options(api, args):
    graphs, triggers, connections = _connection_context(api, args.agent_id)
    if args.trigger:
        trigger = next((t for t in triggers if t["id"] == args.trigger), None)
        if trigger is None or not _is_integration_trigger(trigger):
            raise BeamError(f"Trigger {args.trigger} is not an integration trigger of agent {args.agent_id}.",
                            code="validation_error")
        integration_id, integration_name = _trigger_integration(trigger)
        target = {"triggerId": args.trigger}
    else:
        if not args.node:
            raise BeamError("Pass --node <nodeId> (and --tool for an LLM-step tool) or --trigger <triggerId>.",
                            code="validation_error")
        mode = args.mode or "test"
        _, node, tool_config = _resolve_target(graphs, args.agent_id, mode, args.node, args.tool)
        integration_id, integration_name, _ = _tool_integration(tool_config)
        target = {"nodeId": args.node, "toolId": args.tool, "stepName": node.get("objective"), "mode": mode}
    candidates = _candidates(connections, integration_id)
    result = {"agentId": args.agent_id, **target, "integrationId": integration_id,
              "integrationName": integration_name, "candidates": candidates}
    mode = target.get("mode", "test")
    suggested = _suggest(candidates, mode)
    result["nextStep"] = (_integration_url(api, integration_id) if suggested is None
                          else _set_command(args.agent_id, mode, suggested, node_id=args.node,
                                            tool_id=args.tool, trigger_id=args.trigger))
    if not candidates:
        result["note"] = "The workspace has no active connection for this integration; add one in Beam first."
    elif suggested is None:
        result["note"] = ONLY_LIVE_NOTE
    return result


def _tool_in(graph, node_id, tool_id):
    node = _find_node(graph, node_id)
    if node is None:
        return None
    if tool_id:
        return next((t for t in node.get("agentGraphNodeTools") or [] if t.get("id") == tool_id), None)
    return node.get("toolConfiguration")


def _write_connection(api, agent_id, graph, node_id, tool_id, field, connection_id):
    current = _tool_in(graph, node_id, tool_id) or {}
    before = {"integrationProviderId": current.get("integrationProviderId"),
              "testIntegrationProviderId": current.get("testIntegrationProviderId")}
    body = {"mode": "live" if field == "integrationProviderId" else "test", "connectionId": connection_id}
    if tool_id:
        body["toolConfigurationId"] = tool_id
    api.patch_with_body(f"/agent-graphs/{agent_id}/nodes/{node_id}/connection", body)
    saved = _tool_in(_load_graph(api, agent_id, graph["id"]), node_id, tool_id) or {}
    after = {"integrationProviderId": saved.get("integrationProviderId"),
             "testIntegrationProviderId": saved.get("testIntegrationProviderId")}
    other = "testIntegrationProviderId" if field == "integrationProviderId" else "integrationProviderId"
    if after[field] != connection_id:
        raise BeamError("The connection did not persist; the re-read still shows the old value.",
                        code="internal_error", extra={"before": before, "after": after},
                        next_step=f"Re-run `beam connections summary {agent_id}` before retrying.")
    if before[other] and after[other] != before[other]:
        raise BeamError(f"Saving changed {other} from {before[other]} to {after[other]}; report this before "
                        "making further changes.", code="internal_error", extra={"before": before, "after": after})
    return before, after


def _mirror_live_to_draft(api, agent_id, live_node, live_tool, tool_id, connection_id):
    reverts = {"draftUpdated": False, "nextPublishReverts": True,
               "warning": "The draft still has the old live connection, so the next publish reverts this change; "
                          "set the same connection on the draft in Beam before publishing."}
    _, draft_id = _agent_graph_ids(api, agent_id)
    draft = _load_graph(api, agent_id, draft_id)
    if draft is None:
        return {"draftUpdated": False, "nextPublishReverts": False}
    custom_id = live_node.get("customId")
    matches = [n for n in draft.get("nodes") or [] if custom_id and n.get("customId") == custom_id]
    if len(matches) != 1:
        return reverts
    draft_node = matches[0]
    if tool_id:
        tools = [t for t in draft_node.get("agentGraphNodeTools") or []
                 if t.get("toolFunctionName") == live_tool.get("toolFunctionName")]
        if len(tools) != 1:
            return reverts
        target, draft_tool_id = tools[0], tools[0].get("id")
    else:
        target, draft_tool_id = draft_node.get("toolConfiguration") or {}, None
        if target.get("toolFunctionName") != live_tool.get("toolFunctionName"):
            return reverts
    result = {"draftUpdated": True, "draftGraphId": draft["id"], "draftNodeId": draft_node["id"],
              "nextPublishReverts": False}
    if target.get("integrationProviderId") == connection_id:
        return result
    try:
        _write_connection(api, agent_id, draft, draft_node["id"], draft_tool_id, "integrationProviderId",
                          connection_id)
    except BeamError as exc:
        if (exc.extra or {}).get("outcome") == "unknown":
            reverts.update(draftUpdated=None, nextPublishReverts=None, warning="It is unknown if the draft has the new connection. If not, the next publish reverts this change. "
                           f"Look with beam connections summary {agent_id} before you publish.")
        return {**reverts, "draftError": str(exc)}
    return result


def _set_tool_connection(api, args, graphs, connections):
    field = "integrationProviderId" if args.mode == "live" else "testIntegrationProviderId"
    graph, node, tool_config = _resolve_target(graphs, args.agent_id, args.mode, args.node, args.tool)
    integration_id, _, _ = _tool_integration(tool_config)
    connection = _check_connection(connections, args.connection, integration_id, args.agent_id, args.mode)
    if args.mode == "live" and not args.confirm_live:
        raise BeamError(
            f"This changes the published agent: live runs of step '{node.get('objective') or args.node}' will use "
            f"{connection['name']} ({connection['id']}) instead of {tool_config.get('integrationProviderId') or 'no connection'}, "
            "and the draft gets the same connection so the next publish keeps it.",
            code="confirmation_required",
            extra={"currentLiveConnection": tool_config.get("integrationProviderId")},
            next_step=_set_command(args.agent_id, "live", args.connection, node_id=args.node,
                                   tool_id=args.tool) + " --confirm-live")
    before, after = _write_connection(api, args.agent_id, graph, args.node, args.tool, field, args.connection)
    result = {"updated": True, "verified": True, "agentId": args.agent_id, "graphId": graph["id"],
              "nodeId": args.node, "toolId": args.tool, "mode": args.mode,
              "connection": {"id": connection["id"], "name": connection["name"]},
              "before": before, "after": after}
    if args.mode == "live":
        result.update(_mirror_live_to_draft(api, args.agent_id, node, tool_config, args.tool, args.connection))
    return result


def _restart_overrides(live_triggers, test_triggers, trigger_id, connection_id):
    overrides = []
    unmatched = list(test_triggers)
    for live in live_triggers:
        test = _match_test_trigger(live, unmatched)
        if test is None and live["id"] != trigger_id:
            continue
        if test is not None:
            unmatched.remove(test)
        override = {"triggerId": live["id"]}
        for key in ("integrationProviderId", "title", "prompt", "timezone", "onlyOnce",
                    "userDefinedFrequency", "userDefinedFrequencyValue", "userDefinedFrequencyDateTime"):
            if test is not None and test.get(key) is not None:
                override[key] = test[key]
        if live["id"] == trigger_id:
            override["integrationProviderId"] = connection_id
        overrides.append(override)
    return overrides, unmatched


def _require_test_connections(api, agent_id, draft, connections):
    unsafe = [r for r in _test_rows(agent_id, draft, connections) if r["missing"] or r["usesLiveInTest"]]
    if unsafe:
        _add_setup_links(api, unsafe)
        raise BeamError("Test mode needs separate test connections. No tasks or triggers were started.",
                        code="connections_missing", extra={"rows": unsafe},
                        next_step=f"beam connections summary {agent_id} --mode test")


def _set_trigger_connection(api, args, draft, live_triggers, connections):
    agent_id = args.agent_id
    if args.mode == "live":
        raise BeamError(
            "A trigger's live connection also drives its event subscription, which this command cannot "
            "re-create, so it is not changed from the CLI.", code="validation_error",
            next_step=f"Change it in Beam: beam://agent.flow?agentId={agent_id}")
    trigger = next((t for t in live_triggers if t["id"] == args.trigger), None)
    if trigger is None or not _is_integration_trigger(trigger):
        raise BeamError(f"Trigger {args.trigger} is not an integration trigger of agent {agent_id}.",
                        code="validation_error",
                        next_step=f"Use trigger ids from `beam connections summary {agent_id}`.")
    integration_id, _ = _trigger_integration(trigger)
    connection = _check_connection(connections, args.connection, integration_id, agent_id)
    status = _test_mode_status(api, agent_id)
    if status["testMode"] != "on":
        raise BeamError(
            "A trigger's test connection is set when test mode starts, and test mode is off.",
            code="test_mode_inactive", extra={"testMode": status},
            next_step=f"beam test-mode start {agent_id} --trigger-connection {args.trigger}={args.connection}")
    if not args.confirm_restart:
        raise BeamError(
            f"Changing a trigger's test connection restarts test mode: it stops the session and starts a new one "
            f"with the same {status['maxRuns']} runs, and runsUsed resets from {status['runsUsed']} to 0.",
            code="confirmation_required",
            extra={"testMode": status, "warning": "runsUsed resets to 0"},
            next_step=_set_command(agent_id, "test", args.connection, trigger_id=args.trigger) + " --confirm-restart")
    test_triggers = _list_triggers(api, agent_id, test=True)
    overrides, unmatched = _restart_overrides(live_triggers, test_triggers, args.trigger, args.connection)
    if unmatched:
        raise BeamError("Some test triggers could not be matched to a live trigger, so restarting would lose "
                        "them; nothing was changed.", code="validation_error",
                        extra={"unmatchedTestTriggers": [t["id"] for t in unmatched]},
                        next_step=f"Open beam://agent.flow?agentId={agent_id} to change the test trigger.")
    _require_test_connections(api, agent_id, draft, connections)
    by_id = {t["id"]: t for t in live_triggers}
    for override in overrides:
        live = by_id[override["triggerId"]]
        if _is_integration_trigger(live) or override.get("integrationProviderId"):
            _check_connection(connections, override.get("integrationProviderId"), _trigger_integration(live)[0], agent_id)
    api.t_delete(f"/agents/{agent_id}/test-mode/stop")
    body = {"maxTestRuns": status["maxRuns"], "testTriggerOverrides": overrides}
    try:
        api.t_post(f"/agents/{agent_id}/test-mode/start", body)
    except BeamError as exc:
        raise BeamError(f"Test mode was stopped, and starting it again failed: {exc}",
                        code=_translate_api_error(exc, agent_id).code, extra={**exc.extra, "restartBody": body},
                        next_step=f"See if it is on with `beam test-mode status {agent_id}`. If it is off, start it with "
                                  f"`beam test-mode start {agent_id}` and the same --trigger-connection values.") from exc
    after = _test_mode_status(api, agent_id)
    return {"updated": True, "restarted": True, "agentId": agent_id, "triggerId": args.trigger, "mode": "test",
            "connection": {"id": connection["id"], "name": connection["name"]},
            "runsUsedBefore": status["runsUsed"], "testMode": after, "triggerOverrides": overrides}


def cmd_connections_set(api, args):
    if bool(args.node) == bool(args.trigger):
        raise BeamError("Pass exactly one of --node <nodeId> or --trigger <triggerId>.", code="validation_error")
    if args.trigger and args.tool:
        raise BeamError("--tool applies to a node, not a trigger.", code="validation_error")
    if not args.connection:
        raise BeamError("--connection <connectionId> is required; it is the connection row id (providerId).",
                        code="validation_error")
    graphs, triggers, connections = _connection_context(api, args.agent_id)
    if args.trigger:
        return _set_trigger_connection(api, args, graphs["test"], triggers, connections)
    return _set_tool_connection(api, args, graphs, connections)


def _parse_pairs(values, flag):
    pairs = []
    for value in values or []:
        key, sep, connection = value.partition("=")
        if not sep or not key or not connection:
            raise BeamError(f"{flag} expects <id>=<connectionId>, got {value!r}.", code="validation_error")
        pairs.append((key.strip(), connection.strip()))
    return pairs


def cmd_test_mode_start(api, args):
    agent_id = args.agent_id
    if not MIN_TEST_RUNS <= args.max_runs <= MAX_TEST_RUNS:
        raise BeamError(f"--max-runs must be from {MIN_TEST_RUNS} to {MAX_TEST_RUNS}.", code="validation_error")
    status = _test_mode_status(api, agent_id)
    if status["testMode"] == "on":
        raise BeamError(f"Test mode is already on for agent {agent_id}; its options are set only at start.",
                        code="test_mode_active", extra={"testMode": status},
                        next_step=f"Stop it with `beam test-mode stop {agent_id}`, then start it again.")
    tool_pairs = _parse_pairs(args.tool_connection, "--tool-connection")
    trigger_pairs = _parse_pairs(args.trigger_connection, "--trigger-connection")
    tool_overrides = []
    if tool_pairs or trigger_pairs:
        graphs, triggers, connections = _connection_context(api, agent_id)
        graph = copy.deepcopy(graphs["test"])
        if graph is None:
            raise BeamError(f"Agent {agent_id} has no draft graph to test.", code="not_found")
    if tool_pairs:
        by_key = {node["id"] if kind == "step_tool" else tool.get("id"): tool
                  for node, tool, kind in _graph_tools(graph) if kind != "mcp_integration"}
        for key, connection_id in tool_pairs:
            tool_config = by_key.get(key)
            if not tool_config or not tool_config.get("id"):
                raise BeamError(f"{key} is not a draft step or LLM-step tool with an integration.",
                                code="validation_error",
                                next_step=f"Use node or tool ids from `beam connections summary {agent_id} --mode test`.")
            _check_connection(connections, connection_id, _tool_integration(tool_config)[0], agent_id)
            tool_config["testIntegrationProviderId"] = connection_id
            tool_overrides.append({"agentToolConfigurationId": tool_config["id"],
                                   "integrationProviderId": connection_id})
    trigger_overrides = []
    if trigger_pairs:
        live_triggers = {t["id"]: t for t in triggers}
        for trigger_id, connection_id in trigger_pairs:
            trigger = live_triggers.get(trigger_id)
            if trigger is None or not _is_integration_trigger(trigger):
                raise BeamError(f"{trigger_id} is not an integration trigger of agent {agent_id}.",
                                code="validation_error")
            _check_connection(connections, connection_id, _trigger_integration(trigger)[0], agent_id)
            trigger_overrides.append({"triggerId": trigger_id, "integrationProviderId": connection_id})
        _require_test_connections(api, agent_id, graph, connections)
    body = {"maxTestRuns": args.max_runs, "testTriggerOverrides": trigger_overrides}
    if tool_overrides:
        body["toolOverrides"] = tool_overrides
    api.t_post(f"/agents/{agent_id}/test-mode/start", body)
    after = _test_mode_status(api, agent_id)
    return {"started": True, "testMode": after, "toolOverrides": tool_overrides,
            "triggerOverrides": trigger_overrides, "warning": TEST_MODE_WARNING,
            "nextStep": f"beam connections missing {agent_id} --mode test"}


def cmd_test_mode_stop(api, args):
    before = _test_mode_status(api, args.agent_id)
    if before["testMode"] != "on":
        raise BeamError(f"Test mode is already off for agent {args.agent_id}; there is nothing to stop.",
                        code="test_mode_inactive", extra={"testMode": before},
                        next_step=f"Check it with `beam test-mode status {args.agent_id}`.")
    api.t_delete(f"/agents/{args.agent_id}/test-mode/stop")
    return {"stopped": True, "runsUsedBeforeStop": before["runsUsed"],
            "testMode": _test_mode_status(api, args.agent_id)}


def cmd_test_mode_status(api, args):
    return {"testMode": _test_mode_status(api, args.agent_id)}


def _test_inputs(args):
    inputs = list(args.input or [])
    if args.inputs_file:
        data = _read_json_file(args.inputs_file, "Inputs file")
        if not isinstance(data, list):
            raise BeamError("The inputs file must be a JSON array of strings or {\"query\": ...} objects.",
                            code="validation_error")
        for item in data:
            value = item.get("query") if isinstance(item, dict) else item
            if not isinstance(value, str) or not value.strip():
                raise BeamError("Every input must be a non-empty string.", code="validation_error")
            inputs.append(value)
    if not inputs:
        raise BeamError("Pass --input <text> (repeatable) or --inputs-file <file.json>.", code="validation_error")
    return inputs


def _require_runs_left(status, count, noun, next_step):
    if status["runsRemaining"] is not None and count > status["runsRemaining"]:
        raise BeamError(
            f"{count} {noun} but only {status['runsRemaining']} of {status['maxRuns']} test runs remain; "
            "nothing was started.", code="validation_error", extra={"testMode": status},
            next_step=next_step)


def _start_test_tasks(api, agent_id, task_queries, row, started_key, pending):
    graphs, _, connections = _connection_context(api, agent_id)
    _require_test_connections(api, agent_id, graphs["test"], connections)
    started = []
    for index, task_query in enumerate(task_queries):
        try:
            task = api.post("/agent-tasks", {"agentId": agent_id, "taskQuery": task_query,
                                             "isTestTask": True})
        except BeamError as exc:
            translated = _translate_api_error(exc, agent_id)
            lost = "outcome" in translated.extra
            translated.extra = {**translated.extra, started_key: started, "notStarted": pending[index + lost:], **({"unknown": pending[index]} if lost else {})}
            raise translated from exc
        if not isinstance(task, dict) or not task.get("id"):
            raise BeamError("Beam's answer has no task id, so it is unknown if this test run started. The agent may have no draft graph.",
                            code="api_error", extra={"outcome": "unknown", started_key: started, "unknown": pending[index], "notStarted": pending[index + 1:]},
                            next_step=f"Check the draft with `beam agents get {agent_id}`.")
        started.append(row(index, task))
    return started


def cmd_test_mode_run(api, args):
    agent_id = args.agent_id
    inputs = _test_inputs(args)
    status = _test_mode_status(api, agent_id)
    _require_test_mode_on(status)
    _require_runs_left(status, len(inputs), "inputs",
                       "Send fewer inputs, or stop and start test mode again with a higher --max-runs.")
    tasks = _start_test_tasks(
        api, agent_id, [{"query": text} for text in inputs],
        lambda index, task: {"id": task["id"], "input": inputs[index], "status": task.get("status"),
                             "customId": task.get("customId"), "url": task.get("taskUrl") or task.get("url")},
        "tasks", inputs)
    after = _test_mode_status(api, agent_id)
    return {"agentId": agent_id, "tasks": tasks, "runsUsed": after["runsUsed"],
            "runsRemaining": after["runsRemaining"], "maxRuns": after["maxRuns"],
            "testMode": after["testMode"], "warning": TEST_MODE_WARNING}


REPLAY_STRIPPED_KEYS = ("beamAgentOSTaskID", "beamAgentOSTaskId", "beamTaskId", "beamTaskTimestamp")


def _replay_task_ids(args):
    ids = list(args.task or [])
    if args.tasks_file:
        data = _read_json_file(args.tasks_file, "Tasks file")
        if not isinstance(data, list):
            raise BeamError("The tasks file must be a JSON array of task ids or {\"taskId\": ...} objects.",
                            code="validation_error")
        for item in data:
            ids.append((item.get("taskId") or item.get("id")) if isinstance(item, dict) else item)
    unique, seen = [], set()
    for value in ids:
        if not isinstance(value, str) or not value.strip():
            raise BeamError("Every task id must be a non-empty string.", code="validation_error")
        task_id = value.strip()
        if task_id.lower() not in seen:
            seen.add(task_id.lower())
            unique.append(task_id)
    if not unique:
        raise BeamError("Pass --task <taskId> (repeatable) or --tasks-file <file.json>.", code="validation_error")
    return unique


def _replay_query(stored):
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except json.JSONDecodeError:
            return None
    if not isinstance(stored, dict):
        return None
    return {key: value for key, value in stored.items() if key not in REPLAY_STRIPPED_KEYS}


def _replay_dataset(api, agent_id, task_ids):
    rows, left_out = [], []
    for task_id in task_ids:
        try:
            task = api.get(f"/agent-tasks/{task_id}")
        except BeamError as exc:
            if getattr(exc, "status", None) == 404:
                left_out.append({"taskId": task_id, "reason": "not found in this workspace"})
                continue
            if getattr(exc, "status", None) == 403:
                left_out.append({"taskId": task_id, "reason": "not accessible to your role"})
                continue
            if getattr(exc, "status", None) == 400:
                left_out.append({"taskId": task_id, "reason": "is not a valid task id"})
                continue
            raise _translate_api_error(exc, agent_id) from exc
        if not isinstance(task, dict) or not task.get("id"):
            left_out.append({"taskId": task_id, "reason": "not found in this workspace"})
            continue
        graph = task.get("agentGraph") if isinstance(task.get("agentGraph"), dict) else {}
        owner = graph.get("agentId")
        if not isinstance(owner, str) or owner.lower() != agent_id.lower():
            reason = f"belongs to agent {owner}, not {agent_id}" if owner else "its agent could not be read"
            left_out.append({"taskId": task_id, "reason": reason})
            continue
        stored = task.get("originalTaskQuery")
        if stored is None or (isinstance(stored, str) and not stored.strip()):
            left_out.append({"taskId": task_id, "reason": "has no stored input (originalTaskQuery)"})
            continue
        task_query = _replay_query(stored)
        if task_query is None:
            left_out.append({"taskId": task_id, "reason": "its stored input (originalTaskQuery) is not a JSON object"})
            continue
        if not task_query:
            left_out.append({"taskId": task_id, "reason": "its stored input is empty once the task ids are removed"})
            continue
        rows.append({"taskId": task_id, "taskQuery": task_query})
    return rows, left_out


def cmd_test_mode_replay(api, args):
    agent_id = args.agent_id
    task_ids = _replay_task_ids(args)
    if args.dry_run:
        rows, left_out = _replay_dataset(api, agent_id, task_ids)
        return {"agentId": agent_id, "dryRun": True, "dataset": rows, "leftOut": left_out,
                "runsNeeded": len(rows), "removedKeys": list(REPLAY_STRIPPED_KEYS),
                "nextStep": (f"beam test-mode replay {agent_id} "
                             + " ".join(f"--task {row['taskId']}" for row in rows)) if rows else None}
    status = _test_mode_status(api, agent_id)
    _require_test_mode_on(status)
    rows, left_out = _replay_dataset(api, agent_id, task_ids)
    if not rows:
        raise BeamError("None of the tasks can be replayed; nothing was started.", code="validation_error",
                        extra={"leftOut": left_out},
                        next_step=f"Pick tasks of agent {agent_id} that have a stored input; check them with `beam tasks get <taskId>`.")
    _require_runs_left(status, len(rows), "tasks to replay",
                       "Replay fewer tasks, or stop and start test mode again with a higher --max-runs.")
    source_ids = [row["taskId"] for row in rows]
    started = _start_test_tasks(
        api, agent_id, [row["taskQuery"] for row in rows],
        lambda index, task: {"sourceTaskId": source_ids[index], "taskId": task["id"], "status": task.get("status")},
        "started", source_ids)
    after = _test_mode_status(api, agent_id)
    return {"agentId": agent_id, "started": started, "leftOut": left_out, "runsUsed": after["runsUsed"],
            "runsRemaining": after["runsRemaining"], "maxRuns": after["maxRuns"],
            "testMode": after["testMode"], "warning": TEST_MODE_WARNING}


# ===========================================================================
# Small shared helpers for commands
# ===========================================================================

def _maybe_publish(api, args):
    """Publish the agent's current draft graph if --publish was given."""
    if not getattr(args, "publish", False):
        return None
    nodes_data = api.get(f"/agent-graphs/{args.agent_id}/nodes/lite")
    graph_id = nodes_data.get("graphId")
    if not graph_id:
        raise BeamError("Beam's answer has no draft to publish.", code="api_error")
    _publish(api, args.agent_id, graph_id)
    return graph_id


def _api_patch_with_body(self, path, body):
    return _http("PATCH", self.base + path,
                 self._headers_for(path), body=body)


Api.patch_with_body = _api_patch_with_body


# ===========================================================================
# CLI
# ===========================================================================

def build_parser():
    p = argparse.ArgumentParser(
        prog="beam.py",
        description="Beam Agent Builder CLI - build and deploy Beam AI agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="`beam` passes the credentials that `beam login` saved in env vars; "
               "BEAM_API_URL defaults to the public API. "
               "There is no .env file. Every command prints JSON to stdout; errors "
               "carry a 'code' and usually a 'next'. Do not merge stderr into stdout "
               "with 2>&1 before parsing.",
    )
    # A shortened or misspelt flag stops the command, instead of standing for a longer one.
    sub = p.add_subparsers(dest="command", metavar="<command>", parser_class=functools.partial(argparse.ArgumentParser, allow_abbrev=False))

    s = sub.add_parser("validate", help="Check that credentials reach the Beam API.")

    s = sub.add_parser("models", help="List the workspace's live model catalog: tokens, the "
                                       "default, credits per run. Read it before setting a model.")

    s = sub.add_parser("docs", help="Search the live Beam docs (llms.txt) and read a page. "
                                     "Needs no credentials.")
    s.add_argument("query", nargs="?", default="",
                   help="Words matched against page titles, URLs and descriptions.")
    s.add_argument("--page", help="Docs page URL (or path under the docs site) to read in full.")
    s.add_argument("--limit", type=int, default=8, help="Max matches to return (default 8).")
    s.add_argument("--max-chars", type=int, default=12000,
                   help="Max page characters to return (default 12000).")

    s = sub.add_parser("search-tools", help="Search integration tools by keyword.")
    s.add_argument("keyword")
    s.add_argument("--wait-only", action="store_true",
                   help="Only tools whose replies a condition_based wait node can await.")
    s.add_argument("--managed-only", action="store_true",
                   help="Drop prompt-only tools (custom_gpt_tool / gpt_tool); keep "
                        "every real beam_tool, including Beam built-ins like web "
                        "search. Use this for the common case.")

    s = sub.add_parser("search-agents", help="Search existing agents by name.")
    s.add_argument("keyword")

    s = sub.add_parser("get-nodes", help="List an agent's nodes (id + objective).")
    s.add_argument("agent_id")

    s = sub.add_parser("get-node", help="Get one or more nodes (params, edges, UUIDs).")
    s.add_argument("agent_id")
    s.add_argument("node_ids", nargs="+", metavar="node_id")
    s.add_argument("--full", action="store_true", help="Return raw node JSON.")

    s = sub.add_parser("get-graph", help="Get an agent's full graph.")
    s.add_argument("agent_id")
    s.add_argument("--full", action="store_true", help="Return raw graph JSON.")

    s = sub.add_parser("verify-links", help="Check every linked param is intact.")
    s.add_argument("agent_id")

    s = sub.add_parser("readiness", help="Evaluate required fields and publish readiness.")
    s.add_argument("agent_id")

    s = sub.add_parser("deploy",
                       help="Full deploy: create/update + attach + relink + verify + publish.")
    s.add_argument("spec_file")
    s.add_argument("--agent-id", help="Update this existing agent instead of creating.")
    s.add_argument("--publish", action="store_true",
                   help="Publish after deploy. Omit to leave a draft (default).")
    s.add_argument("--dry-run", action="store_true", help="Print the payload, no API call.")
    s.add_argument("--summary", action="store_true",
                   help="With --dry-run, print counts and node names instead of the "
                        "full payload (which runs to thousands of tokens).")

    s = sub.add_parser("create", help="Create/update an agent (no integration attach).")
    s.add_argument("spec_file")
    s.add_argument("--agent-id")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("publish", help="Publish a draft graph (makes the agent live).")
    s.add_argument("graph_id")
    s.add_argument("--agent-id", required=True,
                   help="Agent that owns the draft; required for the readiness gate.")

    s = sub.add_parser("attach-tool", help="Attach an integration tool to a node.")
    s.add_argument("agent_id")
    s.add_argument("graph_id")
    s.add_argument("node_id")
    s.add_argument("toolconfig_file")
    s.add_argument("--objective", default="")

    s = sub.add_parser("attach-mcp-tools",
                       help="Attach MCP tools to a node without replacing its tool configuration.")
    s.add_argument("agent_id")
    s.add_argument("node_id")
    s.add_argument("attachments_file",
                   help="JSON array: [{integrationId, integrationProviderId?, tools:[{toolId,isActive}]}].")

    s = sub.add_parser("update-node", help="Update a node from a full node-payload file.")
    s.add_argument("agent_id")
    s.add_argument("graph_id")
    s.add_argument("node_file")

    s = sub.add_parser("update-node-prompt", help="Update only a node's prompt.")
    s.add_argument("agent_id")
    s.add_argument("node_id")
    s.add_argument("prompt_file", help="Text/markdown file containing the new prompt.")
    s.add_argument("--publish", action="store_true")

    s = sub.add_parser("update-node-consent",
                       help="Set an integration node's requiresConsent setting.")
    s.add_argument("agent_id")
    s.add_argument("node_id")
    s.add_argument("requires_consent", choices=("true", "false"),
                   help="Whether task execution must request consent before this tool runs.")

    s = sub.add_parser("update-node-params", help="Update only a node's input/output params.")
    s.add_argument("agent_id")
    s.add_argument("node_id")
    s.add_argument("--input-params-file", help="JSON array of input params.")
    s.add_argument("--output-params-file", help="JSON array of output params.")
    s.add_argument("--publish", action="store_true")

    s = sub.add_parser("update-edge", help="Update an edge's condition.")
    s.add_argument("edge_id")
    s.add_argument("--agent-id", required=True,
                   help="Agent that owns the edge; used to run readiness after the update.")
    s.add_argument("--condition", help="New llm_based condition text ('' = unconditional).")
    s.add_argument("--condition-groups-file", help="JSON array for rule_based edges.")

    s = sub.add_parser("update-metadata", help="Update agent name/description/personality.")
    s.add_argument("agent_id")
    s.add_argument("--name")
    s.add_argument("--description")
    s.add_argument("--personality")
    s.add_argument("--restrictions")
    s.add_argument("--prompts-file", help="JSON array of example prompts.")
    s.add_argument("--publish", action="store_true")

    s = sub.add_parser("add-node", help="Add one node to an existing agent.")
    s.add_argument("agent_id")
    s.add_argument("node_file", help="JSON file with a single node spec.")
    s.add_argument("--source-node-id", help="Connect an edge FROM this node.")
    s.add_argument("--target-node-id", help="Connect an edge TO this node.")
    s.add_argument("--integration-file", help="Integration JSON to attach after adding.")
    s.add_argument("--publish", action="store_true")

    s = sub.add_parser("remove-node", help="Remove a node and rewire its edges.")
    s.add_argument("agent_id")
    s.add_argument("node_id")
    s.add_argument("--rewire-to", help="Point the removed node's parents at this node.")
    s.add_argument("--publish", action="store_true")

    s = sub.add_parser("trigger-actions", help="List trigger actions for an integration.")
    s.add_argument("integration", help="e.g. google-mail, slack, github, timer")

    s = sub.add_parser("create-trigger", help="Create a trigger from a JSON file.")
    s.add_argument("trigger_file")

    s = sub.add_parser("get-triggers", help="List an agent's triggers.")
    s.add_argument("agent_id")
    s.add_argument("entry_node_id")

    s = sub.add_parser("update-trigger", help="Update a trigger from a JSON file.")
    s.add_argument("trigger_id")
    s.add_argument("trigger_file")

    s = sub.add_parser("validate-trigger",
                       help="Validate a saved timer or integration trigger against Beam's runtime contract.")
    s.add_argument("agent_id")
    s.add_argument("entry_node_id")
    s.add_argument("--trigger-id")

    s = sub.add_parser("delete-trigger", help="Delete a trigger.")
    s.add_argument("trigger_id")

    s = sub.add_parser("toggle-trigger", help="Activate / deactivate a trigger.")
    s.add_argument("trigger_id")

    s = sub.add_parser("create-webhook", help="Create a webhook endpoint for an agent.")
    s.add_argument("agent_id")
    s.add_argument("--entry-node-id")

    s = sub.add_parser("get-webhook", help="Get an agent's webhook URL.")
    s.add_argument("agent_id")

    s = sub.add_parser("validate-webhook",
                       help="Validate a saved webhook endpoint and optional entry-node binding.")
    s.add_argument("agent_id")
    s.add_argument("--entry-node-id")

    s = sub.add_parser("delete-webhook", help="Delete an agent's webhook.")
    s.add_argument("agent_id")

    s = sub.add_parser(
        "test-node",
        help="Run a single graph node with explicit JSON params (smoke test before full deploy).",
    )
    s.add_argument("agent_id", help="Agent ID")
    s.add_argument("graph_id", help="Draft graph ID")
    s.add_argument("node_id", help="Node ID to test")
    s.add_argument("params", help='JSON object of input values, for example: {"message":"sample"}')

    s.add_argument("--confirm-live", metavar="TOKEN", help="Confirm this one test with the listed real accounts.")

    s = sub.add_parser("draft-test-check", help="Check the draft and task body from stdin before one draft test.")
    s.add_argument("agent_id")
    s.add_argument("--confirm-live", metavar="TOKEN")

    s = sub.add_parser("test-mode-start", help="Turn on test mode for an agent (runs its draft graph).")
    s.add_argument("agent_id")
    s.add_argument("--max-runs", type=int, default=DEFAULT_TEST_RUNS,
                   help=f"Test runs allowed in this session, {MIN_TEST_RUNS}-{MAX_TEST_RUNS} (default {DEFAULT_TEST_RUNS}).")
    s.add_argument("--trigger-connection", action="append", metavar="TRIGGER_ID=CONNECTION_ID",
                   help="Test connection for an integration trigger. Repeatable.")
    s.add_argument("--tool-connection", action="append", metavar="NODE_OR_TOOL_ID=CONNECTION_ID",
                   help="Test connection for a draft step (node id) or LLM-step tool (tool id). Repeatable.")

    s = sub.add_parser("test-mode-stop", help="Turn off test mode for an agent.")
    s.add_argument("agent_id")

    s = sub.add_parser("test-mode-status", help="Show test mode: on/off, runs used, runs remaining.")
    s.add_argument("agent_id")

    s = sub.add_parser("test-mode-run", help="Start test-mode runs (one per input) against the draft graph.")
    s.add_argument("agent_id")
    s.add_argument("--input", action="append", help="Task input. Repeatable.")
    s.add_argument("--inputs-file", help="JSON array of inputs (strings or {\"query\": ...}).")

    s = sub.add_parser("test-mode-replay", help="Replay past tasks of the agent as test-mode runs (one per task).")
    s.add_argument("agent_id")
    s.add_argument("--task", action="append", help="Past task id to replay. Repeatable.")
    s.add_argument("--tasks-file", help="JSON array of task ids (strings or {\"taskId\": ...}).")
    s.add_argument("--dry-run", action="store_true",
                   help="Show the replay inputs and the tasks left out; start nothing (test mode not needed).")

    for name, text in (("connections-summary", "List every live and test connection of an agent."),
                       ("connections-missing", "List only the missing connections; exits 10 when any are.")):
        s = sub.add_parser(name, help=text)
        s.add_argument("agent_id")
        s.add_argument("--mode", choices=["live", "test", "all"], default="all")

    s = sub.add_parser("agent-health", allow_abbrev=False, help="Check the draft's test accounts and Slack approval settings.")
    s.add_argument("agent_id")
    s.add_argument("--check-slack", action="store_true",
                   help="Look up Slack channels through test accounts. Beam may disconnect rejected credentials.")

    s = sub.add_parser("agent-first-test", allow_abbrev=False, help="Preview one test task or confirm a matching preview.")
    s.add_argument("agent_id")
    s.add_argument("--input", help="Sample query. Defaults to synthetic text.")
    s.add_argument("--confirm", metavar="TOKEN", help="Confirm the exact preview within ten minutes.")

    s = sub.add_parser("agent-setup", help="Guide draft test connection setup in a local terminal.")
    s.add_argument("agent_id")
    s.add_argument("--dry-run", action="store_true", help="Preview only. Never open a browser or change the draft.")

    s = sub.add_parser("connections-authorize", help="Connect an integration for the selected draft without writing.")
    s.add_argument("agent_id")
    s.add_argument("integration_id")
    opt = s.add_mutually_exclusive_group()
    opt.add_argument("--open", action="store_true", help="Open the workspace setup link in a local browser.")
    opt.add_argument("--resume", metavar="SETUP_ID", help="Wait up to 30 seconds for authorization on this draft.")

    s = sub.add_parser("connections-set", help="Set one live or test connection on a step, LLM-step tool or trigger.")
    s.add_argument("agent_id")
    s.add_argument("--node")
    s.add_argument("--tool")
    s.add_argument("--trigger")
    s.add_argument("--mode", choices=["live", "test"], required=True)
    s.add_argument("--connection", required=True, help="Connection row id (integrationProviderId).")
    s.add_argument("--confirm-restart", action="store_true",
                   help="Accept that a trigger's test connection restarts test mode and resets runsUsed to 0.")
    s.add_argument("--confirm-live", action="store_true",
                   help="Accept that --mode live changes the published agent (and the draft, so publish keeps it).")

    s = sub.add_parser("connections-options", help="List the connections that can fill one step, tool or trigger.")
    s.add_argument("agent_id")
    s.add_argument("--node")
    s.add_argument("--tool")
    s.add_argument("--trigger")
    s.add_argument("--mode", choices=["live", "test"])

    for name, command in sub.choices.items():
        if name in _CONFIRM or name in _MAY_CONFIRM or any(action.dest == "publish" for action in command._actions):
            command.add_argument("--confirm", nargs="?", metavar="ID", help="Repeat the id, after the user has said yes.")
    return p


def _test_confirmation(api, scope, supplied, *, namespace="test"):
    session = os.environ.get("BEAM_SESSION_ID")
    fingerprint = hashlib.sha256(json.dumps([session, scope], sort_keys=True).encode()).digest()
    if os.environ.get("BEAM_MANAGED_CONTEXT") == "1":
        if not session:
            raise BeamError("A managed test requires a session.", code="validation_error")

        def signed(timestamp):
            message = b"beam-draft-test:" + fingerprint + timestamp.encode()
            return timestamp + "." + hmac.new(api.api_key.encode(), message, "sha256").hexdigest()[:24]

        now = int(time.time())
        if supplied and re.fullmatch(r"[0-9]{10}\.[0-9a-f]{24}", supplied):
            timestamp = supplied[:10]
            if 0 <= now - int(timestamp) < 600 and hmac.compare_digest(supplied, signed(timestamp)):
                return None
        return signed(str(now))

    folder = Path(_config_dir()) / (namespace + "-confirmations")
    pending = folder / hashlib.sha256((session or str(os.getppid())).encode()).hexdigest()

    def digest(token):
        return hashlib.sha256(fingerprint + token.encode()).hexdigest()

    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            record = Path(work) / "confirmation"
            if supplied:
                try:
                    pending.replace(record)
                except FileNotFoundError:
                    pass
                else:
                    if 0 <= time.time() - record.stat().st_mtime < 600 and record.read_text() == digest(supplied):
                        return None
            token = uuid.uuid4().hex[:20]
            record.write_text(digest(token))
            record.chmod(0o600)
            record.replace(pending)
            return token
    except OSError as exc:
        raise BeamError("Could not verify the local test confirmation. No test was started.",
                        next_step="Check access to the Beam configuration directory.") from exc


def _check_draft_test(api, args, payload):
    _, draft_id = _agent_graph_ids(api, args.agent_id)
    if not draft_id or draft_id != getattr(args, "graph_id", draft_id):
        raise BeamError("The requested draft is no longer current.", code="validation_error")
    graph = _load_graph(api, args.agent_id, draft_id)
    if graph.get("isDraft") is False:
        raise BeamError("Could not verify the draft.", code="api_error")
    target = graph
    if getattr(args, "node_id", None):
        node = _find_node(graph, args.node_id)
        if node is None:
            raise BeamError("The requested step is missing from the draft.", code="validation_error")
        target = {"nodes": [node]}
    result = {"agentId": args.agent_id, "graphId": draft_id}
    supplied = getattr(args, "confirm_live", None)
    if not any(_graph_tools(target)):
        if supplied:
            raise BeamError("The draft no longer matches this confirmation.", code="validation_error")
        return result
    connections = _active_connections(api)
    actions = []
    for row in _graph_rows(args.agent_id, "live", target, connections):
        account = row["liveConnection"]
        if not account or connections.get(account["id"], {}).get("integrationId") != row["integrationId"]:
            raise BeamError(f"Could not verify the real account for step {row['stepName']}. No test was started.",
                            code="connections_missing", extra={**result, "nodeId": row["nodeId"],
                                                              "integrationId": row["integrationId"]},
                            next_step=_integration_url(api, row["integrationId"]) or
                            "Check the step's real account in the selected Beam workspace.")
        actions.append({k: row[k] for k in ("nodeId", "stepName", "kind", "toolId", "toolName", "integrationId",
                                           "integrationName", "liveConnection", "requiresConsent",
                                           "toolFunctionName", "tools") if k in row})
    scope = [api.base, api.workspace_id, args.agent_id, graph, actions, payload]
    token = _test_confirmation(api, scope, supplied)
    if token:
        raise BeamError("This test can use real accounts. It may read data, send messages or edit records.",
                        code="confirmation_required",
                        extra={**result, "actions": actions, "confirmationToken": token},
                        next_step="Review each step and account with the user. Recommend enabling Consent required "
                                  "for sends and edits. Only after explicit approval for this test, repeat the "
                                  "same command with --confirm-live <confirmationToken> within 10 minutes.")
    return result


def cmd_draft_test_check(api, args):
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise BeamError("Expected the draft task body on stdin.", code="validation_error") from exc
    if (not isinstance(payload, dict) or payload.get("agentId") != args.agent_id
            or payload.get("isDraftTask") is not True or not isinstance(payload.get("taskQuery"), dict)
            or not isinstance(payload["taskQuery"].get("query"), str) or not payload["taskQuery"]["query"]):
        raise BeamError("Expected a draft task for this agent with a query.", code="validation_error")
    return _check_draft_test(api, args, payload)


def cmd_test_node(api, args):
    """POST /agent-graphs/test-node using the documented graph-bound payload."""
    try:
        params = json.loads(args.params)
    except json.JSONDecodeError as exc:
        raise BeamError("test-node params must be a JSON object.", code="validation_error",
                        next_step='Pass JSON such as: {"message":"sample"}.') from exc
    if not isinstance(params, dict):
        raise BeamError("test-node params must be a JSON object.", code="validation_error",
                        next_step='Pass JSON such as: {"message":"sample"}.')
    payload = {
        "agentId": args.agent_id,
        "graphId": args.graph_id,
        "nodeId": args.node_id,
        "params": params,
    }
    _check_draft_test(api, args, payload)
    result = api.post("/agent-graphs/test-node", payload)
    return {"result": result}


COMMANDS = {
    "validate": cmd_validate,
    "search-tools": cmd_search_tools,
    "models": cmd_models,
    "docs": cmd_docs,
    "search-agents": cmd_search_agents,
    "get-nodes": cmd_get_nodes,
    "get-node": cmd_get_node,
    "get-graph": cmd_get_graph,
    "verify-links": cmd_verify_links,
    "readiness": cmd_readiness,
    "deploy": cmd_deploy,
    "create": cmd_create,
    "publish": cmd_publish,
    "attach-tool": cmd_attach_tool,
    "attach-mcp-tools": cmd_attach_mcp_tools,
    "update-node": cmd_update_node,
    "update-node-prompt": cmd_update_node_prompt,
    "update-node-consent": cmd_update_node_consent,
    "update-node-params": cmd_update_node_params,
    "update-edge": cmd_update_edge,
    "update-metadata": cmd_update_metadata,
    "add-node": cmd_add_node,
    "remove-node": cmd_remove_node,
    "trigger-actions": cmd_trigger_actions,
    "create-trigger": cmd_create_trigger,
    "get-triggers": cmd_get_triggers,
    "update-trigger": cmd_update_trigger,
    "validate-trigger": cmd_validate_trigger,
    "delete-trigger": cmd_delete_trigger,
    "toggle-trigger": cmd_toggle_trigger,
    "create-webhook": cmd_create_webhook,
    "get-webhook": cmd_get_webhook,
    "validate-webhook": cmd_validate_webhook,
    "delete-webhook": cmd_delete_webhook,
    "test-node": cmd_test_node,
    "draft-test-check": cmd_draft_test_check,
    "test-mode-start": _with_api_errors(cmd_test_mode_start),
    "test-mode-stop": _with_api_errors(cmd_test_mode_stop),
    "test-mode-status": _with_api_errors(cmd_test_mode_status),
    "test-mode-run": _with_api_errors(cmd_test_mode_run),
    "test-mode-replay": _with_api_errors(cmd_test_mode_replay),
    "connections-summary": _with_api_errors(cmd_connections_summary),
    "agent-health": cmd_agent_health,
    "agent-first-test": cmd_agent_first_test,
    "agent-setup": cmd_agent_setup,
    "connections-authorize": _with_api_errors(cmd_connections_authorize),
    "connections-missing": _with_api_errors(cmd_connections_missing),
    "connections-set": _with_api_errors(cmd_connections_set),
    "connections-options": _with_api_errors(cmd_connections_options),
}


# What each of these does, and the argument whose value --confirm has to repeat.
_CONFIRM = {
    "publish": ("graph_id", "Publishing makes this draft live"),
    "delete-trigger": ("trigger_id", "This deletes the trigger"),
    "update-trigger": ("trigger_id", "This changes when the agent starts runs by itself"),
    "create-webhook": ("agent_id", "This makes a URL. Anyone who has it can start runs of the agent"),
    "toggle-trigger": ("trigger_id", "This turns the trigger on or off. When on, the agent starts runs by itself"),
    "delete-webhook": ("agent_id", "This deletes the webhook. Its URL stops working"),
}


# These send the whole graph of an agent and ask right before that, when they know what it changes.
_WHOLE_GRAPH = ("deploy", "create", "add-node", "update-metadata", "remove-node")
_MAY_CONFIRM = (*_WHOLE_GRAPH, "create-trigger")


def _check_confirmed(args, api=None):
    if getattr(args, "dry_run", False) or args.command in _WHOLE_GRAPH and getattr(args, "agent_id", None):
        return
    if args.command in _CONFIRM:
        name, effect = _CONFIRM[args.command]
        expected = getattr(args, name)
    elif getattr(args, "publish", False):
        expected, effect = args.agent_id or "publish", "--publish makes the change live at once"
    else:
        return
    extra = {}
    if args.confirm != expected and api and getattr(args, "agent_id", None) and (args.command == "publish" or getattr(args, "publish", False)):
        extra["alsoLive"] = _draft_changes(api, args.agent_id)
        effect += ". " + _goes_live(extra["alsoLive"], args.command == "publish")
    _need_yes(args.confirm, expected, effect, extra)


def _how_to_check(command, agent_id, publishes, node_id=None):
    if "trigger" in command:
        return f"beam agent-builder get-triggers {agent_id or '<agentId>'} <entryNodeId>"
    if not agent_id:
        return "beam agents list"
    if command.startswith("test-mode") and command not in ("test-mode-run", "test-mode-replay"):
        return f"beam test-mode status {agent_id}"
    if command in ("test-mode-run", "test-mode-replay", "agent-first-test", "test-node"):
        return f"beam tasks list --agent-id {agent_id}"
    if command == "connections-set":
        return f"beam connections summary {agent_id}"
    if "webhook" in command:
        return f"beam agent-builder get-webhook {agent_id}"
    if publishes:
        return f"beam agents history {agent_id}"
    if node_id and command.startswith(("attach-", "update-node")):  # the graph doesn't show a step's approval
        return f"beam agent-builder get-node {agent_id} {node_id} --full"
    return f"beam agent-builder get-graph {agent_id}"


def _tell_what_was_done(payload, args):
    """Add to an error what this command changed before it. Then the way on is to look, and not to run the same command again.

    Only for an approval that is open it is the same command again, because that sends the tool and its approval together. What
    is said here has to be right whether the last change arrived or not. So it never names a command that turns an approval off."""
    unknown = payload.get("outcome") == "unknown"
    if not unknown and not _DONE["saved"]:
        return
    lost = (_DONE["lost"] or _DONE["sending"]) if unknown else None
    # null: nobody knows. false is only for what surely did not happen.
    payload["saved"] = _DONE["saved"] or None
    payload["published"] = None if _publishes(lost) else _DONE["published"]
    known = {name: getattr(args, field, None) for name, field in (("agentId", "agent_id"), ("graphId", "graph_id"), ("nodeId", "node_id"), ("triggerId", "trigger_id"))}
    for name, value in {**known, **_DONE["ids"]}.items():
        if isinstance(value, str) and value:
            payload.setdefault(name, value)
    if _DONE["saved"]:
        payload["error"] += f" What this command did before that is saved{' and live' if _DONE['published'] else ''}."
    agent, missing = payload.get("agentId"), list(_DONE["approvals"].values())
    if missing and not ("expectedConsent" in payload and [payload.get("nodeId")] == [one["nodeId"] for one in missing]):
        payload["approvals"] = missing
        for one in missing:
            if not one["toolSaved"]:
                payload["error"] += f" It isn't known if {json.dumps(one['step'], ensure_ascii=False)} has the new tool and its approval." if one["toolSaved"] is None else (
                    f" {json.dumps(one['step'], ensure_ascii=False)} doesn't have the new tool, and {'asks' if one['savedConsent'] else 'does not ask'} a person first now.")
                continue
            has = "and it isn't known if the draft has that" if one["savedConsent"] is None else f"but the draft has that {'on' if one['savedConsent'] else 'off'} now"
            payload["error"] += f" {_quoted([{'objective': one['step']}])} {'has' if one['expectedConsent'] else 'is not'} to ask a person first, {has}."
        if all(one["toolSaved"] and one["expectedConsent"] for one in missing):
            payload["next"] = "Don't publish before the approval is right. First set it, which also reads it back: " + ", then ".join(
                f"beam agent-builder update-node-consent {agent} {one['nodeId']} true" for one in missing)
        else:
            payload["next"] = "Don't publish before the approval is right. Look at what Beam has now: " + ", then ".join(
                f"beam agent-builder get-node {agent} {one['nodeId']} --full" for one in missing) + ". Then run the same command again: " + (
                "it adds nothing twice, and says what the step still needs" if args.command == "add-node" else "it sends the tool and the approval together")
        look = True
    else:
        look = not payload.get("next") or payload.get("code") in ("network_error", "auth_error", "api_error") and args.command not in ("agent-first-test", "connections-set")
        if look:
            payload["next"] = f"Look at what Beam has now, before anything else: {_how_to_check(args.command, agent, args.command == 'publish' or getattr(args, 'publish', False), payload.get('nodeId'))}"
    if look:
        if args.command in ("deploy", "create") and agent and not getattr(args, "agent_id", None):
            payload["next"] += f". The agent exists, so go on with it: --agent-id {agent}. The same command without it makes a second agent"


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help(sys.stderr)
        return 2

    handler = COMMANDS[args.command]
    try:
        _check_ids(args)
        # A new-agent `deploy --dry-run` builds purely locally and does not need
        # credentials.  An update dry-run (`--agent-id`) must first read the
        # current graph in order to merge and verify the proposed patch, so it
        # requires the normal authenticated client.
        offline = (args.command == "docs"
                   or (args.command == "deploy" and getattr(args, "dry_run", False)
                       and not getattr(args, "agent_id", None)))
        if offline:
            # A new-agent dry-run builds locally, but when credentials resolve it
            # still reads the workspace model catalog so the summary names the
            # real default instead of the offline fallback.
            api = Api("", "", DEFAULT_API_URL)
            if args.command != "docs":
                try:
                    api = Api(*resolve_creds())
                except BeamError:
                    pass
        else:
            api = Api(*resolve_creds())
        _check_confirmed(args, api)
        result = handler(api, args)
        if args.command in ("deploy", "create", "add-node"):
            result.update(_model_report())
        # A draft must surface its complete readiness state immediately after
        # every graph mutation. This does not prevent saving a draft—the
        # publish gate below does that—but it makes missing required fields
        # visible before a user attempts to run or publish it.
        graph_mutations = {
            "create", "deploy", "attach-tool", "attach-mcp-tools", "update-node", "update-node-prompt",
            "update-node-consent", "update-node-params", "update-edge",
            "update-metadata", "add-node", "remove-node",
        }
        if args.command in graph_mutations and not getattr(args, "dry_run", False):
            agent_id = result.get("agentId") or getattr(args, "agent_id", None)
            if agent_id:
                try:
                    result["readiness"] = _draft_readiness(api, agent_id)
                except BeamError as exc:  # the change itself is made
                    result["readiness"] = {"ready": False, "unverified": True, "error": str(exc), "next": f"beam agent-builder readiness {agent_id}"}
        print(json.dumps({"ok": True, "command": args.command, **result}, indent=2))
        return 0
    except BeamError as exc:
        payload = {"ok": False, "command": args.command,
                   "code": getattr(exc, "code", "internal_error"), "error": str(exc)}
        payload.update(getattr(exc, "extra", None) or {})
        if getattr(exc, "next_step", None):
            payload["next"] = exc.next_step
        _tell_what_was_done(payload, args)
        print(json.dumps(payload, indent=2))
        # stderr stays human; note that stdout carries the machine-readable copy,
        # so callers must not merge the streams with 2>&1 before parsing JSON.
        print(f"[beam.py] ERROR: {exc}", file=sys.stderr)
        if payload.get("next"):
            print(f"[beam.py] NEXT: {payload['next']}", file=sys.stderr)
        return EXIT_CODES.get(payload["code"], 1)
    except KeyboardInterrupt:
        payload = {"ok": False, "command": args.command, "error": "interrupted", **({"outcome": "unknown"} if _DONE["sending"] else {})}
        _tell_what_was_done(payload, args)
        print(json.dumps(payload))
        return 130
    except Exception as exc:  # noqa: BLE001 - surface unexpected errors as JSON too
        payload = {"ok": False, "command": args.command, "error": f"Unexpected {type(exc).__name__}: {exc}", **({"outcome": "unknown"} if _DONE["sending"] else {})}
        _tell_what_was_done(payload, args)
        print(json.dumps(payload, indent=2))
        print(f"[beam.py] UNEXPECTED ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
