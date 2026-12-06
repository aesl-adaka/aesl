import hashlib
import hmac
import json
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    LicenseKey,
    Payment,
    Registration,
    plan_amount_pesewas,
    plan_duration,
)


class LicensingConsoleTests(TestCase):
    """Access control and rendering for the staff licensing console."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(
            username="licensing-staff",
            password="staff-password-123",
            is_staff=True,
        )
        cls.visitor = User.objects.create_user(
            username="licensing-visitor",
            password="visitor-password-123",
        )

        now = timezone.now()
        cls.registration = Registration.objects.create(
            fingerprint="smoke-fingerprint-0001",
            device_name="Test workstation",
            email="owner@example.com",
            trial_started_at=now - timedelta(days=2),
            trial_ends_at=now + timedelta(days=28),
            last_seen_at=now,
        )
        cls.key = LicenseKey.objects.create(
            key="PRIMUS-TEST-TEST-TEST-TEST",
            email="owner@example.com",
            plan="monthly",
            expires_at=now + timedelta(days=30),
            registration=cls.registration,
        )
        cls.payment = Payment.objects.create(
            reference="primus_smoke_payment",
            email="owner@example.com",
            plan="monthly",
            amount_pesewas=10000,
            status="success",
            license_key=cls.key,
            paid_at=now,
        )
        cls.paid_payment = Payment.objects.create(
            reference="primus_paid_payment",
            email="buyer@example.com",
            plan="monthly",
            amount_pesewas=10000,
            status="paid",
            paid_at=now,
        )

    def test_dashboard_requires_login(self):
        response = self.client.get(reverse("licensing_admin:dashboard"))
        self.assertRedirects(
            response,
            f"{reverse('licensing_admin:login')}?next={reverse('licensing_admin:dashboard')}",
        )

    def test_staff_login_opens_dashboard(self):
        response = self.client.post(
            reverse("licensing_admin:login"),
            {"username": "licensing-staff", "password": "staff-password-123"},
        )
        self.assertRedirects(response, reverse("licensing_admin:dashboard"))

        dashboard = self.client.get(reverse("licensing_admin:dashboard"))
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, "Test workstation")
        self.assertContains(dashboard, "Licensing overview")

    def test_non_staff_login_is_rejected(self):
        response = self.client.post(
            reverse("licensing_admin:login"),
            {"username": "licensing-visitor", "password": "visitor-password-123"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not have staff access")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_non_staff_account_cannot_open_dashboard(self):
        self.client.force_login(self.visitor)
        response = self.client.get(reverse("licensing_admin:dashboard"))
        self.assertEqual(response.status_code, 403)

    def test_each_tab_renders_its_records(self):
        self.client.force_login(self.staff)

        devices = self.client.get(
            reverse("licensing_admin:dashboard"), {"tab": "devices"}
        )
        self.assertContains(devices, "smoke-fingerprint")

        keys = self.client.get(reverse("licensing_admin:dashboard"), {"tab": "keys"})
        self.assertContains(keys, "PRIMUS-TEST-TEST-TEST-TEST")

        payments = self.client.get(
            reverse("licensing_admin:dashboard"), {"tab": "payments"}
        )
        self.assertContains(payments, "primus_smoke_payment")
        self.assertContains(payments, "100.00")

    def test_search_and_status_filters(self):
        self.client.force_login(self.staff)

        response = self.client.get(
            reverse("licensing_admin:dashboard"),
            {"tab": "devices", "q": "Test workstation"},
        )
        self.assertContains(response, "Test workstation")

        response = self.client.get(
            reverse("licensing_admin:dashboard"),
            {"tab": "devices", "status": "expired"},
        )
        self.assertNotContains(response, "Test workstation")

    def test_payments_tab_separates_paystack_paid_from_verification(self):
        self.client.force_login(self.staff)

        response = self.client.get(
            reverse("licensing_admin:dashboard"), {"tab": "payments"}
        )

        # Paystack's confirmation is its own indicator.
        self.assertContains(response, "badge--paystack")
        self.assertContains(response, "primus_paid_payment")
        # The old "paid" state is shown as not verified, with an action button.
        self.assertContains(response, "Not verified")
        self.assertContains(response, "Verify &amp; send")
        # A verified record whose email failed offers a resend instead.
        self.assertContains(response, "Email not sent")
        self.assertContains(response, "Resend email")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    @patch("licensing.paystack.verify_transaction")
    def test_verify_payment_creates_key_and_emails_buyer(self, verify):
        verify.return_value = {
            "status": "success",
            "currency": "GHS",
            "amount": 10000,
            "reference": "primus_paid_payment",
        }
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse(
                "licensing_admin:verify-payment", args=[self.paid_payment.pk]
            )
        )

        self.assertRedirects(
            response,
            f"{reverse('licensing_admin:dashboard')}?tab=payments",
        )
        self.paid_payment.refresh_from_db()
        self.assertEqual(self.paid_payment.status, "success")
        self.assertIsNotNone(self.paid_payment.license_key_id)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["buyer@example.com"])
        self.assertIn(self.paid_payment.license_key.key, mail.outbox[0].body)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    @patch("licensing.views.send_mail", side_effect=RuntimeError("smtp down"))
    @patch("licensing.paystack.verify_transaction")
    def test_verify_payment_reports_email_failure(self, verify, _send_mail):
        verify.return_value = {
            "status": "success",
            "currency": "GHS",
            "amount": 10000,
            "reference": "primus_paid_payment",
        }
        self.client.force_login(self.staff)

        with self.assertLogs("licensing.views", level="ERROR"):
            response = self.client.post(
                reverse(
                    "licensing_admin:verify-payment", args=[self.paid_payment.pk]
                ),
                follow=True,
            )

        self.paid_payment.refresh_from_db()
        self.assertEqual(self.paid_payment.status, "success")
        self.assertIsNotNone(self.paid_payment.license_key_id)
        self.assertContains(response, "could not be sent")

    @patch("licensing.paystack.verify_transaction")
    def test_verify_payment_refuses_unpaid_paystack_record(self, verify):
        verify.return_value = {"status": "failed", "reference": "primus_paid_payment"}
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse(
                "licensing_admin:verify-payment", args=[self.paid_payment.pk]
            )
        )

        self.assertRedirects(
            response,
            f"{reverse('licensing_admin:dashboard')}?tab=payments",
        )
        self.paid_payment.refresh_from_db()
        self.assertEqual(self.paid_payment.status, "paid")
        self.assertIsNone(self.paid_payment.license_key_id)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    @patch("licensing.paystack.verify_transaction")
    def test_verify_payment_can_recover_a_pending_checkout(self, verify):
        pending = Payment.objects.create(
            reference="primus_pending_payment",
            email="pending@example.com",
            plan="yearly",
            amount_pesewas=96000,
            status="pending",
        )
        verify.return_value = {
            "status": "success",
            "currency": "GHS",
            "amount": 96000,
            "reference": pending.reference,
        }
        self.client.force_login(self.staff)

        self.client.post(
            reverse("licensing_admin:verify-payment", args=[pending.pk])
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, "success")
        self.assertIsNotNone(pending.license_key_id)
        self.assertEqual(len(mail.outbox), 1)

    def test_verify_payment_is_staff_post_only(self):
        url = reverse(
            "licensing_admin:verify-payment", args=[self.paid_payment.pk]
        )

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 405)

        self.client.force_login(self.visitor)
        self.assertEqual(self.client.post(url).status_code, 403)

    def test_logout_is_post_only(self):
        self.client.force_login(self.staff)

        self.assertEqual(
            self.client.get(reverse("licensing_admin:logout")).status_code, 405
        )

        response = self.client.post(reverse("licensing_admin:logout"))
        self.assertRedirects(response, reverse("licensing_admin:login"))
        self.assertNotIn("_auth_user_id", self.client.session)


@override_settings(
    PAYSTACK_SECRET_KEY="sk_test_webhook",
    PRIMUS_AUTO_FULFIL=True,
    PAYMENT_RETURN_URL="https://example.com/return",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class PaystackFulfilmentTests(TestCase):
    """Webhook/callback fulfilment, idempotency, and amount validation."""

    def setUp(self):
        self.payment = Payment.objects.create(
            reference="primus_webhook_test",
            email="webhook@example.com",
            plan="monthly",
            amount_pesewas=plan_amount_pesewas("monthly"),
            status="pending",
        )

    def _payload(self, **overrides):
        data = {
            "reference": self.payment.reference,
            "status": "success",
            "currency": "GHS",
            "amount": plan_amount_pesewas(self.payment.plan),
        }
        data.update(overrides)
        return {"event": "charge.success", "data": data}

    def _post_webhook(self, payload, signature=None):
        body = json.dumps(payload).encode("utf-8")
        if signature is None:
            signature = hmac.new(
                b"sk_test_webhook", body, hashlib.sha512
            ).hexdigest()

        return self.client.post(
            reverse("licensing:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

    def test_webhook_rejects_invalid_signature(self):
        response = self._post_webhook(self._payload(), signature="not-valid")

        self.assertEqual(response.status_code, 401)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "pending")

    def test_webhook_fulfils_once_and_emails_buyer(self):
        response = self._post_webhook(self._payload())

        self.assertEqual(response.status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "success")
        self.assertIsNotNone(self.payment.license_key_id)
        self.assertTrue(self.payment.email_sent)
        self.assertEqual(len(mail.outbox), 1)

        # Paystack can deliver the same event more than once.
        duplicate = self._post_webhook(self._payload())
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(
            LicenseKey.objects.filter(
                payment_reference=self.payment.reference
            ).count(),
            1,
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_webhook_refuses_amount_mismatch(self):
        response = self._post_webhook(self._payload(amount=1))

        self.assertEqual(response.status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "pending")
        self.assertIsNone(self.payment.license_key_id)
        self.assertEqual(len(mail.outbox), 0)

    @patch("licensing.views.verify_transaction")
    def test_callback_fulfils_and_redirects_with_key(self, verify):
        verify.return_value = {
            "status": "success",
            "currency": "GHS",
            "amount": plan_amount_pesewas(self.payment.plan),
            "reference": self.payment.reference,
        }

        response = self.client.get(
            reverse("licensing:checkout-callback"),
            {"reference": self.payment.reference},
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("status=success", response["Location"])
        self.assertIn("key=", response["Location"])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "success")
        self.assertIsNotNone(self.payment.license_key_id)
        self.assertEqual(len(mail.outbox), 1)


@override_settings(
    TRIAL_DAYS=30,
    MONTHLY_PRICE_PESEWAS=10000,
    YEARLY_PRICE_PESEWAS=96000,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class LicenceTermTests(TestCase):
    """Server-authoritative dates and renewal stacking."""

    def _post(self, url_name, data):
        return self.client.post(
            reverse(url_name),
            data=json.dumps(data),
            content_type="application/json",
        )

    def test_trial_uses_the_configured_days(self):
        before = timezone.now()

        response = self._post(
            "licensing:register",
            {"fingerprint": "fp-minutes", "device_name": "Test workstation"},
        )

        self.assertEqual(response.status_code, 200)
        ends_at = datetime.fromisoformat(response.json()["trial_ends_at"])
        self.assertAlmostEqual(
            (ends_at - before).total_seconds(),
            30 * 24 * 60 * 60,
            delta=5,
        )

    def test_unactivated_key_starts_its_term_on_activation(self):
        key = LicenseKey.objects.create(
            email="buyer@example.com",
            plan="monthly",
            expires_at=timezone.now() - timedelta(days=1),
        )
        before = timezone.now()

        response = self._post(
            "licensing:activate",
            {"fingerprint": "fp-activate", "license_key": key.key},
        )

        self.assertEqual(response.status_code, 200)
        key.refresh_from_db()
        self.assertIsNotNone(key.activated_at)
        self.assertAlmostEqual(
            (key.expires_at - before).total_seconds(),
            30 * 24 * 60 * 60,
            delta=5,
        )

    def test_renewal_stacks_on_the_active_licence(self):
        now = timezone.now()
        current_expiry = now + timedelta(days=10)
        Registration.objects.create(
            fingerprint="fp-renewal",
            device_name="Renewal workstation",
            trial_started_at=now - timedelta(days=20),
            trial_ends_at=now + timedelta(days=10),
            license_key="PRIMUS-OLD1-OLD2-OLD3-OLD4",
            license_expires_at=current_expiry,
            plan="monthly",
        )
        key = LicenseKey.objects.create(
            email="buyer@example.com",
            plan="yearly",
            expires_at=now - timedelta(days=1),
        )

        response = self._post(
            "licensing:activate",
            {"fingerprint": "fp-renewal", "license_key": key.key},
        )

        self.assertEqual(response.status_code, 200)
        key.refresh_from_db()
        self.assertAlmostEqual(
            (key.expires_at - current_expiry).total_seconds(),
            365 * 24 * 60 * 60,
            delta=5,
        )

    def test_expired_active_key_still_reports_its_expiry(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-expired",
            device_name="Expired workstation",
            trial_started_at=now - timedelta(days=40),
            trial_ends_at=now - timedelta(days=10),
            license_key="PRIMUS-EXP1-EXP2-EXP3-EXP4",
            license_expires_at=now - timedelta(days=1),
            plan="monthly",
        )
        LicenseKey.objects.create(
            key=registration.license_key,
            email="buyer@example.com",
            plan="monthly",
            expires_at=now - timedelta(days=1),
            activated_at=now - timedelta(days=31),
            registration=registration,
        )

        response = self._post(
            "licensing:validate",
            {
                "fingerprint": registration.fingerprint,
                "license_key": registration.license_key,
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "expired")
        self.assertIsNotNone(payload["license_expires_at"])

    def test_test5_plan_starts_a_five_minute_licence(self):
        key = LicenseKey.objects.create(
            email="tester@example.com",
            plan="test5",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        before = timezone.now()

        response = self._post(
            "licensing:activate",
            {"fingerprint": "fp-test5", "license_key": key.key},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plan"], "test5")
        key.refresh_from_db()
        self.assertAlmostEqual(
            (key.expires_at - before).total_seconds(),
            5 * 60,
            delta=5,
        )
        self.assertEqual(plan_duration("test5"), timedelta(minutes=5))

        registration = Registration.objects.get(fingerprint="fp-test5")
        self.assertLessEqual(registration.trial_ends_at, timezone.now())

    def test_licence_expiry_does_not_fall_back_to_the_trial(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-consume-trial",
            device_name="Consume trial workstation",
            trial_started_at=now,
            trial_ends_at=now + timedelta(days=30),
        )
        key = LicenseKey.objects.create(
            email="buyer@example.com",
            plan="test5",
            expires_at=now - timedelta(minutes=1),
        )

        response = self._post(
            "licensing:activate",
            {"fingerprint": registration.fingerprint, "license_key": key.key},
        )

        self.assertEqual(response.status_code, 200)
        registration.refresh_from_db()
        self.assertLessEqual(registration.trial_ends_at, timezone.now())
        self.assertEqual(registration.status, "active")

        # Simulate the five-minute term running out.
        key.refresh_from_db()
        past = timezone.now() - timedelta(minutes=1)
        LicenseKey.objects.filter(pk=key.pk).update(expires_at=past)
        registration.license_expires_at = past
        registration.save(update_fields=["license_expires_at"])

        payload = self._post(
            "licensing:validate",
            {
                "fingerprint": registration.fingerprint,
                "license_key": key.key,
            },
        ).json()

        self.assertEqual(payload["status"], "expired")
        self.assertLessEqual(
            datetime.fromisoformat(payload["trial_ends_at"]),
            timezone.now(),
        )

    def test_bound_key_never_reports_a_trial(self):
        # Legacy rows from before trials were consumed still have trial days
        # left. A bound key must win, so the device reports "expired".
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-legacy-trial",
            device_name="Legacy trial workstation",
            trial_started_at=now - timedelta(days=1),
            trial_ends_at=now + timedelta(days=29),
            license_key="PRIMUS-LEGA-CYTR-IAL0-0001",
            license_expires_at=now - timedelta(minutes=1),
            plan="test5",
        )
        LicenseKey.objects.create(
            key=registration.license_key,
            email="buyer@example.com",
            plan="test5",
            expires_at=now - timedelta(minutes=1),
            activated_at=now - timedelta(minutes=6),
            registration=registration,
        )

        payload = self._post(
            "licensing:validate",
            {
                "fingerprint": registration.fingerprint,
                "license_key": registration.license_key,
            },
        ).json()

        self.assertEqual(payload["status"], "expired")


class CheckoutPlanTests(TestCase):
    """The website can start normal plans and the hidden 5-minute plan."""

    @patch("licensing.views.initialize_transaction")
    def test_checkout_accepts_the_hidden_test_plan(self, initialize):
        initialize.return_value = {
            "authorization_url": "https://paystack.test/authorize",
            "access_code": "test-code",
        }

        response = self.client.post(
            reverse("licensing:checkout"),
            data=json.dumps(
                {"plan": "test5", "email": "tester@example.com"}
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get(email="tester@example.com")
        self.assertEqual(payment.plan, "test5")
        self.assertEqual(payment.amount_pesewas, 100)
        self.assertEqual(
            payment.amount_pesewas, plan_amount_pesewas("test5")
        )

    def test_checkout_rejects_unknown_plans(self):
        response = self.client.post(
            reverse("licensing:checkout"),
            data=json.dumps({"plan": "free", "email": "tester@example.com"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.filter(email="tester@example.com").exists())


class ResetLicenceCommandTests(TestCase):
    """Staff can send one device back to a fresh trial."""

    def test_reset_revokes_the_key_and_starts_a_fresh_trial(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-reset",
            device_name="Reset workstation",
            email="owner@example.com",
            trial_started_at=now - timedelta(days=60),
            trial_ends_at=now - timedelta(days=30),
            license_key="PRIMUS-RESE-TRES-TRES-TRES",
            license_expires_at=now + timedelta(days=20),
            plan="monthly",
        )
        key = LicenseKey.objects.create(
            key=registration.license_key,
            email="owner@example.com",
            plan="monthly",
            expires_at=now + timedelta(days=20),
            activated_at=now - timedelta(days=10),
            registration=registration,
        )

        before = timezone.now()
        call_command(
            "reset_licence",
            fingerprint=[registration.fingerprint],
            stdout=StringIO(),
        )

        registration.refresh_from_db()
        key.refresh_from_db()

        self.assertEqual(registration.license_key, "")
        self.assertIsNone(registration.license_expires_at)
        self.assertEqual(registration.plan, "trial")
        self.assertAlmostEqual(
            (registration.trial_ends_at - before).total_seconds(),
            30 * 24 * 60 * 60,
            delta=5,
        )

        self.assertIsNone(key.registration)
        self.assertLessEqual(key.expires_at, timezone.now())

        # The desktop's next validate call must clear the old licence locally
        # and receive the fresh trial window.
        response = self.client.post(
            reverse("licensing:validate"),
            data=json.dumps(
                {
                    "fingerprint": registration.fingerprint,
                    "license_key": key.key,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["license_key"], "")
        self.assertIsNone(payload["license_expires_at"])
        self.assertEqual(payload["plan"], "trial")
        self.assertEqual(payload["status"], "trial")

    def test_reset_command_can_use_a_short_test_trial(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-reset-minutes",
            device_name="Short reset workstation",
            trial_started_at=now - timedelta(days=60),
            trial_ends_at=now - timedelta(days=30),
        )

        before = timezone.now()
        call_command(
            "reset_licence",
            fingerprint=[registration.fingerprint],
            minutes=10,
            stdout=StringIO(),
        )

        registration.refresh_from_db()
        self.assertAlmostEqual(
            (registration.trial_ends_at - before).total_seconds(),
            10 * 60,
            delta=5,
        )


@override_settings(ADMIN_API_KEY="owner-secret")
class AdminResetApiTests(TestCase):
    """The owner-only reset API can clear a licence and restart a fresh trial."""

    def setUp(self):
        now = timezone.now()
        self.registration = Registration.objects.create(
            fingerprint="fp-api-reset",
            device_name="API workstation",
            email="api@example.com",
            trial_started_at=now - timedelta(days=60),
            trial_ends_at=now - timedelta(days=30),
            license_key="PRIMUS-APIR-ESET-APIR-ESET",
            license_expires_at=now + timedelta(days=20),
            plan="monthly",
        )
        self.key = LicenseKey.objects.create(
            key=self.registration.license_key,
            email="api@example.com",
            plan="monthly",
            expires_at=now + timedelta(days=20),
            activated_at=now - timedelta(days=10),
            registration=self.registration,
        )

    def _reset(self, **overrides):
        body = {"fingerprint": self.registration.fingerprint}
        body.update(overrides)

        return self.client.post(
            reverse("licensing:admin-reset"),
            data=json.dumps(body),
            content_type="application/json",
            HTTP_X_ADMIN_KEY="owner-secret",
        )

    def test_rejects_missing_or_wrong_owner_key(self):
        url = reverse("licensing:admin-reset")
        body = json.dumps({"fingerprint": self.registration.fingerprint})

        self.assertEqual(
            self.client.post(
                url, data=body, content_type="application/json"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                url,
                data=body,
                content_type="application/json",
                HTTP_X_ADMIN_KEY="wrong",
            ).status_code,
            403,
        )

        self.registration.refresh_from_db()
        self.assertEqual(self.registration.plan, "monthly")

    def test_resets_device_to_a_fresh_trial(self):
        before = timezone.now()

        response = self._reset()

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["registration"]["license_key"], "")
        self.assertEqual(payload["registration"]["plan"], "trial")
        self.assertEqual(payload["registration"]["status"], "trial")
        self.assertEqual(payload["revoked_keys"], [self.key.key])

        self.registration.refresh_from_db()
        self.key.refresh_from_db()

        self.assertIsNone(self.registration.license_expires_at)
        self.assertAlmostEqual(
            (self.registration.trial_ends_at - before).total_seconds(),
            30 * 24 * 60 * 60,
            delta=5,
        )
        self.assertIsNone(self.key.registration)
        self.assertLessEqual(self.key.expires_at, timezone.now())

        follow_up = self.client.post(
            reverse("licensing:validate"),
            data=json.dumps(
                {
                    "fingerprint": self.registration.fingerprint,
                    "license_key": self.key.key,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(follow_up.status_code, 200)
        self.assertEqual(follow_up.json()["plan"], "trial")
        self.assertEqual(follow_up.json()["license_key"], "")

    def test_rejects_unknown_device(self):
        self.assertEqual(self._reset(fingerprint="missing").status_code, 404)

    def test_owner_can_request_a_shorter_test_trial(self):
        before = timezone.now()

        response = self._reset(minutes=10)

        self.assertEqual(response.status_code, 200)

        self.registration.refresh_from_db()
        self.assertAlmostEqual(
            (self.registration.trial_ends_at - before).total_seconds(),
            600,
            delta=5,
        )

    def test_rejects_invalid_minutes(self):
        self.assertEqual(self._reset(minutes=0).status_code, 400)
        self.assertEqual(self._reset(minutes="abc").status_code, 400)

    def test_reset_revokes_an_unactivated_key_too(self):
        self.key.activated_at = None
        self.key.save(update_fields=["activated_at"])

        self.assertEqual(self._reset().status_code, 200)

        self.key.refresh_from_db()
        self.assertIsNotNone(self.key.activated_at)
        self.assertFalse(self.key.is_usable)

        # A revoked key that was never activated must not re-licence the
        # device through the "start a new term" branch in validate_license.
        follow_up = self.client.post(
            reverse("licensing:validate"),
            data=json.dumps(
                {
                    "fingerprint": self.registration.fingerprint,
                    "license_key": self.key.key,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(follow_up.status_code, 200)
        self.assertEqual(follow_up.json()["plan"], "trial")
        self.assertEqual(follow_up.json()["license_key"], "")


@override_settings(TRIAL_DAYS=30)
class TrialRegistrationTests(TestCase):
    """A shortened explicit reset must survive the app's later register call."""

    def _register(self, fingerprint: str, trial_started_at: str):
        return self.client.post(
            reverse("licensing:register"),
            data=json.dumps(
                {
                    "fingerprint": fingerprint,
                    "trial_started_at": trial_started_at,
                }
            ),
            content_type="application/json",
        )

    def test_register_does_not_extend_an_explicit_reset(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-reset-register",
            trial_started_at=now,
            trial_ends_at=now + timedelta(days=1),
            trial_reset_at=now,
        )

        # Stale local state from before the reset.
        response = self._register(
            registration.fingerprint, (now - timedelta(days=10)).isoformat()
        )

        self.assertEqual(response.status_code, 200)

        registration.refresh_from_db()
        self.assertAlmostEqual(
            (
                registration.trial_ends_at - (now + timedelta(days=1))
            ).total_seconds(),
            0,
            delta=2,
        )

    def test_register_can_still_shorten_with_an_older_start(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-older-start",
            trial_started_at=now,
            trial_ends_at=now + timedelta(days=30),
        )
        older_start = now - timedelta(minutes=5)

        response = self._register(
            registration.fingerprint, older_start.isoformat()
        )

        self.assertEqual(response.status_code, 200)

        registration.refresh_from_db()
        self.assertEqual(registration.trial_started_at, older_start)
        self.assertAlmostEqual(
            (
                registration.trial_ends_at
                - (older_start + timedelta(days=30))
            ).total_seconds(),
            0,
            delta=2,
        )


