"""Synthetic cookie authentication through unregistered test-only views."""

from datetime import timedelta

from django.test import TestCase
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .api.authentication import CookieJWTAuthentication
from .api.views import LoginView, RegistrationView
from .models import User
from .test_login import PASSWORD


ORIGIN = "http://127.0.0.1:5500"


class ProtectedTestView(APIView):
    authentication_classes = [CookieJWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({"id": request.user.pk})

    def post(self, request):
        return Response({"id": request.user.pk})


class CookieAuthenticationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "cookie-auth@example.invalid", PASSWORD, is_active=True,
        )

    def setUp(self):
        self.factory = APIRequestFactory(enforce_csrf_checks=True)
        self.token = AccessToken.for_user(self.user)

    def request(self, token=None, method="GET", **headers):
        request = self.factory.generic(method, "/test-only/", **headers)
        if token is not None:
            request.COOKIES["access_token"] = str(token)
        return request

    def response(self, token=None, method="GET", **headers):
        request = self.request(token, method, **headers)
        return ProtectedTestView.as_view()(request)

    def test_valid_cookie_identifies_database_user(self):
        request = self.request(self.token)
        user, validated = CookieJWTAuthentication().authenticate(request)
        self.assertEqual(user.pk, self.user.pk)
        self.assertTrue(validated["user_id"] == str(self.user.pk))
        response = ProtectedTestView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"id": self.user.pk})

    def test_missing_cookie_returns_none_and_protected_view_denies(self):
        request = self.request()
        self.assertIsNone(CookieJWTAuthentication().authenticate(request))
        response = ProtectedTestView.as_view()(request)
        self.assertEqual(response.status_code, 401)
        self.assertIn("WWW-Authenticate", response)

    def test_authorization_header_is_not_a_cookie_fallback(self):
        response = self.response(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(response.status_code, 401)

    def test_malformed_and_empty_cookies_are_rejected(self):
        for token in ("invalid", "", "a.b.c"):
            self.assertEqual(self.response(token).status_code, 401)

    def test_expired_cookie_is_rejected(self):
        self.token.set_exp(lifetime=timedelta(seconds=-1))
        self.assertEqual(self.response(self.token).status_code, 401)

    def test_tampered_cookie_signature_is_rejected(self):
        parts = str(self.token).split(".")
        replacement = "A" if parts[2][0] != "A" else "B"
        parts[2] = replacement + parts[2][1:]
        self.assertEqual(self.response(".".join(parts)).status_code, 401)

    def test_original_login_cookie_authenticates_protected_test_view(self):
        client = APIClient(enforce_csrf_checks=True)
        response = client.post("/api/login/", {
            "email": self.user.email, "password": PASSWORD,
        }, format="json", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        token = response.cookies["access_token"].value
        self.assertEqual(self.response(token).status_code, 200)

    def test_inactive_database_user_is_rejected(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.response(self.token).status_code, 401)

    def test_deleted_database_user_is_rejected(self):
        User.objects.filter(pk=self.user.pk).delete()
        self.assertEqual(self.response(self.token).status_code, 401)

    def test_refresh_cookie_cannot_authenticate_as_access(self):
        refresh = RefreshToken.for_user(self.user)
        self.assertEqual(self.response(refresh).status_code, 401)

    def test_refresh_cookie_without_access_is_ignored(self):
        request = self.request()
        refresh = RefreshToken.for_user(self.user)
        request.COOKIES["refresh_token"] = str(refresh)
        self.assertIsNone(CookieJWTAuthentication().authenticate(request))

    def test_unsafe_request_with_trusted_origin(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            request = self.request(self.token, method, HTTP_ORIGIN=ORIGIN)
            result = CookieJWTAuthentication().authenticate(request)
            self.assertEqual(result[0].pk, self.user.pk)

    def test_unsafe_missing_null_untrusted_origin_denied(self):
        for origin in (None, "null", "", "https://evil.invalid"):
            headers = {} if origin is None else {"HTTP_ORIGIN": origin}
            response = self.response(self.token, "POST", **headers)
            self.assertEqual(response.status_code, 403)

    def test_unsafe_trusted_referer_fallback(self):
        response = self.response(
            self.token, "POST", HTTP_REFERER=ORIGIN + "/pages/auth/login.html",
        )
        self.assertEqual(response.status_code, 200)

    def test_untrusted_origin_cannot_use_trusted_referer(self):
        response = self.response(
            self.token, "POST", HTTP_ORIGIN="null", HTTP_REFERER=ORIGIN + "/",
        )
        self.assertEqual(response.status_code, 403)

    def test_adapter_is_not_enabled_on_public_views_or_globally(self):
        self.assertEqual(LoginView.authentication_classes, [])
        self.assertEqual(RegistrationView.authentication_classes, [])
        self.assertNotIn(
            CookieJWTAuthentication, APIView.authentication_classes,
        )
