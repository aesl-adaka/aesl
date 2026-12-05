"""Staff-only web console for the Primus Presenter licensing service.

The desktop client and the Paystack integration use the JSON endpoints in
:mod:`licensing.views`. This module adds a small, session-authenticated
dashboard so an administrator can sign in with their Django account and inspect
trials, licence keys, and payments without touching the raw API.
"""

from __future__ import annotations

import logging
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .models import LicenseKey, Payment, Registration

PAGE_SIZE = 15
TABS = ("devices", "keys", "payments")
PAYMENT_STATUSES = {choice[0] for choice in Payment.STATUS_CHOICES}

logger = logging.getLogger(__name__)


def staff_required(view_func):
    """Require an authenticated user whose account is marked as staff."""

    @login_required(login_url="licensing_admin:login")
    @wraps(view_func)
    def _wrapped(request: HttpRequest, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied(
                "Your account does not have access to the licensing console."
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def _safe_next(request: HttpRequest) -> str:
    """Return the ``next`` URL only when it points back at this host."""

    candidate = request.POST.get("next") or request.GET.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return ""


def licensing_login(request: HttpRequest) -> HttpResponse:
    """Sign a staff member in to the licensing console."""

    if request.user.is_authenticated and request.user.is_staff:
        return redirect("licensing_admin:dashboard")

    next_url = _safe_next(request)
    form = AuthenticationForm(request, data=request.POST or None)
    error = ""

    if request.method == "POST" and form.is_valid():
        user = authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password"],
        )

        if user is None:
            error = "The username or password was not correct."
        elif not user.is_staff:
            error = (
                "That account can sign in to the website but it does not have "
                "staff access to the licensing console."
            )
        else:
            auth_login(request, user)
            messages.success(
                request,
                f"Welcome back, {user.get_full_name() or user.get_username()}.",
            )
            return redirect(next_url or reverse("licensing_admin:dashboard"))

    context = {
        "form": form,
        "error": error,
        "next": next_url,
        "trial_days": settings.TRIAL_DAYS,
        "monthly_price": settings.MONTHLY_PRICE_PESEWAS // 100,
        "yearly_price": settings.YEARLY_PRICE_PESEWAS // 100,
    }
    return render(request, "licensing/login.html", context)


@require_POST
def licensing_logout(request: HttpRequest) -> HttpResponse:
    """Sign the current user out. POST-only so links cannot log users out."""

    auth_logout(request)
    messages.info(request, "You have been signed out of the licensing console.")
    return redirect("licensing_admin:login")


def _registration_filters(now):
    active = Q(license_expires_at__gt=now)
    trial = Q(trial_ends_at__gt=now) & ~active
    expired = Q(trial_ends_at__lte=now) & ~active
    return active, trial, expired


def _dashboard_context(request: HttpRequest) -> dict:
    now = timezone.now()
    active, trial, expired = _registration_filters(now)

    tab = request.GET.get("tab", "devices")
    if tab not in TABS:
        tab = "devices"

    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()

    registrations = Registration.objects.all()
    keys = LicenseKey.objects.all()
    payments = Payment.objects.all()

    revenue = payments.filter(status__in=["paid", "success"]).aggregate(
        total=Sum("amount_pesewas")
    )
    stats = {
        "devices_total": registrations.count(),
        "devices_active": registrations.filter(active).count(),
        "devices_trial": registrations.filter(trial).count(),
        "devices_expired": registrations.filter(expired).count(),
        "keys_total": keys.count(),
        "keys_usable": keys.filter(expires_at__gt=now).count(),
        "keys_bound": keys.filter(registration__isnull=False).count(),
        "payments_total": payments.count(),
        "payments_paid": payments.filter(status="paid").count(),
        "payments_success": payments.filter(status="success").count(),
        "revenue_ghs": f"{(revenue['total'] or 0) / 100:,.2f}",
    }

    if tab == "devices":
        records = registrations
        if query:
            records = records.filter(
                Q(device_name__icontains=query)
                | Q(fingerprint__icontains=query)
                | Q(email__icontains=query)
                | Q(license_key__icontains=query)
            )
        if status == "active":
            records = records.filter(active)
        elif status == "trial":
            records = records.filter(trial)
        elif status == "expired":
            records = records.filter(expired)
        records = records.order_by("-created_at")
        filter_options = [
            ("active", "Active licence"),
            ("trial", "On trial"),
            ("expired", "Expired"),
        ]
        search_placeholder = "Search device, email, fingerprint, or licence key"
        panel_title = "Registered devices"
        panel_copy = "Every machine that has started a trial or activated a key."
    elif tab == "keys":
        records = keys
        if query:
            records = records.filter(
                Q(key__icontains=query)
                | Q(email__icontains=query)
                | Q(payment_reference__icontains=query)
            )
        if status == "usable":
            records = records.filter(expires_at__gt=now)
        elif status == "expired":
            records = records.filter(expires_at__lte=now)
        elif status == "bound":
            records = records.filter(registration__isnull=False)
        elif status == "unbound":
            records = records.filter(registration__isnull=True)
        records = records.select_related("registration").order_by("-created_at")
        filter_options = [
            ("usable", "Usable"),
            ("expired", "Expired"),
            ("bound", "Activated on a device"),
            ("unbound", "Not activated"),
        ]
        search_placeholder = "Search licence key, email, or payment reference"
        panel_title = "Licence keys"
        panel_copy = "Keys issued by Paystack and the machines they are bound to."
    else:
        records = payments
        if query:
            records = records.filter(
                Q(reference__icontains=query)
                | Q(email__icontains=query)
                | Q(paystack_reference__icontains=query)
                | Q(license_key__key__icontains=query)
            )
        if status in PAYMENT_STATUSES:
            records = records.filter(status=status)
        records = records.select_related("license_key").order_by("-created_at")
        filter_options = [
            ("paid", "Not verified · paid on Paystack"),
            ("success", "Verified · licence sent"),
            ("pending", "Pending"),
            ("failed", "Failed"),
            ("abandoned", "Abandoned"),
        ]
        search_placeholder = "Search reference, email, or licence key"
        panel_title = "Paystack payments"
        panel_copy = (
            "Paystack shows Paid for money it confirmed. A payment stays "
            "Not verified until you press Verify & send to create the licence "
            "and email it."
        )

    paginator = Paginator(records, PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    return {
        "tab": tab,
        "query": query,
        "status": status,
        "page_obj": page_obj,
        "stats": stats,
        "filter_options": filter_options,
        "search_placeholder": search_placeholder,
        "panel_title": panel_title,
        "panel_copy": panel_copy,
        "trial_days": settings.TRIAL_DAYS,
        "paystack_configured": bool(settings.PAYSTACK_SECRET_KEY),
        "today": now,
    }


@staff_required
def dashboard(request: HttpRequest) -> HttpResponse:
    """Overview of trials, licence keys, and payments."""

    return render(request, "licensing/dashboard.html", _dashboard_context(request))


@staff_required
@require_POST
def verify_payment(request: HttpRequest, payment_id: int) -> HttpResponse:
    """Confirm a payment with Paystack, then issue and email its licence key.

    Staff can use this on ``paid`` records (Paystack already confirmed the
    money but no licence was issued) and on ``pending`` records when the
    webhook/callback never arrived. Paystack is always re-checked before a
    licence is created, unless the record is already marked paid and Paystack
    cannot be reached.
    """

    from .paystack import PaystackError, verify_transaction
    from .views import (
        fulfil_payment,
        mark_payment_paid,
        plan_amount_pesewas,
        resend_license_email,
    )

    target = reverse("licensing_admin:dashboard") + "?tab=payments"

    payment = Payment.objects.filter(pk=payment_id).first()
    if payment is None:
        messages.error(request, "That payment record was not found.")
        return redirect(target)

    if payment.is_verified:
        if payment.email_sent:
            messages.info(
                request,
                f"Payment {payment.reference} is already verified "
                f"(key: {payment.license_key.key}).",
            )
            return redirect(target)

        if resend_license_email(payment):
            messages.success(
                request,
                f"Licence {payment.license_key.key} re-sent to {payment.email}.",
            )
        else:
            messages.warning(
                request,
                f"Licence {payment.license_key.key} exists, but the email to "
                f"{payment.email} could not be sent. Share the key manually.",
            )
        return redirect(target)

    payload = None
    # Best-effort: confirm with Paystack so we do not issue a key for a bad record.
    try:
        payload = verify_transaction(payment.reference)
    except PaystackError as exc:
        # If Paystack cannot be reached, only proceed when this record was
        # already confirmed as paid (e.g. by the webhook).
        if payment.status != "paid":
            messages.error(
                request,
                f"Could not confirm with Paystack ({exc}). If the Paystack "
                "dashboard shows this payment as successful, try again once "
                "Paystack is reachable.",
            )
            return redirect(target)
        messages.warning(
            request,
            f"Paystack could not be reached ({exc}); proceeding because the "
            "record is already marked paid.",
        )

    if payload is not None:
        if payload.get("status") != "success":
            messages.error(
                request,
                f"Paystack still reports this payment as "
                f"'{payload.get('status')}'. Licence was not issued.",
            )
            return redirect(target)

        try:
            paid_amount = int(payload.get("amount") or 0)
        except (TypeError, ValueError):
            paid_amount = 0
        if (
            payload.get("currency") != "GHS"
            or paid_amount != plan_amount_pesewas(payment.plan)
        ):
            messages.error(
                request,
                "The Paystack amount or currency does not match the plan. "
                "Licence was not issued.",
            )
            return redirect(target)

        payment = mark_payment_paid(payment, payload)

    try:
        payment = fulfil_payment(payment, payload, send_email=True)
    except Exception:
        logger.exception("Manual licence fulfilment failed for %s", payment.reference)
        messages.error(
            request,
            "The payment is confirmed, but creating or emailing the licence "
            "failed. Press Verify again to retry.",
        )
        return redirect(target)

    if payment.email_sent:
        messages.success(
            request,
            f"Verified. Licence {payment.license_key.key} created and emailed "
            f"to {payment.email}.",
        )
    else:
        messages.warning(
            request,
            f"Verified. Licence {payment.license_key.key} was created, but the "
            f"email to {payment.email} could not be sent. Share the key with "
            "the customer manually.",
        )
    return redirect(target)
