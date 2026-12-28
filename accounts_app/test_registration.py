"""Synthetic registration/security tests; email is captured in memory only."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import authenticate
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from .models import User
from .registration import registration_account
from .tokens import activation_token_generator


PASSWORD = "Synthetic-test-password-482!"
ORIGIN = "http://127.0.0.1:5500"
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
GENERIC_ERROR = {"detail": "Please check your inputs and try again."}


def activation_query(message):
    url = next(line for line in message.body.splitlines()
               if line.startswith(ORIGIN))
    return parse_qs(urlsplit(url).query)


@override_settings(EMAIL_BACKEND=EMAIL_BACKEND)
class RegistrationTests(APITestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.url = reverse("register")
        self.data = {
            "email": "Register@EXAMPLE.COM", "password": PASSWORD,
            "confirmed_password": PASSWORD, "privacy_policy": "on",
        }

    def register(self, **changes):
        return self.client.post(
            self.url, self.data | changes, format="json", HTTP_ORIGIN=ORIGIN,
        )

    def test_create_exact_response_and_inactive_hashed_account(self):
        response = self.register()
        user = User.objects.get()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(set(response.data), {"user"})
        self.assertEqual(response.data["user"], {
            "id": user.pk, "email": "register@example.com",
        })
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_active or user.is_staff or user.is_superuser)
        self.assertFalse(response.cookies)
        self.assertTrue(activation_token_generator.check_token(
            user, activation_query(mail.outbox[0])["token"][0],
        ))

    def test_activation_token_is_email_only_and_targets_frontend_page(self):
        response = self.register()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["register@example.com"])
        self.assertIn("/pages/auth/activate.html?uid=", message.body)
        query = activation_query(message)
        self.assertNotIn("token", response.data)
        self.assertTrue(activation_token_generator.check_token(
            User.objects.get(), query["token"][0],
        ))
        self.assertEqual(message.alternatives[0].mimetype, "text/html")
        self.assertNotIn("/api/activate/", message.body)

    def test_privacy_policy_is_optional_and_not_persisted(self):
        del self.data["privacy_policy"]
        self.assertEqual(self.register().status_code, 201)
        self.assertNotIn("privacy_policy", {
            field.name for field in User._meta.get_fields()
        })

    def test_missing_required_fields(self):
        for field in ("email", "password", "confirmed_password"):
            data = self.data.copy()
            del data[field]
            response = self.client.post(self.url, data, format="json")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data, GENERIC_ERROR)
        self.assertFalse(User.objects.exists())

    def test_invalid_inputs_are_generic_and_do_not_create_accounts(self):
        cases = [
            {"email": "invalid"}, {"email": ""}, {"email": None},
            {"password": ""}, {"password": None},
            {"confirmed_password": "different"},
            {"password": "short", "confirmed_password": "short"},
            {"password": "123456789", "confirmed_password": "123456789"},
            {"password": "password", "confirmed_password": "password"},
        ]
        for changes in cases:
            response = self.register(**changes)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data, GENERIC_ERROR)
        self.assertFalse(User.objects.exists())

    def test_email_similar_password_is_rejected(self):
        response = self.register(
            email="longuniquelocalpart@example.com",
            password="longuniquelocalpart",
            confirmed_password="longuniquelocalpart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, GENERIC_ERROR)

    def test_password_whitespace_is_preserved(self):
        password = f" {PASSWORD} "
        self.assertEqual(self.register(
            password=password, confirmed_password=password,
        ).status_code, 201)
        self.assertTrue(User.objects.get().check_password(password))

    def test_resend_returns_200_and_preserves_account(self):
        self.register()
        original = User.objects.values().get()
        response = self.register(email=" REGISTER@example.com ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"user"})
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(User.objects.values().get(), original)
        self.assertEqual(len(mail.outbox), 2)

    def test_wrong_password_cannot_resend_or_change_account(self):
        self.register()
        original = User.objects.values().get()
        response = self.register(
            password="Different-synthetic-password-582!",
            confirmed_password="Different-synthetic-password-582!",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, GENERIC_ERROR)
        self.assertEqual(User.objects.values().get(), original)
        self.assertEqual(len(mail.outbox), 1)

    def test_active_account_is_never_changed_or_sent_email(self):
        User.objects.create_user(
            email=self.data["email"], password=PASSWORD, is_active=True,
        )
        original = User.objects.values().get()
        self.assertEqual(self.register().data, GENERIC_ERROR)
        self.assertEqual(User.objects.values().get(), original)
        self.assertEqual(len(mail.outbox), 0)

    def test_privileged_extra_fields_are_not_applied(self):
        self.assertEqual(self.register(
            is_active=True, is_staff=True, is_superuser=True, username="admin",
        ).status_code, 201)
        user = User.objects.get()
        self.assertFalse(user.is_active or user.is_staff or user.is_superuser)
        self.assertNotEqual(user.username, "admin")

    def test_inactive_registration_cannot_authenticate(self):
        self.register()
        self.assertIsNone(authenticate(
            email="register@example.com", password=PASSWORD,
        ))

    def test_send_failure_is_safe_and_retry_recovers(self):
        with patch("accounts_app.registration.send_account_email") as send:
            send.side_effect = OSError("Synthetic SMTP detail")
            response = self.register()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SMTP", str(response.data))
        self.assertEqual(set(response.data), {"detail"})
        self.assertFalse(User.objects.get().is_active)
        self.assertEqual(self.register().status_code, 200)
        self.assertEqual(User.objects.count(), 1)

    def test_zero_delivery_returns_503_and_retains_account(self):
        target = "accounts_app.services.EmailMultiAlternatives.send"
        with patch(target) as send:
            send.return_value = 0
            response = self.register()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(User.objects.count(), 1)
        send.assert_called_once_with(fail_silently=False)

    def test_repeated_delivery_failure_retains_same_account(self):
        self.register()
        original = User.objects.values().get()
        with patch("accounts_app.registration.send_account_email") as send:
            send.side_effect = TimeoutError("Synthetic transport timeout")
            response = self.register()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(User.objects.values().get(), original)
        send.assert_called_once()


class RegistrationSecurityTests(SimpleTestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.url = reverse("register")

    def test_allowed_preflight_is_narrow_and_credentialed(self):
        response = self.client.options(
            self.url, HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertEqual(
            response["Access-Control-Allow-Methods"], "POST, OPTIONS",
        )
        self.assertEqual(
            response["Access-Control-Allow-Headers"], "content-type",
        )

    def test_disallowed_origins_are_rejected_before_registration(self):
        origins = ("null", "https://evil.invalid", "http://localhost:5500")
        for origin in origins:
            response = self.client.post(
                self.url, {}, format="json", HTTP_ORIGIN=origin,
            )
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_cors_is_not_enabled_on_admin_or_other_api_paths(self):
        for path in (
            "/admin/login/", "/api/video/other", "/api/register/other",
        ):
            response = self.client.options(
                path, HTTP_ORIGIN=ORIGIN,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            )
            self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_untrusted_preflight_has_no_allow_origin(self):
        response = self.client.options(
            self.url, HTTP_ORIGIN="https://evil.invalid",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_non_json_content_types_are_rejected(self):
        for content_type in (
            "text/plain", "application/x-www-form-urlencoded", "text/html",
        ):
            response = self.client.post(
                self.url, "email=synthetic", content_type=content_type,
            )
            self.assertEqual(response.status_code, 415)

    def test_malformed_json_is_rejected(self):
        response = self.client.post(
            self.url, "{", content_type="application/json", HTTP_ORIGIN=ORIGIN,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)

    def test_non_object_json_is_rejected(self):
        for data in ([], "synthetic", None):
            response = self.client.post(self.url, data, format="json")
            self.assertEqual(response.status_code, 400)

    def test_unexpected_methods_are_not_allowed(self):
        for method in ("get", "put", "patch", "delete"):
            response = getattr(self.client, method)(self.url)
            self.assertEqual(response.status_code, 405)

    def test_admin_still_requires_csrf(self):
        response = self.client.post("/admin/login/", {"username": "synthetic"})
        self.assertEqual(response.status_code, 403)

    def test_public_registration_does_not_authenticate_cookies(self):
        self.client.cookies["sessionid"] = "synthetic-invalid"
        self.client.cookies["access_token"] = "synthetic-invalid"
        response = self.client.post(self.url, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, GENERIC_ERROR)


class ActivationTokenTests(SimpleTestCase):
    def setUp(self):
        self.user = User(pk=42, email="synthetic@example.com")
        self.user.set_password(PASSWORD)
        self.generator = activation_token_generator

    def test_token_is_bound_to_account_and_valid_only_while_inactive(self):
        token = self.generator.make_token(self.user)
        self.assertTrue(self.generator.check_token(self.user, token))
        other = User(pk=43, email=self.user.email, password=self.user.password)
        self.assertFalse(self.generator.check_token(other, token))
        self.user.is_active = True
        self.assertFalse(self.generator.check_token(self.user, token))

    def test_lifetime_is_exactly_24_hours(self):
        with patch("django.core.signing.time.time", return_value=2000000000):
            token = self.generator.make_token(self.user)
        with patch("django.core.signing.time.time", return_value=2000086400):
            self.assertTrue(self.generator.check_token(self.user, token))
        with patch("django.core.signing.time.time", return_value=2000086401):
            self.assertFalse(self.generator.check_token(self.user, token))

    def test_password_reset_tokens_are_not_interchangeable(self):
        activation = self.generator.make_token(self.user)
        reset = default_token_generator.make_token(self.user)
        self.assertFalse(default_token_generator.check_token(
            self.user, activation,
        ))
        self.assertFalse(self.generator.check_token(self.user, reset))

    def test_password_or_email_change_invalidates_token(self):
        token = self.generator.make_token(self.user)
        self.user.email = "changed@example.com"
        self.assertFalse(self.generator.check_token(self.user, token))
        self.user.email = "synthetic@example.com"
        self.user.set_password("Different-synthetic-password-582!")
        self.assertFalse(self.generator.check_token(self.user, token))

    def test_tampered_and_missing_tokens_are_invalid(self):
        token = self.generator.make_token(self.user)
        for invalid in (token + "x", "invalid", "", None):
            self.assertFalse(self.generator.check_token(self.user, invalid))
        self.assertFalse(self.generator.check_token(None, token))


@override_settings(EMAIL_BACKEND=EMAIL_BACKEND)
class RegistrationCommitTests(TransactionTestCase):
    def registration_data(self, password=PASSWORD):
        return {
            "email": "commit@example.com", "password": password,
            "confirmed_password": password,
        }

    def test_existing_account_does_not_generate_unused_hash(self):
        user = User.objects.create_user(
            email="commit@example.com", password=PASSWORD,
        )
        with patch("accounts_app.registration.make_password") as hash_password:
            account, created = registration_account(user.email, PASSWORD)
        self.assertFalse(created)
        self.assertEqual(account.pk, user.pk)
        hash_password.assert_not_called()

    def fail_after_commit(self, *args):
        self.delivery_atomic = connection.in_atomic_block
        self.delivery_account_count = User.objects.count()
        raise OSError("Synthetic delivery failure")

    def assert_delivery_was_committed(self):
        self.assertFalse(self.delivery_atomic)
        self.assertEqual(self.delivery_account_count, 1)

    def test_failure_after_commit_retains_account_and_retry_recovers(self):
        target = "accounts_app.registration.send_account_email"
        with patch(target, side_effect=self.fail_after_commit) as send:
            response = APIClient().post(
                reverse("register"), self.registration_data(), format="json",
            )
        self.assertEqual(response.status_code, 503)
        self.assert_delivery_was_committed()
        send.assert_called_once()
        connection.close()
        user = User.objects.get()
        self.assertFalse(user.is_active)
        self.assertTrue(user.check_password(PASSWORD))
        self.assert_recovery_preserves_account(user)

    def assert_recovery_preserves_account(self, user):
        original = User.objects.values().get()
        response = APIClient().post(
            reverse("register"), self.registration_data(), format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["user"]["id"], user.pk)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(User.objects.values().get(), original)

    def concurrent_request(self, barrier, password):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            response = APIClient().post(
                reverse("register"), self.registration_data(password),
                format="json",
            )
            return response.status_code, password
        finally:
            connection.close()

    def concurrent_results(self, passwords):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.concurrent_request, barrier, value)
                       for value in passwords]
            return [future.result(timeout=30) for future in futures]

    def test_concurrent_same_password_creates_once_and_resends(self):
        target = "accounts_app.registration.send_account_email"
        with patch(target) as send:
            results = self.concurrent_results([PASSWORD, PASSWORD])
        self.assertEqual(sorted(status for status, _ in results), [200, 201])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(send.call_count, 2)
        user = User.objects.get()
        self.assertFalse(user.is_active or user.is_staff or user.is_superuser)
        self.assertTrue(user.check_password(PASSWORD))

    def test_concurrent_different_password_rejects_loser(self):
        passwords = [PASSWORD, "Different-synthetic-password-582!"]
        with patch("accounts_app.registration.send_account_email") as send:
            results = self.concurrent_results(passwords)
        self.assertEqual(sorted(status for status, _ in results), [201, 400])
        self.assertEqual(User.objects.count(), 1)
        send.assert_called_once()
        user = User.objects.get()
        self.assertFalse(user.is_active or user.is_staff or user.is_superuser)
        winner = next(value for status, value in results if status == 201)
        loser = next(value for status, value in results if status == 400)
        self.assertTrue(user.check_password(winner))
        self.assertFalse(user.check_password(loser))

    def test_email_runs_after_account_transaction_commits(self):
        def verify_commit(*args):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(User.objects.count(), 1)
        data = {
            "email": "commit@example.com", "password": PASSWORD,
            "confirmed_password": PASSWORD,
        }
        target = "accounts_app.registration.send_account_email"
        with patch(target, verify_commit):
            response = APIClient().post(
                reverse("register"), data, format="json",
            )
        self.assertEqual(response.status_code, 201)
