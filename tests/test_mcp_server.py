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
import stat
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime, timezone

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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        "startedAt": _now_iso(),
        "processName": "",
        "projectName": bridge.project_name,
    }
    (instances / f"bridge-{os.getpid()}.json").write_text(json.dumps(handshake), encoding="utf-8")

    monkeypatch.delenv("SUPERVERTALER_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("SUPERVERTALER_TRADOS_INSTANCE", raising=False)
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_server, "cache_path", lambda: tmp_path / "cache" / "tools.json")
    # The fake handshake uses a real PID; never let tests call os.kill on it.
    monkeypatch.setattr(mcp_server, "_pid_alive", lambda inst: True)
    monkeypatch.setattr(mcp_server, "_TOOL_CACHE", {})
    monkeypatch.setattr(mcp_server, "_LAST_CACHE_TEXT", {})
    monkeypatch.setattr(mcp_server, "_LAST_LIVE_FETCH", {})
    monkeypatch.setattr(mcp_server, "_IDENTITY_CACHE", {})
    monkeypatch.setattr(mcp_server, "_MCP_TOOLS_CACHE", {})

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


def test_unknown_tool_is_a_jsonrpc_protocol_error(workbench, monkeypatch):
    sent = []
    monkeypatch.setattr(mcp_server, "send", sent.append)
    mcp_server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "nope", "arguments": {}},
    })
    assert sent[0]["error"]["code"] == -32602
    assert "Unknown tool" in sent[0]["error"]["message"]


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
        "pid": 424242,
        "startedAt": "2026-12-23T09:05:00Z",
        "processName": "",
        "projectName": "second-book",
    }
    (instances / "bridge-424242.json").write_text(json.dumps(second), encoding="utf-8")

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
        (instances / "bridge-424243.json").write_text(json.dumps({
            "port": bridge_b.port,
            "token": bridge_b.token,
            "pid": 424243,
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


def test_stdio_forces_utf8_even_with_cp1252_env():
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "Перевод"}, ensure_ascii=False
    ) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "modules.mcp_server"],
        input=payload, text=True, encoding="utf-8", capture_output=True,
        cwd=ROOT, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    message = json.loads(proc.stdout.splitlines()[0])
    assert message["error"]["code"] == -32601
    assert "Перевод" in message["error"]["message"]


def test_stdio_survives_lone_surrogate_in_request():
    # json.dumps emits "\ud800" for a lone surrogate; the response must not
    # crash the strict stdout encoder.
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "\ud800"}) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "modules.mcp_server"],
        input=payload.encode("utf-8"), capture_output=True,
        cwd=ROOT, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    message = json.loads(proc.stdout.decode("utf-8").splitlines()[0])
    assert message["error"]["code"] == -32601


def test_unknown_protocol_version_falls_back_to_default():
    assert mcp_server._negotiate_protocol_version("1999-01-01") == mcp_server.DEFAULT_PROTOCOL_VERSION
    assert mcp_server._negotiate_protocol_version("2024-11-05") == "2024-11-05"


def test_unknown_method_returns_jsonrpc_error(monkeypatch):
    sent = []
    monkeypatch.setattr(mcp_server, "send", sent.append)
    mcp_server.handle({"jsonrpc": "2.0", "id": 9, "method": "does/not/exist"})
    assert sent[0]["error"]["code"] == -32601


def test_malformed_params_returns_invalid_params(monkeypatch):
    sent = []
    monkeypatch.setattr(mcp_server, "send", sent.append)
    mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": "oops"})
    assert sent[0]["error"]["code"] == -32602


def test_windows_pid_probe_never_calls_os_kill(monkeypatch):
    monkeypatch.setattr(mcp_server.sys, "platform", "win32")
    monkeypatch.setattr(mcp_server, "_win_pid_exists", lambda pid: True)

    def _boom(*args):
        raise AssertionError("os.kill must never be used as a probe on Windows")

    monkeypatch.setattr(mcp_server.os, "kill", _boom)
    assert mcp_server._pid_exists(4242) is True


def test_posix_pid_probe_treats_permission_error_as_alive(monkeypatch):
    def _eperm(pid, sig):
        raise PermissionError("not yours")

    monkeypatch.setattr(mcp_server.sys, "platform", "linux")
    monkeypatch.setattr(mcp_server.os, "kill", _eperm)
    assert mcp_server._pid_exists(4242) is True


def test_pid_probe_rejects_out_of_range_pid(monkeypatch):
    def _boom(pid, sig):
        raise AssertionError("os.kill must not be called with an invalid PID")

    monkeypatch.setattr(mcp_server.sys, "platform", "linux")
    monkeypatch.setattr(mcp_server.os, "kill", _boom)
    assert mcp_server._pid_exists(0) is False
    assert mcp_server._pid_exists(-1) is False
    assert mcp_server._pid_exists(1 << 40) is False


