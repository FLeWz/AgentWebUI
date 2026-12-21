"""Remote connections: lets an agent work on another PC. That PC runs the `remote` binary (remote-client/), which
dials OUT to /api/remote/ws with a token made on the Settings page; no port opens on either side. Agents reach the
PC through an MCP server (POST /api/remote/mcp) that AgentWebUI hands to every agent session; each tool call is
forwarded over the PC's WebSocket as {"id", "tool", "args"} and answered with {"id", "ok", "result"|"error"}."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import unquote
from typing import Any

from aiohttp import WSMsgType, web

from . import __version__
from .store import Store

DIST = Path(__file__).parent.parent / "remote-client" / "dist"
BINARIES = ("remote.exe", "remote")
CALL_TIMEOUT = 60  # seconds a tool may take, run_command adds its own timeout_s
MCP_VERSION = "2025-03-26"

REMOTES = web.AppKey("remotes", dict)  # token id → Connection
RSTORE = web.AppKey("remote_store", Store)
MCP_KEY = web.AppKey("mcp_key", str)  # what agents send to /api/remote/mcp; new on every start

S, I = "string", "integer"
# name → (what it does, {argument: type}, required arguments). Every tool but the first also takes `connection`.
TOOLS: dict[str, tuple[str, dict[str, str], tuple[str, ...]]] = {
    "remote_connections": ("List the remote PCs that are online: label, hostname, OS and workspace.", {}, ()),
    "list_dir": ("List a folder on the remote PC, `depth` levels deep.", {"path": S, "depth": I}, ("path",)),
    "read_file": ("Read a file on the remote PC with line numbers (at most 256 KB).",
                  {"path": S, "start_line": I, "end_line": I}, ("path",)),
    "write_file": ("Write a file on the remote PC, creating parent folders.", {"path": S, "content": S},
                   ("path", "content")),
    "edit_file": ("Replace the one exact occurrence of `old` with `new` in a file on the remote PC.",
                  {"path": S, "old": S, "new": S}, ("path", "old", "new")),
    "search": ("Regex search under `path` on the remote PC; first 200 matches as file:line:text.",
               {"pattern": S, "path": S, "glob": S}, ("pattern", "path")),
    "run_command": ("Run a command on the remote PC (PowerShell on Windows, sh -c on Linux). Returns the exit "
                    "code and the last 32 KB of stdout and stderr.", {"cmd": S, "cwd": S, "timeout_s": I}, ("cmd",)),
    "set_workspace": ("Change the remote PC's workspace folder, which relative paths resolve against.",
                      {"path": S}, ("path",)),
}


class RemoteError(Exception):
    pass


class Connection:
    def __init__(self, token_id: str, label: str, ws: web.WebSocketResponse) -> None:
        self.token_id, self.label, self.ws = token_id, label, ws
        self.info: dict[str, str] = {}  # hostname, os, workspace as the binary last said
        self.pending: dict[int, asyncio.Future] = {}
        self.seq = 0

    def fail_all(self) -> None:
        for future in self.pending.values():
            if not future.done():
                future.set_exception(RemoteError(f"connection {self.label} is offline"))

    async def call(self, tool: str, args: dict[str, Any], timeout: float) -> str:
        if self.ws.closed:
            raise RemoteError(f"connection {self.label} is offline")
        self.seq += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.seq] = future
        try:
            await self.ws.send_json({"id": self.seq, "tool": tool, "args": args})
            return await asyncio.wait_for(future, timeout)
        except (ConnectionError, RuntimeError):
            raise RemoteError(f"connection {self.label} is offline") from None
        except TimeoutError:
            raise RemoteError(f"connection {self.label} did not answer within {timeout:g} s") from None
        finally:
            self.pending.pop(self.seq, None)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _bearer(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header[:7].lower() == "bearer " else ""


def _http(status: int, message: str) -> web.HTTPException:
    cls = {400: web.HTTPBadRequest, 401: web.HTTPUnauthorized, 404: web.HTTPNotFound, 409: web.HTTPConflict}[status]
    return cls(text=json.dumps({"error": message}), content_type="application/json")


async def list_remotes(request: web.Request) -> web.Response:
    online = request.app[REMOTES]
    rows = []
    for row in request.app[RSTORE].remote_tokens():
        conn = online.get(row["id"])
        rows.append({**row, "online": conn is not None, **(conn.info if conn else {})})
    return web.json_response({"tokens": rows, "downloads": {name: (DIST / name).is_file() for name in BINARIES}})


async def create_remote(request: web.Request) -> web.Response:
    body = await request.json()
    label = str(body.get("label", "")).strip()[:60] if isinstance(body, dict) else ""
    if not label:
        raise _http(400, "give the connection a label")
    token = secrets.token_urlsafe(32)  # 32 random bytes; shown once, only its hash is stored
    try:
        row = request.app[RSTORE].add_remote_token(label, _digest(token))
    except sqlite3.IntegrityError:
        raise _http(409, f"a connection called {label!r} already exists") from None
    return web.json_response({**row, "token": token}, status=201)


async def revoke_remote(request: web.Request) -> web.Response:
    token_id = request.match_info["id"]
    if not request.app[RSTORE].delete_remote_token(token_id):
        raise _http(404, "no such connection")
    conn = request.app[REMOTES].pop(token_id, None)
    if conn:
        conn.fail_all()
        await conn.ws.close(code=4001, message=b"revoked")
    return web.Response(status=204)


async def browse(request: web.Request) -> web.Response:
    """Folders of a connected PC, for the folder picker. An empty path is its workspace."""
    label = request.query.get("label", "")
    conn = next((c for c in request.app[REMOTES].values() if c.label == label), None)
    if conn is None:
        raise _http(409, f"connection {label} is offline")
    try:
        return web.json_response(json.loads(await conn.call("browse", {"path": request.query.get("path", "")}, 30)))
    except RemoteError as exc:
        raise _http(409, str(exc)) from None


def remote_target(cwd: Any) -> tuple[str, str] | None:
    """(label, path) from the page's `remote://<label>|<path>` folder, else None."""
    if not isinstance(cwd, str) or not cwd.startswith("remote://") or "|" not in cwd:
        return None
    label, _, path = cwd[9:].partition("|")
    return (unquote(label), path) if label and path else None


