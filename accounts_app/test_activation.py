"""Synthetic email-only activation and PostgreSQL consumption regressions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import authenticate
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core import mail
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient, APITestCase

from .models import User
from .test_registration import activation_query
from .tokens import activation_token_generator


PASSWORD = "Synthetic-activation-password-573!"
ORIGIN = "http://127.0.0.1:5500"
ERROR = {"message": "Activation failed."}


def activation_url(user, token=None):
    return reverse("activate", kwargs={
        "uidb64": urlsafe_base64_encode(str(user.pk).encode()),
        "token": token or activation_token_generator.make_token(user),
    })


class ActivationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("activation@example.invalid", PASSWORD)
        self.url = activation_url(self.user)

    def assert_invalid(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ERROR)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_success_updates_only_active_and_replay_fails(self):
        before = User.objects.values().get()
        response = self.client.get(self.url, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            "message": "Account successfully activated.",
        })
        self.assertEqual(User.objects.values().get(), before | {"is_active": True})
        self.assertFalse(response.cookies)
        self.assertEqual(response["Cache-Control"], "no-store")
        replay = self.client.get(self.url)
        self.assertEqual((replay.status_code, replay.data), (400, ERROR))

    def test_invalid_uid_and_unknown_user(self):
        values = ("!", "_w", "MA", "LTE", "OTk5OTk5", "OQ" * 80)
        for uid in values:
            with self.subTest(uid=uid):
                self.assert_invalid(reverse("activate", kwargs={
                    "uidb64": uid, "token": "invalid",
                }))

    def test_invalid_wrong_account_and_reset_tokens(self):
        other = User(pk=self.user.pk + 1, email=self.user.email)
        tokens = ("invalid", default_token_generator.make_token(self.user),
                  activation_token_generator.make_token(other))
        for token in tokens:
            self.assert_invalid(activation_url(self.user, token))

    def test_expired_token(self):
        with patch("django.core.signing.time.time", return_value=2000000000):
            url = activation_url(self.user)
        with patch("django.core.signing.time.time", return_value=2000086401):
            self.assert_invalid(url)

    def test_existing_active_account_is_rejected(self):
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response.data), (400, ERROR))

    def test_failed_activation_rolls_back_active_update(self):
        original_save = User.save

        def fail_after_save(user, *args, **kwargs):
            original_save(user, *args, **kwargs)
            raise ValidationError("Synthetic activation failure")

        with patch.object(User, "save", fail_after_save):
            self.assert_invalid(self.url)

    def test_invalid_cookies_are_ignored_and_success_has_cors(self):
        self.client.cookies["sessionid"] = "synthetic-invalid"
        self.client.cookies["access_token"] = "synthetic-invalid"
        response = self.client.get(self.url, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertFalse(response.cookies)

    def test_tampering_is_rejected_without_state_change(self):
        self.assert_invalid(activation_url(
            self.user, activation_token_generator.make_token(self.user) + "x",
        ))

    def test_uid_with_invalid_base64_characters_is_rejected(self):
        uid = urlsafe_base64_encode(str(self.user.pk).encode()) + "!"
        url = reverse("activate", kwargs={
            "uidb64": uid,
            "token": activation_token_generator.make_token(self.user),
        })
        self.assert_invalid(url)

    def test_untrusted_preflight_has_no_cors_permission(self):
        response = self.client.options(
            self.url, HTTP_ORIGIN="https://evil.invalid",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_login_eligibility_changes_without_automatic_login(self):
        self.assertIsNone(authenticate(email=self.user.email, password=PASSWORD))
        self.client.get(self.url)
        self.assertEqual(authenticate(
            email=self.user.email, password=PASSWORD,
        ).pk, self.user.pk)
        response = self.client.post(reverse("login"), {
            "email": self.user.email, "password": PASSWORD,
        }, format="json", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.cookies), {"access_token", "refresh_token"})

    def test_cors_preflight_is_narrow(self):
        response = self.client.options(
            self.url, HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Methods"], "GET, OPTIONS")
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertEqual(response["Access-Control-Allow-Headers"], "content-type")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_untrusted_origins_and_methods_cannot_activate(self):
        for origin in ("null", "https://evil.invalid", "http://localhost:5500"):
            response = self.client.get(self.url, HTTP_ORIGIN=origin)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("Access-Control-Allow-Origin", response)
        for method in ("post", "put", "patch", "delete", "head"):
            self.assertEqual(getattr(self.client, method)(self.url).status_code, 405)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_registration_and_resend_deliver_tokens_only_in_email(self):
        data = {"email": "email-only@example.invalid", "password": PASSWORD,
                "confirmed_password": PASSWORD}
        for expected in (201, 200):
            response = self.client.post(reverse("register"), data, format="json")
            self.assertEqual(response.status_code, expected)
            self.assertEqual(set(response.data), {"user"})
            query = activation_query(mail.outbox[-1])
            user = User.objects.get(email=data["email"])
            self.assert_email_token_valid(user, query)
        self.assertEqual(self.client.get(activation_url(
            user, query["token"][0],
        )).status_code, 200)

    def assert_email_token_valid(self, user, query):
        self.assertTrue(activation_token_generator.check_token(
            user, query["token"][0],
        ))


class ActivationConcurrencyTests(TransactionTestCase):
    def consume(self, barrier, url):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return APIClient().get(url).status_code
        finally:
            connection.close()

    def test_two_connections_consume_token_exactly_once(self):
        self.assertEqual(connection.vendor, "postgresql")
        user = User.objects.create_user("race@example.invalid", PASSWORD)
        url = activation_url(user)
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.consume, barrier, url) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(sorted(results), [200, 400])
        user.refresh_from_db()
        self.assertTrue(user.is_active)
