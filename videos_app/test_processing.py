"""Synthetic FFmpeg integration and isolated processing failure regressions."""

import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from . import services, utils
from .models import Video
from .services import ProcessingRun, process_video
from .utils import ProcessingBudget, ProcessingError, ProcessingTimeout, probe


def make_mp4(path, audio):
    size = "320x180" if audio else "160x120"
    arguments = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                 f"testsrc2=size={size}:rate=8"]
    if audio:
        arguments += ["-f", "lavfi", "-i",
                      "sine=frequency=440:sample_rate=44100"]
    arguments += ["-t", "7", "-c:v", "libx264", "-preset", "ultrafast",
                  "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac",
                  str(path)]
    subprocess.run(arguments, check=True, capture_output=True, timeout=30)


class ProcessingTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixtures.cleanup)
        for audio in (False, True):
            make_mp4(Path(cls.fixtures.name) / f"{audio}.mp4", audio)

    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        self.root = Path(self.files.name)
        self.override = override_settings(MEDIA_ROOT=self.root)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.source = self.root / "private/originals/source.mp4"
        self.source.parent.mkdir(parents=True)
        self.video = Video(pk=17, source_file="private/originals/source.mp4")
        self.use_source(False)

    def use_source(self, audio):
        shutil.copyfile(Path(self.fixtures.name) / f"{audio}.mp4", self.source)
        self.original = self.source.read_bytes()

    def assert_clean_failure(self):
        self.assertTrue(self.source.read_bytes() == self.original)
        self.assertFalse((self.root / "private/hls/17").exists())
        self.assertFalse(list(self.root.glob("private/staging/17/*")))
        self.assertFalse(list(self.root.glob("thumbnails/*.jpg")))
        self.assertEqual(self.video.processing_status, "pending")
        self.assertFalse(self.video.thumbnail.name)

    def check_real_output(self, audio):
        self.use_source(audio)
        result = process_video(self.video)
        self.assertEqual(set(result["playlists"]), {"480p", "720p", "1080p"})
        for quality, name in result["playlists"].items():
            self.check_playlist(self.root / name, int(quality[:-1]), audio)
        thumbnail = self.root / result["thumbnail"]
        self.assertTrue(thumbnail.read_bytes().startswith(b"\xff\xd8"))
        self.assertTrue(thumbnail.read_bytes().endswith(b"\xff\xd9"))
        self.assertEqual(self.video.processing_status, "pending")
        self.assertFalse(self.video.thumbnail.name)
        self.assertTrue(self.source.read_bytes() == self.original)
        self.assertFalse(list(self.root.glob("private/staging/17/*")))

    def check_playlist(self, playlist, height, audio):
        lines = playlist.read_text().splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertEqual(lines[-1], "#EXT-X-ENDLIST")
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", lines)
        self.assertNotIn("#EXT-X-STREAM-INF", playlist.read_text())
        segments = [line for line in lines if not line.startswith("#")]
        self.assertEqual(segments, ["000.ts", "001.ts"])
        lengths = [float(line.split(":")[1].rstrip(",")) for line in lines
                   if line.startswith("#EXTINF:")]
        self.assertAlmostEqual(lengths[0], 6, delta=0.125)
        for segment in segments:
            self.check_segment(playlist.parent / segment, height, audio)

    def check_segment(self, path, height, audio):
        metadata = probe(path, ProcessingBudget())
        streams = metadata["streams"]
        video = next(s for s in streams if s["codec_type"] == "video")
        self.assertEqual(video["height"], height)
        self.assertEqual(video["width"] % 2, 0)
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertAlmostEqual(video["width"] / height,
                               16 / 9 if audio else 4 / 3, delta=2 / height)
        codecs = [s["codec_name"] for s in streams
                  if s["codec_type"] == "audio"]
        self.assertEqual(codecs, ["aac"] if audio else [])
        utils.decode(path, ProcessingBudget())

    def test_real_upscaled_outputs_with_audio(self):
        self.check_real_output(True)

    def test_real_upscaled_outputs_without_audio_and_four_three_aspect(self):
        self.check_real_output(False)

    def test_third_quality_failure_and_fresh_real_rerun(self):
        attempts = []
        original_encode = services.encode_quality
        def fail_third(source, directory, height, budget):
            attempts.append(directory.parent)
            if height == 1080:
                raise ProcessingError("Synthetic third quality failure.")
            original_encode(source, directory, height, budget)

        with patch.object(services, "encode_quality", side_effect=fail_third):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        self.assert_clean_failure()
        self.check_fresh_rerun(attempts[0])

    def check_fresh_rerun(self, prior_staging):
        current = []
        original_encode = services.encode_quality

        def record(source, directory, height, budget):
            current.append(directory.parent)
            original_encode(source, directory, height, budget)

        with patch.object(services, "encode_quality", side_effect=record):
            result = process_video(self.video)
        self.assertNotEqual(prior_staging, current[0])
        self.assertTrue((self.root / result["thumbnail"]).is_file())

    def fake_build(self, run, budget):
        # Publication fault tests isolate filesystem ownership, not encoding.
        for height in utils.QUALITIES:
            directory = run.staging / f"{height}p"
            directory.mkdir()
            (directory / "index.m3u8").write_text("synthetic fixture")
            (directory / "000.ts").write_bytes(b"synthetic segment")
        (run.staging / "thumbnail.jpg").write_bytes(b"synthetic thumbnail")

    @contextmanager
    def stub_build(self):
        with patch.object(ProcessingRun, "build", autospec=True,
                          side_effect=self.fake_build):
            yield

    def test_publication_failure_after_two_quality_moves(self):
        original_rename = Path.rename

        def fail_third(path, target):
            if path.name == "1080p":
                raise OSError("Synthetic publication failure")
            return original_rename(path, target)

        with self.stub_build(), patch.object(Path, "rename", fail_third):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        self.assert_clean_failure()

    def test_partial_thumbnail_publication_is_removed(self):
        def fail_copy(source, target):
            target.write(b"partial thumbnail")
            raise OSError("Synthetic copy failure")

        with self.stub_build(), patch.object(shutil, "copyfileobj", fail_copy):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        self.assert_clean_failure()

    def test_cleanup_failure_is_reported_without_private_details(self):
        with self.stub_build(), patch.object(ProcessingRun, "publish",
                                             side_effect=OSError("private")):
            failure = patch.object(shutil, "rmtree", side_effect=OSError())
            with failure:
                with self.assertRaises(ProcessingError) as caught:
                    process_video(self.video)
        self.assertEqual(str(caught.exception), "Cleanup incomplete.")
        self.assertEqual(len(caught.exception.cleanup_failures), 1)
        self.assertTrue(caught.exception.cleanup_failures[0].startswith(
            "private/staging/17/",
        ))
        self.assertTrue(self.source.read_bytes() == self.original)

    def test_existing_hls_is_preserved(self):
        destination = self.root / "private/hls/17"
        destination.mkdir(parents=True)
        marker = destination / "existing.ts"
        marker.write_bytes(b"existing")
        with self.assertRaises(ProcessingError):
            process_video(self.video)
        self.assertEqual(marker.read_bytes(), b"existing")
        self.assertTrue(self.source.read_bytes() == self.original)

    def test_existing_thumbnail_is_preserved(self):
        destination = self.root / "thumbnails/fixed.jpg"
        destination.parent.mkdir()
        destination.write_bytes(b"existing")
        with patch.object(services, "uuid4", return_value=SimpleNamespace(
            hex="fixed",
        )), self.assertRaises(ProcessingError):
            process_video(self.video)
        self.assertEqual(destination.read_bytes(), b"existing")

    def test_existing_staging_is_never_owned_or_removed(self):
        destination = self.root / "private/staging/17/fixed"
        destination.mkdir(parents=True)
        marker = destination / "existing"
        marker.write_bytes(b"existing")
        with patch.object(services, "uuid4", return_value=SimpleNamespace(
            hex="fixed",
        )), self.assertRaises(ProcessingError):
            process_video(self.video)
        self.assertEqual(marker.read_bytes(), b"existing")

    def test_ready_video_is_rejected_without_processing(self):
        self.video.processing_status = "ready"
        with patch.object(ProcessingRun, "build") as build:
            with self.assertRaises(ProcessingError):
                process_video(self.video)
            build.assert_not_called()
        self.assertTrue(self.source.read_bytes() == self.original)

    def test_publication_collision_does_not_remove_other_output(self):
        def build_and_collide(run, budget):
            self.fake_build(run, budget)
            run.final.mkdir(parents=True)
            (run.final / "other-run").write_bytes(b"existing")

        with patch.object(ProcessingRun, "build", autospec=True,
                          side_effect=build_and_collide):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        marker = self.root / "private/hls/17/other-run"
        self.assertEqual(marker.read_bytes(), b"existing")
        self.assertFalse(list(self.root.glob("private/staging/17/*")))

    def test_thumbnail_publication_collision_preserves_existing_file(self):
        def build_and_collide(run, budget):
            self.fake_build(run, budget)
            run.thumbnail.parent.mkdir()
            run.thumbnail.write_bytes(b"existing")

        with patch.object(ProcessingRun, "build", autospec=True,
                          side_effect=build_and_collide):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        self.assertEqual(next(self.root.glob("thumbnails/*.jpg")).read_bytes(),
                         b"existing")
        self.assertFalse((self.root / "private/hls/17").exists())
        self.assertFalse(list(self.root.glob("private/staging/17/*")))

    def test_source_outside_private_originals_is_rejected(self):
        self.video.source_file.name = "../outside.mp4"
        with self.assertRaises(ProcessingError):
            process_video(self.video)
        self.assert_clean_failure()

    def test_invalid_mp4_is_not_converted(self):
        self.source.write_bytes(b"invalid")
        self.original = b"invalid"
        with self.assertRaises(ProcessingError):
            process_video(self.video)
        self.assert_clean_failure()

    def test_invalid_thumbnail_prevents_any_publication(self):
        def invalid_thumbnail(source, destination, budget):
            destination.write_bytes(b"not a JPEG")

        with patch.object(services, "create_thumbnail", invalid_thumbnail):
            with self.assertRaises(ProcessingError):
                process_video(self.video)
        self.assert_clean_failure()

    def test_symlinked_staging_parent_is_rejected(self):
        with tempfile.TemporaryDirectory() as external:
            (self.root / "private/staging").symlink_to(
                external, target_is_directory=True,
            )
            with self.assertRaises(ProcessingError):
                process_video(self.video)
            self.assertEqual(list(Path(external).iterdir()), [])
        self.assertTrue(self.source.read_bytes() == self.original)

    def test_expired_total_budget_cleans_staging_before_publication(self):
        with patch.object(utils, "monotonic", return_value=0) as clock:
            def expired_build(run, budget):
                self.fake_build(run, budget)
                clock.return_value = 780

            with patch.object(ProcessingRun, "build", autospec=True,
                              side_effect=expired_build):
                with self.assertRaises(ProcessingTimeout):
                    process_video(self.video)
        self.assert_clean_failure()


