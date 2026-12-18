"""Timestamped activation tokens, isolated from password-reset tokens."""

from django.conf import settings
from django.core import signing
from django.utils.crypto import constant_time_compare, salted_hmac


class ActivationTokenGenerator:
    salt = "accounts_app.account_activation"

    def _state(self, user):
        value = f"{user.pk}:{user.email}:{user.password}:{user.is_active}"
        return salted_hmac(self.salt, value).hexdigest()

    def make_token(self, user):
        return signing.dumps(self._state(user), salt=self.salt)

    def check_token(self, user, token):
        if user is None or user.is_active:
            return False
        try:
            state = signing.loads(
                token, salt=self.salt,
                max_age=settings.ACCOUNT_ACTIVATION_TIMEOUT,
            )
        except (signing.BadSignature, TypeError, ValueError):
            return False
        return isinstance(state, str) and constant_time_compare(
            state, self._state(user),
        )


activation_token_generator = ActivationTokenGenerator()
