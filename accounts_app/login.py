"""Internal login foundation; no HTTP response or cookie handling."""

from django.contrib.auth import authenticate
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.tokens import RefreshToken


def authenticate_credentials(*, email, password, request=None):
    user = authenticate(request=request, email=email, password=password)
    if user is None or not user.is_active:
        raise AuthenticationFailed("Please check your inputs and try again.")
    return user


def login_account(*, email, password, request=None):
    """Issue internal tokens only after active-user authentication succeeds."""
    user = authenticate_credentials(
        email=email, password=password, request=request,
    )
    refresh = RefreshToken.for_user(user)
    return user, refresh.access_token, refresh
