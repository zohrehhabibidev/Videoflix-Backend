"""One-attempt claims and guarded transitions for the default RQ queue."""

from uuid import UUID

from django.db import transaction

from .models import Video
from .journal import AttemptJournal
from .services import process_video


def matching(video_id, attempt_id):
    return Video.objects.filter(
        pk=video_id, processing_attempt_id=UUID(str(attempt_id)),
    )


def claim_video(video_id, attempt_id):
    with transaction.atomic():
        video = matching(video_id, attempt_id).select_for_update().first()
        if video is None or video.processing_status != "pending":
            return None
        video.processing_status = "processing"
        video.save(update_fields=["processing_status"])
    return video


def finalize_video(video_id, attempt_id, result, states=("processing",)):
    with transaction.atomic():
        video = matching(video_id, attempt_id).select_for_update().first()
        if video is None or video.processing_status not in states:
            return False
        video.thumbnail.name = result["thumbnail"]
        video.processing_status = "ready"
        video.save(update_fields=["thumbnail", "processing_status"])
    return True


def fail_video(video_id, attempt_id):
    matching(video_id, attempt_id).filter(
        processing_status="processing",
    ).update(processing_status="failed")


def record_failure(video_id, attempt_id, error):
    try:
        fail_video(video_id, attempt_id)
        video = matching(video_id, attempt_id).filter(
            processing_status="failed").first()
        if video:
            AttemptJournal(video, create=False).note_failure(error)
    except Exception:
        return "recovery_required"
    return "failed"


def process_video_task(video_id, attempt_id):
    try:
        video = claim_video(video_id, attempt_id)
        if video is None:
            return "ignored"
        result = process_video(video)
        if finalize_video(video_id, attempt_id, result):
            return "ready"
        return "ignored"
    except Exception as error:
        return record_failure(video_id, attempt_id, error)