def test_identity_rejects_pid_reused_after_handshake(monkeypatch):
    started = mcp_server._parse_started_at("2026-12-23T09:00:00Z")
    inst = mcp_server.BridgeInstance(
        port=1, token="t", pid=4242, started_at="2026-12-23T09:00:00Z",
    )
    monkeypatch.setattr(mcp_server, "_process_start_time", lambda pid: started + 3600)
    assert mcp_server._identity_matches(inst) is False
    monkeypatch.setattr(mcp_server, "_process_start_time", lambda pid: started - 3600)
    assert mcp_server._identity_matches(inst) is True


def test_process_name_mismatch_with_matching_start_time_is_alive(monkeypatch):
    started = mcp_server._parse_started_at("2026-12-23T09:00:00Z")
    inst = mcp_server.BridgeInstance(
        port=1, token="t", pid=4242,
        started_at="2026-12-23T09:00:00Z", process_name="python3",
    )
    monkeypatch.setattr(mcp_server, "_process_start_time", lambda pid: started - 10)
    assert mcp_server._identity_matches(inst) is True


def test_registry_is_fetched_once_per_bridge_process(workbench):
    bridge, _, _ = workbench
    mcp_server.mcp_tools()
    mcp_server.mcp_tools()
    mcp_server.call_tool("get_active_project", {})
    mcp_server.call_tool("get_active_project", {})
    registry_gets = [r for r in bridge.requests if r[1] == "/v1/tools"]
    assert len(registry_gets) == 1


def test_tools_list_offline_uses_disk_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERVERTALER_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("SUPERVERTALER_TRADOS_INSTANCE", raising=False)
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    cache = tmp_path / "cache" / "tools.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(REGISTRY), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "cache_path", lambda: cache)
    monkeypatch.setattr(mcp_server, "_TOOL_CACHE", {})
    monkeypatch.setattr(mcp_server, "_LAST_LIVE_FETCH", {})
    monkeypatch.setattr(mcp_server, "_MCP_TOOLS_CACHE", {})
    assert [t["name"] for t in mcp_server.mcp_tools()] == [
        "get_active_project", "check_numbers", "go_to_segment",
    ]


def test_unknown_tool_refresh_is_rate_limited(workbench):
    bridge, _, _ = workbench
    mcp_server.mcp_tools()
    for _ in range(3):
        with pytest.raises(mcp_server.UnknownTool):
            mcp_server.call_tool("does_not_exist", {})
    registry_gets = [r for r in bridge.requests if r[1] == "/v1/tools"]
    assert len(registry_gets) == 1


def test_transport_error_keeps_registry_cache(workbench, monkeypatch):
    bridge, _, _ = workbench
    mcp_server.mcp_tools()
    key = mcp_server._instance_key(mcp_server.resolve().chosen)
    original_http = mcp_server._http

    def failing_http(inst, method, path, body=None, timeout=None):
        if path.startswith("/v1/project"):
            raise mcp_server.BridgeUnavailable("bridge went away")
        if timeout is None:
            return original_http(inst, method, path, body)
        return original_http(inst, method, path, body, timeout)

    monkeypatch.setattr(mcp_server, "_http", failing_http)
    result = mcp_server.call_tool("get_active_project", {})
    assert "bridge went away" in _json_text(result)["error"]
    assert key in mcp_server._TOOL_CACHE


def test_live_instances_finds_data_root_with_glob_characters(tmp_path, monkeypatch):
    root = tmp_path / "Supervertaler [old]"
    instances = root / "workbench" / "runtime" / "instances"
    instances.mkdir(parents=True)
    handshake = {
        "port": 1234, "token": "t", "pid": 4242,
        "startedAt": _now_iso(), "processName": "", "projectName": "book",
    }
    (instances / "bridge-4242.json").write_text(json.dumps(handshake), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: root)
    monkeypatch.setattr(mcp_server, "_pid_alive", lambda inst: True)
    assert [i.pid for i in mcp_server.live_instances()] == [4242]


def test_live_instances_prunes_dead_handshakes(tmp_path, monkeypatch):
    instances = tmp_path / "workbench" / "runtime" / "instances"
    instances.mkdir(parents=True)
    for pid in (4242, 4243):
        (instances / f"bridge-{pid}.json").write_text(json.dumps({
            "port": 1234, "token": "t", "pid": pid,
            "startedAt": _now_iso(), "processName": "", "projectName": f"book-{pid}",
        }), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_server, "_pid_alive", lambda inst: inst.pid == 4242)
    assert [i.pid for i in mcp_server.live_instances()] == [4242]
    assert not (instances / "bridge-4243.json").exists()


