"""Small validators for environment-driven email settings."""

import os
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator


def validate_email_backend(value):
    """Allow only the project's two runtime delivery backends."""
    allowed = {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.smtp.EmailBackend",
    }
    if value not in allowed:
        raise ImproperlyConfigured(
            "EMAIL_BACKEND must be the Django Console or SMTP backend."
        )
    return value


def email_boolean(name, default):
    """Read an explicit boolean without treating 'False' as truthy."""
    value = os.environ.get(name, default).strip().lower()
    if value not in {"true", "false"}:
        raise ImproperlyConfigured(f"{name} must be True or False.")
    return value == "true"


def email_integer(name, default, maximum=None):
    """Read a positive integer without exposing its configured value."""
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        raise ImproperlyConfigured(f"Invalid integer for {name}.") from None
    if value <= 0 or (maximum is not None and value > maximum):
        raise ImproperlyConfigured(f"{name} is outside its allowed range.")
    return value


def validate_frontend_origin(value):
    """Accept only an HTTP(S) origin, never an arbitrary redirect URL."""
    try:
        URLValidator(schemes=["http", "https"])(value)
        parsed = urlsplit(value)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname
        valid = valid and parsed.username is None and parsed.password is None
        valid = valid and parsed.path in {"", "/"} and parsed.port != 0
        valid = valid and not any(char in value for char in "?#\\")
    except (ValueError, ValidationError):
        valid = False
    if not valid:
        raise ImproperlyConfigured("Invalid FRONTEND_BASE_URL origin.")
    return value.rstrip("/")


def validate_email_transport(use_tls, use_ssl):
    """Reject mutually exclusive SMTP transport modes."""
    if use_tls and use_ssl:
        raise ImproperlyConfigured("EMAIL_USE_TLS and EMAIL_USE_SSL conflict.")


def validate_smtp_sender(backend, host, sender):
    """Require explicit SMTP host and sender without requiring SMTP auth."""
    if backend != "django.core.mail.backends.smtp.EmailBackend":
        return
    if not host.strip() or not sender.strip():
        raise ImproperlyConfigured(
            "SMTP requires EMAIL_HOST and DEFAULT_FROM_EMAIL."
        )
