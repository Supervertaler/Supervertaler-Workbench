# MCP server — connect an AI assistant to Supervertaler Workbench

Supervertaler Workbench includes a cross-platform **MCP (Model Context Protocol) server** in
[`modules/mcp_server.py`](../../modules/mcp_server.py). It lets an AI assistant (Claude Desktop,
ChatGPT Desktop, Hermes Agent, Cursor, or any other MCP client) read the project that is open in
Workbench: the project itself, its segments with source and target, comments, termbases,
translation memories, QA checks, and the prompt library.

The assistant can also move Workbench's cursor to a segment (`go_to_segment`), but it **cannot
change** text, statuses, terms, or TMs. To translate, use Workbench's own AI translation or the
re-importable bilingual workflow described below.

## How it works

```
  MCP client (Hermes, Claude Desktop, ...)
        │  stdio, JSON-RPC 2.0 (MCP)
        ▼
  modules/mcp_server.py        ← this repository (stdlib-only Python)
        │  HTTP on 127.0.0.1, random port, bearer token
        ▼
  Workbench HTTP bridge        ← modules/supervertaler_bridge_server.py
        │
        ▼
  Tool registry and handlers   ← modules/bridge_tools.py
```

Workbench runs its loopback HTTP bridge while the app is open. It writes a small handshake file
per window: `<data folder>/workbench/runtime/instances/bridge-<pid>.json` with `port`, `token`,
`pid`, `startedAt`, `processName`, `projectName`. The MCP server reads the live tool registry
(`GET /v1/tools`) and forwards each tool call to the bridge path that registry names.

`modules/mcp_server.py` is a drop-in replacement for the Windows-only
`SupervertalerMcpServer.exe` inside `Supervertaler-Workbench-MCP-Server.mcpb`: same discovery
files, same environment variables, same tools. It has no third-party dependencies and runs on
Windows, macOS and Linux.

## Requirements

- Supervertaler Workbench running (the bridge was added in Workbench 1.10.382; use 1.10.383 or
  newer).
- A **project open** in Workbench (the bridge answers `503` with “No project is open…” otherwise).
- Python 3.10+ (the app's own requirement; the script itself only uses the standard library).

## Start the server

Three equivalent ways:

1. **Installed from PyPI** (`pip install supervertaler`) — a console script is installed:

   ```bash
   supervertaler-mcp
   ```

2. **From a checkout** of this repository:

   ```bash
   python -m modules.mcp_server
   ```

   or with an absolute path (works from any working directory):

   ```bash
   python /path/to/Supervertaler-Workbench/modules/mcp_server.py
   ```

3. **From the standalone macOS app** (the `modules` folder is bundled as resources):

   ```bash
   python3 "/Applications/Supervertaler.app/Contents/Resources/modules/mcp_server.py"
   ```

Running it by hand waits for JSON-RPC on stdin, so you normally do not start it yourself — your MCP
client starts it. To check the connection first:

```bash
python -m modules.mcp_server --check
```

Example output:

```
supervertaler-workbench 1.0.0
Data root: /Users/you/Supervertaler
Bridge: http://127.0.0.1:53437 - Supervertaler Workbench (project "angora-book", PID 41806)
Tools: 16
```

`--check` prints diagnostics and exits; it never writes to stdout when running as an MCP server.

## Register the server in your MCP client

The server speaks MCP over stdio (newline-delimited JSON-RPC 2.0). Only stdout carries protocol
messages; diagnostics go to stderr.

### Hermes Agent

```bash
hermes mcp add supervertaler-workbench --command supervertaler-mcp
hermes mcp test supervertaler-workbench
```

If the package is not installed, point Hermes at the script instead:

```bash
hermes mcp add supervertaler-workbench \
  --command python3 \
  --args /path/to/Supervertaler-Workbench/modules/mcp_server.py
hermes mcp test supervertaler-workbench
```

In `~/.hermes/config.yaml` this is:

```yaml
mcp_servers:
  supervertaler-workbench:
    command: supervertaler-mcp
    enabled: true
```

Turn it on or off at will with `hermes mcp enable supervertaler-workbench` /
`hermes mcp disable supervertaler-workbench`; when disabled, Hermes does not start the process
and the tools do not enter the context. `hermes mcp configure supervertaler-workbench` lets you
enable only a subset of the tools.

### Claude Desktop, ChatGPT Desktop, Cursor and other MCP clients

Most clients take a JSON block in their MCP settings:

```json
{
  "mcpServers": {
    "supervertaler-workbench": {
      "command": "supervertaler-mcp",
      "args": []
    }
  }
}
```

Or, without installing the package:

```json
{
  "mcpServers": {
    "supervertaler-workbench": {
      "command": "python3",
      "args": ["/path/to/Supervertaler-Workbench/modules/mcp_server.py"]
    }
  }
}
```

On Windows, the existing `Supervertaler-Workbench-MCP-Server.mcpb` bundle
(`SupervertalerMcpServer.exe`) still works and exposes the same tools.

## Standard workflow for a book

1. Start Supervertaler Workbench and open your project (`.svproj`) in the GUI. The MCP connection
   cannot open or create projects — ask the user to open one.
2. Ask the assistant to orient itself. It calls `get_active_project` first, then `get_files` and
   `get_segments`.
3. For reading and analysis use:
   - `get_segments` with `status` / `contains` / `file` / `fromNumber` / `toNumber` / `limit` /
     `offset` filters (results are paged; follow `nextOffset` while `truncated` is true);
   - `get_active_segment` for “this segment” / “where am I”;
   - `get_comments`, `lookup_term`, `list_tms`, `search_tm`, `list_prompts`, `get_prompt`;
   - QA checks: `check_numbers`, `check_tags`, `check_nbsp`, `find_inconsistencies`.
4. To translate, remember that this connection is **read-only**. Two standard ways:
   - Use Workbench's own AI translation (the assistant can read context, terms and TMs via MCP and
     review the result).
   - Use Workbench's re-importable bilingual workflow: **Project → Export → 🔁 Supervertaler
     Re-importable → Bilingual Text (AI-friendly)…**, translate the exported file with your AI
     assistant, then **Project → Import → 🔁 Supervertaler Re-importable → … – Update Project**.
