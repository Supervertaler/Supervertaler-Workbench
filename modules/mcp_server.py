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
import http.client
import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SERVER_NAME = "supervertaler-workbench"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
HTTP_TIMEOUT_SECONDS = 300
# Registry/discovery requests are cheap and must not inherit the long tool timeout.
REGISTRY_TIMEOUT_SECONDS = 10
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_RESPONSE_CHUNK = 64 * 1024
# Slack between process start and handshake write (mirrors the C# client).
PROCESS_START_TOLERANCE_SECONDS = 30.0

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
    started_mtime: float = 0.0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def label(self) -> str:
        if self.project_name:
            return f'Supervertaler Workbench (project "{self.project_name}", PID {self.pid})'
        return f"Supervertaler Workbench (no project open, PID {self.pid})"


def _read_handshake(path: str | Path) -> Optional[BridgeInstance]:
    p = Path(path)
    try:
        st = p.lstat()
    except OSError:
        return None
    # Never follow symlinks: the handshake carries the bridge bearer token.
    if not stat.S_ISREG(st.st_mode):
        return None
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return None
    # Older Workbench versions wrote the token file with the default umask
    # (0644). Tighten it on read; the patched bridge writes 0600 directly.
    if os.name != "nt" and (st.st_mode & 0o077):
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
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
        started_mtime=st.st_mtime,
    )


def _parse_started_at(value: str) -> Optional[float]:
    """Parse Workbench's ISO-8601 startedAt into a UTC epoch timestamp."""
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _win_kernel32():
    """kernel32 with explicit 64-bit-safe prototypes (HANDLE is a pointer)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return ctypes, wintypes, kernel32


def _win_pid_exists(pid: int) -> bool:
    """Windows: OpenProcess probe.  Never calls os.kill (it would terminate)."""
    ctypes, _, kernel32 = _win_kernel32()
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        kernel32.CloseHandle(handle)
        return True
    # ERROR_ACCESS_DENIED means the process exists but belongs to someone else.
    return ctypes.get_last_error() == 5


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _win_pid_exists(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # EPERM: the process exists, just not ours
    except OSError:
        return False
    return True


def _parse_elapsed(text: str) -> Optional[int]:
    """Parse ``ps -o etime=`` (``MM:SS``, ``HH:MM:SS``, ``D-HH:MM:SS``)."""
    text = (text or "").strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        day_text, text = text.split("-", 1)
        days = int(day_text)
    parts = [int(part) for part in text.split(":")]
    if len(parts) == 2:
        hours, minutes, seconds = 0, parts[0], parts[1]
    elif len(parts) == 3:
        hours, minutes, seconds = parts
    else:
        return None
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _process_start_time(pid: int) -> Optional[float]:
    """Return the process creation time as a UTC epoch, or None if unknown."""
    try:
        if sys.platform == "win32":
            ctypes, wintypes, kernel32 = _win_kernel32()
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel_time = wintypes.FILETIME()
                user_time = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle, ctypes.byref(creation), ctypes.byref(exit_time),
                    ctypes.byref(kernel_time), ctypes.byref(user_time),
                ):
                    return None
                filetime = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                return (filetime - 116444736000000000) / 10_000_000
            finally:
                kernel32.CloseHandle(handle)
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "etime="],
            stderr=subprocess.DEVNULL, timeout=5,
            env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        ).decode("utf-8", "replace").strip()
        elapsed = _parse_elapsed(out)
        return None if elapsed is None else time.time() - elapsed
    except Exception:
        return None


def _process_name(pid: int) -> str:
    try:
        if sys.platform == "win32":
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", "replace")
            return out.strip().strip('"').split('","')[0].strip().strip('"')
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "comm="],
            stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", "replace").strip()
        return os.path.basename(out)
    except Exception:
        return ""


def _normalise_process_name(name: str) -> str:
    name = os.path.basename((name or "").strip().strip('"')).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _identity_matches(inst: BridgeInstance) -> bool:
    """PID-reuse guard, using process start time first (cross-platform safe)."""
    proc_start = _process_start_time(inst.pid)
    handshake_start = _parse_started_at(inst.started_at)
    if proc_start is not None and handshake_start is not None:
        return proc_start <= handshake_start + PROCESS_START_TOLERANCE_SECONDS

    # No usable start time: compare names only as a diagnostic.  A mismatch
    # must not hide a live Workbench (e.g. Homebrew's "Python" vs "python3").
    if inst.process_name:
        actual = _normalise_process_name(_process_name(inst.pid))
        expected = _normalise_process_name(inst.process_name)
        if actual and expected and actual != expected and not (
            actual.startswith(expected) or expected.startswith(actual)
        ):
            log(f"process name mismatch for PID {inst.pid}: "
                f"expected '{inst.process_name}', got '{actual}'")
    return True


# Cache process identity checks per bridge process: ps/tasklist is spawned at
# most once per Workbench session, not on every tool call.
_IDENTITY_CACHE: dict[tuple[int, str, str], bool] = {}


def _pid_alive(inst: BridgeInstance) -> bool:
    """Check the handshake still belongs to a running Workbench process."""
    if inst.pid <= 0:
        return False
    if not _pid_exists(inst.pid):
        return False
    key = (inst.pid, inst.started_at, inst.process_name)
    cached = _IDENTITY_CACHE.get(key)
    if cached is not None:
        return cached
    alive = _identity_matches(inst)
    _IDENTITY_CACHE[key] = alive
    if not alive:
        log(f"ignoring handshake for PID {inst.pid}: "
            "process started after the handshake (PID reused)")
    return alive


def live_instances() -> list[BridgeInstance]:
    """All running Workbench bridge instances (newest handshake files first)."""
    override = os.environ.get("SUPERVERTALER_BRIDGE_FILE")
    if override:
        inst = _read_handshake(override)
        return [inst] if inst and _pid_alive(inst) else []

    found: list[BridgeInstance] = []
    seen_pids: set[int] = set()
    for path in sorted(instances_dir().glob("bridge-*.json")):
        inst = _read_handshake(path)
        if inst is None or not _pid_alive(inst):
            # Dead handshakes are pruned so the folder does not grow forever.
            try:
                path.unlink()
            except OSError:
                pass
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
    def sort_key(inst: BridgeInstance) -> tuple[float, int]:
        timestamp = _parse_started_at(inst.started_at)
        if timestamp is None:
            timestamp = inst.started_mtime
        return (timestamp, inst.pid)

    return max(instances, key=sort_key)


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

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the request carries the bridge bearer token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Loopback only: ignore http_proxy/https_proxy and never forward the token.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _bridge_url(inst: BridgeInstance, path: str) -> str:
    """Build the URL and reject registry paths that leave the loopback bridge."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise BridgeUnavailable("Supervertaler Workbench returned an invalid tool path.")
    url = inst.base_url + path
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port != inst.port:
        raise BridgeUnavailable(
            "Supervertaler Workbench returned a tool path outside the local bridge."
        )
    return url


