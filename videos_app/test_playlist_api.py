"""Private playlist contract, authentication, URI safety and scoped CORS."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from accounts_app.models import User
from videos_app.models import Video
from videos_app.utils import manifest_lines, protected_lines


ORIGIN = "http://127.0.0.1:5500"
MANIFEST = ("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:6\n"
            "#EXTINF:6.000,\n000.ts\n#EXTINF:1.000,\n001.ts\n"
            "#EXT-X-ENDLIST\n")


class PlaylistTests(TestCase):
    def temporary_media(self):
        self.media = TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        override = self.settings(MEDIA_ROOT=self.media.name, DEBUG=False)
        override.enable()
        self.addCleanup(override.disable)

    def setUp(self):
        self.temporary_media()
        self.user = User.objects.create_user(
            "playlist@example.invalid", "Synthetic-playlist-42!",
            is_active=True,
        )
        self.video = Video.objects.create(title="Synthetic", category="Drama",
                                         processing_status="ready")
        self.client = APIClient(enforce_csrf_checks=True)
        token = AccessToken.for_user(self.user)
        self.client.cookies["access_token"] = str(token)

    def url(self, quality="480p", movie_id=None):
        return (f"/api/video/{movie_id or self.video.pk}/{quality}/"
                "index.m3u8")

    def write(self, quality="480p", content=MANIFEST):
        directory = Path(self.media.name) / "private/hls"
        directory = directory / str(self.video.pk) / quality
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "index.m3u8"
        path.write_text(content, encoding="utf-8")
        return path

    def assert_missing(self, url):
        response = self.client.get(url, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Not found."})
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)

    def test_all_qualities_rewrite_only_segment_uris(self):
        for quality in ("480p", "720p", "1080p"):
            with self.subTest(quality=quality):
                self.write(quality)
                response = self.client.get(self.url(quality))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"],
                                 "application/vnd.apple.mpegurl")
                expected = MANIFEST.replace("000.ts", self.segment(quality, 0))
                expected = expected.replace("001.ts", self.segment(quality, 1))
                self.assertEqual(response.content.decode(), expected)
                self.assertEqual(response["Cache-Control"],
                                 "private, no-store")

    def segment(self, quality, number):
        return f"/api/video/{self.video.pk}/{quality}/{number:03d}.ts/"

    def test_missing_video_quality_manifest_and_nonready_are_generic(self):
        self.assert_missing(self.url(movie_id=999999))
        self.assert_missing(self.url("2160p"))
        self.assert_missing(self.url())
        self.write()
        for status in ("pending", "processing", "failed"):
            Video.objects.filter(pk=self.video.pk).update(
                processing_status=status)
            self.assert_missing(self.url())

    def test_authentication_precedes_lookup_and_file_access(self):
        expired = AccessToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-1))
        refresh = RefreshToken.for_user(self.user)
        for token in (None, "", "bad", str(expired), str(refresh)):
            self.client.cookies.clear()
            if token is not None:
                self.client.cookies["access_token"] = token
            with patch("videos_app.api.views.playlist_body") as body:
                response = self.client.get(self.url(), HTTP_ORIGIN=ORIGIN)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
            body.assert_not_called()

    def test_inactive_and_deleted_users_are_denied(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.client.get(self.url()).status_code, 401)
        self.user.delete()
        self.assertEqual(self.client.get(self.url()).status_code, 401)

    def test_header_or_refresh_cookie_cannot_replace_access_cookie(self):
        access = self.client.cookies["access_token"].value
        self.client.cookies.clear()
        refresh = RefreshToken.for_user(self.user)
        self.client.cookies["refresh_token"] = str(refresh)
        response = self.client.get(
            self.url(), HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(response.status_code, 401)

    def test_unsafe_segment_uris_are_refused(self):
        for name in ("../000.ts", "/media/000.ts", "https://bad.invalid/a.ts",
                     "000.ts?token=x", "000.ts/", "000.mp4"):
            self.write(content=MANIFEST.replace("000.ts", name))
            self.assert_missing(self.url())

    def test_incomplete_manifests_are_refused(self):
        empty_segments = MANIFEST.replace("000.ts\n", "")
        empty_segments = empty_segments.replace("001.ts\n", "")
        for content in ("", MANIFEST.replace("#EXT-X-ENDLIST", ""),
                        empty_segments):
            self.write(content=content)
            self.assert_missing(self.url())

    def test_uri_tag_reaches_rewriter_and_is_rejected(self):
        tag = '#EXT-X-KEY:METHOD=AES-128,URI="/private/key"'
        content = MANIFEST.replace("#EXT-X-ENDLIST", tag + "\n#EXT-X-ENDLIST")
        path = self.write(content=content)
        lines = manifest_lines(path.parent)
        self.assertIn(tag, lines)
        self.assertEqual(lines[-1], "#EXT-X-ENDLIST")
        with patch("videos_app.utils.protected_lines",
                   wraps=protected_lines) as rewrite:
            self.assert_missing(self.url())
        rewrite.assert_called_once_with(lines, self.video.pk, "480p")

    def test_nonregular_manifest_is_refused_without_reading(self):
        path = self.write()
        path.unlink()
        path.mkdir()
        with patch("videos_app.utils.read_playlist") as read:
            self.assert_missing(self.url())
        read.assert_not_called()

    def test_symlink_manifest_is_refused(self):
        path = self.write()
        outside = Path(self.media.name) / "outside.m3u8"
        outside.write_text(MANIFEST)
        path.unlink()
        path.symlink_to(outside)
        self.assert_missing(self.url())

    def test_symlink_quality_directory_is_refused(self):
        path = self.write()
        original = path.parent
        moved = original.with_name("moved")
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
        self.assert_missing(self.url())

    def test_unexpected_storage_error_is_not_404(self):
        self.write()
        with patch("videos_app.utils.read_playlist",
                   side_effect=PermissionError("private diagnostic")):
            response = self.client.get(self.url())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Manifest unavailable."})

    def test_no_segment_endpoint_or_trailing_slash_alias(self):
        self.write()
        for url in (self.url() + "/", self.segment("480p", 0)):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404)
        response = self.client.post(self.url(), {}, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 405)

    def test_get_is_read_only_and_returns_trusted_cors(self):
        path = self.write()
        before = list(Video.objects.values())
        response = self.client.get(self.url(), HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertEqual(list(Video.objects.values()), before)
        self.assertEqual(path.read_text(), MANIFEST)


class PlaylistCorsTests(TestCase):
    def preflight(self, path, origin=ORIGIN, method="GET"):
        return self.client.options(
            path, HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )

    def test_credentialed_preflight_without_authentication(self):
        response = self.preflight("/api/video/1/480p/index.m3u8")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertEqual(response["Access-Control-Allow-Methods"],
                         "GET, OPTIONS")
        self.assertEqual(response["Access-Control-Allow-Headers"],
                         "content-type")
        response = self.preflight("/api/video/1/480p/index.m3u8",
                                  method="POST")
        self.assertEqual(response["Access-Control-Allow-Methods"],
                         "GET, OPTIONS")

    def test_untrusted_origins_and_unrelated_paths_are_not_exposed(self):
        for origin in ("null", "http://localhost:5500", "https://bad.invalid"):
            response = self.preflight("/api/video/1/480p/index.m3u8", origin)
            self.assertNotIn("Access-Control-Allow-Origin", response)
        for path in ("/api/video/1/480p/000.ts/", "/media/private/hls/1/",
                     "/api/video/1/480p/index.m3u8/", "/api/video/other"):
            response = self.preflight(path)
            self.assertNotIn("Access-Control-Allow-Origin", response)
