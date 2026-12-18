"""Account email delivery, independent of account persistence and HTTP APIs."""

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from .utils import build_account_email_url


EMAIL_SUBJECTS = {
    "activation": "Confirm your email",
    "password_reset": "Reset your Password",
}
EMAIL_TIMEOUT_SETTINGS = {
    "activation": "ACCOUNT_ACTIVATION_TIMEOUT",
    "password_reset": "PASSWORD_RESET_TIMEOUT",
}


def account_email_context(purpose, uidb64, token):
    """Keep the advertised lifetime aligned with the project policy."""
    action_url = build_account_email_url(purpose, uidb64, token)
    timeout = getattr(settings, EMAIL_TIMEOUT_SETTINGS[purpose])
    return {"action_url": action_url, "validity_hours": timeout // 3600}


def build_account_email(purpose, recipient, uidb64, token):
    """Render text and HTML alternatives using only a trusted frontend link."""
    context = account_email_context(purpose, uidb64, token)
    template = f"accounts_app/emails/{purpose}"
    message = EmailMultiAlternatives(
        subject=EMAIL_SUBJECTS[purpose],
        body=render_to_string(f"{template}.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient],
    )
    message.attach_alternative(
        render_to_string(f"{template}.html", context), "text/html"
    )
    return message


def send_account_email(purpose, recipient, uidb64, token):
    """Send once; callers handle failures after committed account data."""
    message = build_account_email(purpose, recipient, uidb64, token)
    if message.send(fail_silently=False) != 1:
        raise RuntimeError("Account email delivery was not accepted.")
