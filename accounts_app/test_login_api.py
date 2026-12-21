"""Login contract and browser security; synthetic data, no token output."""

from email.utils import parsedate_to_datetime

from django.test import override_settings
from rest_framework.test import APITestCase, APIClient
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .models import User
from .test_login import ERROR, PASSWORD


ORIGIN = "http://127.0.0.1:5500"


@override_settings(DEBUG=True)
class LoginAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "login@example.invalid", PASSWORD, is_active=True,
        )
        User.objects.create_user("inactive@example.invalid", PASSWORD)

    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.data = {"email": self.user.email, "password": PASSWORD}

    def login(self, data=None, **headers):
        return self.client.post(
            "/api/login/", self.data if data is None else data, format="json",
            **({"HTTP_ORIGIN": ORIGIN} | headers),
        )

    def test_exact_success_body_and_no_token_exposure(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "detail": "Login successful",
            "user": {"id": self.user.pk, "username": self.user.email},
        })
        self.assertEqual(set(response.cookies),
                         {"access_token", "refresh_token"})
        self.assertEqual(response["Cache-Control"], "no-store")

    def check_cookie(self, response, name, token_class, lifetime):
        cookie = response.cookies[name]
        token = token_class(cookie.value)
        self.assertTrue(token["user_id"] == str(self.user.pk))
        self.assertEqual(token["exp"] - token["iat"], lifetime)
        expiry = parsedate_to_datetime(cookie["expires"]).timestamp()
        self.assertEqual(expiry, token["exp"])
        self.assertLessEqual(abs(int(cookie["max-age"]) - lifetime), 1)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["path"], "/api/")
        self.assertEqual(cookie["domain"], "")
        self.assertFalse(cookie["secure"])

    def test_local_http_cookies_expire_with_valid_jwts(self):
        response = self.login()
        self.check_cookie(response, "access_token", AccessToken, 1800)
        self.check_cookie(response, "refresh_token", RefreshToken, 86400)

    @override_settings(DEBUG=False)
    def test_production_cookies_are_secure_even_for_http_requests(self):
        for https in (False, True):
            response = self.login(secure=https)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.cookies), 2)
            cookies = response.cookies.values()
            self.assertTrue(all(cookie["secure"] for cookie in cookies))

    def test_generic_input_and_authentication_failures(self):
        cases = ({}, {"email": "invalid", "password": PASSWORD},
                 self.data | {"password": "wrong"},
                 self.data | {"email": "unknown@example.invalid"},
                 self.data | {"email": "inactive@example.invalid"})
        for data in cases:
            response = self.login(data)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"detail": ERROR})
            self.assertFalse(response.cookies)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_missing_null_untrusted_and_deceptive_origins(self):
        for origin in (None, "null", "", "https://evil.invalid",
                       ORIGIN + ".evil.invalid", ORIGIN + "/"):
            headers = {} if origin is None else {"HTTP_ORIGIN": origin}
            response = self.client.post("/api/login/", self.data,
                                        format="json", **headers)
            self.assertEqual(response.status_code, 403)
            self.assertFalse(response.cookies)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_referer_fallback_without_origin(self):
        response = self.client.post(
            "/api/login/", self.data, format="json",
            HTTP_REFERER=ORIGIN + "/pages/auth/login.html",
        )
        self.assertEqual(response.status_code, 200)

    def test_untrusted_or_malformed_referer(self):
        for referer in ("https://evil.invalid/", "null", "http://[bad",
                        ORIGIN + "@evil.invalid/", ORIGIN + "/#fragment",
                        ORIGIN + "/bad\\path", ORIGIN + "/bad\npath"):
            response = self.client.post("/api/login/", self.data,
                                        format="json", HTTP_REFERER=referer)
            self.assertEqual(response.status_code, 403)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_bad_origin_cannot_use_trusted_referer(self):
        response = self.login(HTTP_ORIGIN="null", HTTP_REFERER=ORIGIN + "/")
        self.assertEqual(response.status_code, 403)

    def test_https_rejects_http_referer_fallback(self):
        response = self.client.post(
            "/api/login/", self.data, format="json", secure=True,
            HTTP_REFERER=ORIGIN + "/pages/auth/login.html",
        )
        self.assertEqual(response.status_code, 403)

    @override_settings(
        LOGIN_TRUSTED_ORIGINS=["https://frontend.example.invalid"],
    )
    def test_https_accepts_trusted_https_referer(self):
        response = self.client.post(
            "/api/login/", self.data, format="json", secure=True,
            HTTP_REFERER="https://frontend.example.invalid/auth/login.html",
        )
        self.assertEqual(response.status_code, 200)

    def test_malformed_json_is_rejected_without_tokens(self):
        response = self.client.generic(
            "POST", "/api/login/", b"{", content_type="application/json",
            HTTP_ORIGIN=ORIGIN,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.cookies)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_json_only(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded",
                             "multipart/form-data"):
            response = self.client.generic(
                "POST", "/api/login/", b"{}", content_type=content_type,
                HTTP_ORIGIN=ORIGIN,
            )
            self.assertEqual(response.status_code, 415)
            self.assertFalse(response.cookies)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_unsupported_methods(self):
        for method in ("GET", "PUT", "PATCH", "DELETE", "HEAD"):
            response = self.client.generic(method, "/api/login/",
                                            HTTP_ORIGIN=ORIGIN)
            self.assertEqual(response.status_code, 405)

    def test_credentialed_login_preflight(self):
        response = self.client.options(
            "/api/login/", HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertIn("content-type", response["Access-Control-Allow-Headers"])
        self.assertFalse(response.cookies)

    def test_untrusted_preflight_gets_no_cors_permission(self):
        response = self.client.options(
            "/api/login/", HTTP_ORIGIN="https://evil.invalid",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)
        self.assertFalse(response.cookies)

    def test_successful_fetch_has_credentialed_cors(self):
        response = self.login()
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")

    def test_cors_is_not_extended_to_other_api_routes(self):
        response = self.client.options(
            "/api/token/refresh/other", HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)
