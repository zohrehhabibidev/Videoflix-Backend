"""Origin checks for public registration, independent of cookie identity."""

from django.conf import settings
from rest_framework.permissions import BasePermission


class RegistrationOriginPermission(BasePermission):
    def has_permission(self, request, view):
        origin = request.headers.get("Origin")
        return origin is None or origin in settings.CORS_ALLOWED_ORIGINS
