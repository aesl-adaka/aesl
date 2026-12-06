"""HTTP endpoints for trial registration, activation, and Paystack payments."""

import json
import logging
import secrets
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
    PAID_PLANS,
    LicenseKey,
    Payment,
    Registration,
    plan_amount_pesewas,
    plan_duration,
    plan_label,
    trial_duration,
)
from .paystack import (
    PaystackError,
    initialize_transaction,
    valid_webhook_signature,
    verify_transaction,
)

logger = logging.getLogger(__name__)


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


def _admin_authorized(request: HttpRequest) -> bool:
    configured_key = str(getattr(settings, "ADMIN_API_KEY", "")).strip()
    provided_key = request.headers.get("X-Admin-Key", "").strip()

    return bool(
        configured_key
        and provided_key
        and secrets.compare_digest(provided_key, configured_key)
    )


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
            trial_ends_at=start + trial_duration(),
            last_seen_at=now,
        )
    else:
        # An existing registration keeps the server's dates. A client may only
        # move the trial *earlier* (for example when the app was first used
        # offline), and only if that date is after the last explicit reset.
        # The resulting end must also be earlier than the stored end, so stale
        # local state can never turn a 10-minute reset back into 30 days.
        if client_start and client_start < registration.trial_started_at:
            after_last_reset = (
                registration.trial_reset_at is None
                or client_start >= registration.trial_reset_at
            )

            if after_last_reset:
                candidate_end = client_start + trial_duration()

                if candidate_end < registration.trial_ends_at:
                    registration.trial_started_at = client_start
                    registration.trial_ends_at = candidate_end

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

        now = timezone.now()

        if key.activated_at is None:
            # A key that was bought but never pasted starts its term when it is
            # first used. A renewal stacks on top of any active licence.
            base = now
            if (
                registration.license_expires_at
                and registration.license_expires_at > now
            ):
                base = registration.license_expires_at

            key.expires_at = base + plan_duration(key.plan)
            key.activated_at = now
        elif not key.is_usable:
            # Do not 4xx here: the client needs the real (past) expiry date so
            # it can lock the gated features precisely.
            registration.last_seen_at = now
            registration.save(update_fields=["last_seen_at"])
            return JsonResponse(registration.registration_payload())

        key.registration = registration
        key.save(update_fields=["registration", "activated_at", "expires_at"])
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

    if key.activated_at is not None and not key.is_usable:
        return _json_error(
            "That licence key has expired. Renew on the website for a new key.", 410
        )

    now = timezone.now()

    if key.registration_id:
        registration = key.registration
        if registration.fingerprint != fingerprint:
            return _json_error(
                "That licence key is already active on another workstation.", 403
            )
    else:
        registration, _ = Registration.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "device_name": str(body.get("device_name") or "").strip()[:200],
                "trial_started_at": now,
                # A device that activates a paid key does not need a trial, so
                # do not create one that could resurface after the key expires.
                "trial_ends_at": now,
                "last_seen_at": now,
            },
        )

    # Start a brand-new key at activation time, not payment time. A renewal
    # stacks on top of any licence that is still active.
    base = now
    if registration.license_expires_at and registration.license_expires_at > now:
        base = registration.license_expires_at

    if key.activated_at is None:
        key.expires_at = base + plan_duration(key.plan)
        key.activated_at = now

    key.registration = registration
    key.save(update_fields=["registration", "activated_at", "expires_at"])

    registration.apply_license(key)
    registration.last_seen_at = now
    registration.save()

    return JsonResponse(key.activation_payload())


@require_GET
def admin_registrations(request: HttpRequest) -> JsonResponse:
    if not _admin_authorized(request):
        return _json_error("Owner access denied.", 403)

    registrations = [
        registration.admin_payload()
        for registration in Registration.objects.all()[:500]
    ]

    return JsonResponse({"registrations": registrations})


