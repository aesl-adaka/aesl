"""HTTP endpoints for trial registration, activation, and Paystack payments."""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import (
    LicenseKey,
    Payment,
    Registration,
    plan_amount_pesewas,
    plan_duration,
)
from .paystack import (
    PaystackError,
    initialize_transaction,
    valid_webhook_signature,
    verify_transaction,
)

logger = logging.getLogger(__name__)

TRIAL_DAYS = settings.TRIAL_DAYS


def _json_error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"detail": message}, status=status)


def _parse_body(request: HttpRequest) -> dict[str, Any]:
    if not request.body:
        return {}

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}

    return payload if isinstance(payload, dict) else {}


def _parse_datetime(value: Any):
    if not isinstance(value, str) or not value.strip():
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None

    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, UTC)

    return parsed


def _normalize_key(value: Any) -> str:
    return str(value or "").strip().upper()


def _sync_license(registration: Registration) -> None:
    """Refresh the denormalised expiry from the newest bound key."""

    if not registration.license_key:
        return

    key = LicenseKey.objects.filter(key=registration.license_key).first()

    if key is None:
        return

    registration.license_expires_at = key.expires_at
    registration.plan = key.plan


@csrf_exempt
@require_POST
def register_device(request: HttpRequest) -> JsonResponse:
    body = _parse_body(request)
    fingerprint = str(body.get("fingerprint") or "").strip()

    if not fingerprint:
        return _json_error("A device fingerprint is required.")

    now = timezone.now()
    client_start = _parse_datetime(body.get("trial_started_at"))
    device_name = str(body.get("device_name") or "").strip()[:200]

    registration = Registration.objects.filter(fingerprint=fingerprint).first()

    if registration is None:
        start = client_start if client_start and client_start <= now else now
        registration = Registration.objects.create(
            fingerprint=fingerprint,
            device_name=device_name,
            trial_started_at=start,
            trial_ends_at=start + timedelta(days=TRIAL_DAYS),
            last_seen_at=now,
        )
    else:
        # The earliest trial start always wins, so a wiped local state cannot
        # hand the same machine a second 30-day window.
        if client_start and client_start < registration.trial_started_at:
            registration.trial_started_at = client_start
            registration.trial_ends_at = client_start + timedelta(days=TRIAL_DAYS)

        if device_name:
            registration.device_name = device_name

        registration.last_seen_at = now
        _sync_license(registration)
        registration.save()

    return JsonResponse(registration.registration_payload())


@csrf_exempt
@require_POST
def validate_license(request: HttpRequest) -> JsonResponse:
    body = _parse_body(request)
    fingerprint = str(body.get("fingerprint") or "").strip()
    license_key = _normalize_key(body.get("license_key"))

    if not fingerprint:
        return _json_error("A device fingerprint is required.")

    registration = Registration.objects.filter(fingerprint=fingerprint).first()

    if registration is None:
        return _json_error("This device has not registered a trial yet.", 404)

    if license_key and registration.license_key != license_key:
        # The key may be newer than the one stored locally (for example after a
        # renewal email). Accept it only when it is not bound elsewhere.
        key = LicenseKey.objects.filter(key=license_key).first()

        if key is None:
            return _json_error("That licence key was not found.", 404)

        if key.registration_id and key.registration_id != registration.id:
            return _json_error(
                "That licence key is already active on another workstation.", 403
            )

        if not key.is_usable:
            return _json_error("That licence key has expired.", 410)

        key.registration = registration
        key.activated_at = key.activated_at or timezone.now()
        key.save(update_fields=["registration", "activated_at"])
        registration.apply_license(key)

    registration.last_seen_at = timezone.now()
    registration.save()

    return JsonResponse(registration.registration_payload())


@csrf_exempt
@require_POST
def activate_license(request: HttpRequest) -> JsonResponse:
    body = _parse_body(request)
    fingerprint = str(body.get("fingerprint") or "").strip()
    license_key = _normalize_key(body.get("license_key"))

    if not fingerprint:
        return _json_error("A device fingerprint is required.")

    if not license_key:
        return _json_error("Enter the licence key from your email.")

    key = LicenseKey.objects.filter(key=license_key).first()

    if key is None:
        return _json_error(
            "That licence key was not found. Check the key in your receipt.", 404
        )

    if not key.is_usable:
        return _json_error(
            "That licence key has expired. Renew on the website for a new key.", 410
        )

    if key.registration_id:
        registration = key.registration
        if registration.fingerprint != fingerprint:
            return _json_error(
                "That licence key is already active on another workstation.", 403
            )
    else:
        now = timezone.now()
        registration, _ = Registration.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "device_name": str(body.get("device_name") or "").strip()[:200],
                "trial_started_at": now,
                "trial_ends_at": now + timedelta(days=TRIAL_DAYS),
                "last_seen_at": now,
            },
        )
        key.registration = registration
        key.activated_at = now
        key.save(update_fields=["registration", "activated_at"])

    registration.apply_license(key)
    registration.last_seen_at = timezone.now()
    registration.save()

    return JsonResponse(key.activation_payload())


