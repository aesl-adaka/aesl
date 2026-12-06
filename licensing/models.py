"""Database models for trial registration, licence keys, and Paystack payments.

The server is the authority on when a trial started. A machine registers once
with its fingerprint; later re-registrations can only move the trial start
*earlier*, never later, so deleting local files cannot reset the 30 days.
"""

import secrets
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TEST_PLAN = "test5"
TEST_PLAN_MINUTES = 5
TEST_PLAN_PRICE_PESEWAS = 100  # GHS 1.00, the Paystack minimum
PLAN_CHOICES = [
    ("trial", "Trial"),
    ("monthly", "Monthly"),
    ("yearly", "Yearly"),
    (TEST_PLAN, "5-minute test"),
]
PAID_PLANS = ("monthly", "yearly", TEST_PLAN)
PLAN_LABELS = {
    "trial": "Trial",
    "monthly": "Monthly",
    "yearly": "Yearly",
    TEST_PLAN: "5-minute test",
}


def generate_license_key() -> str:
    """Return a human-readable key such as PRIMUS-ABCD-EFGH-JKLM-NPQR."""

    groups = [
        "".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(4)
    ]
    return "PRIMUS-" + "-".join(groups)


def trial_duration() -> timedelta:
    """Return the configured trial length in days."""

    return timedelta(days=int(settings.TRIAL_DAYS))


def plan_duration(plan: str) -> timedelta:
    """Return the licence length for a paid plan."""

    if plan == TEST_PLAN:
        return timedelta(minutes=TEST_PLAN_MINUTES)

    return timedelta(days=365 if plan == "yearly" else 30)


def plan_amount_pesewas(plan: str) -> int:
    if plan == TEST_PLAN:
        return int(
            getattr(settings, "TEST5_PRICE_PESEWAS", TEST_PLAN_PRICE_PESEWAS)
        )
    if plan == "yearly":
        return settings.YEARLY_PRICE_PESEWAS
    return settings.MONTHLY_PRICE_PESEWAS


def plan_label(plan: str) -> str:
    """Return the human-readable label used in emails and receipts."""

    return PLAN_LABELS.get(plan, plan.title())


class Registration(models.Model):
    """One row per machine fingerprint."""

    fingerprint = models.CharField(max_length=128, unique=True)
    device_name = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    plan = models.CharField(max_length=16, choices=PLAN_CHOICES, default="trial")
    trial_started_at = models.DateTimeField()
    trial_ends_at = models.DateTimeField()
    # Set whenever staff explicitly reset this device. Client-supplied trial
    # dates from before this moment are ignored, so a stale local state cannot
    # turn a short test trial back into 30 days.
    trial_reset_at = models.DateTimeField(null=True, blank=True)
    license_key = models.CharField(max_length=64, blank=True, db_index=True)
    license_expires_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.device_name or 'Unknown device'} · {self.fingerprint[:12]}"

    @property
    def status(self) -> str:
        now = timezone.now()

        if self.license_expires_at and self.license_expires_at > now:
            return "active"
        # A device that has ever held a licence never falls back to trial days.
        # Otherwise a short licence (the 5-minute test plan, or a monthly term
        # that runs out early) would silently re-enable the leftover trial.
        if not self.license_key and self.trial_ends_at > now:
            return "trial"
        return "expired"

    def apply_license(self, license_key: "LicenseKey") -> None:
        now = timezone.now()
        self.license_key = license_key.key
        self.license_expires_at = license_key.expires_at
        self.plan = license_key.plan
        # Using a licence ends the free trial permanently. When the licence
        # later expires the app must report "expired", not the unused trial.
        # Staff can still hand back a fresh trial with reset_to_trial().
        if self.trial_ends_at > now:
            self.trial_ends_at = now
        if license_key.email and not self.email:
            self.email = license_key.email

    def reset_to_trial(self, duration: timedelta) -> list["LicenseKey"]:
        """Clear this device's licence and start a fresh trial.

        Any key that could still licence the device is revoked and unbound
        first, so the desktop cannot immediately re-activate it. The key rows
        are kept for payment history and are returned to the caller so staff
        can see (and re-issue) them.
        """

        now = timezone.now()
        keys = list(
            LicenseKey.objects.filter(
                Q(registration=self) | Q(key=self.license_key)
            ).distinct()
        )

        if keys:
            # Mark the keys as activated as well as expired. Otherwise a key
            # that was never activated would hit the "start a new term" branch
            # in validate_license and silently re-licence the device.
            LicenseKey.objects.filter(
                id__in=[key.id for key in keys]
            ).update(expires_at=now, registration=None, activated_at=now)

        self.trial_started_at = now
        self.trial_ends_at = now + duration
        self.trial_reset_at = now
        self.license_key = ""
        self.license_expires_at = None
        self.plan = "trial"
        self.last_seen_at = now
        self.save(
            update_fields=[
                "trial_started_at",
                "trial_ends_at",
                "trial_reset_at",
                "license_key",
                "license_expires_at",
                "plan",
                "last_seen_at",
            ]
        )

        return keys

    def registration_payload(self) -> dict:
        return {
            "fingerprint": self.fingerprint,
            "device_name": self.device_name,
            "trial_started_at": self.trial_started_at.isoformat(),
            "trial_ends_at": self.trial_ends_at.isoformat(),
            "license_key": self.license_key,
            "license_expires_at": (
                self.license_expires_at.isoformat()
                if self.license_expires_at
                else None
            ),
            "plan": self.plan,
            "status": self.status,
        }

    def admin_payload(self) -> dict:
        return {
            "fingerprint": self.fingerprint,
            "device_name": self.device_name,
            "email": self.email,
            "plan": self.plan,
            "status": self.status,
            "trial_started_at": self.trial_started_at.isoformat(),
            "trial_ends_at": self.trial_ends_at.isoformat(),
            "license_expires_at": (
                self.license_expires_at.isoformat()
                if self.license_expires_at
                else None
            ),
            "last_seen_at": self.last_seen_at.isoformat(),
            "created_at": self.created_at.isoformat(),
        }


