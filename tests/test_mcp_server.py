"""Tests for the cross-platform Workbench MCP server (modules/mcp_server.py).

The MCP server is a thin forwarder: it reads Workbench's live tool registry
from the local HTTP bridge and forwards each tool call.  These tests run a
fake bridge (plain ``http.server``) and exercise discovery, the tool
registry, query/body mapping, instance selection and the stdio JSON-RPC loop.
No PyQt6 and no running Workbench are needed.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.parse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from modules import mcp_server


REGISTRY = {
    "schemaVersion": 1,
    "tools": [
        {
            "name": "get_active_project",
            "description": "Get the active project.",
            "method": "GET",
            "path": "/v1/project",
            "access": "read",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "check_numbers",
            "description": "Run the number check.",
            "method": "GET",
            "path": "/v1/qa-check",
            "access": "read",
            "fixedQuery": {"type": "numbers"},
            "paramMap": {"segment": "segmentNumber"},
            "inputSchema": {
                "type": "object",
                "properties": {"segment": {"type": "integer"}},
            },
        },
        {
            "name": "go_to_segment",
            "description": "Move the cursor to a segment.",
            "method": "POST",
            "path": "/v1/go-to-segment",
            "access": "write",
            "fixedBody": {"source": "mcp"},
            "inputSchema": {
                "type": "object",
                "properties": {"number": {"type": "integer"}},
            },
        },
    ],
}


class FakeBridge:
    """A loopback HTTP server that imitates the Workbench bridge."""

    def __init__(self, project_name="angora-book", token="test-token"):
        self.token = token
        self.project_name = project_name
        self.requests = []
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorised(self):
                return self.headers.get("Authorization") == "Bearer " + bridge.token

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                bridge.requests.append(("GET", parsed.path, query, None))
                if not self._authorised():
                    return self._send(401, {"ok": False, "error": "unauthorised"})
                if parsed.path == "/v1/tools":
                    return self._send(200, REGISTRY)
                if parsed.path == "/v1/project":
                    return self._send(200, {"ok": True, "project": bridge.project_name})
                if parsed.path == "/v1/qa-check":
                    return self._send(200, {"ok": True, "query": query})
                return self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                body = json.loads(raw) if raw else None
                bridge.requests.append(("POST", parsed.path, None, body))
                if not self._authorised():
                    return self._send(401, {"ok": False, "error": "unauthorised"})
                if parsed.path == "/v1/go-to-segment":
                    return self._send(200, {"ok": True, "body": body})
                return self._send(404, {"ok": False, "error": "not found"})

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    """A temp data root with one live fake bridge and a redirect of the cache."""
    bridge = FakeBridge()
    instances = tmp_path / "workbench" / "runtime" / "instances"
    instances.mkdir(parents=True)
    handshake = {
        "port": bridge.port,
        "token": bridge.token,
        "pid": os.getpid(),
        "startedAt": "2026-12-23T09:00:00Z",
        "processName": "",
        "projectName": bridge.project_name,
    }
    (instances / f"bridge-{os.getpid()}.json").write_text(json.dumps(handshake), encoding="utf-8")

    monkeypatch.delenv("SUPERVERTALER_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("SUPERVERTALER_TRADOS_INSTANCE", raising=False)
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_server, "cache_path", lambda: tmp_path / "cache" / "tools.json")

    yield bridge, tmp_path, instances
    bridge.close()


def _json_text(result):
    return json.loads(result["content"][-1]["text"])


def test_tools_list_comes_from_bridge_with_instance_param(workbench):
    bridge, tmp_path, _ = workbench
    tools = mcp_server.mcp_tools()
    assert [t["name"] for t in tools] == [
        "get_active_project", "check_numbers", "go_to_segment",
    ]
    for tool in tools:
        assert "instance" in tool["inputSchema"]["properties"]
    # The registry is cached for the next start when Workbench is closed.
    assert json.loads((tmp_path / "cache" / "tools.json").read_text(encoding="utf-8"))["tools"]


def test_get_tool_maps_fixed_query_and_param_map(workbench):
    bridge, _, _ = workbench
    result = mcp_server.call_tool("check_numbers", {"segment": 7, "limit": 3})
    assert result["isError"] is False
    payload = _json_text(result)
    assert payload["ok"] is True
    assert payload["query"]["type"] == ["numbers"]
    assert payload["query"]["segmentNumber"] == ["7"]
    assert payload["query"]["limit"] == ["3"]


def test_post_tool_maps_fixed_body_and_labels_target(workbench):
    bridge, _, _ = workbench
    result = mcp_server.call_tool("go_to_segment", {"number": 5})
    payload = _json_text(result)
    assert payload["body"] == {"source": "mcp", "number": 5}
    assert payload["target"]["project"] == "angora-book"
    assert bridge.requests[-1][0] == "POST"
    assert bridge.requests[-1][1] == "/v1/go-to-segment"


def test_unknown_tool_is_an_error(workbench):
    result = mcp_server.call_tool("nope", {})
    assert result["isError"] is True
    assert "unknown tool" in _json_text(result)["error"]


def test_no_running_workbench_is_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERVERTALER_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("SUPERVERTALER_TRADOS_INSTANCE", raising=False)
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_server, "cache_path", lambda: tmp_path / "cache" / "tools.json")
    result = mcp_server.call_tool("get_active_project", {})
    assert result["isError"] is False
    assert "not running" in _json_text(result)["error"]


def test_ambiguous_instances_warn_on_read_and_refuse_write(workbench, monkeypatch):
    bridge, _, instances = workbench
    # Add a second handshake (another Workbench window).
    second = {
        "port": bridge.port,
        "token": bridge.token,
        "pid": os.getpid() + 1,
        "startedAt": "2026-12-23T09:05:00Z",
        "processName": "",
        "projectName": "second-book",
    }
    (instances / f"bridge-{os.getpid() + 1}.json").write_text(
        json.dumps(second), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "_pid_alive", lambda inst: True)

    read = mcp_server.call_tool("get_active_project", {})
    assert read["isError"] is False
    assert len(read["content"]) == 2
    assert "More than one Supervertaler Workbench" in read["content"][0]["text"]

    write = mcp_server.call_tool("go_to_segment", {"number": 1})
    payload = _json_text(write)
    assert payload["ok"] is False
    assert "Refusing to run" in payload["error"]
    assert {i["project"] for i in payload["instances"]} == {"angora-book", "second-book"}
    # No request reached the bridge for the refused write.
    assert all(req[1] != "/v1/go-to-segment" for req in bridge.requests)

    # Naming the instance makes the write unambiguous.
    write = mcp_server.call_tool("go_to_segment", {"number": 1, "instance": "angora"})
    assert _json_text(write)["ok"] is True


def test_per_call_instance_picks_matching_even_if_not_newest(workbench):
    bridge_a, tmp_path, instances = workbench
    bridge_b = FakeBridge(project_name="beta-book", token="token-b")
    try:
        (instances / f"bridge-{os.getpid() + 2}.json").write_text(json.dumps({
            "port": bridge_b.port,
            "token": bridge_b.token,
            "pid": os.getpid() + 2,
            "startedAt": "2026-12-23T10:00:00Z",
            "processName": "",
            "projectName": "beta-book",
        }), encoding="utf-8")
        # The newest instance is "beta-book"; ask explicitly for "angora-book".
        result = mcp_server.call_tool("get_active_project", {"instance": "angora"})
        payload = _json_text(result)
        assert payload["project"] == "angora-book"
        assert payload["target"]["pid"] == os.getpid()
        assert bridge_a.requests[-1][1] == "/v1/project"
        assert bridge_b.requests == []
    finally:
        bridge_b.close()


def test_stdio_jsonrpc_roundtrip(workbench):
    bridge, tmp_path, instances = workbench
    handshake = instances / f"bridge-{os.getpid()}.json"
    env = dict(os.environ)
    env["SUPERVERTALER_BRIDGE_FILE"] = str(handshake)
    env.pop("SUPERVERTALER_TRADOS_INSTANCE", None)

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "get_active_project", "arguments": {}}},
    ]
    stdin = "".join(json.dumps(r) + "\n" for r in requests)
    proc = subprocess.run(
        [sys.executable, "-m", "modules.mcp_server"],
        input=stdin, text=True, capture_output=True, cwd=ROOT, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    messages = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {m.get("id"): m for m in messages}

    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert by_id[1]["result"]["serverInfo"]["name"] == "supervertaler-workbench"
    assert [t["name"] for t in by_id[2]["result"]["tools"]] == [
        "get_active_project", "check_numbers", "go_to_segment",
    ]
    assert by_id[3]["result"] == {}
    assert json.loads(by_id[4]["result"]["content"][0]["text"])["project"] == "angora-book"
    assert "started" in proc.stderr


def test_unknown_protocol_version_falls_back_to_default():
    assert mcp_server._negotiate_protocol_version("1999-01-01") == mcp_server.DEFAULT_PROTOCOL_VERSION
    assert mcp_server._negotiate_protocol_version("2024-11-05") == "2024-11-05"


def test_unknown_method_returns_jsonrpc_error(monkeypatch):
    sent = []
    monkeypatch.setattr(mcp_server, "send", sent.append)
    mcp_server.handle({"jsonrpc": "2.0", "id": 9, "method": "does/not/exist"})
    assert sent[0]["error"]["code"] == -32601
