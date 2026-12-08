"""Mount the archived tools only for tests that exercise their original HTTP contracts."""
from django.urls import include, path

from .urls import urlpatterns as site_urls

urlpatterns = [
    *site_urls,
    path("tools/", include("vehicle_tracker.urls")),
]
