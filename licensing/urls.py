from django.urls import path

from . import views

app_name = "licensing"

urlpatterns = [
    path("health/", views.health, name="health"),
    path("register/", views.register_device, name="register"),
    path("validate/", views.validate_license, name="validate"),
    path("activate/", views.activate_license, name="activate"),
    path(
        "admin/registrations/",
        views.admin_registrations,
        name="admin-registrations",
    ),
    path(
        "admin/reset/",
        views.admin_reset_device,
        name="admin-reset",
    ),
    path("checkout/", views.checkout_init, name="checkout"),
    path(
        "checkout/callback/",
        views.checkout_callback,
        name="checkout-callback",
    ),
    path("paystack/webhook/", views.paystack_webhook, name="paystack-webhook"),
]
