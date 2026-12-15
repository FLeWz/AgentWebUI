"""Remote connections: the token routes, the relay and MCP route with a fake PC, and the real `remote` binary."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import aiohttp
import pytest

from agentwebui.remote import DIST, MCP_KEY, remote_note

from .conftest import events

BINARY = DIST / "remote"


async def make_token(client, label: str) -> dict:
    response = await client.post("/api/remote", json={"label": label})
    assert response.status == 201
    return await response.json()


async def tool(client, name: str, **args) -> tuple[str, bool]:
    """Call a tool the way an agent does, through the MCP route. Returns (text, is_error)."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    response = await client.post("/api/remote/mcp", json=body, headers={"Authorization": f"Bearer {client.app[MCP_KEY]}"})
    result = (await response.json())["result"]
    return result["content"][0]["text"], result["isError"]


async def until(condition, seconds: float = 5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if (value := await condition()):
            return value
        await asyncio.sleep(0.1)
    raise AssertionError("did not happen in time")


async def test_a_token_is_shown_once_and_only_its_hash_is_kept(settings_for, client_for):
    settings = settings_for()
    client = await client_for(settings)
    made = await make_token(client, "work laptop")
    assert len(made["token"]) >= 43  # 32 random bytes, URL-safe
    listed = await (await client.get("/api/remote")).json()
    assert [t["label"] for t in listed["tokens"]] == ["work laptop"] and "token" not in listed["tokens"][0]
    assert listed["tokens"][0]["online"] is False
    rows = sqlite3.connect(settings.data_dir / "chats.db")
    assert made["token"] not in json.dumps(rows.execute("SELECT * FROM remote_tokens").fetchall())
    assert (await client.post("/api/remote", json={"label": "work laptop"})).status == 409
    assert (await client.post("/api/remote", json={"label": "  "})).status == 400


async def test_the_relay_and_mcp_routes_need_their_own_bearer(settings_for, client_for):
    client = await client_for(settings_for(password="secret"))
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await client.ws_connect("/api/remote/ws", headers={"Authorization": "Bearer nope"})
    assert err.value.status == 401
    assert (await client.post("/api/remote/mcp", json={"id": 1, "method": "ping"})).status == 401
    assert (await client.get("/api/remote")).status == 401  # the token routes still need the sign-in


async def test_agent_tools_reach_a_connected_pc_and_fail_fast_when_it_is_gone(settings_for, client_for):
    client = await client_for(settings_for())
    made = await make_token(client, "pc")
    assert await tool(client, "read_file", path="x", connection="pc") == ("connection pc is offline", True)
    assert await tool(client, "read_file", path="x", connection="other") == ("no connection called other", True)
    ws = await client.ws_connect("/api/remote/ws", headers={"Authorization": f"Bearer {made['token']}"})
    await ws.send_json({"hello": {"hostname": "box", "os": "linux/amd64", "workspace": "/w"}})

    async def pc():
        async for msg in ws:
            req = json.loads(msg.data)
            await ws.send_json({"id": req["id"], "ok": True, "result": f"{req['tool']} {req['args']}"})

    task = asyncio.create_task(pc())
    await until(lambda: _online(client, "pc"))
    listing, _ = await tool(client, "remote_connections")
    assert json.loads(listing) == [{"label": "pc", "hostname": "box", "os": "linux/amd64", "workspace": "/w"}]
    assert await tool(client, "list_dir", path=".") == ("list_dir {'path': '.'}", False)  # one online: no label needed
    await ws.close()
    task.cancel()
    await until(lambda: _offline(client, "pc"))
    assert await tool(client, "list_dir", path=".") == ("no connection is online", True)


async def _online(client, label):
    return any(t["online"] and t["label"] == label for t in (await (await client.get("/api/remote")).json())["tokens"])


async def _offline(client, label):
    return not await _online(client, label)


async def test_revoking_a_token_closes_its_socket_and_blocks_it(settings_for, client_for):
    client = await client_for(settings_for())
    made = await make_token(client, "pc")
    headers = {"Authorization": f"Bearer {made['token']}"}
    ws = await client.ws_connect("/api/remote/ws", headers=headers)
    await until(lambda: _online(client, "pc"))
    assert (await client.delete(f"/api/remote/{made['id']}")).status == 204
    msg = await ws.receive(timeout=5)
    assert ws.close_code == 4001 or msg.type == aiohttp.WSMsgType.CLOSE
    with pytest.raises(aiohttp.WSServerHandshakeError):
        await client.ws_connect("/api/remote/ws", headers=headers)


async def test_agents_get_the_mcp_server_in_new_sessions(settings_for, client_for, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "echo")
    client = await client_for(settings_for())
    chat = await (await client.post("/api/chats", json={"target": "agent:fake"})).json()
    got = await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "mcp servers"}))
    said = "".join(e["text"] for e in got if e["type"] == "delta")
    [server] = json.loads(said.removeprefix("You said: "))
    assert server["type"] == "http" and server["url"].endswith("/api/remote/mcp")
    assert server["headers"] == [{"name": "Authorization", "value": f"Bearer {client.app[MCP_KEY]}"}]