@csrf_exempt
@require_POST
def admin_reset_device(request: HttpRequest) -> JsonResponse:
    """Owner-only: clear a device's licence and restart its trial.

    The normal desktop flow never exposes this. It exists for testing the trial
    and for support staff who need to release a workstation from a key.
    """

    if not _admin_authorized(request):
        return _json_error("Owner access denied.", 403)

    body = _parse_body(request)
    fingerprint = str(body.get("fingerprint") or "").strip()

    if not fingerprint:
        return _json_error("A device fingerprint is required.")

    registration = Registration.objects.filter(fingerprint=fingerprint).first()

    if registration is None:
        return _json_error("That device is not registered.", 404)

    # Support staff can still request a shorter test trial from the Django
    # shell or admin API. Leave the field blank to use the normal configured
    # trial (30 days by default).
    raw_minutes = body.get("minutes")
    duration = trial_duration()

    if raw_minutes not in (None, ""):
        try:
            minutes = int(raw_minutes)
        except (TypeError, ValueError):
            return _json_error("Trial minutes must be a whole number.")

        if minutes <= 0:
            return _json_error("Trial minutes must be greater than zero.")

        duration = timedelta(minutes=minutes)

    revoked_keys = registration.reset_to_trial(duration)

    return JsonResponse(
        {
            "registration": registration.registration_payload(),
            "revoked_keys": [key.key for key in revoked_keys],
        }
    )


@csrf_exempt
@require_POST
def checkout_init(request: HttpRequest) -> JsonResponse:
    body = _parse_body(request)
    plan = str(body.get("plan") or "").strip().lower()
    email = str(body.get("email") or "").strip()

    if plan not in PAID_PLANS:
        return _json_error("Choose a valid subscription plan.")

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
        transaction_data = initialize_transaction(
            email=email,
            amount_pesewas=amount,
            reference=reference,
            callback_url=getattr(
                settings,
                "PAYSTACK_CALLBACK_URL",
                getattr(settings, "PAYMENT_CALLBACK_URL", ""),
            ),
            metadata={"plan": plan, "product": "Primus Presenter"},
        )
    except PaystackError as exc:
        payment.status = "failed"
        payment.save(update_fields=["status"])
        return _json_error(str(exc), 502)

    return JsonResponse(
        {
            "reference": reference,
            "authorization_url": transaction_data.get("authorization_url"),
            "access_code": transaction_data.get("access_code"),
        }
    )


