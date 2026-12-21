"""Synthetic internal-login tests; never print credentials or JWT values."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import Resolver404, resolve
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .api.serializers import LoginSerializer
from .login import login_account
from .models import User


PASSWORD = "Synthetic-login-password-842!"
ERROR = "Please check your inputs and try again."


class LoginInputTests(SimpleTestCase):
    def test_valid_inputs_are_write_only_and_preserve_password(self):
        serializer = LoginSerializer(data={
            "email": "login@example.invalid", "password": " padded ",
        })
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.validated_data["password"], " padded ")
        self.assertEqual(serializer.data, {})

    def test_invalid_inputs(self):
        for data in ({}, {"email": "invalid", "password": PASSWORD},
                     {"email": "login@example.invalid", "password": ""},
                     {"email": None, "password": PASSWORD}):
            with self.subTest(fields=tuple(data)):
                self.assertFalse(LoginSerializer(data=data).is_valid())

    def test_lifetimes_and_blacklist_configuration(self):
        self.assertEqual(settings.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"],
                         timedelta(minutes=30))
        self.assertEqual(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"],
                         timedelta(hours=24))
        self.assertIn("rest_framework_simplejwt.token_blacklist",
                      settings.INSTALLED_APPS)

    def test_no_public_login_refresh_or_logout_endpoint(self):
        for path in ("/api/login/", "/api/token/refresh/", "/api/logout/"):
            with self.assertRaises(Resolver404):
                resolve(path)


class LoginFoundationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.active = User.objects.create_user(
            "login@example.invalid", PASSWORD, is_active=True,
        )
        cls.inactive = User.objects.create_user(
            "inactive@example.invalid", PASSWORD,
        )

    def test_active_login_generates_valid_tokens_and_outstanding_refresh(self):
        user, access, refresh = login_account(
            email=" LOGIN@EXAMPLE.INVALID ", password=PASSWORD,
        )
        self.assertEqual(user.pk, self.active.pk)
        self.assertTrue(AccessToken(str(access))["user_id"] == str(user.pk))
        self.assertTrue(RefreshToken(str(refresh))["user_id"] == str(user.pk))
        self.assertEqual(access["exp"] - access["iat"], 1800)
        self.assertEqual(refresh["exp"] - refresh["iat"], 86400)
        self.assertEqual(OutstandingToken.objects.filter(user=user).count(), 1)

    def assert_rejected(self, email, password):
        with patch("accounts_app.login.RefreshToken.for_user") as issue:
            with self.assertRaises(AuthenticationFailed) as caught:
                login_account(email=email, password=password)
            self.assertEqual(str(caught.exception.detail), ERROR)
            issue.assert_not_called()
        self.assertFalse(OutstandingToken.objects.exists())

    def test_inactive_account_is_rejected(self):
        self.assert_rejected(self.inactive.email, PASSWORD)

    def test_wrong_password_is_rejected(self):
        self.assert_rejected(self.active.email, "incorrect")

    def test_unknown_account_is_rejected(self):
        self.assert_rejected("unknown@example.invalid", PASSWORD)

    def test_inactive_result_from_custom_backend_is_rejected(self):
        with patch("accounts_app.login.authenticate",
                   return_value=self.inactive):
            self.assert_rejected(self.inactive.email, PASSWORD)

    def test_django_authentication_receives_request_and_credentials(self):
        request = object()
        with patch("accounts_app.login.authenticate",
                   return_value=self.active) as auth:
            login_account(email=self.active.email, password=PASSWORD,
                          request=request)
        auth.assert_called_once_with(request=request, email=self.active.email,
                                     password=PASSWORD)