async def test_a_chat_can_work_on_a_remote_folder(settings_for, client_for, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "echo")
    client = await client_for(settings_for())
    await make_token(client, "my pc")
    made = await client.post("/api/chats", json={"target": "agent:fake", "cwd": "remote://my%20pc|/srv/app"})
    chat = await made.json()
    assert made.status == 201 and chat["config"]["remote"] == "my pc" and chat["config"]["remote_path"] == "/srv/app"
    assert not chat["cwd"].startswith("remote")  # the agent itself still starts in its own local folder
    note = remote_note(client.app, chat)
    assert 'remote PC "my pc"' in note and "/srv/app" in note and "offline" in note
    assert remote_note(client.app, {"config": {}}) == ""
    assert (await client.post("/api/chats", json={"target": "agent:fake", "cwd": "remote://nope|/x"})).status == 422
    assert (await client.get("/api/remote/browse?label=my%20pc")).status == 409  # known but offline


# --- the real binary ---

class Pc:
    """One `remote` process with its own config folder, as on another PC."""

    def __init__(self, tmp: Path, name: str) -> None:
        self.dir, self.name, self.out, self.proc = tmp / name, name, "", None
        self.config = self.dir / "cfg" / "remote"
        self.config.mkdir(parents=True)

    def write_config(self, url: str, token: str, recent: tuple | list = ()) -> None:
        (self.config / "config.json").write_text(json.dumps({"url": url, "token": token, "recent": list(recent)}))

    async def start(self, *flags: str) -> None:
        env = {**os.environ, "XDG_CONFIG_HOME": str(self.dir / "cfg")}
        self.proc = await asyncio.create_subprocess_exec(
            str(BINARY), *flags, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while chunk := await self.proc.stdout.read(4096):
            self.out += chunk.decode()

    async def type(self, text: str) -> None:
        self.proc.stdin.write(text.encode())
        await self.proc.stdin.drain()

    async def stop(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()
        await self.proc.wait()


@pytest.mark.skipif(sys.platform != "linux" or not BINARY.is_file(), reason="needs the Linux build in remote-client/dist")
async def test_two_real_binaries_serve_every_tool(settings_for, client_for, tmp_path):
    client = await client_for(settings_for())
    url = str(client.make_url("")).rstrip("/")
    tokens = {n: await make_token(client, n) for n in ("one", "two")}
    homes = {n: tmp_path / f"ws-{n}" for n in tokens}
    for home in homes.values():
        home.mkdir()
    outside = tmp_path / "outside"
    one, two = Pc(tmp_path, "one"), Pc(tmp_path, "two")
    try:
        # first run asks for the address, the token and the workspace
        await one.start()
        await one.type(f"{url}\n{tokens['one']['token']}\n{homes['one']}\n")
        two.write_config(url, tokens["two"]["token"])
        await two.start("--workspace", str(homes["two"]))

        async def info(label):
            rows = (await (await client.get("/api/remote")).json())["tokens"]
            return next(t for t in rows if t["label"] == label)

        await until(lambda: _online(client, "one"))
        await until(lambda: _online(client, "two"))
        assert (await info("one"))["workspace"] == str(homes["one"]) and (await info("two"))["os"] == "linux/amd64"
        text, error = await tool(client, "remote_connections")
        assert not error and len(json.loads(text)) == 2
        (homes["one"] / "sub").mkdir()
        (homes["one"] / "file.txt").write_text("x")
        browsed = await (await client.get("/api/remote/browse?label=one")).json()  # the folder picker's view
        assert browsed["path"] == str(homes["one"]) and browsed["parent"] == str(tmp_path)
        assert [e["name"] for e in browsed["entries"]] == ["sub"]  # folders only
        assert (await tool(client, "list_dir", path="."))[1] is True  # two online: the label is needed

        # every tool, on each connection by label; relative paths resolve against that connection's workspace
        for label, home in homes.items():
            assert (await tool(client, "write_file", connection=label, path="src/a.txt", content="one\ntwo\ntwo\n"))[1] is False
            assert (home / "src" / "a.txt").read_text() == "one\ntwo\ntwo\n"
            assert "a.txt" in (await tool(client, "list_dir", connection=label, path="src"))[0]
            assert "     2\ttwo" in (await tool(client, "read_file", connection=label, path="src/a.txt", start_line=2, end_line=2))[0]
            assert (await tool(client, "edit_file", connection=label, path="src/a.txt", old="one", new="1"))[1] is False
            text, error = await tool(client, "edit_file", connection=label, path="src/a.txt", old="nope", new="x")
            assert error and "not found" in text
            text, error = await tool(client, "edit_file", connection=label, path="src/a.txt", old="two", new="x")
            assert error and "matches 2 times" in text
            assert (home / "src" / "a.txt").read_text() == "1\ntwo\ntwo\n"
            assert "a.txt:2:two" in (await tool(client, "search", connection=label, pattern="^tw", path=".", glob="*.txt"))[0]
            run = json.loads((await tool(client, "run_command", connection=label, cmd="pwd; echo err >&2; exit 3"))[0])
            assert run["exit_code"] == 3 and run["stdout"].strip() == str(home) and run["stderr"].strip() == "err"

        # an absolute path outside the workspace is used as given
        assert (await tool(client, "write_file", connection="one", path=str(outside / "x" / "o.txt"), content="hi"))[1] is False
        assert (outside / "x" / "o.txt").read_text() == "hi"

        # CRLF files keep their line endings through edit_file
        (homes["one"] / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\n")
        await tool(client, "edit_file", connection="one", path="crlf.txt", old="a\nb", new="a\nB")
        assert (homes["one"] / "crlf.txt").read_bytes() == b"a\r\nB\r\nc\r\n"

        # a big file is cut off, a long command times out
        (homes["one"] / "big.txt").write_text("x" * 99 + "\n" * 1 + ("y" * 99 + "\n") * 5000)
        text, _ = await tool(client, "read_file", connection="one", path="big.txt")
        assert "cut off at the 256 KB limit" in text and len(text) < 270_000
        started = time.monotonic()
        run = json.loads((await tool(client, "run_command", connection="one", cmd="sleep 30", timeout_s=1))[0])
        assert run["exit_code"] == -1 and "timed out" in run["error"] and time.monotonic() - started < 6

        # set_workspace, then the console's `w` with a typed path, move where relative paths go
        assert (await tool(client, "set_workspace", connection="one", path=str(outside)))[1] is False
        assert (await info("one"))["workspace"] == str(outside)
        assert (await tool(client, "list_dir", connection="one", path="x"))[0].strip().startswith("o.txt")
        await one.type(f"w\n{homes['one']}\n")
        await until(lambda: _workspace_is(info, "one", homes["one"]))
        assert "src" in (await tool(client, "list_dir", connection="one", path="."))[0]

        # the picker: a restart lists recent workspaces by number
        await one.stop()
        await until(lambda: _offline(client, "one"))
        one.write_config(url, tokens["one"]["token"], [str(outside), str(homes["one"])])
        await one.start()
        await one.type("1\n")
        await until(lambda: _workspace_is(info, "one", outside))

        # killing a binary shows as offline within 5 s, immediately failing calls
        await one.stop()
        await until(lambda: _offline(client, "one"), 5)
        assert await tool(client, "list_dir", connection="one", path=".") == ("connection one is offline", True)

        # revoking disconnects that binary within 5 s; the other stays up
        assert (await client.delete(f"/api/remote/{tokens['two']['id']}")).status == 204
        await asyncio.wait_for(two.proc.wait(), 5)
        await two.reader
        assert "token revoked" in two.out and two.proc.returncode == 1
    finally:
        await one.stop()
        await two.stop()


async def _workspace_is(info, label, path):
    return (await info(label)).get("workspace") == str(path)
