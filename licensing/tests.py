from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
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

    def test_logout_is_post_only(self):
        self.client.force_login(self.staff)

        self.assertEqual(
            self.client.get(reverse("licensing_admin:logout")).status_code, 405
        )

        response = self.client.post(reverse("licensing_admin:logout"))
        self.assertRedirects(response, reverse("licensing_admin:login"))
        self.assertNotIn("_auth_user_id", self.client.session)