5. Use `go_to_segment` to bring a segment the assistant is talking about into view. It only moves
   the cursor; it never edits text.

### Tool reference

| Tool | Purpose |
|------|---------|
| `help` | Curated menu of what the assistant can do in Workbench |
| `get_active_project` | Project name, languages, file, segment status counts, active segment |
| `get_files` | Files in the project with segment counts |
| `get_segments` | Segments with source, target, status, locked, file, match percent, comment count |
| `get_active_segment` | The segment the translator is in, plus its neighbours |
| `get_comments` | Comments on one segment (segment/range scope) |
| `go_to_segment` | Move Workbench's cursor to a segment (the only write-marked tool) |
| `lookup_term` | Glossary/termbase matches for a text, with forbidden-term flags |
| `list_tms` | Translation memories and which ones are active for the project |
| `search_tm` | Concordance search across TMs (source or target contains text) |
| `check_numbers` | QA: numbers in source vs target differ |
| `check_tags` | QA: inline tags/codes differ between source and target |
| `check_nbsp` | QA: fewer non-breaking spaces in target than source |
| `find_inconsistencies` | Repeated source segments translated differently |
| `list_prompts` | Prompt library listing |
| `get_prompt` | Full text of one prompt by `path` or `name` |

All tools also accept an optional `instance` argument (see below).

## Multiple Workbench windows

If more than one Workbench window is running, handshake files exist for each instance. The
assistant chooses one by passing `instance` — a substring of the project name, or `pid:<N>` when
set in the environment:

- A **read** tool without `instance` answers from the newest instance and prefixes the result with
  a warning naming every other running project.
- A **write-marked** tool (`go_to_segment`) is **refused** until the target is unambiguous.
- Passing `instance: "part of the project name"` narrows the call to matching windows; if nothing
  matches, the tool is refused and lists the running projects.
- `SUPERVERTALER_TRADOS_INSTANCE` sets a default selector; `SUPERVERTALER_BRIDGE_FILE` pins a
  specific handshake JSON file and skips discovery.

## Where the data lives

The server resolves the data folder exactly like Workbench
(`modules/user_data_location.py`):

1. the `user_data_path` value in the shared pointer file:
   - Windows: `%APPDATA%\Supervertaler\config.json`
   - macOS: `~/Library/Application Support/Supervertaler/config.json`
   - Linux: `$XDG_CONFIG_HOME/Supervertaler/config.json` (default `~/.config`)
2. otherwise `~/Supervertaler`.

Handshakes are read from `<data folder>/workbench/runtime/instances/bridge-*.json` (fallback
`<data folder>/workbench/runtime/sidekick-bridge.json`, then legacy `bridge.json`). The last good
tool registry is cached at `<app data>/Supervertaler/mcp-tools-cache-workbench.json` so
`tools/list` still works when Workbench is closed.

## Security

- The bridge binds to `127.0.0.1` on a random port only, and requires the per-session bearer token
  written in the handshake file. Nothing is exposed to the network.
- Handshake files (both the per-instance files and the shared `sidekick-bridge.json`) are
  written atomically and owner-only (`0600`); the runtime and instances directories are `0700`.
  The server ignores symlinks and files owned by another user, and tightens an older `0644`
  handshake on read.
- The HTTP client ignores `http_proxy`/`https_proxy` environment variables, never follows
  redirects, and refuses registry paths that would leave the loopback bridge.
- Tool names and paths come only from the Workbench bridge registry; unknown tools and invalid
  parameters are reported as JSON-RPC errors (`-32602`), never as executed calls.
- The server never prints anything but MCP messages to stdout; logs go to stderr.
- All project tools are read-only except moving the cursor (`go_to_segment`). The bridge itself
  enforces this in `modules/bridge_tools.py`.

## Troubleshooting

| Symptom | Cause / fix |
|---------|--------------|
| “Supervertaler Workbench is not running (no Supervertaler bridge found)” | Start Workbench. If it is running, run `python -m modules.mcp_server --check` to see the data root it looks in. |
| `{"ok": false, "error": "No project is open in Supervertaler Workbench. Ask the user to open one."}` | Open a `.svproj` project in Workbench. |
| Tool list is empty | Workbench was never started with a project open since the cache was cleared; open Workbench and open a project, then retry. |
| `Unknown tool: …` (JSON-RPC `-32602`) | The Workbench version is older than the tool list; update Workbench. |
| Multiple windows: write refused | Pass `instance` (part of the project name) or close the other window. |
| MCP client cannot start the command | Check that `supervertaler-mcp` is on `PATH` (pip install) or use the absolute path to `modules/mcp_server.py` with your Python interpreter. |
