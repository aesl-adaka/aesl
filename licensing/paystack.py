"""Thin wrapper around the Paystack transaction API."""

import hashlib
import hmac
from typing import Any

import requests
from django.conf import settings


class PaystackError(Exception):
    pass


def _headers() -> dict[str, str]:
    if not settings.PAYSTACK_SECRET_KEY:
        raise PaystackError(
            "PAYSTACK_SECRET_KEY is not configured on the licence server."
        )

    return {
        "Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}",
        "Content-Type": "application/json",
    }


def initialize_transaction(
    *,
    email: str,
    amount_pesewas: int,
    reference: str,
    callback_url: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a Paystack checkout and return its ``authorization_url``."""

    payload = {
        "email": email,
        "amount": amount_pesewas,
        "currency": "GHS",
        "reference": reference,
        "callback_url": callback_url,
        "metadata": metadata or {},
    }

    try:
        response = requests.post(
            f"{settings.PAYSTACK_BASE_URL}/transaction/initialize",
            json=payload,
            headers=_headers(),
            timeout=20,
        )
    except requests.RequestException as exc:
        raise PaystackError("Could not reach Paystack. Try again shortly.") from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise PaystackError("Paystack returned an unreadable response.") from exc

    if not response.ok or not body.get("status"):
        message = body.get("message") or "Paystack rejected the checkout."
        raise PaystackError(message)

    return body["data"]


def verify_transaction(reference: str) -> dict[str, Any]:
    """Fetch a transaction so callbacks and webhooks can trust its status."""

    try:
        response = requests.get(
            f"{settings.PAYSTACK_BASE_URL}/transaction/verify/{reference}",
            headers=_headers(),
            timeout=20,
        )
    except requests.RequestException as exc:
        raise PaystackError("Could not reach Paystack to verify the payment.") from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise PaystackError("Paystack returned an unreadable response.") from exc

    if not response.ok or not body.get("status"):
        message = body.get("message") or "Paystack could not verify the payment."
        raise PaystackError(message)

    return body["data"]


def valid_webhook_signature(raw_body: bytes, signature: str | None) -> bool:
    """Paystack signs webhook bodies with HMAC-SHA512 of the raw bytes."""

    if not settings.PAYSTACK_SECRET_KEY or not signature:
        return False

    computed = hmac.new(
        settings.PAYSTACK_SECRET_KEY.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()

    return hmac.compare_digest(computed, signature)
