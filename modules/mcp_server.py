"""
Supervertaler Workbench MCP server (cross-platform, stdlib only)
==================================================================

A drop-in replacement for the Windows-only ``SupervertalerMcpServer.exe``
that ships inside ``Supervertaler-Workbench-MCP-Server.mcpb``.  That exe is
only a stdio MCP forwarder: it asks the Workbench HTTP bridge for its live
tool registry (``GET /v1/tools``) and forwards each tool call to the path
that registry names.  This module does the same in pure Python, so any MCP
client (Claude Desktop, ChatGPT Desktop, Hermes Agent, Cursor, ...) can drive
Supervertaler Workbench on Windows, macOS and Linux without a .NET runtime.

Where the Workbench side lives
--------------------------------
* ``modules/supervertaler_bridge_server.py`` -- Workbench's loopback HTTP
  server (random port, per-session bearer token, handshake JSON file).
* ``modules/bridge_tools.py`` -- the tool registry (``ROUTES``) and handlers.

How this server finds Workbench (same files as the official exe)
------------------------------------------------------------------
* data root: ``user_data_path`` from the shared config pointer
  ``%APPDATA%\\Supervertaler\\config.json`` (Windows),
  ``~/Library/Application Support/Supervertaler/config.json`` (macOS),
  ``$XDG_CONFIG_HOME/Supervertaler/config.json`` (Linux);
  fallback ``~/Supervertaler``.
* per-instance handshakes:
  ``<data root>/workbench/runtime/instances/bridge-<pid>.json``
  (fallback ``<data root>/workbench/runtime/bridge.json``).
* each handshake holds ``port``, ``token``, ``pid``, ``startedAt``,
  ``processName``, ``projectName``.

Environment overrides (kept for parity with the official exe):
* ``SUPERVERTALER_BRIDGE_FILE`` -- use this handshake JSON instead of scanning.
* ``SUPERVERTALER_TRADOS_INSTANCE`` -- default instance selector (part of the
  project name, or ``pid:<N>``).

Protocol: MCP over stdio, newline-delimited JSON-RPC 2.0.  Nothing is ever
printed to stdout except protocol messages; diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

SERVER_NAME = "supervertaler-workbench"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
HTTP_TIMEOUT_SECONDS = 300

INSTRUCTIONS = (
    "Read-only access to the project open in Supervertaler Workbench "
    "(a CAT tool for translation). Use these tools to read the project, "
    "its segments, termbases and translation memories, and to run QA checks. "
    "The assistant can move the Workbench cursor to a segment but cannot "
    "change text, statuses, terms or TMs. If Workbench is not running or no "
    "project is open, say so and ask the user to open one. Always cite "
    "segment numbers exactly as get_segments returns them."
)

WORKBENCH_NOT_RUNNING = (
    "Supervertaler Workbench is not running (no Supervertaler bridge found). "
    "Start Supervertaler Workbench and open a project. If it is running, it "
    "may be a version from before this connection existed: update Workbench."
)


# ── Logging (stderr only) ──────────────────────────────────────────────────

def log(message: str) -> None:
    """Write a diagnostic line to stderr (stdout is reserved for MCP)."""
    try:
        sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


# ── Path resolution ───────────────────────────────────────────────────────

def _config_pointer_path() -> Path:
    """The shared pointer file that stores the user's chosen data folder."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home())))
        return base / "Supervertaler" / "config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Supervertaler" / "config.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return xdg / "Supervertaler" / "config.json"


def user_data_root() -> Path:
    """Resolve the Supervertaler data folder (pointer file, else ~/Supervertaler)."""
    pointer = _config_pointer_path()
    if pointer.exists():
        try:
            data = json.loads(pointer.read_text(encoding="utf-8-sig"))
            configured = data.get("user_data_path")
            if isinstance(configured, str) and configured.strip():
                return Path(configured).expanduser()
        except Exception:
            pass
    return Path.home() / "Supervertaler"


def runtime_dir() -> Path:
    return user_data_root() / "workbench" / "runtime"


def instances_dir() -> Path:
    return runtime_dir() / "instances"


