"""Host-only JWT cookies; token values never enter response bodies."""

from datetime import datetime, timezone

from django.conf import settings


def set_login_cookies(response, access, refresh):
    for name, token in (("access_token", access), ("refresh_token", refresh)):
        response.set_cookie(
            name, str(token),
            expires=datetime.fromtimestamp(token["exp"], tz=timezone.utc),
            httponly=True, secure=not settings.DEBUG,
            samesite="Lax", path="/api/",
        )
    return response
