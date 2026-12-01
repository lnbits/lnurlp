import json
from unittest.mock import Mock

import pytest
from pynostr.event import Event
from pynostr.key import PrivateKey

from .. import tasks
from .fakes import FakeRelay, make_event, patch_relay_connection

RELAY = "wss://relay.example"


@pytest.fixture
def relay_log(monkeypatch):
    log = Mock()
    monkeypatch.setattr(tasks, "logger", log)
    return log


@pytest.mark.anyio
async def test_delivery_returns_on_ok(monkeypatch, relay_log):
    websocket = FakeRelay()
    connect = patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()
    event = make_event(private_key)

    await tasks._send_to_relay(RELAY, event, private_key)

    assert [frame[0] for frame in websocket.received] == ["EVENT"]
    assert websocket.received[0][1]["id"] == event.id
    assert connect.call_args.kwargs["host"] == "8.8.8.8"
    relay_log.warning.assert_not_called()


@pytest.mark.anyio
async def test_rejection_is_reported(monkeypatch, relay_log):
    websocket = FakeRelay(accept=False)
    patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()

    await tasks._send_to_relay(RELAY, make_event(private_key), private_key)

    relay_log.warning.assert_called_once_with(
        "LNURLp relay delivery failed: {}", "ValueError"
    )


@pytest.mark.anyio
async def test_unrelated_frames_are_ignored(monkeypatch, relay_log):
    websocket = FakeRelay(
        preamble=[["NOTICE", "rate limited"], ["OK", "other", False, ""]]
    )
    patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()

    await tasks._send_to_relay(RELAY, make_event(private_key), private_key)

    relay_log.warning.assert_not_called()


@pytest.mark.anyio
async def test_auth_challenge_is_answered_and_event_republished(monkeypatch, relay_log):
    websocket = FakeRelay(require_auth=True)
    patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()
    event = make_event(private_key)

    await tasks._send_to_relay(RELAY, event, private_key)

    assert [frame[0] for frame in websocket.received] == ["EVENT", "AUTH", "EVENT"]
    assert websocket.received[2][1]["id"] == event.id

    auth_event = websocket.received[1][1]
    assert auth_event["kind"] == 22242
    assert ["relay", RELAY] in auth_event["tags"]
    assert ["challenge", "challenge-abc"] in auth_event["tags"]
    assert auth_event["pubkey"] == private_key.public_key.hex()
    assert Event.from_dict(auth_event).verify()
    relay_log.warning.assert_not_called()


@pytest.mark.anyio
async def test_failed_authentication_is_reported(monkeypatch, relay_log):
    websocket = FakeRelay(require_auth=True, auth_ok=False)
    patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()

    await tasks._send_to_relay(RELAY, make_event(private_key), private_key)

    assert [frame[0] for frame in websocket.received] == ["EVENT", "AUTH"]
    relay_log.warning.assert_called_once_with(
        "LNURLp relay delivery failed: {}", "ValueError"
    )


@pytest.mark.anyio
async def test_auth_required_before_challenge_is_retried(monkeypatch, relay_log):
    class AuthRequiredFirstRelay(FakeRelay):
        """Rejects the first EVENT with auth-required, then offers a challenge."""

        def __init__(self):
            super().__init__(require_auth=True)
            self.rejected_once = False

        async def send(self, message):
            frame = json.loads(message)
            self.received.append(frame)
            if (
                frame[0] == "EVENT"
                and not self.authenticated
                and not self.rejected_once
            ):
                self.rejected_once = True
                await self.inbox.put(
                    json.dumps(["OK", frame[1]["id"], False, "auth-required: yes"])
                )
                await self.inbox.put(json.dumps(["AUTH", "challenge-abc"]))
            elif frame[0] == "EVENT":
                await self.inbox.put(json.dumps(["OK", frame[1]["id"], True, ""]))
            elif frame[0] == "AUTH":
                self.authenticated = True
                await self.inbox.put(json.dumps(["OK", frame[1]["id"], True, ""]))

    websocket = AuthRequiredFirstRelay()
    patch_relay_connection(monkeypatch, websocket)
    private_key = PrivateKey()

    await tasks._send_to_relay(RELAY, make_event(private_key), private_key)

    assert [frame[0] for frame in websocket.received] == ["EVENT", "AUTH", "EVENT"]
    relay_log.warning.assert_not_called()
