from django.contrib import admin

from .models import LicenseKey, Payment, Registration


@admin.register(Registration)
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


@admin.register(LicenseKey)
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


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "reference",
        "email",
        "plan",
        "amount_pesewas",
        "status",
        "license_key",
        "created_at",
        "paid_at",
    )
    search_fields = ("reference", "email", "paystack_reference")
    list_filter = ("plan", "status")
    readonly_fields = ("raw_payload",)