@override_settings(TRIAL_DAYS=30)
class ExpiredTrialTests(TestCase):
    """An expired machine must not get another trial unless it is new."""

    def _register(self, fingerprint: str, trial_started_at: str):
        return self.client.post(
            reverse("licensing:register"),
            data=json.dumps(
                {
                    "fingerprint": fingerprint,
                    "trial_started_at": trial_started_at,
                }
            ),
            content_type="application/json",
        )

    def test_reload_keeps_an_expired_trial_expired(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-expired-reload",
            trial_started_at=now - timedelta(days=40),
            trial_ends_at=now - timedelta(days=10),
        )

        response = self._register(
            registration.fingerprint, registration.trial_started_at.isoformat()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "expired")

        registration.refresh_from_db()
        self.assertEqual(
            registration.trial_ends_at, now - timedelta(days=10)
        )

    def test_reinstall_without_local_state_keeps_the_trial_expired(self):
        now = timezone.now()
        registration = Registration.objects.create(
            fingerprint="fp-expired-reinstall",
            trial_started_at=now - timedelta(days=40),
            trial_ends_at=now - timedelta(days=10),
        )

        # A wiped install sends "now" because it has no local start date.
        response = self._register(registration.fingerprint, now.isoformat())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "expired")

        registration.refresh_from_db()
        self.assertLess(registration.trial_ends_at, now)
        self.assertIsNone(registration.license_expires_at)

    def test_a_new_machine_still_gets_the_full_trial(self):
        before = timezone.now()
        response = self._register("fp-brand-new-machine", before.isoformat())

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "trial")

        registration = Registration.objects.get(
            fingerprint="fp-brand-new-machine"
        )
        self.assertAlmostEqual(
            (registration.trial_ends_at - before).total_seconds(),
            30 * 24 * 60 * 60,
            delta=5,
        )

