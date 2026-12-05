from django.contrib import admin

try:
    from frontend.admin_site import admin_site
except ImportError:  # pragma: no cover - depends on the host project layout
    from order.admin_site import admin_site

from .models import LicenseKey, Payment, Registration


@admin.register(Registration, site=admin_site)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = (
        "device_name",
        "fingerprint",
        "email",
        "plan",
        "status",
        "trial_ends_at",
        "license_expires_at",
        "last_seen_at",
    )
    search_fields = ("fingerprint", "device_name", "email", "license_key")
    list_filter = ("plan",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(LicenseKey, site=admin_site)
class LicenseKeyAdmin(admin.ModelAdmin):
    list_display = (
        "key",
        "email",
        "plan",
        "expires_at",
        "activated_at",
        "registration",
        "created_at",
    )
    search_fields = ("key", "email", "payment_reference")
    list_filter = ("plan",)


@admin.register(Payment, site=admin_site)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "reference",
        "email",
        "plan",
        "amount_pesewas",
        "status",
        "email_sent",
        "license_key",
        "created_at",
        "paid_at",
    )
    search_fields = ("reference", "email", "paystack_reference")
    list_filter = ("plan", "status", "email_sent")
    readonly_fields = ("raw_payload", "email_sent", "email_error")