def mark_payment_paid(
    payment: Payment, payload: dict[str, Any] | None = None
) -> Payment:
    """Record that Paystack confirmed the money, without creating a licence.

    This is the trusted "Paid on Paystack" indicator. The webhook and callback
    then call :func:`fulfil_payment` automatically; the admin console keeps a
    manual fallback for deliveries that never arrive.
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

    Called automatically by the webhook and callback, and manually by staff as
    a fallback. It is idempotent: if the payment was already fulfilled, the
    existing key is kept and a duplicate is never issued.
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
        sent = _send_license_email(locked, license_key)
        Payment.objects.filter(pk=locked.pk).update(email_sent=sent)
        locked.email_sent = sent

    return locked


# Backwards-compatible name used by older call sites/tests.
def _fulfil_payment(payment: Payment, payload: dict[str, Any]) -> Payment:
    return fulfil_payment(payment, payload, send_email=True)


def _send_license_email(payment: Payment, license_key: LicenseKey) -> bool:
    subject = "Your Primus Presenter licence key"
    valid_until = license_key.expires_at.strftime("%d %B %Y at %H:%M")
    message = (
        "Thank you for supporting Primus Presenter.\n\n"
        f"Plan: {plan_label(payment.plan)}\n"
        f"Licence key: {license_key.key}\n"
        f"Valid until: {valid_until}\n\n"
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
    except Exception as exc:  # pragma: no cover - depends on deployment mail config
        logger.exception(
            "Could not email licence %s to %s", license_key.pk, payment.email
        )
        Payment.objects.filter(pk=payment.pk).update(
            email_error=str(exc)[:2000]
        )
        return False

    Payment.objects.filter(pk=payment.pk).update(email_error="")
    return True


def resend_license_email(payment: Payment) -> bool:
    """Retry delivery of an existing licence email without creating a new key."""

    if not payment.license_key_id:
        return False

    sent = _send_license_email(payment, payment.license_key)
    Payment.objects.filter(pk=payment.pk).update(email_sent=sent)
    payment.email_sent = sent
    return sent


@require_GET
def checkout_callback(request: HttpRequest) -> HttpResponse:
    reference = request.GET.get("reference", "").strip()

    if not reference:
        return _json_error("A payment reference is required.")

    payment = Payment.objects.filter(reference=reference).first()

    if payment is None:
        return _json_error("That payment reference was not found.", 404)

    payload: dict[str, Any] | None = None

    if payment.status not in {"paid", "success"}:
        try:
            payload = verify_transaction(reference)
        except PaystackError as exc:
            return _json_error(str(exc), 502)

        if payload.get("status") == "success":
            expected = plan_amount_pesewas(payment.plan)
            try:
                paid_amount = int(payload.get("amount") or 0)
            except (TypeError, ValueError):
                paid_amount = 0

            if payload.get("currency") != "GHS" or paid_amount != expected:
                return _json_error(
                    "The payment amount or currency did not match the plan.", 400
                )

            payment = mark_payment_paid(payment, payload)
        else:
            payment.status = "failed"
            payment.raw_payload = payload
            payment.save(update_fields=["status", "raw_payload"])

    if (
        payment.status == "paid"
        and getattr(settings, "PRIMUS_AUTO_FULFIL", True)
    ):
        try:
            payment = fulfil_payment(payment, payload, send_email=True)
        except Exception:
            # The money is safe and the payment stays "paid"; staff can retry.
            logger.exception(
                "Automatic licence fulfilment failed for %s", payment.reference
            )

    target = getattr(
        settings,
        "PAYMENT_RETURN_URL",
        getattr(settings, "PAYMENT_CALLBACK_URL", ""),
    )
    separator = "&" if "?" in target else "?"

    if payment.status == "success" and payment.license_key_id:
        target = (
            f"{target}{separator}reference={payment.reference}"
            f"&status=success&key={payment.license_key.key}"
        )
    elif payment.status in {"paid", "success"}:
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

    event_name = event.get("event")
    data = event.get("data") or {}
    reference = str(data.get("reference") or "").strip()

    if event_name == "charge.failed":
        if reference:
            Payment.objects.filter(reference=reference).exclude(
                status="success"
            ).update(status="failed", raw_payload=data)
        logger.info("Paystack charge failed: %s", reference or "(no reference)")
        return JsonResponse({"received": True, "failed": True})

    if event_name != "charge.success":
        return JsonResponse({"received": True, "ignored": True})

    if not reference:
        logger.warning("Paystack webhook arrived without a reference")
        return JsonResponse({"received": True, "ignored": True})

    payment = Payment.objects.filter(reference=reference).first()

    if payment is None:
        logger.error("Paystack webhook for unknown reference %s", reference)
        return JsonResponse({"received": True, "found": False})

    if payment.status == "success" and payment.license_key_id:
        return JsonResponse({"received": True, "fulfilled": True})

    expected = plan_amount_pesewas(payment.plan)

    try:
        paid_amount = int(data.get("amount") or 0)
    except (TypeError, ValueError):
        paid_amount = 0

    if (
        data.get("status") != "success"
        or data.get("currency") != "GHS"
        or paid_amount != expected
    ):
        logger.error(
            "Paystack webhook mismatch for %s: status=%s currency=%s "
            "amount=%s expected=%s",
            reference,
            data.get("status"),
            data.get("currency"),
            paid_amount,
            expected,
        )
        return JsonResponse({"received": True, "amount_ok": False})

    try:
        payment = mark_payment_paid(payment, data)
    except Exception:
        logger.exception("Paystack payment record update failed for %s", reference)
        return _json_error("Payment record update failed.", 500)

    if getattr(settings, "PRIMUS_AUTO_FULFIL", True):
        try:
            payment = fulfil_payment(payment, data, send_email=True)
        except Exception:
            logger.exception("Paystack licence fulfilment failed for %s", reference)
            return _json_error("Licence fulfilment failed.", 500)

    logger.info(
        "Paystack payment confirmed: %s (%s), fulfilled=%s",
        reference,
        payment.plan,
        payment.is_verified,
    )
    return JsonResponse(
        {
            "received": True,
            "paid": True,
            "fulfilled": payment.is_verified,
            "email_sent": payment.email_sent,
        }
    )


@require_GET
def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {
            "status": "ok",
            "trial_days": settings.TRIAL_DAYS,
            "paystack_configured": bool(settings.PAYSTACK_SECRET_KEY),
            "admin_configured": bool(settings.ADMIN_API_KEY),
        }
    )
