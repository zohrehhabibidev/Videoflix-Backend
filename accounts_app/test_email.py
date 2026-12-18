"""Synthetic, database-free email tests; no SMTP connection is permitted."""

import os
import runpy
from io import StringIO
from pathlib import Path
from smtplib import SMTPException
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import get_connection
from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings

from .services import build_account_email, send_account_email
from .utils import build_account_email_url


SYNTHETIC_ENV = {
    "SECRET_KEY": "synthetic-email-settings-test-only",
    "DB_NAME": "unused", "DB_USER": "unused", "DB_PASSWORD": "unused",
    "DB_HOST": "unused", "DB_PORT": "5432", "REDIS_HOST": "unused",
    "REDIS_LOCATION": "redis://unused:6379/1", "REDIS_PORT": "6379",
    "REDIS_DB": "0",
}
PAGES = {
    "activation": "activate.html", "password_reset": "confirm_password.html",
}
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
SETTINGS_PATH = Path(__file__).resolve().parents[1] / "core" / "settings.py"


def load_email_settings(**values):
    """Evaluate configuration using synthetic environment values only."""
    with patch.dict(os.environ, SYNTHETIC_ENV | values, clear=True):
        with patch("dotenv.load_dotenv"):
            return runpy.run_path(str(SETTINGS_PATH))


class EmailSettingsTests(SimpleTestCase):
    def test_explicit_console_backend(self):
        backend = "django.core.mail.backends.console.EmailBackend"
        config = load_email_settings(EMAIL_BACKEND=backend)
        self.assertEqual(config["EMAIL_BACKEND"], backend)

    def test_invalid_runtime_backends_rejected_at_settings_load(self):
        values = ["", "   ", "invalid.backend.EmailBackend", LOCMEM,
                  "django.core.mail.backends.dummy.EmailBackend"]
        for value in values:
            with self.subTest(backend=value):
                with self.assertRaisesRegex(
                    ImproperlyConfigured, "EMAIL_BACKEND.*Console or SMTP"
                ) as error:
                    load_email_settings(EMAIL_BACKEND=value)
                self.assertNotIn("invalid.backend", str(error.exception))

    @override_settings(EMAIL_BACKEND=LOCMEM)
    def test_locmem_remains_available_as_test_override(self):
        self.assertEqual(get_connection().__class__.__module__,
                         "django.core.mail.backends.locmem")

    def test_console_defaults_and_token_policy(self):
        config = load_email_settings()
        self.assertEqual(config["EMAIL_BACKEND"],
                         "django.core.mail.backends.console.EmailBackend")
        self.assertEqual(config["EMAIL_TIMEOUT"], 10)
        self.assertEqual(config["EMAIL_PORT"], 587)
        self.assertTrue(config["EMAIL_USE_TLS"])
        self.assertFalse(config["EMAIL_USE_SSL"])
        self.assertEqual(config["PASSWORD_RESET_TIMEOUT"], 86400)
        self.assertEqual(config["ACCOUNT_ACTIVATION_TIMEOUT"], 86400)
        self.assertIn("example.invalid", config["DEFAULT_FROM_EMAIL"])

    def smtp_values(self, **values):
        return {
            "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "EMAIL_HOST": "smtp.example.invalid",
            "DEFAULT_FROM_EMAIL": "Videoflix <sender@example.invalid>",
        } | values

    def test_smtp_environment_and_starttls(self):
        config = load_email_settings(**self.smtp_values(
            EMAIL_PORT="587", EMAIL_TIMEOUT="12", EMAIL_USE_TLS=" TRUE ",
            EMAIL_USE_SSL="false", EMAIL_HOST_USER="synthetic-user",
            EMAIL_HOST_PASSWORD="synthetic-test-only",
        ))
        with override_settings(**{k: v for k, v in config.items()
                                  if k.startswith("EMAIL_")}):
            connection = get_connection()
        self.assertEqual(connection.host, "smtp.example.invalid")
        self.assertEqual(connection.username, "synthetic-user")
        self.assertEqual(connection.password, "synthetic-test-only")
        self.assertEqual((connection.port, connection.timeout), (587, 12))
        self.assertTrue(connection.use_tls and not connection.use_ssl)

    def test_implicit_ssl(self):
        config = load_email_settings(**self.smtp_values(
            EMAIL_PORT="465", EMAIL_USE_TLS="False", EMAIL_USE_SSL="True",
        ))
        self.assertEqual(config["EMAIL_PORT"], 465)
        self.assertFalse(config["EMAIL_USE_TLS"])
        self.assertTrue(config["EMAIL_USE_SSL"])

    def test_tls_ssl_conflict(self):
        with self.assertRaises(ImproperlyConfigured):
            load_email_settings(EMAIL_USE_TLS="True", EMAIL_USE_SSL="True")

    def test_invalid_boolean_rejected_without_value_disclosure(self):
        for name in ("EMAIL_USE_TLS", "EMAIL_USE_SSL"):
            with self.subTest(name=name):
                with self.assertRaises(ImproperlyConfigured) as error:
                    load_email_settings(**{name: "synthetic-private-value"})
                self.assertNotIn("synthetic-private-value",
                                 str(error.exception))

    def test_invalid_numeric_settings(self):
        cases = {"EMAIL_PORT": ["0", "-1", "65536", "bad"],
                 "EMAIL_TIMEOUT": ["0", "-1", "bad", "1.5"]}
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ImproperlyConfigured):
                        load_email_settings(**{name: value})

    def test_smtp_requires_explicit_host_and_sender(self):
        for name in ("EMAIL_HOST", "DEFAULT_FROM_EMAIL"):
            with self.subTest(name=name):
                with self.assertRaises(ImproperlyConfigured):
                    load_email_settings(**self.smtp_values(**{name: " "}))

    def test_environment_overrides_defaults(self):
        config = load_email_settings(
            FRONTEND_BASE_URL="https://frontend.example.invalid/",
            DEFAULT_FROM_EMAIL="sender@example.invalid",
        )
        self.assertEqual(config["FRONTEND_BASE_URL"],
                         "https://frontend.example.invalid")
        self.assertEqual(config["DEFAULT_FROM_EMAIL"],
                         "sender@example.invalid")


