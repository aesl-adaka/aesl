"""Browser-facing URLs for the Primus Presenter licensing console.

The JSON API lives under ``/api/licensing/`` (see :mod:`licensing.urls`). These
routes serve the staff-only dashboard where an administrator can sign in and
review devices, licence keys, and payments.
"""

from django.urls import path

from . import web_views

app_name = "licensing_admin"

urlpatterns = [
    path("", web_views.dashboard, name="dashboard"),
    path("login/", web_views.licensing_login, name="login"),
    path("logout/", web_views.licensing_logout, name="logout"),
    path(
        "payments/<int:payment_id>/verify/",
        web_views.verify_payment,
        name="verify-payment",
    ),
]
