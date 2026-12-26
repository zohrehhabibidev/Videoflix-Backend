"""Local HLS processing without database mutations or queue integration."""

import shutil
from pathlib import Path
from uuid import uuid4

from django.conf import settings

from .journal import AttemptJournal
from .utils import (
    QUALITIES, ProcessingBudget, ProcessingError, create_thumbnail,
    encode_quality, source_metadata, validate_outputs,
)


def safe_media_path(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise ProcessingError("Invalid media path.")
    path = root / relative
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ProcessingError("Symbolic media paths are not supported.")
    return path


def journal_for(video):
    return AttemptJournal(video) if video.processing_attempt_id else None


class ProcessingRun:
    def __init__(self, video):
        self.root = Path(settings.MEDIA_ROOT).resolve()
        self.video = video
        self.run_id = (video.processing_attempt_id or uuid4()).hex
        self.owned = []
        self.source = safe_media_path(self.root, video.source_file.name)
        self.staging = safe_media_path(
            self.root, f"private/staging/{video.pk}/{self.run_id}",
        )
        self.final = safe_media_path(self.root, f"private/hls/{video.pk}")
        self.thumbnail = safe_media_path(
            self.root, f"thumbnails/{self.run_id}.jpg",
        )
        self.journal = journal_for(video)

    def prepare(self):
        if not isinstance(self.video.pk, int) or self.video.pk <= 0:
            raise ProcessingError("Saved video required.")
        if self.video.processing_status == "ready" or self.final.exists():
            raise ProcessingError("Ready or existing output is protected.")
        originals = self.root / "private/originals"
        if (not self.source.is_relative_to(originals)
                or not self.source.is_file()):
            raise ProcessingError("Private source file required.")
        if self.thumbnail.exists():
            raise ProcessingError("Existing thumbnail cannot be replaced.")
        self.staging.mkdir(parents=True)
        self.owned.append(self.staging)
        self.receipt(self.staging)

    def build(self, budget):
        metadata = source_metadata(self.source, budget)
        for height in QUALITIES:
            encode_quality(self.source, self.staging / f"{height}p",
                           height, budget)
            if self.journal:
                self.journal.snapshot()
        create_thumbnail(self.source, self.staging / "thumbnail.jpg", budget)
        validate_outputs(self.staging, metadata, budget)

    def publish(self, budget):
        budget.remaining()
        if self.journal:
            self.journal.plan_moves()
        self.final.mkdir(parents=True)
        self.owned.append(self.final)
        self.receipt(self.final)
        for height in QUALITIES:
            (self.staging / f"{height}p").rename(self.final / f"{height}p")
        self.publish_thumbnail()
        budget.remaining()
        self.finish_publication()
        return self.published_paths()

    def finish_publication(self):
        self.staging.rmdir()
        self.owned.remove(self.staging)
        if self.journal:
            self.journal.phase("published")

    def publish_thumbnail(self):
        self.thumbnail.parent.mkdir(parents=True, exist_ok=True)
        with self.thumbnail.open("xb") as target:
            self.owned.append(self.thumbnail)
            self.receipt(self.thumbnail)
            with (self.staging / "thumbnail.jpg").open("rb") as source:
                shutil.copyfileobj(source, target)
        (self.staging / "thumbnail.jpg").unlink()

    def receipt(self, path):
        if self.journal:
            self.journal.record(path)

    def published_paths(self):
        playlists = {
            f"{height}p": (self.final / f"{height}p/index.m3u8").relative_to(
                self.root,
            ).as_posix() for height in QUALITIES
        }
        return {"playlists": playlists,
                "thumbnail": self.thumbnail.relative_to(self.root).as_posix()}

    def cleanup(self):
        if self.journal:
            return self.journal_cleanup()
        failures = []
        for path in reversed(self.owned):
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                failures.append(path.relative_to(self.root).as_posix())
        return failures

    def journal_cleanup(self):
        try:
            self.journal.cleanup()
        except ProcessingError as error:
            return error.cleanup_failures or ["Ownership requires inspection."]
        except OSError:
            return ["Journal cleanup failed."]
        return []


def process_video(video):
    budget = ProcessingBudget()
    run = ProcessingRun(video)
    try:
        run.prepare()
        run.build(budget)
        return run.publish(budget)
    except Exception as error:
        failures = run.cleanup()
        if failures:
            raise ProcessingError("Cleanup incomplete.", failures) from None
        if isinstance(error, ProcessingError):
            raise error from None
        raise ProcessingError("Video processing failed.") from None
