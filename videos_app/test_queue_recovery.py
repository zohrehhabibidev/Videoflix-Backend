"""Disposable PostgreSQL, private media and optional isolated real RQ tests."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest import skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

import django_rq
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.db import (
    DatabaseError, close_old_connections, connection, transaction,
)
from django.test import RequestFactory, TransactionTestCase, override_settings
from redis.exceptions import ConnectionError

from . import tasks
from .admin import VideoAdmin
from .journal import AttemptJournal
from .models import Video
from .queueing import deliver
from .recovery import recover_video
from .services import ProcessingRun
from .test_processing import make_mp4
from .utils import ProcessingBudget, ProcessingError


class AttemptFixtures(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fixture = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixture.cleanup)
        make_mp4(Path(cls.fixture.name) / "source.mp4", False)

    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        self.root = Path(self.files.name)
        self.override = override_settings(MEDIA_ROOT=self.root)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.source = self.make_source()
        self.video = Video.objects.create(
            title="Synthetic", source_file="private/originals/source.mp4",
            processing_attempt_id=uuid4(),
        )
        self.journal = AttemptJournal(self.video)

    def make_source(self):
        source = self.root / "private/originals/source.mp4"
        source.parent.mkdir(parents=True)
        shutil.copyfile(Path(self.fixture.name) / "source.mp4", source)
        return source

    def request(self):
        request = RequestFactory().post("/admin/")
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def save_admin(self, change=False):
        video = self.video if change else Video(
            title="Admin synthetic", source_file=self.video.source_file.name,
        )
        VideoAdmin(Video, admin.site).save_model(self.request(), video, None,
                                               change=change)
        return video

    def prepared_run(self):
        run = ProcessingRun(self.video)
        run.prepare()
        return run

    def recover(self, action="inspect", stopped=False):
        return recover_video(self.video.pk, self.video.processing_attempt_id,
                             action, stopped)


class QueueRecoveryTests(AttemptFixtures):
    def test_creation_delivers_once_after_commit_and_not_during_save(self):
        sender = patch("videos_app.queueing.deliver", return_value="queued")
        with sender as send:
            with transaction.atomic():
                video = self.save_admin()
                send.assert_not_called()
            send.assert_called_once_with(video.pk, video.processing_attempt_id)
        self.assertIsNotNone(video.processing_attempt_id)

    def test_rollback_does_not_enqueue(self):
        with patch("videos_app.queueing.deliver") as send:
            with self.assertRaises(RuntimeError), transaction.atomic():
                self.save_admin()
                raise RuntimeError("Synthetic rollback")
            send.assert_not_called()

    def test_metadata_edit_does_not_enqueue(self):
        with patch("videos_app.queueing.deliver") as send:
            self.save_admin(change=True)
            send.assert_not_called()

    def test_stale_admin_edit_preserves_newer_processing_fields(self):
        stale = Video.objects.get(pk=self.video.pk)
        newer = self.newer_processing_values()
        Video.objects.filter(pk=stale.pk).update(**newer)
        metadata = {"title": "Edited", "description": "Updated",
                    "category": "Custom"}
        for field, value in metadata.items():
            setattr(stale, field, value)
        with patch("videos_app.queueing.deliver") as send:
            VideoAdmin(Video, admin.site).save_model(self.request(), stale,
                                                   None, change=True)
            send.assert_not_called()
        self.assert_admin_values(stale, newer | metadata)

    def assert_admin_values(self, video, expected):
        actual = Video.objects.values(*expected).get(pk=video.pk)
        self.assertEqual(actual, expected)

    def newer_processing_values(self):
        return {"processing_status": "ready", "processing_attempt_id": uuid4(),
                "thumbnail": "thumbnails/newer.jpg",
                "source_file": "private/originals/newer.mp4"}

    def test_redis_preflight_failure_is_definite_and_keeps_source(self):
        queue = Mock()
        queue.connection.ping.side_effect = ConnectionError("private details")
        with patch("django_rq.get_queue", return_value=queue):
            outcome = deliver(self.video.pk, self.video.processing_attempt_id)
        self.assertEqual(outcome, "failed")
        queue.enqueue_call.assert_not_called()
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "failed")
        self.assertTrue(self.source.exists())

    def test_lost_ack_remains_pending_and_is_never_blindly_resent(self):
        queue = Mock()
        queue.enqueue_call.side_effect = ConnectionError("private details")
        with patch("django_rq.get_queue", return_value=queue):
            for unused in range(2):
                self.assertEqual(deliver(self.video.pk,
                                         self.video.processing_attempt_id),
                                 "uncertain")
        self.assertEqual(queue.enqueue_call.call_count, 1)
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "pending")

    def test_admin_warning_is_safe_for_both_delivery_outcomes(self):
        from .queueing import deliver_with_warning

        for outcome in ("failed", "uncertain"):
            request = self.request()
            with patch("videos_app.queueing.deliver", return_value=outcome):
                deliver_with_warning(self.video, request)
            text = " ".join(str(message) for message in request._messages)
            self.assertIn("Video saved", text)
            self.assertNotIn(self.video.source_file.name, text)

    def claim_thread(self, barrier):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            claim = tasks.claim_video(self.video.pk,
                                      self.video.processing_attempt_id)
            return claim is not None
        finally:
            close_old_connections()

    def test_two_connections_claim_only_once(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(self.claim_thread, (barrier, barrier)))
        self.assertEqual(sum(claims), 1)

    def test_stale_and_duplicate_jobs_do_not_process(self):
        with patch.object(tasks, "process_video") as process:
            self.assertEqual(tasks.process_video_task(self.video.pk, uuid4()),
                             "ignored")
            tasks.claim_video(self.video.pk, self.video.processing_attempt_id)
            self.assertEqual(tasks.process_video_task(
                self.video.pk, self.video.processing_attempt_id), "ignored")
            process.assert_not_called()

    def test_processing_occurs_outside_claim_transaction(self):
        def processor(video):
            self.assertFalse(connection.in_atomic_block)
            return {"thumbnail": "thumbnails/synthetic.jpg"}

        with patch.object(tasks, "process_video", side_effect=processor):
            self.assertEqual(tasks.process_video_task(
                self.video.pk, self.video.processing_attempt_id), "ready")
        self.video.refresh_from_db()
        self.assertEqual(self.video.thumbnail.name, "thumbnails/synthetic.jpg")

    def test_ordinary_failure_sets_failed_without_private_error(self):
        with patch.object(tasks, "process_video", side_effect=ProcessingError(
            "private command output",
        )):
            self.assertEqual(tasks.process_video_task(
                self.video.pk, self.video.processing_attempt_id), "failed")
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "failed")

    def test_late_failure_cannot_overwrite_newer_attempt_or_ready(self):
        old_attempt = self.video.processing_attempt_id
        self.video.processing_attempt_id = uuid4()
        self.video.processing_status = "ready"
        self.video.save()
        tasks.fail_video(self.video.pk, old_attempt)
        tasks.fail_video(self.video.pk, self.video.processing_attempt_id)
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "ready")

    def test_db_failure_does_not_disclose_error_or_retry_processing(self):
        failure = patch.object(tasks, "finalize_video",
                               side_effect=DatabaseError())
        with failure:
            processor = patch.object(tasks, "process_video", return_value={})
            with processor as process:
                self.assertEqual(tasks.process_video_task(
                    self.video.pk, self.video.processing_attempt_id), "failed")
                process.assert_called_once()
        self.assertTrue(self.source.exists())

    def test_default_command_only_inspects_without_writes(self):
        run = self.prepared_run()
        before = run.journal.path.read_bytes()
        output = io.StringIO()
        call_command("recover_video", self.video.pk,
                     str(self.video.processing_attempt_id), stdout=output)
        self.assertIn("status=pending", output.getvalue())
        self.assertEqual(run.journal.path.read_bytes(), before)
        self.assertTrue(run.staging.exists())

    def test_changes_require_stopped_confirmation_and_ready_is_protected(self):
        self.prepared_run()
        with self.assertRaises(ProcessingError):
            self.recover("cleanup")
        self.video.processing_status = "ready"
        self.video.save()
        with self.assertRaises(ProcessingError):
            self.recover("cleanup", True)

    def test_crash_after_staging_creation_cleans_proven_empty_directory(self):
        run = self.prepared_run()
        self.assertEqual(self.recover("cleanup", True), "cleaned")
        self.assertFalse(run.staging.exists())
        self.assertTrue(self.source.exists())

    def test_unrecorded_partial_or_unrelated_file_is_preserved(self):
        run = self.prepared_run()
        partial = run.staging / "unrelated.txt"
        partial.write_bytes(b"not proven")
        with self.assertRaises(ProcessingError):
            self.recover("cleanup", True)
        self.assertTrue(partial.exists())
        self.assertTrue(self.source.exists())

    def test_planned_path_without_inode_evidence_is_not_owned(self):
        journal = AttemptJournal(self.video)
        destination = self.root / journal.final
        destination.mkdir(parents=True)
        with self.assertRaises(ProcessingError):
            self.recover("requeue", True)
        self.assertTrue(destination.exists())

    def test_inode_replacement_is_ambiguous(self):
        run = self.prepared_run()
        path = run.staging / "000.ts"
        path.write_bytes(b"owned")
        run.journal.record(path)
        other = run.staging / "replacement"
        other.write_bytes(b"other")
        other.replace(path)
        with self.assertRaises(ProcessingError):
            self.recover("cleanup", True)
        self.assertEqual(path.read_bytes(), b"other")

    def test_cleanup_requeue_requires_explicit_request_and_new_id(self):
        run = self.prepared_run()
        old_attempt = self.video.processing_attempt_id
        with patch("videos_app.recovery.command_delivery") as send:
            self.recover("requeue", True)
            send.assert_called_once()
        self.video.refresh_from_db()
        self.assertNotEqual(self.video.processing_attempt_id, old_attempt)
        self.assertEqual(self.video.processing_status, "pending")
        self.assertFalse(run.staging.exists())

    def test_crash_mid_publication_removes_only_recorded_outputs(self):
        run = self.prepared_run()
        run.build(ProcessingBudget())
        run.journal.plan_moves()
        run.final.mkdir(parents=True)
        run.journal.record(run.final)
        (run.staging / "480p").rename(run.final / "480p")
        self.assertEqual(self.recover("cleanup", True), "cleaned")
        self.assertFalse(run.final.exists())
        self.assertTrue(self.source.exists())

    def test_completed_output_after_db_failure_finalizes_without_encode(self):
        failure = patch.object(tasks, "finalize_video",
                               side_effect=DatabaseError())
        with failure:
            self.assertEqual(tasks.process_video_task(
                self.video.pk, self.video.processing_attempt_id), "failed")
        with patch("videos_app.services.encode_quality") as encode:
            self.assertEqual(self.recover("finalize", True), "ready")
            encode.assert_not_called()
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "ready")
        self.assertTrue((self.root / self.video.thumbnail.name).is_file())

    def test_completed_output_is_not_removed_by_cleanup_or_requeue(self):
        run = self.prepared_run()
        run.build(ProcessingBudget())
        run.publish(ProcessingBudget())
        with self.assertRaises(ProcessingError):
            self.recover("requeue", True)
        self.assertTrue(run.thumbnail.exists())

    def test_crash_in_encoder_preserves_unrecorded_partial_segment(self):
        run = self.prepared_run()
        partial = run.staging / "480p/000.ts"
        partial.parent.mkdir()
        partial.write_bytes(b"interrupted encoder")
        with self.assertRaises(ProcessingError):
            self.recover("requeue", True)
        self.assertEqual(partial.read_bytes(), b"interrupted encoder")

    def test_crash_after_publication_before_db_finalization(self):
        with patch.object(tasks, "finalize_video", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                tasks.process_video_task(self.video.pk,
                                         self.video.processing_attempt_id)
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "processing")
        self.assertEqual(self.recover("finalize", True), "ready")

    def test_stale_success_cannot_finalize_new_attempt(self):
        old_attempt = self.video.processing_attempt_id
        self.video.processing_attempt_id = uuid4()
        self.video.save()
        self.assertFalse(tasks.finalize_video(
            self.video.pk, old_attempt, {"thumbnail": "thumbnails/old.jpg"},
        ))
        self.video.refresh_from_db()
        self.assertFalse(self.video.thumbnail.name)

    def test_missing_journal_inspection_never_creates_one(self):
        self.journal.path.unlink()
        with self.assertRaises(ProcessingError):
            self.recover()
        self.assertFalse(self.journal.path.exists())

    def test_changed_source_refuses_recovery(self):
        self.source.write_bytes(b"replacement source")
        with self.assertRaises(ProcessingError):
            self.recover("cleanup", True)
        self.assertTrue(self.source.exists())

    def test_partial_db_finalization_rolls_back_thumbnail_and_status(self):
        tasks.claim_video(self.video.pk, self.video.processing_attempt_id)
        original_save = Video.save
        def save_then_fail(video, **options):
            original_save(video, **options)
            raise DatabaseError()

        with patch.object(Video, "save", save_then_fail):
            with self.assertRaises(DatabaseError):
                tasks.finalize_video(
                    self.video.pk, self.video.processing_attempt_id,
                    {"thumbnail": "thumbnails/result.jpg"},
                )
        self.assert_unchanged_processing()

    def assert_unchanged_processing(self):
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "processing")
        self.assertFalse(self.video.thumbnail.name)

    def test_owned_cleanup_failure_is_reported_and_source_kept(self):
        run = self.prepared_run()
        path = run.staging / "owned"
        path.write_bytes(b"owned")
        run.journal.record(path)
        with patch.object(Path, "unlink", side_effect=OSError()):
            with self.assertRaises(ProcessingError) as caught:
                self.recover("cleanup", True)
        self.assertTrue(caught.exception.cleanup_failures)
        self.assertTrue(path.exists())
        self.assertTrue(self.source.exists())

    def test_old_nullable_attempt_record_is_preserved(self):
        self.video.processing_attempt_id = None
        self.video.save()
        with patch("videos_app.queueing.deliver") as send:
            self.save_admin(change=True)
            send.assert_not_called()
        self.video.refresh_from_db()
        self.assertIsNone(self.video.processing_attempt_id)


WORKER_CODE = """
import os, sys
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['NAME'] = sys.argv[1]
settings.MEDIA_ROOT = sys.argv[2]
settings.RQ_QUEUES = {'default': {'HOST': sys.argv[3], 'PORT': 6379, 'DB': 0}}
import django_rq
from rq import Worker
worker = Worker([django_rq.get_queue('default')])
worker.work(burst=True, logging_level='CRITICAL')
"""


@skipUnless(os.environ.get("VIDEOFLIX_TEST_REDIS_HOST"), "Redis needed")
class RealWorkerTests(AttemptFixtures):
    def test_real_worker_with_synthetic_media(self):
        host = os.environ["VIDEOFLIX_TEST_REDIS_HOST"]
        config = {"default": {"HOST": host, "PORT": 6379, "DB": 0}}
        with override_settings(RQ_QUEUES=config):
            queue = django_rq.get_queue("default")
            self.assertEqual(queue.count, 0)
            outcome = deliver(self.video.pk, self.video.processing_attempt_id)
            self.assertEqual(outcome, "queued")
            self.execute_worker(host)
            self.assertEqual(queue.count, 0)
            self.check_job(queue)
        self.video.refresh_from_db()
        self.assertEqual(self.video.processing_status, "ready")
        self.assertTrue((self.root / self.video.thumbnail.name).is_file())

    def check_job(self, queue):
        job = queue.fetch_job(self.video.processing_attempt_id.hex)
        self.assertEqual(job.timeout, 900)
        self.assertEqual(job.return_value(), "ready")

    def execute_worker(self, host):
        database = connection.settings_dict["NAME"]
        result = subprocess.run(
            [sys.executable, "-B", "-c", WORKER_CODE, database,
             str(self.root), host], capture_output=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, "Isolated worker failed")
