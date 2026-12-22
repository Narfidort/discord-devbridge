"""Discord Gateway listener: online presence + instant wake on new messages.

The gateway connection subscribes only to GUILD_MESSAGES (1 << 9) and is used as a
wake-up signal; message bodies are fetched via REST. Note that Discord also blanks
`content` in REST responses for bots without the privileged MESSAGE_CONTENT intent,
so enable "Message Content Intent" in the Developer Portal.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import random
import threading
import time
from typing import Callable

import websockets

from .common import log

GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
INTENTS = 1 << 9  # GUILD_MESSAGES (non-privileged)
REFRESH_SEC = 30.0
PRESENCE_NAME = os.environ.get("DEVBRIDGE_PRESENCE_NAME") or "devbridge"


class GatewayWatcher:
    def __init__(
        self,
        token: str,
        status_fn: Callable[[], tuple[str, str]],
        wake_event: threading.Event,
    ) -> None:
        self.token = token
        self.status_fn = status_fn
        self.wake_event = wake_event
        self.stop_event = threading.Event()
        self.bot_user_id: str | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, name="discord-gateway", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _presence_payload(self, status: str, text: str) -> dict:
        return {
            "op": 3,
            "d": {
                "since": 0,
                "afk": False,
                "status": status,
                "activities": [{"name": PRESENCE_NAME, "type": 4, "state": text[:128]}],
            },
        }

    def _run_loop(self) -> None:
        backoff = 3.0
        while not self.stop_event.is_set():
            try:
                asyncio.run(self._session())
                backoff = 3.0
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                log(f"Gateway disconnected: {exc!r} (reconnecting in {backoff:.0f}s)")
                self.stop_event.wait(backoff + random.uniform(0, 2.0))
                backoff = min(backoff * 1.8, 60.0)

    async def _session(self) -> None:
        async with websockets.connect(GATEWAY_URL, max_size=4 * 1024 * 1024) as ws:
            hello = json.loads(await ws.recv())
            heartbeat_sec = hello["d"]["heartbeat_interval"] / 1000.0
            status, text = self.status_fn()
            identify = {
                "op": 2,
                "d": {
                    "token": self.token,
                    "intents": INTENTS,
                    "properties": {
                        "os": platform.system().lower() or "linux",
                        "browser": "discord-devbridge",
                        "device": "discord-devbridge",
                    },
                    "presence": self._presence_payload(status, text)["d"],
                },
            }
            await ws.send(json.dumps(identify))

            seq: int | None = None
            last_beat = time.monotonic()
            last_refresh = time.monotonic()
            shown = (status, text)

            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - last_beat >= heartbeat_sec:
                    await ws.send(json.dumps({"op": 1, "d": seq}))
                    last_beat = now

                if now - last_refresh >= REFRESH_SEC:
                    cur = self.status_fn()
                    if cur != shown:
                        await ws.send(json.dumps(self._presence_payload(*cur)))
                        shown = cur
                    last_refresh = now

                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                pkt = json.loads(raw)
                if pkt.get("s") is not None:
                    seq = pkt["s"]
                op = pkt.get("op")
                if op == 1:
                    await ws.send(json.dumps({"op": 1, "d": seq}))
                    last_beat = time.monotonic()
                elif op in (7, 9):
                    # Reconnect / Invalid session
                    return
                elif op == 0:
                    ev = pkt.get("t")
                    data = pkt.get("d") or {}
                    if ev == "READY":
                        user = data.get("user") or {}
                        self.bot_user_id = str(user.get("id") or "")
                        log(f"Gateway connected as {user.get('username')} ({self.bot_user_id})")
                    elif ev == "MESSAGE_CREATE":
                        author = data.get("author") or {}
                        if str(author.get("id") or "") != self.bot_user_id and not author.get("bot"):
                            self.wake_event.set()
                    elif ev == "THREAD_CREATE":
                        self.wake_event.set()
