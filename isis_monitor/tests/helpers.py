"""Shared test helpers: polling, fake PVWS and push site servers, an IPC server context."""
import asyncio
import contextlib
import hashlib
import hmac
import json
from dataclasses import replace
from unittest.mock import MagicMock, patch

import websockets
from aiohttp import web
from aiohttp.test_utils import TestServer

from isis_monitor import cli
from isis_monitor.config import AppConfig
from isis_monitor.ipc import IPCServer
from isis_monitor.notifiers import NotificationChannel

SECRET = b"s" * 32  # shared with the push site
# What Diamond's PVWS sent for its beam during a shutdown: no value at first, then the sensor's noise around 0
DIAMOND_FRAMES = (
    '{"type":"update","pv":"SR-DI-DCCT-01:SIGNAL","readonly":true,"seconds":1798566000,"nanos":121507973}',
    '{"type":"update","pv":"SR-DI-DCCT-01:SIGNAL","vtype":"VDouble","units":"mA","description":null,"precision":4,'
    '"min":0.0,"max":300.0,"warn_low":"NaN","warn_high":"NaN","alarm_low":"NaN","alarm_high":"NaN","severity":"NONE",'
    '"value":-0.00452341986625,"seconds":1798565999,"nanos":784140609}',
    '{"type":"update","pv":"SR-DI-DCCT-01:SIGNAL","value":-9.143392795999987E-4,"seconds":1798566014,"nanos":780557177}',
)
# And for its machine mode, whose timestamp is years old
DIAMOND_MODE_FRAMES = (
    '{"type":"update","pv":"CS-CS-MSTAT-01:MODE","readonly":true,"seconds":1798566000,"nanos":121507973}',
    '{"type":"update","pv":"CS-CS-MSTAT-01:MODE","vtype":"VEnum","labels":["Shutdown","Injection","No Beam",'
    '"Mach. Dev.","User","Special","BL Startup","Unknown"],"severity":"NONE","value":0,"text":"Shutdown",'
    '"seconds":631152000,"nanos":0}',
)


async def wait_until(predicate, timeout=2.0):
    async def _poll():
        while not predicate():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(_poll(), timeout)


def fake_channel(name="Test"):
    """A NotificationChannel whose broadcast is a mock."""
    channel = NotificationChannel(name)
    channel.broadcast = MagicMock()
    return channel


class FakePVWS:
    """A local PVWS stand-in: records subscriptions, pushes scripted messages.

    Pass ``port`` to (re)start a server on a known port."""

    def __init__(self, messages=(), close_after_send=False, port=0):
        self.messages = list(messages)
        self.close_after_send = close_after_send
        self.port = port
        self.connections = 0
        self.subscriptions = []
        self.connected = asyncio.Event()
        self._server = None

    async def _handler(self, ws):
        self.connections += 1
        self.subscriptions.append(json.loads(await ws.recv()))
        self.connected.set()
        for msg in self.messages:
            await ws.send(msg if isinstance(msg, str) else json.dumps(msg))
        if self.close_after_send:
            return
        await ws.wait_closed()

    async def __aenter__(self):
        self._server = await websockets.serve(self._handler, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()


def check_signature(headers, body: bytes) -> None:
    """As the push site checks each request."""
    signed = headers["X-Timestamp"].encode() + b"." + body
    assert headers["X-Signature"] == hmac.new(SECRET, signed, hashlib.sha256).hexdigest()


@contextlib.asynccontextmanager
async def receiver(status=204):
    """A push site stand-in recording each verified status it's sent."""
    received = []

    async def ingest_status(request):
        body = await request.read()
        check_signature(request.headers, body)
        received.append(json.loads(body))
        return web.Response(status=status)
    app = web.Application()
    app.router.add_post("/ingest/status", ingest_status)
    async with TestServer(app) as server:
        server.received = received
        yield server


@contextlib.asynccontextmanager
async def running(monitor):
    task = asyncio.create_task(monitor.run())
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@contextlib.asynccontextmanager
async def serving(tmp_path, command_handler=None, config_handler=None, status=None):
    async def default_handler(name):
        return {"handled": name}

    server = IPCServer(tmp_path / "d.sock", command_handler or default_handler, config_handler, status)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def raw_request(server, line: bytes) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
    writer.write(line)
    await writer.drain()
    reply = json.loads(await reader.readline())
    writer.close()
    await writer.wait_closed()
    return reply


async def never_answers(_name):
    await asyncio.sleep(3600)


def app_config(tmp_path, **overrides) -> AppConfig:
    """An AppConfig with everything the daemon writes under tmp_path."""
    return replace(
        AppConfig(
            mcr_news_url="http://127.0.0.1:9/news",
            daemon_db_path=str(tmp_path / "state.db"),
            daemon_socket_path=str(tmp_path / "d.sock"),
            daemon_lock_file=str(tmp_path / "d.lock"),
            mcr_poll_interval=3600,
        ),
        **overrides,
    )


def write_ini(tmp_path) -> str:
    """A minimal config file's path."""
    ini = tmp_path / "c.ini"
    ini.write_text(f"[DATA]\nmcr_news_url = http://x\n[DAEMON]\nlock_file = {tmp_path / 'd.lock'}\n"
                   "[INSTRUMENT:PEARL]\nnotify_counts = 130\n")
    return str(ini)


def run_cli(*argv):
    """cli.main() with the given command line, and logging setup stubbed out."""
    with patch.object(cli.sys, "argv", ["isis-monitor", *argv]), patch("isis_monitor.cli.configure_logging"):
        cli.main()
