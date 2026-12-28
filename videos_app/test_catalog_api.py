"""Synthetic catalog metadata and credentialed CORS contract tests."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from accounts_app.models import User
from videos_app.api.serializers import VideoCatalogSerializer
from videos_app.models import Video


URL = "/api/video/"
ORIGIN = "http://127.0.0.1:5500"
METHODS_HEADER = "Access-Control-Allow-Methods"


class CatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "catalog@example.invalid", "Synthetic-catalog-42!", is_active=True,
        )

    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        token = AccessToken.for_user(self.user)
        self.client.cookies["access_token"] = str(token)

    def video(self, **overrides):
        values = {
            "title": "Synthetic movie", "description": "Synthetic description",
            "category": "Drama", "source_file": "private/originals/test.mp4",
            "thumbnail": "thumbnails/test.jpg",
            "processing_status": Video.ProcessingStatus.READY,
        }
        values.update(overrides)
        return Video.objects.create(**values)

    def test_exact_read_only_fields_and_absolute_thumbnail(self):
        video = self.video()
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{
            "id": video.pk, "created_at": video.created_at.isoformat().replace(
                "+00:00", "Z"), "title": video.title,
            "description": video.description, "category": "Drama",
            "thumbnail_url": "http://testserver/media/thumbnails/test.jpg",
        }])
        serializer = VideoCatalogSerializer()
        self.assertTrue(all(field.read_only
                            for field in serializer.fields.values()))

    def test_thumbnail_uses_storage_and_request(self):
        self.video()
        with patch("django.core.files.storage.FileSystemStorage.url",
                   return_value="/custom/synthetic.jpg"):
            response = self.client.get(URL, secure=True)
        self.assertEqual(response.json()[0]["thumbnail_url"],
                         "https://testserver/custom/synthetic.jpg")

    def test_only_ready_with_thumbnail_and_no_record_changes(self):
        ready = self.video()
        for state in ("pending", "processing", "failed"):
            self.video(processing_status=state)
        inconsistent = self.video(thumbnail="")
        before = list(Video.objects.values())
        response = self.client.get(URL)
        self.assertEqual([item["id"] for item in response.json()], [ready.pk])
        self.assertEqual(list(Video.objects.values()), before)
        inconsistent.refresh_from_db()
        self.assertEqual(inconsistent.processing_status, "ready")
        self.assertEqual(inconsistent.thumbnail.name, "")

    def test_newest_first_and_descending_pk_for_equal_dates(self):
        newest = self.video(category="Custom genre")
        older = self.video()
        tied = self.video()
        old_date = timezone.now() - timedelta(days=2)
        Video.objects.filter(pk__in=[older.pk, tied.pk]).update(
            created_at=old_date,
        )
        response = self.client.get(URL)
        self.assertEqual([item["id"] for item in response.json()],
                         [newest.pk, tied.pk, older.pk])
        self.assertEqual(response.json()[0]["category"], "Custom genre")

    def test_empty_catalog_returns_unpaginated_empty_array(self):
        self.video(processing_status="pending")
        self.video(thumbnail="")
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_missing_invalid_empty_and_expired_access_are_401(self):
        expired = AccessToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-1))
        for token in (None, "invalid", "", str(expired)):
            with self.subTest(token_present=token is not None):
                self.client.cookies.clear()
                if token is not None:
                    self.client.cookies["access_token"] = token
                self.assertEqual(self.client.get(URL).status_code, 401)

    def test_refresh_and_bearer_are_not_access_cookie_fallbacks(self):
        self.client.cookies.clear()
        self.client.cookies["refresh_token"] = str(
            RefreshToken.for_user(self.user),
        )
        bearer = str(AccessToken.for_user(self.user))
        self.assertEqual(self.client.get(URL).status_code, 401)
        response = self.client.get(URL, HTTP_AUTHORIZATION=f"Bearer {bearer}")
        self.assertEqual(response.status_code, 401)

    def test_inactive_user_is_denied(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_write_methods_are_not_allowed(self):
        response = self.client.post(URL, {}, format="json", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 405)


class CatalogCorsTests(TestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

    def preflight(self, path=URL, origin=ORIGIN, method="GET"):
        return self.client.options(
            path, HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )

    def test_catalog_preflight_is_credentialed_get_options_only(self):
        response = self.preflight()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertEqual(response[METHODS_HEADER], "GET, OPTIONS")
        self.assertEqual(response["Access-Control-Allow-Headers"],
                         "content-type")

    def test_untrusted_and_null_origins_have_no_cors_permission(self):
        origins = ("http://localhost:5500", "https://example.invalid", "null")
        for origin in origins:
            with self.subTest(origin=origin):
                response = self.preflight(origin=origin)
                self.assertNotIn("Access-Control-Allow-Origin", response)
                response = self.client.get(URL, HTTP_ORIGIN=origin)
                self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_post_preflight_does_not_advertise_post(self):
        response = self.preflight(method="POST")
        self.assertEqual(response[METHODS_HEADER], "GET, OPTIONS")

    def test_authentication_errors_keep_trusted_cors_headers(self):
        response = self.client.get(URL, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")

    def test_unrelated_video_routes_have_no_cors_permission(self):
        for path in ("/api/video/1/480p/index.m3u8", "/api/videos/"):
            response = self.preflight(path=path)
            self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_existing_account_preflight_methods_are_preserved(self):
        for path in ("login", "register", "logout", "token/refresh",
                     "password_reset", "password_confirm/uid/token"):
            response = self.preflight(path=f"/api/{path}/", method="POST")
            self.assertEqual(response["Access-Control-Allow-Methods"],
                             "POST, OPTIONS")
            self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        response = self.preflight(path="/api/activate/uid/token/")
        self.assertEqual(response[METHODS_HEADER], "GET, OPTIONS")

    def test_authenticated_response_has_credentialed_cors(self):
        user = User.objects.create_user(
            "cors@example.invalid", "Synthetic-cors-42!", is_active=True,
        )
        self.client.cookies["access_token"] = str(AccessToken.for_user(user))
        response = self.client.get(URL, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
