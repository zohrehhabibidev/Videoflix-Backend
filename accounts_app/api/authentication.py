"""Opt-in access-cookie JWT authentication for protected API views."""

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS
from rest_framework_simplejwt.authentication import JWTAuthentication

from .permissions import LoginOriginPermission


class CookieJWTAuthentication(JWTAuthentication):
    """Reuse Simple JWT validation and the approved unsafe-request policy."""

    def authenticate(self, request):
        raw_token = request.COOKIES.get("access_token")
        if raw_token is None:
            return None
        token = self.get_validated_token(raw_token)
        user = self.get_user(token)
        if request.method not in SAFE_METHODS:
            if not LoginOriginPermission().has_permission(request, None):
                raise PermissionDenied("Untrusted request origin.")
        return user, token
