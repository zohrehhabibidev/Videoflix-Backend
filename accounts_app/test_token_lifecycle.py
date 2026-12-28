"""Refresh/logout contract and security using synthetic disposable accounts."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken, OutstandingToken,
)
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .models import User
from .test_cookie_authentication import ProtectedTestView
from .test_login import PASSWORD


ORIGIN = "http://127.0.0.1:5500"
REFRESH = "/api/token/refresh/"
LOGOUT = "/api/logout/"


@contextmanager
def token_time(moment):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz else moment.replace(tzinfo=None)

    with patch("rest_framework_simplejwt.tokens.aware_utcnow",
               return_value=moment):
        with patch("jwt.api_jwt.datetime", FixedDatetime):
            yield


@override_settings(DEBUG=True)
class TokenLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "lifecycle@example.invalid", PASSWORD, is_active=True,
        )

    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.refresh = RefreshToken.for_user(self.user)
        self.raw_refresh = str(self.refresh)
        self.client.cookies["refresh_token"] = self.raw_refresh

    def post(self, path=REFRESH, **headers):
        return self.client.generic(
            "POST", path, content_type="application/json",
            **({"HTTP_ORIGIN": ORIGIN} | headers),
        )

    def assert_error(self, response, status, cookies_deleted=False):
        self.assertEqual(response.status_code, status)
        self.assertEqual(set(response.json()), {"detail"})
        if cookies_deleted:
            self.assert_deleted_cookies(response)
        else:
            self.assertFalse(response.cookies)
        if status in (400, 401):
            detail = ("Refresh token required." if status == 400
                      else "Invalid refresh token.")
            self.assertEqual(response.json(), {"detail": detail})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertTrue(self.raw_refresh not in response.content.decode())

    def test_refresh_exact_response_and_access_cookie(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"detail", "access"})
        self.assertEqual(response.json()["detail"], "Token refreshed")
        raw_access = response.json()["access"]
        self.assertTrue(raw_access == response.cookies["access_token"].value)
        access = AccessToken(raw_access)
        self.assertEqual(access["exp"] - access["iat"], 1800)
        self.assertTrue(access["user_id"] == str(self.user.pk))
        self.assertEqual(set(response.cookies), {"access_token"})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertTrue(self.raw_refresh not in response.content.decode())

    def test_refresh_cookie_attributes_match_login(self):
        response = self.post()
        cookie = response.cookies["access_token"]
        token = AccessToken(cookie.value)
        expiry = parsedate_to_datetime(cookie["expires"]).timestamp()
        self.assertEqual(expiry, token["exp"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["path"], "/api/")
        self.assertEqual(cookie["domain"], "")
        self.assertFalse(cookie["secure"])

    @override_settings(DEBUG=False)
    def test_refresh_production_cookie_is_secure(self):
        self.assertTrue(self.post().cookies["access_token"]["secure"])

    def login_at(self, moment):
        with token_time(moment):
            response = self.client.post(
                "/api/login/",
                {"email": self.user.email, "password": PASSWORD},
                format="json", HTTP_ORIGIN=ORIGIN,
            )
        self.assertEqual(response.status_code, 200)
        return response

    def assert_fixed_refresh(self, original, moment):
        with token_time(moment):
            response = self.post()
            access = AccessToken(response.cookies["access_token"].value)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("refresh_token", response.cookies)
        self.assertTrue(self.client.cookies["refresh_token"].value == original)
        self.assertEqual(access["exp"], int(moment.timestamp()) + 1800)
        self.assertEqual(OutstandingToken.objects.count(), 2)
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_twenty_minute_timer_and_fixed_twenty_four_hour_expiry(self):
        start = datetime.now(timezone.utc).replace(microsecond=0)
        login = self.login_at(start)
        original = login.cookies["refresh_token"].value
        expiry = self.client.cookies["refresh_token"]["expires"]
        for minutes in (20, 40, 1420, 1439):
            moment = start + timedelta(minutes=minutes)
            self.assert_fixed_refresh(original, moment)
            self.assertEqual(self.client.cookies["refresh_token"]["expires"],
                             expiry)
        with token_time(start + timedelta(hours=24)):
            self.assert_error(self.post(), 401)
        self.assertFalse(settings.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"])

    def test_missing_and_empty_refresh_cookie(self):
        for path in (REFRESH, LOGOUT):
            self.client.cookies.clear()
            self.assert_error(self.post(path), 400, path == LOGOUT)
            self.client.cookies["refresh_token"] = ""
            self.assert_error(self.post(path), 400, path == LOGOUT)

    def test_body_and_authorization_header_cannot_replace_cookie(self):
        self.client.cookies.clear()
        for path in (REFRESH, LOGOUT):
            response = self.client.post(
                path, {"refresh": self.raw_refresh}, format="json",
                HTTP_ORIGIN=ORIGIN,
                HTTP_AUTHORIZATION=f"Bearer {self.raw_refresh}",
            )
            self.assert_error(response, 400, path == LOGOUT)

    def test_invalid_expired_and_wrong_type_tokens(self):
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-1))
        for token in ("invalid", "a.b.c", str(expired),
                      str(AccessToken.for_user(self.user))):
            for path in (REFRESH, LOGOUT):
                self.client.cookies["refresh_token"] = token
                self.assert_error(self.post(path), 401, path == LOGOUT)
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_blacklisted_tokens_rejected(self):
        self.refresh.blacklist()
        for path in (REFRESH, LOGOUT):
            self.assert_error(self.post(path), 401, path == LOGOUT)

    def test_inactive_account_cannot_refresh(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assert_error(self.post(), 401)

    def test_deleted_account_cannot_refresh(self):
        User.objects.filter(pk=self.user.pk).delete()
        self.assert_error(self.post(), 401)

    def test_missing_and_malformed_user_claim_cannot_refresh(self):
        for user_id in (None, "not-an-id"):
            token = RefreshToken.for_user(self.user)
            del token["user_id"]
            if user_id is not None:
                token["user_id"] = user_id
            self.client.cookies["refresh_token"] = str(token)
            self.assert_error(self.post(), 401)

    def test_refresh_ignores_expired_or_invalid_access_cookie(self):
        for access in ("invalid", ""):
            self.client.cookies["access_token"] = access
            self.assertEqual(self.post().status_code, 200)
        expired = self.refresh.access_token
        expired.set_exp(lifetime=timedelta(seconds=-1))
        self.client.cookies["access_token"] = str(expired)
        self.assertEqual(self.post().status_code, 200)

    def test_logout_exact_success_and_blacklist(self):
        response = self.post(LOGOUT)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "detail": "Logout successful! All tokens will be deleted. "
                      "Refresh token is now invalid.",
        })
        self.assertTrue(BlacklistedToken.objects.filter(
            token__jti=self.refresh["jti"],
        ).exists())
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertTrue(self.raw_refresh not in response.content.decode())

    def test_logout_deletes_matching_cookie_paths_and_domains(self):
        response = self.post(LOGOUT)
        self.assert_deleted_cookies(response)

    def assert_deleted_cookies(self, response):
        self.assertEqual(set(response.cookies),
                         {"access_token", "refresh_token"})
        for cookie in response.cookies.values():
            self.assertEqual(cookie.value, "")
            self.assertEqual(cookie["max-age"], 0)
            self.assertEqual(cookie["path"], "/api/")
            self.assertEqual(cookie["domain"], "")
            self.assertEqual(cookie["samesite"], "Lax")
            self.assertLess(parsedate_to_datetime(cookie["expires"]),
                            datetime.now(timezone.utc))

    def test_logout_with_expired_access_cookie(self):
        access = self.refresh.access_token
        access.set_exp(lifetime=timedelta(seconds=-1))
        self.client.cookies["access_token"] = str(access)
        self.assertEqual(self.post(LOGOUT).status_code, 200)

    def test_logout_with_invalid_access_cookie(self):
        self.client.cookies["access_token"] = "invalid"
        self.assertEqual(self.post(LOGOUT).status_code, 200)

    def test_refresh_rejected_after_logout_even_if_cookie_is_replayed(self):
        self.assertEqual(self.post(LOGOUT).status_code, 200)
        self.client.cookies["refresh_token"] = self.raw_refresh
        self.assert_error(self.post(), 401)

    def protected_response(self, access):
        request = APIRequestFactory().get("/test-only/")
        request.COOKIES["access_token"] = access
        return ProtectedTestView.as_view()(request)

    def test_issued_access_remains_valid_until_natural_expiration(self):
        access = self.refresh.access_token
        raw_access = str(access)
        self.assertEqual(self.post(LOGOUT).status_code, 200)
        self.assertEqual(self.protected_response(raw_access).status_code, 200)
        expiry = datetime.fromtimestamp(access["exp"], timezone.utc)
        with token_time(expiry):
            response = self.protected_response(raw_access)
            self.assertEqual(response.status_code, 401)

    def test_logout_only_blacklists_the_supplied_refresh(self):
        other = RefreshToken.for_user(self.user)
        self.assertEqual(self.post(LOGOUT).status_code, 200)
        self.client.cookies["refresh_token"] = str(other)
        self.assertEqual(self.post().status_code, 200)

    def test_logout_available_after_account_deactivation_or_deletion(self):
        for delete in (False, True):
            user = User.objects.create_user(
                f"logout-{delete}@example.invalid", PASSWORD, is_active=True,
            )
            token = RefreshToken.for_user(user)
            self.change_account(user, delete)
            self.client.cookies["refresh_token"] = str(token)
            self.assertEqual(self.post(LOGOUT).status_code, 200)

    def change_account(self, user, delete):
        if delete:
            user.delete()
        else:
            User.objects.filter(pk=user.pk).update(is_active=False)

    def test_untrusted_or_missing_origins_deny_without_blacklisting(self):
        origins = (None, "null", "", "https://evil.invalid", ORIGIN + "/")
        for path in (REFRESH, LOGOUT):
            for origin in origins:
                headers = {} if origin is None else {"HTTP_ORIGIN": origin}
                response = self.client.post(path, **headers)
                self.assert_error(response, 403)
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_bad_origin_cannot_use_trusted_referer(self):
        for path in (REFRESH, LOGOUT):
            self.assert_error(self.post(
                path, HTTP_ORIGIN="null", HTTP_REFERER=ORIGIN + "/",
            ), 403)

    def test_rejected_logout_origins_never_clear_invalid_credentials(self):
        self.refresh.blacklist()
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-1))
        for token in (None, "", "invalid", str(expired), self.raw_refresh):
            self.client.cookies.clear()
            self.client.cookies["access_token"] = "stale-access"
            if token is not None:
                self.client.cookies["refresh_token"] = token
            response = self.post(LOGOUT, HTTP_ORIGIN="https://evil.invalid")
            self.assert_error(response, 403)
        self.assertEqual(BlacklistedToken.objects.count(), 1)

    def test_trusted_referer_logout_clears_cookies_without_refresh(self):
        self.client.cookies.clear()
        response = self.client.post(LOGOUT, HTTP_REFERER=ORIGIN + "/page")
        self.assert_error(response, 400, cookies_deleted=True)

    def test_trusted_referer_fallback(self):
        for path in (REFRESH, LOGOUT):
            response = self.client.post(path, HTTP_REFERER=ORIGIN + "/page")
            self.assertEqual(response.status_code, 200)

    def test_required_credentialed_cors_preflights(self):
        for path in (REFRESH, LOGOUT):
            response = self.client.options(
                path, HTTP_ORIGIN=ORIGIN,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
            self.assertEqual(response["Access-Control-Allow-Credentials"],
                             "true")
            self.assertEqual(response["Access-Control-Allow-Methods"],
                             "POST, OPTIONS")

    def test_untrusted_preflight_and_unrelated_paths_have_no_cors(self):
        cases = ((REFRESH, "https://evil.invalid"),
                 (LOGOUT, "https://evil.invalid"),
                 ("/api/token/refresh/other", ORIGIN),
                 ("/api/video/other", ORIGIN))
        for path, origin in cases:
            response = self.client.options(
                path, HTTP_ORIGIN=origin,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            )
            self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_frontend_empty_body_json_fetch_and_response_cors(self):
        for path in (REFRESH, LOGOUT):
            response = self.post(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
            self.assertEqual(response["Access-Control-Allow-Credentials"],
                             "true")

    def test_documented_empty_json_object_body(self):
        for path in (REFRESH, LOGOUT):
            response = self.client.post(path, {}, format="json",
                                        HTTP_ORIGIN=ORIGIN)
            self.assertEqual(response.status_code, 200)

    def test_unsupported_methods_do_not_revoke(self):
        for path in (REFRESH, LOGOUT):
            for method in ("GET", "PUT", "PATCH", "DELETE", "HEAD"):
                response = self.client.generic(method, path,
                                               HTTP_ORIGIN=ORIGIN)
                self.assertEqual(response.status_code, 405)
                self.assertFalse(response.cookies)
        self.assertFalse(BlacklistedToken.objects.exists())
