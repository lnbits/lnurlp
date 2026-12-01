import asyncio
import hashlib
import json
import time

import httpx
import websockets
from bolt11 import decode as bolt11_decode
from lnbits.core.crud import get_payment, update_payment
from lnbits.core.models import Payment
from lnbits.task_manager import task_manager
from lnbits.tasks import register_invoice_listener
from loguru import logger
from pynostr.event import Event
from pynostr.key import PrivateKey

from .crud import claim_pay_link_invoice, get_or_create_lnurlp_settings, get_pay_link
from .helpers import (
    create_webhook_client,
    resolve_relay_addresses,
    validate_zap_request,
)
from .models import PayLink, PayLinkInvoice


async def wait_for_paid_invoices():
    invoice_queue = asyncio.Queue()
    register_invoice_listener(invoice_queue, "ext_lnurlp")

    while True:
        payment = await invoice_queue.get()
        try:
            await on_invoice_paid(payment)
        except Exception as exc:
            logger.warning("LNURLp payment notification failed: {}", type(exc).__name__)


async def on_invoice_paid(payment: Payment):
    if (
        not payment.extra
        or payment.extra.get("tag") != "lnurlp"
        or not payment.success
        or not payment.is_in
    ):
        return

    if payment.extra.get("wh_status"):
        # this webhook has already been sent
        return

    pay_link_id = payment.extra.get("link")
    if not pay_link_id:
        logger.error("Invoice paid. But no pay link id found.")
        return

    pay_link = await get_pay_link(pay_link_id)
    if not pay_link:
        logger.error(f"Invoice paid. But Pay link `{pay_link_id}` not found.")
        return

    # shortcut: no retries after a crash; add durable delivery when required.
    if not await claim_pay_link_invoice(
        PayLinkInvoice(
            payment_hash=payment.payment_hash,
            pay_link=pay_link.id,
            wallet_id=payment.wallet_id,
            amount=payment.amount,
        )
    ):
        logger.debug(
            "LNURLp invoice claim skipped: payment_hash={}, pay_link={}",
            payment.payment_hash,
            pay_link.id,
        )
        return

    zap_receipt = None
    if pay_link.zaps:
        try:
            zap_receipt = await send_zap(payment)
        except Exception as exc:
            logger.warning("LNURLp zap receipt failed: {}", type(exc).__name__)

    await send_webhook(
        payment, pay_link, zap_receipt.to_message() if zap_receipt else None
    )


async def send_webhook(payment: Payment, pay_link: PayLink, zap_receipt=None):
    if not pay_link.webhook_url:
        return

    try:
        url = httpx.URL(pay_link.webhook_url)
        headers = (
            json.loads(pay_link.webhook_headers) if pay_link.webhook_headers else {}
        )
        async with create_webhook_client(url) as client:
            response = await client.post(
                url,
                json={
                    "payment_hash": payment.payment_hash,
                    "payment_request": payment.bolt11,
                    "amount": payment.amount,
                    "comment": payment.extra.get("comment") if payment.extra else None,
                    "webhook_data": (
                        payment.extra.get("webhook_data") if payment.extra else None
                    ),
                    "lnurlp": pay_link.id,
                    "body": (
                        json.loads(pay_link.webhook_body)
                        if pay_link.webhook_body
                        else ""
                    ),
                    "zap_receipt": zap_receipt or "",
                },
                headers=headers,
            )
            await mark_webhook_sent(
                payment.checking_id,
                response.status_code,
                response.is_success,
                "Webhook delivered." if response.is_success else "Webhook failed.",
            )
    except Exception as exc:
        logger.warning("LNURLp webhook request failed: {}", type(exc).__name__)
        await mark_webhook_sent(
            payment.checking_id, -1, False, "Webhook request failed."
        )


async def mark_webhook_sent(
    checking_id: str, status: int, is_success: bool, reason_phrase=""
) -> None:
    payment = await get_payment(checking_id)
    extra = payment.extra or {}
    extra["wh_status"] = status  # keep for backwards compability
    extra["wh_success"] = is_success
    extra["wh_message"] = reason_phrase
    # Webhook responses can echo credentials into invoice-key-readable metadata.
    extra["wh_response"] = ""
    payment.extra = extra
    await update_payment(payment)