def remote_note(app: web.Application, chat: dict[str, Any]) -> str:
    """What an agent in a chat on a remote PC must be told: its folder is there, and the tools are the way in."""
    label, path = chat["config"].get("remote"), chat["config"].get("remote_path")
    if not label:
        return ""
    conn = next((c for c in app[REMOTES].values() if c.label == label), None)
    where = f" ({conn.info.get('hostname')}, {conn.info.get('os')})" if conn else " (offline right now)"
    return (f'<context from="AgentWebUI">This chat works on the remote PC "{label}"{where}, in the folder {path}. '
            f'Do all the work there with the tools of the `remote` MCP server (read_file, write_file, edit_file, list_dir, '
            f'search, run_command): pass connection="{label}", absolute paths inside that folder, and that folder as cwd for '
            f'commands. Do not use your own file or shell tools for it: the folder on this machine is not the project.</context>')


async def download(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in BINARIES or not (DIST / name).is_file():
        raise _http(404, "this build has no such download")
    return web.FileResponse(DIST / name, headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def remote_socket(request: web.Request) -> web.StreamResponse:
    """The binary's side: authenticates with its token, says who it is, and answers calls."""
    store = request.app[RSTORE]
    row = store.remote_token_for(_digest(_bearer(request)))
    if row is None:
        raise _http(401, "token revoked or unknown")
    ws = web.WebSocketResponse(heartbeat=2, max_msg_size=8 * 1024 * 1024)  # a dead peer is dropped within ~3 s
    await ws.prepare(request)
    conns = request.app[REMOTES]
    if old := conns.pop(row["id"], None):  # the same token connecting again replaces the earlier session
        old.fail_all()
        await old.ws.close()
    conn = conns[row["id"]] = Connection(row["id"], row["label"], ws)
    store.touch_remote_token(row["id"])
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if isinstance(data.get("hello"), dict):
                conn.info = {k: str(data["hello"].get(k, "")) for k in ("hostname", "os", "workspace")}
            elif (future := conn.pending.get(data.get("id"))) and not future.done():
                if data.get("ok"):
                    future.set_result(str(data.get("result", "")))
                else:
                    future.set_exception(RemoteError(str(data.get("error", "failed"))))
    finally:
        if conns.get(row["id"]) is conn:
            del conns[row["id"]]
        conn.fail_all()
    return ws


def _pick(request: web.Request, label: str) -> Connection:
    online = request.app[REMOTES]
    if label:
        conn = next((c for c in online.values() if c.label == label), None)
        if conn:
            return conn
        if any(r["label"] == label for r in request.app[RSTORE].remote_tokens()):
            raise RemoteError(f"connection {label} is offline")
        raise RemoteError(f"no connection called {label}")
    if len(online) == 1:
        return next(iter(online.values()))
    raise RemoteError("no connection is online" if not online else
                      "several connections are online: pass `connection` (" + ", ".join(c.label for c in online.values()) + ")")


async def _run_tool(request: web.Request, name: str, args: dict[str, Any]) -> str:
    if name == "remote_connections":
        return json.dumps([{"label": c.label, **c.info} for c in request.app[REMOTES].values()], indent=1)
    if name not in TOOLS:
        raise RemoteError(f"unknown tool {name}")
    conn = _pick(request, str(args.pop("connection", "") or ""))
    request.app[RSTORE].touch_remote_token(conn.token_id)
    extra = args.get("timeout_s") or 120 if name == "run_command" else 0
    return await conn.call(name, {k: v for k, v in args.items() if v is not None}, CALL_TIMEOUT + float(extra))


def _schema(name: str) -> dict[str, Any]:
    text, props, required = TOOLS[name]
    properties = {k: {"type": v} for k, v in props.items()}
    if name != "remote_connections":
        properties["connection"] = {"type": S, "description": "Label of the remote connection; optional when only one is online."}
    return {"name": name, "description": text, "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


async def mcp(request: web.Request) -> web.Response:
    """A minimal MCP server over Streamable HTTP (JSON replies only): initialize, tools/list and tools/call."""
    if not hmac.compare_digest(_bearer(request), request.app[MCP_KEY]):
        raise _http(401, "not an agent of this server")
    message = await request.json()
    method, number, params = message.get("method"), message.get("id"), message.get("params") or {}
    if number is None:  # a notification
        return web.Response(status=202)
    if method == "initialize":
        result: dict[str, Any] = {"protocolVersion": params.get("protocolVersion") or MCP_VERSION,
                                  "capabilities": {"tools": {}}, "serverInfo": {"name": "agentwebui-remote", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [_schema(name) for name in TOOLS]}
    elif method == "tools/call":
        try:
            text, error = await _run_tool(request, str(params.get("name")), dict(params.get("arguments") or {})), False
        except RemoteError as exc:
            text, error = str(exc), True
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    else:
        return web.json_response({"jsonrpc": "2.0", "id": number, "error": {"code": -32601, "message": "unknown method"}})
    return web.json_response({"jsonrpc": "2.0", "id": number, "result": result})


def add_routes(app: web.Application, store: Store) -> str:
    """Wire the routes into the app; returns the key agents must send to the MCP route."""
    app[RSTORE], app[REMOTES], app[MCP_KEY] = store, {}, secrets.token_urlsafe(32)
    app.add_routes([web.get("/api/remote", list_remotes), web.post("/api/remote", create_remote),
                    web.delete("/api/remote/{id}", revoke_remote), web.get("/api/remote/browse", browse),
                    web.get("/api/remote/download/{name}", download),
                    web.get("/api/remote/ws", remote_socket), web.post("/api/remote/mcp", mcp)])
    return app[MCP_KEY]


def mcp_servers(host: str, port: int, key: str) -> list[dict[str, Any]]:
    """The `mcpServers` entry for ACP session/new."""
    host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    host = f"[{host}]" if ":" in host else host
    return [{"type": "http", "name": "remote", "url": f"http://{host}:{port}/api/remote/mcp",
             "headers": [{"name": "Authorization", "value": f"Bearer {key}"}]}]
