"""Synthetic upload, Admin and storage tests on disposable data only."""

import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Video
from .storage import original_path
from .validators import validate_mp4


def make_sample(path):
    # Generate a synthetic fixture, never convert a user's uploaded video.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=size=16x16:rate=1", "-t", "1", "-c:v", "mpeg4", str(path)],
        check=True, capture_output=True, timeout=30,
    )


class VideoTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.files = tempfile.TemporaryDirectory()
        cls.settings_override = override_settings(MEDIA_ROOT=cls.files.name)
        cls.settings_override.enable()
        cls.addClassCleanup(cls.files.cleanup)
        cls.addClassCleanup(cls.settings_override.disable)
        path = Path(cls.files.name) / "fixture.mp4"
        make_sample(path)
        cls.sample = path.read_bytes()

    def upload(self, name="sample.mp4", content=None):
        content = self.sample if content is None else content
        return SimpleUploadedFile(name, content)

    def video(self):
        return Video(title="Synthetic video", description="Test description",
                     category="Any genre", source_file=self.upload())

    def admin_login(self):
        user = get_user_model().objects.create_superuser(
            email="admin@example.invalid", password="Synthetic-admin-42!",
        )
        self.client.force_login(user)

    def test_valid_mp4_restores_position(self):
        upload = self.upload("sample.MP4")
        upload.seek(4)
        validate_mp4(upload)
        self.assertEqual(upload.tell(), 4)

    def test_invalid_uploads(self):
        uploads = (self.upload("video.txt"), self.upload(content=b"not video"))
        for upload in uploads:
            with self.subTest(name=upload.name), self.assertRaises(
                ValidationError
            ):
                validate_mp4(upload)

    def test_probe_unavailable_fails_closed(self):
        with patch("videos_app.validators.probe_video",
                   side_effect=FileNotFoundError):
            with self.assertRaises(ValidationError):
                validate_mp4(self.upload())

    def test_probe_timeout_fails_closed(self):
        error = subprocess.TimeoutExpired("ffprobe", 30)
        with patch("videos_app.validators.probe_video", side_effect=error):
            with self.assertRaises(ValidationError):
                validate_mp4(self.upload())

    def test_audio_only_mp4_rejected(self):
        metadata = {"format": {"format_name": "mov,mp4"},
                    "streams": [{"codec_type": "audio"}]}
        with patch("videos_app.validators.probe_video", return_value=metadata):
            with self.assertRaises(ValidationError):
                validate_mp4(self.upload())

    def test_required_metadata_and_status(self):
        video = self.video()
        video.full_clean()
        self.assertEqual(video.processing_status, "pending")
        video.category = ""
        with self.assertRaises(ValidationError):
            video.full_clean()
        video.category = "Any genre"
        video.processing_status = "unknown"
        with self.assertRaises(ValidationError):
            video.full_clean()

    def test_storage_and_ordering(self):
        first = self.video()
        first.save()
        second = self.video()
        second.save()
        self.assertEqual(list(Video.objects.all()), [second, first])
        source = first.source_file
        self.assertTrue(source.storage.exists(source.name))
        self.assertTrue(source.name.startswith("private/originals/"))
        with self.assertRaises(ValueError):
            _ = first.source_file.url
        self.assertNotIn("..", original_path(first, "../../unsafe.mp4"))

    def test_admin_upload_and_private_fields(self):
        self.admin_login()
        response = self.client.post(reverse("admin:videos_app_video_add"), {
            "title": "Admin video", "description": "Test", "category": "Drama",
            "source_file": self.upload(), "processing_status": "ready",
        })
        self.assertEqual(response.status_code, 302)
        video = Video.objects.get()
        self.assertEqual(video.processing_status, "pending")
        self.assert_private_admin(video)

    def assert_private_admin(self, video):
        url = reverse("admin:videos_app_video_change", args=[video.pk])
        response = self.client.get(url)
        self.assertNotContains(response, video.source_file.name)
        self.assertNotContains(response, 'name="source_file"')
        self.assertNotContains(response, "deletelink")

    def test_admin_invalid_upload_not_persisted(self):
        self.admin_login()
        response = self.client.post(reverse("admin:videos_app_video_add"), {
            "title": "Bad video", "description": "Test", "category": "Drama",
            "source_file": self.upload(content=b"invalid"),
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Video.objects.exists())

    def test_admin_requires_login(self):
        response = self.client.get(reverse("admin:videos_app_video_add"))
        self.assertEqual(response.status_code, 302)

    def test_metadata_edit_cannot_replace_source(self):
        self.admin_login()
        video = self.video()
        video.save()
        name = video.source_file.name
        url = reverse("admin:videos_app_video_change", args=[video.pk])
        self.client.post(url, {
            "title": "Edited", "description": "Test", "category": "Custom",
            "source_file": self.upload(), "processing_status": "ready",
        })
        video.refresh_from_db()
        self.assertEqual((video.title, video.source_file.name),
                         ("Edited", name))
        self.assertEqual(video.processing_status, "pending")

    def test_admin_delete_denied_and_bulk_action_absent(self):
        self.admin_login()
        video = self.video()
        video.save()
        url = reverse("admin:videos_app_video_delete", args=[video.pk])
        response = self.client.post(url, {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        url = reverse("admin:videos_app_video_changelist")
        response = self.client.get(url)
        self.assertNotContains(response, "delete_selected")
        self.assertTrue(Video.objects.filter(pk=video.pk).exists())

    def test_thumbnail_public_url(self):
        video = self.video()
        video.thumbnail.name = "thumbnails/synthetic.jpg"
        self.assertEqual(video.thumbnail.url,
                         "/media/thumbnails/synthetic.jpg")

    def test_no_django_public_media_route(self):
        names = ("private/originals/test.mp4", "private/hls/480p/index.m3u8")
        for name in names:
            with self.subTest(name=name):
                response = self.client.get("/media/" + name)
                self.assertEqual(response.status_code, 404)
