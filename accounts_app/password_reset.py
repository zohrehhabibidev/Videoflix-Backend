"""Email-only reset credentials and serialized, single-use password updates."""

from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.http import urlsafe_base64_encode

from .activation import activation_user_id
from .models import User
from .services import send_account_email


def request_password_reset(email):
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if user is None or not user.has_usable_password():
        return
    try:
        uid = urlsafe_base64_encode(str(user.pk).encode())
        token = default_token_generator.make_token(user)
        send_account_email("password_reset", user.email, uid, token)
    except Exception:
        # Preserve the identical public response; never log delivery secrets.
        return


@transaction.atomic
def confirm_password_reset(uidb64, token, new_password, confirm_password):
    user_id = activation_user_id(uidb64)
    user = User.objects.select_for_update().filter(pk=user_id).first()
    validate_reset_token(user, token)
    if new_password != confirm_password:
        raise ValidationError("Password confirmation failed.")
    validate_password(new_password, user=user)
    user.set_password(new_password)
    user.save(update_fields=["password"])


def validate_reset_token(user, token):
    if (user is None or not user.is_active or not user.has_usable_password()
            or not default_token_generator.check_token(user, token)):
        raise ValidationError("Invalid password reset link.")
