"""Test doubles for the zap receipt relay publisher."""

import asyncio
import json
import socket
from unittest.mock import AsyncMock, Mock

from pynostr.event import Event
from pynostr.key import PrivateKey

from .. import tasks

BRAND_PUBKEY = "1944e6c8fd88a9cc948310de5aee0886f49c3c5b69f96bdb79401dd41d77853a"


def make_event(private_key: PrivateKey | None = None) -> Event:
    event = Event(
        kind=9735,
        content="",
        tags=[["p", BRAND_PUBKEY], ["bolt11", "lnbc1invoice"]],
        created_at=1700000000,
    )
    event.sign((private_key or PrivateKey()).hex())
    return event


def patch_relay_connection(monkeypatch, websocket, address="8.8.8.8"):
    connection = Mock(
        __aenter__=AsyncMock(return_value=websocket),
        __aexit__=AsyncMock(return_value=False),
    )
    connect = Mock(return_value=connection)
    monkeypatch.setattr(tasks.websockets, "connect", connect)
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
        ),
    )
    return connect


class FakeRelay:
    """Small NIP-01/NIP-42 relay: stores or rejects a single EVENT."""

    def __init__(
        self,
        *,
        require_auth: bool = False,
        auth_ok: bool = True,
        accept: bool = True,
        preamble: list | None = None,
    ):
        self.require_auth = require_auth
        self.auth_ok = auth_ok
        self.accept = accept
        self.preamble = preamble or []
        self.received: list[list] = []
        self.authenticated = False
        self.inbox: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, message: str) -> None:
        frame = json.loads(message)
        self.received.append(frame)
        if frame[0] == "EVENT":
            event = frame[1]
            for notice in self.preamble:
                await self.inbox.put(json.dumps(notice))
            self.preamble = []
            if self.require_auth and not self.authenticated:
                await self.inbox.put(json.dumps(["AUTH", "challenge-abc"]))
            elif self.accept:
                await self.inbox.put(json.dumps(["OK", event["id"], True, ""]))
            else:
                await self.inbox.put(
                    json.dumps(["OK", event["id"], False, "blocked: not in the WoT"])
                )
        elif frame[0] == "AUTH":
            auth_event = frame[1]
            if self.auth_ok:
                self.authenticated = True
                await self.inbox.put(json.dumps(["OK", auth_event["id"], True, ""]))
            else:
                await self.inbox.put(
                    json.dumps(
                        ["OK", auth_event["id"], False, "restricted: not whitelisted"]
                    )
                )

    async def recv(self) -> str:
        return await self.inbox.get()
