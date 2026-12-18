"""Frontend links for emails, separate from token generation."""

from urllib.parse import urlencode

from django.conf import settings

from core.email_config import validate_frontend_origin


def build_account_email_url(purpose, uidb64, token):
    """Use fixed frontend pages and encode the frontend's uid parameter."""
    pages = {
        "activation": "activate.html",
        "password_reset": "confirm_password.html",
    }
    if purpose not in pages:
        raise ValueError("Unsupported account email purpose.")
    if not uidb64 or not token:
        raise ValueError("Account email requires uid and token.")
    origin = validate_frontend_origin(settings.FRONTEND_BASE_URL)
    query = urlencode({"uid": uidb64, "token": token})
    return f"{origin}/pages/auth/{pages[purpose]}?{query}"
