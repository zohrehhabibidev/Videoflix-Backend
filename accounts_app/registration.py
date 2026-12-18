"""Persist inactive accounts before delivering activation email."""

from functools import partial

from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import APIException

from .models import User
from .services import send_account_email
from .tokens import activation_token_generator


class RegistrationDeliveryError(APIException):
    status_code = 503
    default_detail = "Email delivery is unavailable. Please try again later."
    default_code = "email_unavailable"


@transaction.atomic
def registration_account(email, password):
    user, created = User.objects.select_for_update().get_or_create(
        email=email, defaults={"password": partial(make_password, password)},
    )
    if not created and (user.is_active or not user.check_password(password)):
        raise ValidationError("Invalid registration data.")
    return user, created


def deliver_activation(user, token):
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    try:
        send_account_email("activation", user.email, uidb64, token)
    except Exception:
        # Never pass SMTP details, recipient or token to the HTTP error/logs.
        raise RegistrationDeliveryError() from None


def register_account(email, password):
    user, created = registration_account(email, password)
    token = activation_token_generator.make_token(user)
    deliver_activation(user, token)
    return {
        "user": {"id": user.pk, "email": user.email}, "token": token,
    }, created