def cache_path() -> Path:
    """Where the last good tool registry is cached for offline tool listing."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    return base / "Supervertaler" / "mcp-tools-cache-workbench.json"


# ── Bridge instances ──────────────────────────────────────────────────────

@dataclass
class BridgeInstance:
    port: int
    token: str
    pid: int
    started_at: str = ""
    process_name: str = ""
    project_name: str = ""

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def label(self) -> str:
        if self.project_name:
            return f'Supervertaler Workbench (project "{self.project_name}", PID {self.pid})'
        return f"Supervertaler Workbench (no project open, PID {self.pid})"


def _read_handshake(path: str | Path) -> Optional[BridgeInstance]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        port = int(data.get("port") or 0)
        token = str(data.get("token") or "")
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    if port <= 0 or not token:
        return None
    return BridgeInstance(
        port=port,
        token=token,
        pid=pid,
        started_at=str(data.get("startedAt") or ""),
        process_name=str(data.get("processName") or ""),
        project_name=str(data.get("projectName") or ""),
    )


def _pid_alive(inst: BridgeInstance) -> bool:
    """Check the handshake still belongs to a running Workbench process."""
    if inst.pid <= 0:
        return False
    try:
        os.kill(inst.pid, 0)
    except OSError:
        return False

    if inst.process_name:
        try:
            if sys.platform == "win32":
                out = subprocess.check_output(
                    ["tasklist", "/FI", f"PID eq {inst.pid}", "/FO", "CSV", "/NH"],
                    stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", "replace")
                name = out.strip().strip('"').split('","')[0].strip().strip('"')
            else:
                out = subprocess.check_output(
                    ["ps", "-p", str(inst.pid), "-o", "comm="],
                    stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", "replace").strip()
                name = os.path.basename(out)
            if name and os.path.splitext(name)[0].lower() != inst.process_name.lower() \
                    and name.lower() != inst.process_name.lower():
                return False
        except Exception:
            pass  # unreadable name proves nothing; trust the PID
    return True


def live_instances() -> list[BridgeInstance]:
    """All running Workbench bridge instances (newest handshake files first)."""
    override = os.environ.get("SUPERVERTALER_BRIDGE_FILE")
    if override:
        inst = _read_handshake(override)
        return [inst] if inst and _pid_alive(inst) else []

    found: list[BridgeInstance] = []
    seen_pids: set[int] = set()
    for path in sorted(glob.glob(str(instances_dir() / "bridge-*.json"))):
        inst = _read_handshake(path)
        if inst is None or not _pid_alive(inst):
            continue
        if inst.pid in seen_pids:
            continue
        seen_pids.add(inst.pid)
        found.append(inst)

    if not found:
        shared = runtime_dir() / "bridge.json"
        if shared.exists():
            inst = _read_handshake(shared)
            if inst is not None and _pid_alive(inst):
                found.append(inst)
    return found


def matches(inst: BridgeInstance, selector: str) -> bool:
    """Does an instance selector (pid:<N> or part of the project name) match?"""
    selector = selector.strip()
    if selector.lower().startswith("pid:"):
        try:
            return int(selector[4:]) == inst.pid
        except ValueError:
            return False
    return bool(inst.project_name) and selector.lower() in inst.project_name.lower()


class BridgeUnavailable(Exception):
    """Workbench (or the requested instance) is not reachable."""


@dataclass
class BridgeSelection:
    chosen: BridgeInstance
    live: list[BridgeInstance]
    candidates: list[BridgeInstance]
    selector: Optional[str]

    @property
    def is_ambiguous(self) -> bool:
        return len(self.candidates) > 1

    @property
    def others(self) -> list[BridgeInstance]:
        return [i for i in self.candidates if i.pid != self.chosen.pid]


def _newest(instances: list[BridgeInstance]) -> BridgeInstance:
    return sorted(instances, key=lambda i: i.started_at or "", reverse=True)[0]


def resolve(call_instance: Optional[str] = None) -> BridgeSelection:
    """Pick the Workbench instance for a call, applying the env selector."""
    live = live_instances()
    if not live:
        raise BridgeUnavailable(WORKBENCH_NOT_RUNNING)

    selector = os.environ.get("SUPERVERTALER_TRADOS_INSTANCE") or None
    candidates = live
    if selector:
        candidates = [i for i in live if matches(i, selector)]
        if not candidates and call_instance:
            candidates = live
            selector = None
        if not candidates:
            raise BridgeUnavailable(
                f'No running Supervertaler Workbench matches the selected instance "{selector}". '
                f"Running now: {'; '.join(i.label for i in live)}. Either open that project, "
                "or pass part of one of these project names as 'instance'."
            )

    return BridgeSelection(_newest(candidates), live, candidates, selector)


# ── HTTP to the bridge ────────────────────────────────────────────────────

def _http(inst: BridgeInstance, method: str, path: str, body: Any = None) -> tuple[int, str]:
    url = inst.base_url + path
    data = None
    headers = {
        "Authorization": "Bearer " + inst.token,
        "Accept": "application/json",
        "X-Supervertaler-Exe-Protocol": "3",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return resp.getcode(), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return exc.code, text or json.dumps({"ok": False, "error": str(exc)})
    except urllib.error.URLError as exc:
        raise BridgeUnavailable(
            f"Could not reach Supervertaler Workbench ({exc.reason}). Is Workbench still running?"
        )


# ── Tool registry ────────────────────────────────────────────────────────

def _load_cache() -> list[dict[str, Any]]:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
        tools = data.get("tools") if isinstance(data, dict) else None
        return tools if isinstance(tools, list) else []
    except Exception:
        return []


def _save_cache(registry: dict[str, Any]) -> None:
    try:
        p = cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def load_tools(inst: Optional[BridgeInstance] = None) -> list[dict[str, Any]]:
    """Live registry from the bridge, else disk cache, else empty list."""
    try:
        if inst is None:
            inst = resolve().chosen
        status, text = _http(inst, "GET", "/v1/tools")
        if status == 200:
            registry = json.loads(text)
            tools = registry.get("tools") if isinstance(registry, dict) else None
            if isinstance(tools, list) and tools:
                _save_cache(registry)
                return tools
    except Exception as exc:
        log(f"could not load tools live: {exc}")

    return _load_cache()


def _scalar_to_string(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def build_query(tool: dict[str, Any], args: dict[str, Any]) -> str:
    """Turn tool arguments into the bridge's query string."""
    parts: list[tuple[str, str]] = []
    for key, value in (tool.get("fixedQuery") or {}).items():
        if value is not None:
            parts.append((key, _scalar_to_string(value) or ""))
    param_map = tool.get("paramMap") or {}
    for key, value in args.items():
        val = _scalar_to_string(value)
        if val is None:
            continue
        parts.append((param_map.get(key, key), val))
    if not parts:
        return ""
    return "?" + urllib.parse.urlencode(parts)


