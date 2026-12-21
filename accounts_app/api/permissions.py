"""Endpoint-specific origin checks, independent of cookie identity."""

from urllib.parse import urlsplit

from django.conf import settings
from rest_framework.permissions import BasePermission


class RegistrationOriginPermission(BasePermission):
    def has_permission(self, request, view):
        origin = request.headers.get("Origin")
        return origin is None or origin in settings.CORS_ALLOWED_ORIGINS


def trusted_login_referer(referer):
    try:
        if "\\" in referer or any(char.isspace() for char in referer):
            return False
        parsed = urlsplit(referer)
        if parsed.username or parsed.password or parsed.fragment:
            return False
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return origin in settings.LOGIN_TRUSTED_ORIGINS
    except ValueError:
        return False


class LoginOriginPermission(BasePermission):
    """Origin takes precedence; Referer is used only when Origin is absent."""

    def has_permission(self, request, view):
        origin = request.headers.get("Origin")
        if origin is not None:
            return origin in settings.LOGIN_TRUSTED_ORIGINS
        referer = request.headers.get("Referer")
        if request.is_secure() and not (referer or "").startswith("https://"):
            return False
        return bool(referer) and trusted_login_referer(referer)
