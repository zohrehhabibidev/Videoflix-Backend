"""Password reset contract, credential invalidation and PostgreSQL races."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient, APITestCase, APIRequestFactory
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from .models import User
from .test_cookie_authentication import ProtectedTestView
from .tokens import activation_token_generator


PASSWORD = "Synthetic-reset-old-372!"
NEW_PASSWORD = "Synthetic-reset-new-924!"
ORIGIN = "http://127.0.0.1:5500"
RESET = "/api/password_reset/"
PUBLIC = {"detail": "An email has been sent to reset your password."}


def confirm_url(user, token=None, uid=None):
    return reverse("password_confirm", kwargs={
        "uidb64": uid or urlsafe_base64_encode(str(user.pk).encode()),
        "token": token or default_token_generator.make_token(user),
    })


def confirm(client, url, password=NEW_PASSWORD):
    return client.post(url, {
        "new_password": password, "confirm_password": password,
    }, format="json", HTTP_ORIGIN=ORIGIN)


MEMORY_EMAIL = "django.core.mail.backends.locmem.EmailBackend"


@override_settings(EMAIL_BACKEND=MEMORY_EMAIL)
class PasswordResetTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "reset@example.invalid", PASSWORD, is_active=True,
        )
        self.url = confirm_url(self.user)

    def reset(self, email):
        return self.client.post(RESET, {"email": email}, format="json")

    def assert_rejected(self, url):
        before = User.objects.values().get(pk=self.user.pk)
        response = confirm(self.client, url)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(User.objects.values().get(pk=self.user.pk), before)
        self.assertFalse(response.cookies)

    def test_existing_unknown_and_ineligible_have_identical_responses(self):
        inactive = User.objects.create_user("inactive@example.invalid")
        unusable = User.objects.create_user(
            "unusable@example.invalid", None, is_active=True,
        )
        for email in (self.user.email, "unknown@example.invalid",
                      inactive.email, unusable.email):
            response = self.reset(email)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, PUBLIC)
            self.assertEqual(response["Cache-Control"], "no-store")
            self.assertFalse(response.cookies)
        self.assertEqual(len(mail.outbox), 1)

    def test_email_validation(self):
        for data in ({}, {"email": ""}, {"email": "bad"}, {"email": None}):
            response = self.client.post(RESET, data, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_email_link_uses_original_frontend_and_valid_reset_token(self):
        self.reset(self.user.email.upper())
        message = mail.outbox[0]
        link = next(line for line in message.body.splitlines()
                    if line.startswith("http"))
        parsed = urlsplit(link)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "127.0.0.1:5500")
        self.assertEqual(parsed.path, "/pages/auth/confirm_password.html")
        self.assertEqual(query["uid"], [self.url.split("/")[3]])
        self.assertTrue(default_token_generator.check_token(
            self.user, query["token"][0],
        ))
        self.assert_email_content(message, link)

    def assert_email_content(self, message, link):
        self.assertIn("24", message.body)
        self.assertIn(link.replace("&", "&amp;"),
                      message.alternatives[0].content)

    def test_delivery_failure_is_safe_and_does_not_change_account(self):
        before = User.objects.values().get()
        with patch("accounts_app.password_reset.send_account_email",
                   side_effect=RuntimeError("private transport detail")):
            response = self.reset(self.user.email)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, PUBLIC)
        self.assertEqual(User.objects.values().get(), before)

    def test_success_hashes_password_only_and_does_not_log_in(self):
        before = User.objects.values().get()
        response = confirm(self.client, self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            "detail": "Your Password has been successfully reset.",
        })
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_PASSWORD))
        self.assertFalse(self.user.check_password(PASSWORD))
        self.assertEqual(User.objects.values().get(),
                         before | {"password": self.user.password})
        self.assertFalse(response.cookies)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_password_strength_confirmation_and_required_fields(self):
        cases = ({}, {"new_password": NEW_PASSWORD},
                 {"new_password": NEW_PASSWORD, "confirm_password": "other"})
        cases += tuple({"new_password": value, "confirm_password": value}
                       for value in ("", "short", "123456789", "password",
                                     self.user.email, None))
        for data in cases:
            response = self.client.post(self.url, data, format="json")
            self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))

    def test_invalid_uid_unknown_account_and_invalid_token(self):
        for uid in ("!", "_w", "MA", "LTE", "OTk5OTk5", "OQ" * 80):
            self.assert_rejected(confirm_url(self.user, uid=uid))
        self.assert_rejected(confirm_url(self.user, token="invalid"))
        other = User.objects.create_user("other@example.invalid", PASSWORD)
        self.assert_rejected(confirm_url(other,
                                        self.url.split("/")[-2]))

    def test_reused_and_activation_tokens_are_rejected(self):
        self.assert_rejected(confirm_url(
            self.user, activation_token_generator.make_token(self.user),
        ))
        self.assertEqual(confirm(self.client, self.url).status_code, 200)
        self.assert_rejected(self.url)

    def test_expiry_preserves_24_hour_boundary(self):
        now = datetime(2026, 12, 22, 12)
        with patch.object(default_token_generator, "_now", return_value=now):
            url = confirm_url(self.user)
        with patch.object(default_token_generator, "_now",
                          return_value=now + timedelta(seconds=86401)):
            self.assert_rejected(url)
        with patch.object(default_token_generator, "_now",
                          return_value=now + timedelta(seconds=86400)):
            response = confirm(self.client, url)
            self.assertEqual(response.status_code, 200)

    def test_inactive_and_unusable_accounts_cannot_confirm(self):
        for changes in ({"is_active": False}, {"password": "!unusable"}):
            User.objects.filter(pk=self.user.pk).update(**changes)
            self.user.refresh_from_db()
            self.assert_rejected(confirm_url(self.user))

    def test_failed_save_rolls_back_password_and_token_consumption(self):
        original_save = User.save

        def fail_after_save(user, *args, **kwargs):
            original_save(user, *args, **kwargs)
            raise ValidationError("Synthetic failure")

        with patch.object(User, "save", fail_after_save):
            self.assert_rejected(self.url)
        self.assertEqual(confirm(self.client, self.url).status_code, 200)

    def access_status(self, token):
        request = APIRequestFactory().get("/test-only/")
        request.COOKIES["access_token"] = str(token)
        return ProtectedTestView.as_view()(request).status_code

    def refresh_status(self, token):
        self.client.cookies["refresh_token"] = str(token)
        return self.client.post("/api/token/refresh/", {}, format="json",
                                HTTP_ORIGIN=ORIGIN).status_code

    def test_reset_revokes_all_sessions_and_new_login_works(self):
        sessions = [RefreshToken.for_user(self.user) for _ in range(2)]
        for refresh in sessions:
            self.assertEqual(self.access_status(refresh.access_token), 200)
            self.assertEqual(self.refresh_status(refresh), 200)
        confirm(self.client, self.url)
        for refresh in sessions:
            self.assertEqual(self.access_status(refresh.access_token), 401)
            self.assertEqual(self.refresh_status(refresh), 401)
        self.assert_new_login()

    def assert_new_login(self):
        for password, status in ((PASSWORD, 400), (NEW_PASSWORD, 200)):
            response = self.client.post("/api/login/", {
                "email": self.user.email, "password": password,
            }, format="json", HTTP_ORIGIN=ORIGIN)
            self.assertEqual(response.status_code, status)
        self.assertEqual(self.access_status(
            response.cookies["access_token"].value,
        ), 200)
        self.assertEqual(self.refresh_status(
            response.cookies["refresh_token"].value,
        ), 200)

    def test_pre_setting_tokens_rejected_but_logout_still_revokes(self):
        refresh = RefreshToken.for_user(self.user)
        del refresh[api_settings.REVOKE_TOKEN_CLAIM]
        self.assertEqual(self.access_status(refresh.access_token), 401)
        self.assertEqual(self.refresh_status(refresh), 401)
        response = self.client.post("/api/logout/", {}, format="json",
                                    HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.refresh_status(refresh), 401)

    def test_password_change_outside_reset_revokes_both_token_types(self):
        refresh = RefreshToken.for_user(self.user)
        self.user.set_password(NEW_PASSWORD)
        self.user.save(update_fields=["password"])
        self.assertEqual(self.access_status(refresh.access_token), 401)
        self.assertEqual(self.refresh_status(refresh), 401)

    def test_narrow_cors_and_untrusted_origins(self):
        for path in (RESET, self.url):
            response = self.client.options(
                path, HTTP_ORIGIN=ORIGIN,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
            )
            self.assert_post_cors(response)
            for origin in ("null", "https://evil.invalid"):
                response = self.client.post(path, {}, format="json",
                                            HTTP_ORIGIN=origin)
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("Access-Control-Allow-Origin", response)

    def assert_post_cors(self, response):
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Methods"],
                         "POST, OPTIONS")

    def test_json_methods_cookie_independence_and_cors_scope(self):
        self.client.cookies["access_token"] = "invalid"
        for path in (RESET, self.url):
            self.assertEqual(self.client.get(path).status_code, 405)
            response = self.client.post(path, {"a": "b"})
            self.assertEqual(response.status_code, 415)
        self.assertEqual(confirm(self.client, self.url).status_code, 200)
        response = self.client.options(
            RESET + "other/", HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)


class PasswordResetConcurrencyTests(TransactionTestCase):
    def consume(self, barrier, url, password):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return confirm(APIClient(), url, password).status_code, password
        finally:
            connection.close()

    def test_concurrent_reset_consumes_token_once(self):
        self.assertEqual(connection.vendor, "postgresql")
        user = User.objects.create_user(
            "reset-race@example.invalid", PASSWORD, is_active=True,
        )
        results = self.race(confirm_url(user))
        self.assertEqual(sorted(status for status, _ in results), [200, 400])
        user.refresh_from_db()
        winner = next(value for status, value in results if status == 200)
        self.assertTrue(user.check_password(winner))

    def race(self, url):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.consume, barrier, url, password)
                       for password in (NEW_PASSWORD, NEW_PASSWORD + "other")]
            results = [future.result(timeout=30) for future in futures]
        return results
