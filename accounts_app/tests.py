from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .admin import AccountAdmin
from .forms import AccountChangeForm, AccountCreationForm
from .models import User


PASSWORD = "Synthetic-test-password-482!"


class UserConfigurationTests(SimpleTestCase):
    def test_identity_configuration(self):
        self.assertIs(get_user_model(), User)
        self.assertEqual(User.USERNAME_FIELD, "email")
        self.assertEqual(User.REQUIRED_FIELDS, ["username"])

    def test_normalization_and_defaults(self):
        user = User(email=" Example@EXAMPLE.COM ")
        user.clean()
        self.assertEqual(user.email, "example@example.com")
        self.assertFalse(user.is_active)
        self.assertNotEqual(user.username, User().username)

    def test_missing_email_rejected(self):
        for email in (None, "", "   "):
            with self.subTest(email=email), self.assertRaises(ValueError):
                User.objects.create_user(email=email, password=PASSWORD)

    def test_invalid_superuser_flags_rejected(self):
        for field in ("is_active", "is_staff", "is_superuser"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                User.objects.create_superuser(
                    email="admin@example.com", **{field: False}
                )

    def test_lookup_normalizes_email(self):
        with patch.object(User.objects, "get") as lookup:
            User.objects.get_by_natural_key(" Example@EXAMPLE.COM ")
        lookup.assert_called_once_with(email__iexact="example@example.com")

    def test_admin_registration_and_forms(self):
        self.assertIsInstance(admin.site._registry[User], AccountAdmin)
        self.assertIs(AccountCreationForm._meta.model, User)
        self.assertIs(AccountChangeForm._meta.model, User)


class UserDatabaseTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email=" Example@EXAMPLE.COM ", password=PASSWORD
        )

    def test_creation_hashes_password_and_normalizes_email(self):
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "example@example.com")
        self.assertNotEqual(self.user.password, PASSWORD)
        self.assertTrue(self.user.check_password(PASSWORD))
        self.assertFalse(self.user.is_active)
        self.assertFalse(self.user.is_staff)
        self.assertFalse(self.user.is_superuser)

    def test_case_insensitive_database_constraint(self):
        other = User.objects.create_user(email="other@example.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=other.pk).update(
                email="EXAMPLE@EXAMPLE.COM"
            )

    def test_direct_save_normalizes_email(self):
        self.user.email = " Changed@EXAMPLE.COM "
        self.user.save(update_fields=["email"])
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "changed@example.com")

    def test_inactive_user_cannot_authenticate(self):
        result = authenticate(email=self.user.email, password=PASSWORD)
        self.assertIsNone(result)

    def test_active_user_authenticates_with_mixed_case_email(self):
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        result = authenticate(email=" EXAMPLE@EXAMPLE.COM ", password=PASSWORD)
        self.assertEqual(result, self.user)
        result = authenticate(email=self.user.email, password="wrong")
        self.assertIsNone(result)

    def test_official_entrypoint_superuser_call(self):
        user = User.objects.create_superuser(
            username="academy-admin",
            email="Admin@EXAMPLE.COM", password=PASSWORD,
        )
        self.assertTrue(User.objects.filter(username="academy-admin").exists())
        self.assertTrue(user.is_active and user.is_staff and user.is_superuser)
        self.assertTrue(user.check_password(PASSWORD))


class UserAdminTests(TestCase):
    def creation_data(self, email="New@EXAMPLE.COM"):
        return {
            "email": email, "username": "new-user",
            "password1": PASSWORD, "password2": PASSWORD,
        }

    def test_creation_form_normalizes_and_hashes(self):
        form = AccountCreationForm(data=self.creation_data())
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertEqual(user.email, "new@example.com")
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_active)

    def test_creation_form_rejects_duplicate_email(self):
        User.objects.create_user(email="new@example.com")
        form = AccountCreationForm(data=self.creation_data())
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_creation_form_rejects_invalid_email(self):
        form = AccountCreationForm(data=self.creation_data("invalid"))
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_creation_form_rejects_password_mismatch(self):
        data = self.creation_data()
        data["password2"] = "Different-test-password-521!"
        form = AccountCreationForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("password2", form.errors)

    def test_change_form_normalizes_and_preserves_password(self):
        user = User.objects.create_user(
            email="before@example.com", password=PASSWORD
        )
        form = AccountChangeForm(instance=user)
        data = {name: form[name].value() for name in form.fields}
        data.update(email=" AFTER@EXAMPLE.COM ", is_active=True)
        form = AccountChangeForm(instance=user, data=data)
        self.assertTrue(form.is_valid(), form.errors)
        changed = form.save()
        self.assertEqual(changed.email, "after@example.com")
        self.assertTrue(changed.check_password(PASSWORD))

    def test_superuser_can_access_user_admin(self):
        user = User.objects.create_superuser(
            email="admin@example.com", password=PASSWORD
        )
        self.client.force_login(user)
        url = reverse("admin:accounts_app_user_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_anonymous_user_is_redirected(self):
        url = reverse("admin:accounts_app_user_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response.url)