def build_body(tool: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Turn tool arguments into the JSON body for POST tools."""
    body: dict[str, Any] = {}
    for key, value in (tool.get("fixedBody") or {}).items():
        body[key] = value
    param_map = tool.get("paramMap") or {}
    for key, value in args.items():
        body[param_map.get(key, key)] = value
    return body


# ── MCP tool surface ─────────────────────────────────────────────────────

INSTANCE_PARAM = {
    "type": "string",
    "description": (
        "Which running Supervertaler Workbench this call is for, when more than "
        "one is open: part of its project name. The call is refused if no running "
        "Workbench matches. Optional: omit when only one Workbench is running."
    ),
}


def with_instance_param(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    schema = json.loads(json.dumps(schema))
    props = schema.setdefault("properties", {})
    if isinstance(props, dict) and "instance" not in props:
        props["instance"] = INSTANCE_PARAM
    return schema


def mcp_tools() -> list[dict[str, Any]]:
    tools = []
    for t in load_tools():
        name = t.get("name")
        if not name:
            continue
        tools.append({
            "name": name,
            "description": t.get("description") or "",
            "inputSchema": with_instance_param(
                t.get("inputSchema") or {"type": "object", "properties": {}}
            ),
        })
    return tools


def ambiguous_read_warning(sel: BridgeSelection) -> str:
    return (
        "\u26a0 More than one Supervertaler Workbench is running. This result is from %s. "
        "%s also running.\nTell the user which project this describes. To read another one, "
        "pass part of its project name as 'instance' on the call."
        % (sel.chosen.label, "; ".join(o.label for o in sel.others))
    )


def refuse_ambiguous_write(tool_name: str, sel: BridgeSelection) -> str:
    return json.dumps({
        "ok": False,
        "error": (
            "Refusing to run '%s': %d Supervertaler Workbenches are running and nothing "
            "says which one is meant. Ask the user which project they mean, then run this "
            "tool again with part of that project's name as 'instance'. Closing the other "
            "Workbench works too." % (tool_name, len(sel.candidates))
        ),
        "instances": [
            {"project": i.project_name, "pid": i.pid, "startedAt": i.started_at}
            for i in sel.candidates
        ],
        "note": "Read-only tools still work and report which instance answered.",
    })


def refuse_no_such_instance(tool_name: str, wanted: str, sel: BridgeSelection) -> str:
    return json.dumps({
        "ok": False,
        "error": (
            'Refusing to run \'%s\': this call says it is for "%s", but no running '
            "Supervertaler Workbench has a project whose name contains that. 'running' "
            "lists the ones there are; pass part of one of those project names as the "
            "instance." % (tool_name, wanted)
        ),
        "running": [i.project_name or "(no project open)" for i in sel.live],
    })


def label_target(text: str, inst: BridgeInstance) -> str:
    """Add a ``target`` field so write/multi-instance replies say which Workbench answered."""
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            obj["target"] = {
                "project": inst.project_name,
                "pid": inst.pid,
                "application": "Supervertaler Workbench",
            }
            return json.dumps(obj, ensure_ascii=False)
    except Exception:
        pass
    return text


def call_tool(name: str, arguments: Any) -> dict[str, Any]:
    """Run one MCP tool call against the selected Workbench instance."""
    arguments = dict(arguments or {})
    wanted = arguments.pop("instance", None)
    if not isinstance(wanted, str) or not wanted.strip():
        wanted = None
    else:
        wanted = wanted.strip()

    def text_result(text: str, is_error: bool = False) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    try:
        sel = resolve(wanted)
    except BridgeUnavailable as exc:
        return text_result(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))

    # Per-call instance: narrow down to the matching running Workbench.
    if wanted is not None:
        matching = [i for i in sel.live if matches(i, wanted)]
        if not matching:
            return text_result(refuse_no_such_instance(name, wanted, sel))
        sel = BridgeSelection(_newest(matching), sel.live, matching, wanted)

    tools = load_tools(sel.chosen)
    tool = next((t for t in tools if t.get("name") == name), None)
    if tool is None:
        return text_result(
            json.dumps({"ok": False, "error": f"unknown tool '{name}'"}, ensure_ascii=False),
            is_error=True,
        )

    access = (tool.get("access") or "write").lower()
    is_write = access != "read"
    if is_write and sel.is_ambiguous:
        return text_result(refuse_ambiguous_write(name, sel))

    method = (tool.get("method") or "GET").upper()
    path = tool.get("path") or ""
    try:
        if method == "POST":
            status, text = _http(sel.chosen, "POST", path, build_body(tool, arguments))
        else:
            status, text = _http(sel.chosen, "GET", path + build_query(tool, arguments))
    except BridgeUnavailable as exc:
        return text_result(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))

    if is_write or wanted is not None:
        text = label_target(text, sel.chosen)

    if sel.is_ambiguous:
        return {
            "content": [
                {"type": "text", "text": ambiguous_read_warning(sel)},
                {"type": "text", "text": text},
            ],
            "isError": False,
        }
    return text_result(text)


# ── JSON-RPC stdio loop ──────────────────────────────────────────────────

def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def send_result(req_id: Any, result: dict[str, Any]) -> None:
    send({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id: Any, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _negotiate_protocol_version(requested: Any) -> str:
    """Echo a supported protocol version; otherwise answer with ours."""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def handle(message: Any) -> None:
    """Handle one JSON-RPC message. Never raises for a bad request."""
    if not isinstance(message, dict):
        return
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}

    if req_id is None:
        # Notification (notifications/initialized, notifications/cancelled, ...)
        return

    if method == "initialize":
        send_result(req_id, {
            "protocolVersion": _negotiate_protocol_version(params.get("protocolVersion")),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        })
        return

    if method == "ping":
        send_result(req_id, {})
        return

    if method == "tools/list":
        send_result(req_id, {"tools": mcp_tools()})
        return

    if method == "tools/call":
        name = params.get("name") or ""
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        send_result(req_id, call_tool(name, arguments))
        return

    if method == "resources/list":
        send_result(req_id, {"resources": []})
        return

    if method == "prompts/list":
        send_result(req_id, {"prompts": []})
        return

    if method == "logging/setLevel":
        send_result(req_id, {})
        return

    send_error(req_id, -32601, f"Method not found: {method}")


def run_stdio() -> int:
    """Serve MCP over stdin/stdout until the client closes stdin."""
    log(f"started; data root = {user_data_root()}")
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception as exc:
                log(f"bad JSON from client: {exc}")
                continue
            try:
                handle(message)
            except Exception as exc:  # never die on one bad request
                log(f"handler error: {exc!r}")
                if isinstance(message, dict) and message.get("id") is not None:
                    send_error(message.get("id"), -32603, str(exc))
    except KeyboardInterrupt:
        pass
    log("stdin closed; exiting")
    return 0


def check() -> int:
    """Print a short diagnostic (bridge, project, tool count) and exit."""
    print(f"{SERVER_NAME} {SERVER_VERSION}")
    print(f"Data root: {user_data_root()}")
    try:
        sel = resolve()
    except BridgeUnavailable as exc:
        print(f"Bridge: not available - {exc}")
        return 1
    print(f"Bridge: {sel.chosen.base_url} - {sel.chosen.label}")
    tools = load_tools(sel.chosen)
    print(f"Tools: {len(tools)}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="supervertaler-mcp",
        description="MCP stdio server for Supervertaler Workbench (cross-platform).",
    )
    parser.add_argument("--version", action="version", version=f"{SERVER_NAME} {SERVER_VERSION}")
    parser.add_argument(
        "--check", action="store_true",
        help="print bridge/project/tool diagnostics and exit",
    )
    args = parser.parse_args(argv)
    if args.check:
        return check()
    return run_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