@require_GET
def admin_registrations(request: HttpRequest) -> JsonResponse:
    configured_key = settings.ADMIN_API_KEY.strip()
    provided_key = request.headers.get("X-Admin-Key", "").strip()

    if not configured_key or not provided_key or provided_key != configured_key:
        return _json_error("Owner access denied.", 403)

    registrations = [
        registration.admin_payload()
        for registration in Registration.objects.all()[:500]
    ]

    return JsonResponse({"registrations": registrations})


@csrf_exempt
@require_POST
def checkout_init(request: HttpRequest) -> JsonResponse:
    body = _parse_body(request)
    plan = str(body.get("plan") or "").strip().lower()
    email = str(body.get("email") or "").strip()

    if plan not in {"monthly", "yearly"}:
        return _json_error("Choose the monthly or yearly plan.")

    if "@" not in email or len(email) > 254:
        return _json_error("Enter the email address for your receipt.")

    amount = plan_amount_pesewas(plan)
    reference = f"primus_{uuid.uuid4().hex}"

    payment = Payment.objects.create(
        reference=reference,
        email=email,
        plan=plan,
        amount_pesewas=amount,
    )

    try:
        transaction = initialize_transaction(
            email=email,
            amount_pesewas=amount,
            reference=reference,
            callback_url=settings.PAYMENT_CALLBACK_URL,
            metadata={"plan": plan, "product": "Primus Presenter"},
        )
    except PaystackError as exc:
        payment.status = "failed"
        payment.save(update_fields=["status"])
        return _json_error(str(exc), 502)

    return JsonResponse(
        {
            "reference": reference,
            "authorization_url": transaction.get("authorization_url"),
            "access_code": transaction.get("access_code"),
        }
    )


def mark_payment_paid(
    payment: Payment, payload: dict[str, Any] | None = None
) -> Payment:
    """Record that Paystack confirmed the money, without creating a licence.

    The admin console uses this as the trusted "Paid on Paystack" indicator.
    Licence creation and email delivery are a separate, manual verification step
    so a delivery/config issue never blocks confirmation of the payment.
    """

    with transaction.atomic():
        locked = Payment.objects.select_for_update().get(pk=payment.pk)

        if locked.status == "success" and locked.license_key_id:
            return locked

        locked.status = "paid"
        locked.paid_at = locked.paid_at or timezone.now()
        if payload is not None:
            locked.paystack_reference = str(
                payload.get("reference") or locked.reference
            )
            locked.raw_payload = payload
        locked.save(
            update_fields=["status", "paid_at", "paystack_reference", "raw_payload"]
        )
        return locked


def fulfil_payment(
    payment: Payment,
    payload: dict[str, Any] | None = None,
    *,
    send_email: bool = True,
) -> Payment:
    """Create a fresh licence key for a paid Paystack payment.

    This is the manual "verify & issue licence" step used by staff. It is
    idempotent: if the payment was already fulfilled, the existing key is kept.
    """

    with transaction.atomic():
        locked = Payment.objects.select_for_update().get(pk=payment.pk)

        if locked.status == "success" and locked.license_key_id:
            return locked

        if payload is not None:
            locked.paystack_reference = str(
                payload.get("reference") or locked.reference
            )
            locked.raw_payload = payload

        now = timezone.now()
        license_key = LicenseKey.objects.create(
            email=locked.email,
            plan=locked.plan,
            expires_at=now + plan_duration(locked.plan),
            payment_reference=locked.reference,
        )

        locked.status = "success"
        locked.paid_at = locked.paid_at or now
        locked.license_key = license_key
        locked.save()

    # Commit the licence first. Email must never roll back the payment.
    if send_email:
        # Expose the delivery result to callers that want to report it.
        locked.email_sent = _send_license_email(locked, license_key)

    return locked