def _read_body(resp: Any, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(MAX_RESPONSE_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise BridgeUnavailable(
                "The response from Supervertaler Workbench is larger than expected."
            )
        chunks.append(chunk)
        if time.monotonic() > deadline:
            raise BridgeUnavailable(
                "Timed out reading the response from Supervertaler Workbench."
            )
    return b"".join(chunks).decode("utf-8", "replace")


def _http(
    inst: BridgeInstance,
    method: str,
    path: str,
    body: Any = None,
    timeout: Optional[float] = None,
) -> tuple[int, str]:
    timeout = HTTP_TIMEOUT_SECONDS if timeout is None else timeout
    url = _bridge_url(inst, path)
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
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.getcode(), _read_body(resp, timeout)
    except urllib.error.HTTPError as exc:
        try:
            text = _read_body(exc, timeout)
        except Exception:
            text = ""
        return exc.code, text or json.dumps({"ok": False, "error": str(exc)})
    except BridgeUnavailable:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise BridgeUnavailable(
            f"Could not reach Supervertaler Workbench ({reason}). Is Workbench still running?"
        )


# ── Tool registry ────────────────────────────────────────────────────────

# One live registry per bridge process (PID + session + port + name).
_TOOL_CACHE: dict[tuple[int, str, int, str], list[dict[str, Any]]] = {}
# Last text written to each cache path, so unchanged registries are not rewritten.
_LAST_CACHE_TEXT: dict[str, str] = {}


def _instance_key(inst: BridgeInstance) -> tuple[int, str, int, str]:
    return (inst.pid, inst.started_at, inst.port, inst.process_name)


def _load_cache() -> list[dict[str, Any]]:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except Exception as exc:
        log(f"could not read tool cache: {exc}")
        return []
    tools = data.get("tools") if isinstance(data, dict) else None
    if not isinstance(tools, list):
        return []
    return [t for t in tools if isinstance(t, dict)]


def _save_cache(registry: dict[str, Any]) -> None:
    try:
        text = json.dumps(registry, ensure_ascii=False)
        p = cache_path()
        key = str(p)
        if _LAST_CACHE_TEXT.get(key) == text:
            return
        try:
            if p.exists() and p.read_text(encoding="utf-8") == text:
                _LAST_CACHE_TEXT[key] = text
                return
        except OSError:
            pass
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, p)
        _LAST_CACHE_TEXT[key] = text
    except Exception as exc:
        log(f"could not save tool cache: {exc}")


def load_tools(
    inst: Optional[BridgeInstance] = None,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """Live registry from the bridge (cached per bridge process), else disk cache."""
    if inst is None:
        inst = resolve().chosen
    key = _instance_key(inst)
    if not refresh:
        cached = _TOOL_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        status, text = _http(
            inst, "GET", "/v1/tools", timeout=REGISTRY_TIMEOUT_SECONDS
        )
        if status == 200:
            registry = json.loads(text)
            tools = registry.get("tools") if isinstance(registry, dict) else None
            if isinstance(tools, list):
                tools = [t for t in tools if isinstance(t, dict)]
                if tools:
                    _TOOL_CACHE[key] = tools
                    _save_cache(registry)
                    return tools
    except Exception as exc:
        log(f"could not load tools live: {exc}")

    cached = _TOOL_CACHE.get(key)
    if cached is not None:
        return cached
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


class UnknownTool(Exception):
    """The registry does not name this tool (an MCP protocol error, -32602)."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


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
        # Registry may have changed while Workbench stayed up: refresh once.
        tools = load_tools(sel.chosen, refresh=True)
        tool = next((t for t in tools if t.get("name") == name), None)
    if tool is None:
        raise UnknownTool(name)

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
        _TOOL_CACHE.pop(_instance_key(sel.chosen), None)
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

class _ClientDisconnected(Exception):
    """The MCP client closed its end of the stdio pipe."""


def _configure_stdio() -> None:
    """Force UTF-8 and LF framing on stdio (Windows pipes default to ANSI)."""
    settings = (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        (sys.stdout, {"encoding": "utf-8", "errors": "strict", "newline": "\n"}),
        (sys.stderr, {"encoding": "utf-8", "errors": "backslashreplace"}),
    )
    for stream, kwargs in settings:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(**kwargs)
        except Exception:
            pass


def send(message: dict[str, Any]) -> None:
    try:
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError) as exc:
        raise _ClientDisconnected(str(exc)) from exc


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

    if req_id is None:
        # Notification (notifications/initialized, notifications/cancelled, ...)
        return

    if not isinstance(method, str) or not method:
        send_error(req_id, -32600, "Invalid Request")
        return

    raw_params = message.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        send_error(req_id, -32602, "Invalid params: expected an object")
        return
    params = raw_params or {}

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
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not name:
            send_error(req_id, -32602, "Invalid params: tool name must be a non-empty string")
            return
        if not isinstance(arguments, dict):
            send_error(req_id, -32602, "Invalid params: arguments must be an object")
            return
        try:
            result = call_tool(name, arguments)
        except UnknownTool as exc:
            send_error(req_id, -32602, f"Unknown tool: {exc.name}")
            return
        send_result(req_id, result)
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
    _configure_stdio()
    log(f"started; data root = {user_data_root()}")
    try:
        while True:
            try:
                line = sys.stdin.readline(MAX_REQUEST_BYTES + 1)
            except (BrokenPipeError, OSError):
                break
            if not line:
                break
            if len(line) > MAX_REQUEST_BYTES:
                while not line.endswith("\n"):
                    more = sys.stdin.readline(MAX_REQUEST_BYTES)
                    if not more:
                        break
                    line = more
                log("ignoring oversized JSON-RPC message")
                continue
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
            except _ClientDisconnected:
                break
            except Exception as exc:  # never die on one bad request
                log(f"handler error: {exc!r}")
                if isinstance(message, dict) and message.get("id") is not None:
                    try:
                        send_error(message.get("id"), -32603, "Internal error")
                    except _ClientDisconnected:
                        break
    except KeyboardInterrupt:
        pass
    log("stdin closed; exiting")
    return 0


def check() -> int:
    """Print a short diagnostic (bridge, project, tool count) and exit."""
    _configure_stdio()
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