def test_newest_compares_parsed_timestamps_and_falls_back_to_mtime():
    older_lexically_bigger = mcp_server.BridgeInstance(
        port=1, token="t", pid=1, started_at="2026-12-23T10:00:00+03:00",  # 07:00Z
    )
    newer_lexically_smaller = mcp_server.BridgeInstance(
        port=2, token="t", pid=2, started_at="2026-12-23T09:00:00+00:00",  # 09:00Z
    )
    assert mcp_server._newest([older_lexically_bigger, newer_lexically_smaller]).pid == 2

    older_no_ts = mcp_server.BridgeInstance(port=1, token="t", pid=1, started_mtime=100.0)
    newer_no_ts = mcp_server.BridgeInstance(port=2, token="t", pid=2, started_mtime=200.0)
    assert mcp_server._newest([older_no_ts, newer_no_ts]).pid == 2


@pytest.mark.parametrize("path", ["@127.0.0.1:8080/x", "//evil.example/x", "http://evil.example/x", "v1/tools"])
def test_bridge_path_must_stay_on_loopback(path):
    inst = mcp_server.BridgeInstance(port=53437, token="t", pid=1)
    with pytest.raises(mcp_server.BridgeUnavailable):
        mcp_server._bridge_url(inst, path)


def test_http_ignores_http_proxy(workbench, monkeypatch):
    bridge, _, _ = workbench
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    inst = mcp_server.BridgeInstance(port=bridge.port, token=bridge.token, pid=os.getpid())
    status, text = mcp_server._http(inst, "GET", "/v1/project")
    assert status == 200
    assert json.loads(text)["project"] == "angora-book"


def test_http_does_not_follow_redirects():
    received = []

    class Target(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()

    class Redirector(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirector = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
    threading.Thread(target=redirector.serve_forever, daemon=True).start()
    try:
        inst = mcp_server.BridgeInstance(
            port=redirector.server_address[1], token="SECRET", pid=1234,
        )
        status, _ = mcp_server._http(inst, "GET", "/v1/tools")
        assert status == 302
        assert received == []
    finally:
        redirector.shutdown()
        redirector.server_close()
        target.shutdown()
        target.server_close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_read_handshake_rejects_symlink_and_tightens_permissions(tmp_path):
    target = tmp_path / "real.json"
    target.write_text(json.dumps({
        "port": 1234, "token": "t", "pid": 4242,
        "startedAt": _now_iso(), "processName": "", "projectName": "book",
    }), encoding="utf-8")
    os.chmod(target, 0o644)

    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert mcp_server._read_handshake(link) is None

    inst = mcp_server._read_handshake(target)
    assert inst is not None
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize("filename", ["sidekick-bridge.json", "bridge.json"])
def test_live_instances_reads_shared_handshake_fallback(tmp_path, monkeypatch, filename):
    monkeypatch.delenv("SUPERVERTALER_BRIDGE_FILE", raising=False)
    monkeypatch.delenv("SUPERVERTALER_TRADOS_INSTANCE", raising=False)
    runtime = tmp_path / "workbench" / "runtime"
    runtime.mkdir(parents=True)
    path = runtime / filename
    path.write_text(json.dumps({
        "version": 1, "port": 12345, "token": "t", "pid": os.getpid(),
        "startedAt": _now_iso(),
    }), encoding="utf-8")
    os.chmod(path, 0o644)
    monkeypatch.setattr(mcp_server, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_server, "_pid_alive", lambda inst: True)
    monkeypatch.setattr(mcp_server, "_IDENTITY_CACHE", {})
    found = mcp_server.live_instances()
    assert [i.port for i in found] == [12345]
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_naive_started_at_is_treated_as_local():
    naive = "2026-12-23T10:00:00"
    expected = datetime.fromisoformat(naive).astimezone().timestamp()
    assert mcp_server._parse_started_at(naive) == pytest.approx(expected)


def test_read_handshake_rejects_out_of_range_port(tmp_path):
    path = tmp_path / "handshake.json"
    path.write_text(json.dumps({
        "port": 70000, "token": "t", "pid": 1234,
        "startedAt": _now_iso(),
    }), encoding="utf-8")
    assert mcp_server._read_handshake(path) is None


def test_send_maps_broken_pipe_to_client_disconnected(monkeypatch):
    class Broken:
        def write(self, text):
            raise BrokenPipeError()

        def flush(self):
            pass

    monkeypatch.setattr(mcp_server.sys, "stdout", Broken())
    with pytest.raises(mcp_server._ClientDisconnected):
        mcp_server.send({"jsonrpc": "2.0"})
