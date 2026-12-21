from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path
from django.views.generic import RedirectView

from frontend.admin_site import admin_site

urlpatterns = [
    path("admin/", admin_site.urls),
    path("licensing/", include("licensing.web_urls")),
    path("", include("frontend.urls")),
    path("api/images/", include("media_handle.urls")),
    path("api/", include("frontend.api_urls")),
    path("api/licensing/", include("licensing.urls")),
    path("ckeditor5/", include("django_ckeditor_5.urls")),
    path("__reload__/", include("django_browser_reload.urls")),
    path("webmail/", RedirectView.as_view(url="https://premium361.web-hosting.com:2096/", permanent=True)),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
