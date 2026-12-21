"""Consume email activation tokens under an account row lock."""

import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.http import urlsafe_base64_decode

from .models import User
from .tokens import activation_token_generator


def activation_user_id(uidb64):
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,28}={0,2}", uidb64):
            raise ValueError
        value = urlsafe_base64_decode(uidb64).decode("ascii")
        if not value.isascii() or not value.isdecimal() or len(value) > 19:
            raise ValueError
        user_id = int(value)
        if not 0 < user_id <= 9223372036854775807:
            raise ValueError
        return user_id
    except (ValueError, UnicodeError, OverflowError):
        raise ValidationError("Activation failed.") from None


@transaction.atomic
def activate_account(uidb64, token):
    user_id = activation_user_id(uidb64)
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if not activation_token_generator.check_token(user, token):
        raise ValidationError("Activation failed.")
    user.is_active = True
    user.save(update_fields=["is_active"])
