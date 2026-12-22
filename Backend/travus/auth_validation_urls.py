"""Preserve the URL precedence in travus.urls without loading board or AI dependencies."""
from django.urls import include, path


urlpatterns = [
    path("api/", include("api.urls")),
    path("api/auth/", include("accounts.urls")),
]