# NIP-57 - load the zap request
async def send_zap(payment: Payment):
    nostr = payment.extra.get("nostr") if payment.extra else None
    if not nostr:
        return

    settings = await get_or_create_lnurlp_settings()
    event = validate_zap_request(nostr, payment.amount, settings.public_key)
    assert event.pubkey
    invoice = bolt11_decode(payment.bolt11)
    if (
        invoice.payment_hash != payment.payment_hash
        or invoice.amount_msat != payment.amount
        or invoice.description_hash != hashlib.sha256(nostr.encode()).hexdigest()
    ):
        raise ValueError("Zap request does not match the paid invoice.")

    tags = [[tag[0], tag[1]] for tag in event.tags if tag[0] in {"p", "e", "a"}]
    tags.append(["P", event.pubkey])
    tags.append(["bolt11", payment.bolt11])
    tags.append(["description", nostr])

    zap_receipt = Event(
        kind=9735,
        tags=tags,
        content="",
        created_at=int(payment.updated_at.timestamp()),
    )

    zap_receipt.sign(settings.private_key.hex())
    relays = next(tag[1:] for tag in event.tags if tag[0] == "relays")[:50]
    for relay in relays:
        task_manager.create_task(
            _send_to_relay(relay, zap_receipt, settings.private_key)
        )

    return zap_receipt


async def _send_to_relay(relay_url: str, event: Event, private_key: PrivateKey) -> None:
    try:
        url = httpx.URL(relay_url)
        addresses = await resolve_relay_addresses(url)
        for address in addresses:
            connected = False
            try:
                async with websockets.connect(
                    relay_url,
                    host=address,
                    port=url.port or (443 if url.scheme == "wss" else 80),
                    proxy=None,
                    open_timeout=5,
                    close_timeout=1,
                    max_size=16384,
                ) as websocket:
                    connected = True
                    await websocket.send(event.to_message())
                    await _wait_for_ok(websocket, relay_url, event, private_key)
                return
            except (OSError, asyncio.TimeoutError):
                if connected or address == addresses[-1]:
                    raise
    except Exception as exc:
        # The exception message can carry the user-supplied relay URL (and any
        # token in it), so log the type only, as elsewhere in this extension.
        logger.warning("LNURLp relay delivery failed: {}", type(exc).__name__)


async def _wait_for_ok(
    websocket, relay_url: str, event: Event, private_key: PrivateKey
) -> None:
    """Wait for the relay's verdict, authenticating first if it asks (NIP-42).

    Relays that gate writes behind NIP-42 answer the first EVENT with an AUTH
    challenge. Reading that challenge as an acknowledgement made every delivery
    look successful while the event was never stored, so complete the handshake
    and re-publish before trusting the relay.
    """
    auth_event = None
    republished = False
    while True:
        message = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
        if not isinstance(message, list) or not message:
            continue
        if message[0] == "AUTH" and len(message) > 1 and auth_event is None:
            auth_event = Event(
                kind=22242,
                tags=[["relay", relay_url], ["challenge", message[1]]],
                content="",
                created_at=int(time.time()),
            )
            auth_event.sign(private_key.hex())
            await websocket.send(json.dumps(["AUTH", auth_event.to_dict()]))
        elif message[0] == "OK" and len(message) > 3:
            accepted, reason = message[2], message[3]
            if auth_event is not None and message[1] == auth_event.id:
                if not accepted:
                    raise ValueError(f"relay authentication failed: {reason}")
                if not republished:
                    await websocket.send(event.to_message())
                    republished = True
            elif message[1] == event.id:
                if accepted:
                    return
                if not republished and "auth-required" in (reason or ""):
                    # The relay wants authentication before it looks at the
                    # event; its AUTH challenge should arrive on this connection.
                    continue
                raise ValueError(f"relay rejected the event: {reason}")
        elif message[0] == "CLOSED":
            detail = message[1] if len(message) > 1 else ""
            raise ValueError(f"relay closed the connection: {detail}")