class ProcessingUtilityTests(SimpleTestCase):
    def test_one_budget_is_consumed_across_commands(self):
        with patch.object(utils, "monotonic", return_value=0) as clock:
            def consume(arguments, **options):
                clock.return_value += 300
                return SimpleNamespace(stdout=b"", stderr=b"")
            runner = patch.object(utils.subprocess, "run", side_effect=consume)
            with runner as run:
                budget = ProcessingBudget()
                with self.assertRaises(ProcessingTimeout):
                    for command in ("probe", "encode", "validate"):
                        utils.run_command([command], budget)
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list],
                         [780, 480, 180])
        self.assertTrue(all(not c.kwargs["shell"] for c in run.call_args_list))

    def test_subprocess_timeout_has_safe_error(self):
        error = subprocess.TimeoutExpired(["private-command"], 10)
        with patch.object(utils.subprocess, "run", side_effect=error):
            with self.assertRaises(ProcessingTimeout) as caught:
                utils.run_command(["private-command"], ProcessingBudget())
        self.assertNotIn("private-command", str(caught.exception))

    def test_source_aspect_accounts_for_sar_and_rotation(self):
        stream = {"width": 720, "height": 576, "sample_aspect_ratio": "16:15"}
        self.assertAlmostEqual(float(utils.display_aspect(stream)), 4 / 3)
        stream["side_data_list"] = [{"rotation": 90}]
        self.assertAlmostEqual(float(utils.display_aspect(stream)), 3 / 4)

    def test_unknown_source_sar_uses_square_pixels(self):
        for sar in (None, "N/A", "0:1"):
            stream = {"width": 640, "height": 360, "sample_aspect_ratio": sar}
            self.assertAlmostEqual(float(utils.display_aspect(stream)), 16 / 9)

    def test_missing_endlist_and_unsafe_segment_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name in ("../outside.ts", "https://example.invalid/a.ts"):
                (directory / "index.m3u8").write_text(
                    "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n" + name +
                    "\n#EXT-X-ENDLIST\n",
                )
                with self.assertRaises(ProcessingError):
                    utils.playlist_segments(directory, 7)
            (directory / "index.m3u8").write_text("#EXTM3U\n000.ts\n")
            with self.assertRaises(ProcessingError):
                utils.playlist_segments(directory, 7)
