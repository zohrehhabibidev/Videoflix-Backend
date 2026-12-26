"""Post-commit delivery with definite failure and uncertain ACK outcomes."""

from functools import partial

import django_rq
from django.contrib import messages
from django.db import transaction
from rq.exceptions import DuplicateJobError

from .journal import AttemptJournal
from .tasks import matching


def register_upload(video, request):
    transaction.on_commit(partial(deliver_with_warning, video, request))


def deliver_with_warning(video, request):
    outcome = deliver(video.pk, video.processing_attempt_id)
    if outcome != "queued":
        warning = ("Video saved; queue unavailable. Manual recovery required."
                   if outcome == "failed" else
                   "Video saved; queue delivery uncertain. Do not resubmit.")
        messages.warning(request, warning)


def deliver(video_id, attempt_id):
    try:
        return deliver_attempt(video_id, attempt_id)
    except Exception:
        return "uncertain"


def deliver_attempt(video_id, attempt_id):
    video = matching(video_id, attempt_id).first()
    if video is None or video.processing_status != "pending":
        return "ignored"
    journal = AttemptJournal(video)
    if journal.data["phase"] != "created":
        return "uncertain"
    journal.reserve_delivery()
    try:
        queue = django_rq.get_queue("default")
        queue.connection.ping()
    except Exception:
        return dispatch_failed(video, journal)
    return send_job(queue, video, journal)


def dispatch_failed(video, journal):
    journal.phase("dispatch_failed")
    matching(video.pk, video.processing_attempt_id).filter(
        processing_status="pending",
    ).update(processing_status="failed")
    return "failed"


def send_job(queue, video, journal):
    journal.phase("delivery_started")
    try:
        queue.enqueue_call(
            "videos_app.tasks.process_video_task",
            args=(video.pk, str(video.processing_attempt_id)),
            job_id=video.processing_attempt_id.hex, timeout=900, unique=True,
        )
    except DuplicateJobError:
        return "queued"
    except Exception:
        return "uncertain"
    return "queued"
