from __future__ import annotations

import asyncio

from agentwebui import terminal


async def read_until(ws, needle: bytes, seconds: float = 10) -> bytes:
    seen = b""
    async with asyncio.timeout(seconds):
        while needle not in seen:
            seen += (await ws.receive()).data
    return seen


async def test_terminal_is_off_unless_enabled(settings_for, client_for):
    client = await client_for(settings_for())
    assert (await client.get("/api/config")).status == 200
    assert (await (await client.get("/api/config")).json())["terminal"] is False
    assert (await client.get("/api/terminals")).status == 404


async def test_terminal_runs_commands_and_keeps_sessions(settings_for, client_for):
    client = await client_for(settings_for(terminal=True))
    assert (await (await client.get("/api/config")).json())["terminal"] is True
    first = await (await client.post("/api/terminals", json={})).json()
    second = await (await client.post("/api/terminals", json={})).json()
    assert [t["id"] for t in await (await client.get("/api/terminals")).json()] == [first["id"], second["id"]]

    ws = await client.ws_connect(f"/api/terminals/{first['id']}/socket")
    await ws.send_str("iecho $((6*7))done\r")
    assert b"42done" in await read_until(ws, b"42done\r\n")
    await ws.close()

    # a page reports its size when it connects, and the shell sees it
    sized = await client.ws_connect(f"/api/terminals/{first['id']}/socket?size=61x17")
    await sized.send_str("istty size\r")
    assert b"17 61\r\n" in await read_until(sized, b"17 61\r\n")
    await sized.close()

    # a new page connecting to the same session sees what ran before
    again = await client.ws_connect(f"/api/terminals/{first['id']}/socket")
    assert b"42done" in await read_until(again, b"42done")
    await again.close()

    assert (await client.delete(f"/api/terminals/{first['id']}")).status == 204
    assert (await client.delete(f"/api/terminals/{first['id']}")).status == 404
    assert (await client.get(f"/api/terminals/{first['id']}/socket")).status == 404
    assert [t["id"] for t in await (await client.get("/api/terminals")).json()] == [second["id"]]


async def test_terminal_refuses_other_origins_and_signed_out_pages(settings_for, client_for):
    client = await client_for(settings_for(terminal=True, password="pw"))
    assert (await client.get("/api/terminals")).status == 401
    assert (await client.post("/api/login", json={"password": "pw"})).status == 200
    session = await (await client.post("/api/terminals", json={})).json()
    response = await client.get(f"/api/terminals/{session['id']}/socket", headers={"Origin": "https://evil.example"})
    assert response.status == 403


async def test_terminal_closes_after_idle_and_caps_sessions(settings_for, client_for, monkeypatch):
    client = await client_for(settings_for(terminal=True, terminal_idle_minutes=0.01))
    session = await (await client.post("/api/terminals", json={})).json()
    async with asyncio.timeout(10):
        while await (await client.get("/api/terminals")).json():
            await asyncio.sleep(0.1)
    assert session["id"]

    monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
    client = await client_for(settings_for(terminal=True))
    assert (await client.post("/api/terminals", json={})).status == 201
    assert (await client.post("/api/terminals", json={})).status == 429