# Backwards-compatible name used by older call sites/tests.
def _fulfil_payment(payment: Payment, payload: dict[str, Any]) -> Payment:
    return fulfil_payment(payment, payload, send_email=True)


def _send_license_email(payment: Payment, license_key: LicenseKey) -> bool:
    subject = "Your Primus Presenter licence key"
    message = (
        "Thank you for supporting Primus Presenter.\n\n"
        f"Plan: {payment.plan.title()}\n"
        f"Licence key: {license_key.key}\n"
        f"Valid until: {license_key.expires_at:%d %B %Y}\n\n"
        "Open Primus Presenter, go to Settings → Billing & licence, and paste "
        "the key to unlock the remote, timer, camera, PDF, announcements, "
        "interlinear, and Scripture importing.\n\n"
        "Every renewal issues a new key. Keep this email for your records.\n"
    )

    try:
        send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [payment.email],
            fail_silently=False,
        )
    except Exception:  # pragma: no cover - depends on deployment mail config
        logger.exception(
            "Could not email licence key %s to %s", license_key.key, payment.email
        )
        return False
    return True


@require_GET
def checkout_callback(request: HttpRequest) -> HttpResponse:
    reference = request.GET.get("reference", "").strip()

    if not reference:
        return _json_error("A payment reference is required.")

    payment = Payment.objects.filter(reference=reference).first()

    if payment is None:
        return _json_error("That payment reference was not found.", 404)

    if payment.status not in {"paid", "success"}:
        try:
            payload = verify_transaction(reference)
        except PaystackError as exc:
            return _json_error(str(exc), 502)

        if payload.get("status") == "success":
            expected = plan_amount_pesewas(payment.plan)
            if int(payload.get("amount") or 0) < expected:
                return _json_error("The payment amount did not match the plan.", 400)
            payment = mark_payment_paid(payment, payload)
        else:
            payment.status = "failed"
            payment.raw_payload = payload
            payment.save(update_fields=["status", "raw_payload"])

    target = settings.PAYMENT_CALLBACK_URL
    separator = "&" if "?" in target else "?"

    if payment.status == "success" and payment.license_key_id:
        target = (
            f"{target}{separator}reference={payment.reference}"
            f"&key={payment.license_key.key}"
        )
    elif payment.status == "paid":
        target = f"{target}{separator}reference={payment.reference}&status=paid"
    else:
        target = f"{target}{separator}reference={payment.reference}&status=failed"

    response = HttpResponse(status=302)
    response["Location"] = target
    return response


@csrf_exempt
@require_POST
def paystack_webhook(request: HttpRequest) -> JsonResponse:
    signature = request.headers.get("X-Paystack-Signature")

    if not valid_webhook_signature(request.body, signature):
        logger.warning("Paystack webhook rejected: invalid signature")
        return _json_error("Invalid webhook signature.", 401)

    try:
        event = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        logger.warning("Paystack webhook rejected: invalid JSON body")
        return _json_error("Invalid webhook body.", 400)

    if event.get("event") != "charge.success":
        return JsonResponse({"received": True})

    data = event.get("data") or {}
    reference = str(data.get("reference") or "").strip()

    if not reference:
        logger.warning("Paystack webhook arrived without a reference")
        return JsonResponse({"received": True})

    payment = Payment.objects.filter(reference=reference).first()

    if payment is None:
        logger.error("Paystack webhook for unknown reference %s", reference)
        return JsonResponse({"received": True, "found": False})

    expected = plan_amount_pesewas(payment.plan)

    if int(data.get("amount") or 0) < expected:
        logger.error(
            "Paystack amount mismatch for %s: got %s, expected %s",
            reference,
            data.get("amount"),
            expected,
        )
        return JsonResponse({"received": True, "amount_ok": False})

    try:
        mark_payment_paid(payment, data)
    except Exception:
        logger.exception("Paystack payment record update failed for %s", reference)
        return _json_error("Payment record update failed.", 500)

    logger.info("Paystack payment confirmed: %s (%s)", reference, payment.plan)
    return JsonResponse({"received": True, "paid": True})


@require_GET
def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {
            "status": "ok",
            "trial_days": TRIAL_DAYS,
            "paystack_configured": bool(settings.PAYSTACK_SECRET_KEY),
            "admin_configured": bool(settings.ADMIN_API_KEY),
        }
    )
