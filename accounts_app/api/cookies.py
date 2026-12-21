"""Shared host-only JWT cookie creation and deletion policy."""

from datetime import datetime, timezone

from django.conf import settings


def set_login_cookies(response, access, refresh):
    for name, token in (("access_token", access), ("refresh_token", refresh)):
        set_token_cookie(response, name, token)
    return response


def set_token_cookie(response, name, token):
    response.set_cookie(
        name, str(token),
        expires=datetime.fromtimestamp(token["exp"], tz=timezone.utc),
        httponly=True, secure=not settings.DEBUG,
        samesite="Lax", path="/api/",
    )
    return response


def delete_auth_cookies(response):
    for name in ("access_token", "refresh_token"):
        response.delete_cookie(name, path="/api/", domain=None, samesite="Lax")
    return response
