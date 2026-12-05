from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import LicenseKey, Payment, Registration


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
        # Verified records have no verify button.
        self.assertNotContains(
            response,
            reverse("licensing_admin:verify-payment", args=[self.payment.pk]),
        )

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    @patch("licensing.paystack.verify_transaction")
    def test_verify_payment_creates_key_and_emails_buyer(self, verify):
        verify.return_value = {
            "status": "success",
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
