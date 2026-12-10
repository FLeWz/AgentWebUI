"""Shell sessions on the machine the server runs on (TERMINAL=true). Each session is a login-less shell on a pty,
kept alive when the page closes, replayed from a short scrollback on reconnect, and killed after TERMINAL_IDLE_MINUTES
without input. Commands are never filtered: the protections are that it is off by default, the page's sign-in
(PASSWORD) and same-origin checks apply, and the number of sessions is capped."""
from __future__ import annotations

import asyncio
import fcntl
import os
import secrets
import signal
import struct
import subprocess
import termios
import time
from typing import Any

from aiohttp import WSMsgType, web

MAX_SESSIONS = 8
SCROLLBACK = 256 * 1024  # bytes replayed to a page that connects to a running session
HIDDEN_ENV = ("PASSWORD", "LOGIN_EMAIL", "EMBED_SECRET")  # the server's own secrets stay out of the shell


class Session:
    def __init__(self, shell: str, cwd: str, number: int):
        self.id = secrets.token_hex(6)
        self.number = number
        self.created = self.used = time.time()
        self.buffer = b""
        self.viewers: set[web.WebSocketResponse] = set()
        self.alive = True
        master, slave = os.openpty()
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))  # until the page reports its size
        env = {k: v for k, v in os.environ.items() if k not in HIDDEN_ENV}
        env.update(TERM="xterm-256color", COLORTERM="truecolor")
        # setsid first, then the pty becomes the controlling terminal, so job control and Ctrl-C work.
        self.proc = subprocess.Popen([shell, "-i"], stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env,
                                     start_new_session=True,
                                     preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(slave)
        os.set_blocking(master, False)
        self.fd = master
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(master, self._read)

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.close()
            return
        self.buffer = (self.buffer + data)[-SCROLLBACK:]
        for ws in list(self.viewers):
            self.loop.create_task(ws.send_bytes(data))

    def write(self, data: bytes) -> None:
        self.used = time.time()
        if self.alive:
            os.write(self.fd, data)

    def resize(self, cols: int, rows: int) -> None:
        if self.alive and 1 <= cols <= 500 and 1 <= rows <= 200:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def close(self) -> None:
        if not self.alive:
            return
        self.alive = False
        self.loop.remove_reader(self.fd)
        os.close(self.fd)
        try:
            os.killpg(self.proc.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        self.loop.run_in_executor(None, self._reap)
        for ws in list(self.viewers):
            self.loop.create_task(ws.close())

    def _reap(self) -> None:
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()

    def info(self) -> dict[str, Any]:
        return {"id": self.id, "number": self.number, "created": self.created, "used": self.used}


class Terminals:
    def __init__(self, idle_minutes: float, cwd: str):
        self.idle = idle_minutes * 60
        self.cwd = cwd if os.path.isdir(cwd) else os.path.expanduser("~")
        self.sessions: dict[str, Session] = {}
        self.count = 0
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._reap_idle())

    async def _reap_idle(self) -> None:
        while True:
            await asyncio.sleep(min(30, max(self.idle / 4, 0.05)))
            for session in list(self.sessions.values()):
                if not session.alive or time.time() - session.used > self.idle:
                    self.remove(session.id)

    def open(self) -> Session:
        if len([s for s in self.sessions.values() if s.alive]) >= MAX_SESSIONS:
            raise web.HTTPTooManyRequests(text='{"error": "too many terminals open"}', content_type="application/json")
        self.count += 1
        session = Session(os.environ.get("SHELL") or "/bin/sh", self.cwd, self.count)
        self.sessions[session.id] = session
        return session

    def remove(self, session_id: str) -> bool:
        session = self.sessions.pop(session_id, None)
        if session:
            session.close()
        return session is not None

    def listing(self) -> list[dict[str, Any]]:
        return [s.info() for s in self.sessions.values() if s.alive]

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
        for session_id in list(self.sessions):
            self.remove(session_id)


async def list_terminals(request: web.Request) -> web.Response:
    return web.json_response(request.app[TERMINALS].listing())


async def create_terminal(request: web.Request) -> web.Response:
    return web.json_response(request.app[TERMINALS].open().info(), status=201)


async def delete_terminal(request: web.Request) -> web.Response:
    if not request.app[TERMINALS].remove(request.match_info["id"]):
        raise web.HTTPNotFound(text='{"error": "no such terminal"}', content_type="application/json")
    return web.Response(status=204)


async def terminal_socket(request: web.Request) -> web.WebSocketResponse:
    """Frames from the page: `i<text>` is typed input, `r<cols>x<rows>` a resize. Output goes back as binary."""
    # A WebSocket handshake is a GET, so the guard's cross-site check for writes does not see it.
    origin = request.headers.get("Origin")
    if origin and origin.split("://", 1)[-1] != request.host:
        raise web.HTTPForbidden(text='{"error": "cross-site request refused"}', content_type="application/json")
    session = request.app[TERMINALS].sessions.get(request.match_info["id"])
    if session is None or not session.alive:
        raise web.HTTPNotFound(text='{"error": "no such terminal"}', content_type="application/json")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    # The page's size comes first, so the replay below is drawn for the size it was made for.
    cols, _, rows = request.query.get("size", "").partition("x")
    if cols.isdigit() and rows.isdigit():
        session.resize(int(cols), int(rows))
    if session.buffer:
        await ws.send_bytes(session.buffer)
    session.viewers.add(ws)
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT or not msg.data:
                continue
            kind, rest = msg.data[0], msg.data[1:]
            if kind == "i":
                session.write(rest.encode())
            elif kind == "r":
                cols, _, rows = rest.partition("x")
                if cols.isdigit() and rows.isdigit():
                    session.resize(int(cols), int(rows))
    finally:
        session.viewers.discard(ws)
    return ws


TERMINALS = web.AppKey("terminals", Terminals)