@override_settings(FRONTEND_BASE_URL="http://127.0.0.1:5500")
class AccountEmailTests(SimpleTestCase):
    def setUp(self):
        guard = patch("socket.create_connection",
                      side_effect=AssertionError("Network forbidden in tests"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_frontend_paths_and_encoded_query(self):
        for purpose, page in PAGES.items():
            with self.subTest(purpose=purpose):
                url = build_account_email_url(purpose, "MQ==", "fake&token#/?")
                parsed = urlsplit(url)
                self.assertEqual(parsed.netloc, "127.0.0.1:5500")
                self.assertEqual(parsed.path, f"/pages/auth/{page}")
                self.assertEqual(parse_qs(parsed.query), {
                    "uid": ["MQ=="], "token": ["fake&token#/?"],
                })
                self.assertEqual(parsed.fragment, "")

    def test_invalid_origin_rejected(self):
        origins = ["", "//evil.invalid", "javascript:alert(1)",
                   "https://user:pass@example.invalid", "https://@example.com",
                   "https://example.invalid/path", "https://example.invalid?x",
                   "https://example.invalid#x", "https://example.invalid:bad",
                   "https://example.invalid:0", "https://test.invalid\\evil",
                   "https://exam ple.invalid", "https://[broken"]
        for origin in origins:
            with self.subTest(origin=origin), self.assertRaises(
                ImproperlyConfigured
            ):
                load_email_settings(FRONTEND_BASE_URL=origin)

    def test_runtime_origin_override_is_validated(self):
        with override_settings(FRONTEND_BASE_URL="https://evil.invalid/path"):
            with self.assertRaises(ImproperlyConfigured):
                build_account_email_url("activation", "MQ", "fake-token")

    def test_unknown_purpose_and_missing_parameters(self):
        cases = [("unknown", "MQ", "fake"), ("activation", "", "fake"),
                 ("password_reset", "MQ", "")]
        for purpose, uid, token in cases:
            with self.subTest(purpose=purpose):
                with self.assertRaises(ValueError):
                    build_account_email_url(purpose, uid, token)

    @override_settings(EMAIL_BACKEND=LOCMEM)
    def test_both_messages_are_multipart(self):
        for purpose in PAGES:
            send_account_email(purpose, "r@example.invalid", "MQ", "fake")
        self.assertEqual(len(mail.outbox), 2)
        for purpose, message in zip(PAGES, mail.outbox):
            self.assertEqual(message.to, ["r@example.invalid"])
            self.assertEqual(message.from_email, settings.DEFAULT_FROM_EMAIL)
            self.assertEqual(message.message().get_content_type(),
                             "multipart/alternative")
            self.assert_message_content(purpose, message)

    def assert_message_content(self, purpose, message):
        url = build_account_email_url(purpose, "MQ", "fake")
        self.assertIn(url, message.body)
        self.assertIn("24 hours", message.body)
        self.assertEqual(message.subject, "Confirm your email"
                         if purpose == "activation" else "Reset your Password")
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn(url.replace("&", "&amp;"), html)
        self.assertIn("24 hours", html)
        self.assertNotIn("<img", html)
        self.assertIn("Activate account" if purpose == "activation"
                      else "Reset password", html)

    def test_html_escapes_context_and_text_keeps_url(self):
        template = "accounts_app/emails/activation"
        context = {"action_url": 'https://example.invalid/?x="<script>&y=1'}
        html = render_to_string(f"{template}.html", context)
        text = render_to_string(f"{template}.txt", context)
        self.assertNotIn("<script>", html)
        self.assertIn("&quot;&lt;script&gt;&amp;y=1", html)
        self.assertIn(context["action_url"], text)

    @override_settings(ACCOUNT_ACTIVATION_TIMEOUT=7200)
    def test_advertised_lifetime_uses_project_setting(self):
        message = build_account_email(
            "activation", "r@test.invalid", "MQ", "x"
        )
        self.assertIn("2 hours", message.body)
        self.assertIn("2 hours", message.alternatives[0].content)

    def test_console_backend_captured_for_both_purposes(self):
        output = StringIO()
        connection = get_connection(
            "django.core.mail.backends.console.EmailBackend", stream=output
        )
        for purpose in PAGES:
            message = build_account_email(
                purpose, "recipient@example.invalid", "MQ", "fake-token"
            )
            message.connection = connection
            self.assertEqual(message.send(), 1)
        self.assertIn("multipart/alternative", output.getvalue())
        self.assertIn("text/plain", output.getvalue())
        self.assertIn("text/html", output.getvalue())

    def test_send_failure_propagates_without_logging_or_retry(self):
        target = "accounts_app.services.EmailMultiAlternatives.send"
        with patch(target) as send:
            send.side_effect = SMTPException("synthetic failure")
            with self.assertNoLogs(), self.assertRaises(SMTPException):
                send_account_email("activation", "r@test.invalid", "MQ", "x")
        send.assert_called_once_with(fail_silently=False)

    def test_zero_delivery_is_not_success(self):
        with patch("accounts_app.services.EmailMultiAlternatives.send",
                   return_value=0) as send:
            with self.assertRaises(RuntimeError):
                send_account_email("password_reset", "r@example.invalid",
                                   "MQ", "x")
        send.assert_called_once_with(fail_silently=False)

    def test_timeout_propagates(self):
        with patch("accounts_app.services.EmailMultiAlternatives.send",
                   side_effect=TimeoutError("synthetic timeout")):
            with self.assertRaises(TimeoutError):
                send_account_email("activation", "r@test.invalid", "MQ", "x")
