"""Explicit stopped-attempt recovery without inferred ownership or retries."""

from uuid import uuid4

from django.db import transaction

from .journal import AttemptJournal, media_path
from .models import Video
from .queueing import register_upload
from .tasks import finalize_video
from .utils import (
    ProcessingBudget, ProcessingError, source_metadata, validate_outputs,
)


def inspect_attempt(video):
    journal = AttemptJournal(video, create=False)
    journal.verify_ownership()
    return journal


def validate_complete(video, journal):
    budget = ProcessingBudget()
    source = media_path(journal.root, video.source_file.name)
    final = media_path(journal.root, journal.final)
    thumbnail = media_path(journal.root, journal.thumbnail)
    metadata = source_metadata(source, budget)
    validate_outputs(final, metadata, budget, thumbnail=thumbnail)
    return {"thumbnail": journal.thumbnail}


def recover_video(video_id, attempt_id, action, stopped, request=None):
    with transaction.atomic():
        video = Video.objects.select_for_update().get(pk=video_id)
        if str(video.processing_attempt_id) != str(attempt_id):
            raise ProcessingError("Attempt changed; inspect current attempt.")
        journal = inspect_attempt(video)
        if action == "inspect":
            return (f"status={video.processing_status}; "
                    f"phase={journal.data['phase']}")
        if not stopped or video.processing_status == "ready":
            raise ProcessingError("Confirm stopped processes; READY refused.")
        if action == "finalize":
            return recover_complete(video, journal)
        return recover_incomplete(video, journal, action, request)


def recover_complete(video, journal):
    result = validate_complete(video, journal)
    if not finalize_video(video.pk, video.processing_attempt_id, result,
                          states=("pending", "processing", "failed")):
        raise ProcessingError("Attempt cannot be finalized.")
    return "ready"


def recover_incomplete(video, journal, action, request):
    if action not in {"cleanup", "requeue"}:
        raise ProcessingError("Unsupported recovery action.")
    if looks_complete(journal):
        raise ProcessingError("Output may be complete; use --finalize.")
    journal.cleanup()
    if action == "cleanup":
        video.processing_status = "failed"
        video.save(update_fields=["processing_status"])
        return "cleaned"
    return fresh_attempt(video, request)


def looks_complete(journal):
    names = [f"{journal.final}/{q}p/index.m3u8" for q in (480, 720, 1080)]
    names.append(journal.thumbnail)
    return all(media_path(journal.root, name).is_file() for name in names)


def fresh_attempt(video, request):
    video.processing_attempt_id = uuid4()
    video.processing_status = "pending"
    video.save(update_fields=["processing_attempt_id", "processing_status"])
    if request is None:
        transaction.on_commit(lambda: command_delivery(video))
    else:
        register_upload(video, request)
    return f"fresh attempt {video.processing_attempt_id} scheduled"


def command_delivery(video):
    from .queueing import deliver

    outcome = deliver(video.pk, video.processing_attempt_id)
    if outcome != "queued":
        raise ProcessingError(f"Delivery {outcome}; inspect before retrying.")