class LicenseKey(models.Model):
    """A key created after a successful Paystack payment.

    Keys are unbound until the customer pastes one into the desktop app. Every
    payment creates a fresh key, which is how renewals rotate the credential.
    """

    key = models.CharField(
        max_length=64, unique=True, default=generate_license_key
    )
    email = models.EmailField(blank=True)
    plan = models.CharField(max_length=16, choices=PLAN_CHOICES, default="monthly")
    expires_at = models.DateTimeField()
    activated_at = models.DateTimeField(null=True, blank=True)
    registration = models.ForeignKey(
        Registration,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="license_keys",
    )
    payment_reference = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.key

    @property
    def is_usable(self) -> bool:
        return self.expires_at > timezone.now()

    def activation_payload(self) -> dict:
        return {
            "license_key": self.key,
            "license_expires_at": self.expires_at.isoformat(),
            "plan": self.plan,
            "status": "active",
        }


class Payment(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("paid", "Not verified"),
        ("success", "Verified (licence sent)"),
        ("failed", "Failed"),
        ("abandoned", "Abandoned"),
    ]

    reference = models.CharField(max_length=120, unique=True)
    email = models.EmailField()
    plan = models.CharField(max_length=16, choices=PLAN_CHOICES)
    amount_pesewas = models.PositiveIntegerField()
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="pending"
    )
    license_key = models.OneToOneField(
        LicenseKey,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payment",
    )
    paystack_reference = models.CharField(max_length=120, blank=True)
    raw_payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    email_sent = models.BooleanField(default=False)
    email_error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.reference} · {self.plan} · {self.status}"

    @property
    def amount_ghs(self) -> Decimal:
        """Return the amount in cedis for display in the staff console."""

        return (Decimal(self.amount_pesewas) / Decimal(100)).quantize(
            Decimal("0.01")
        )

    @property
    def paystack_paid(self) -> bool:
        """True when Paystack has confirmed the money for this payment.

        This is deliberately separate from :attr:`is_verified`: a payment can
        be confirmed as paid by Paystack while no licence has been issued yet.
        """

        return self.paid_at is not None or self.status in {"paid", "success"}

    @property
    def is_verified(self) -> bool:
        """True once the licence key has been created and handed to the buyer."""

        return self.status == "success" and self.license_key_id is not None
