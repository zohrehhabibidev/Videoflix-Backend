"""Private durable receipts; planned paths do not establish ownership."""

import json
import os
import re
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings

from .utils import ProcessingError


def media_path(root, name):
    from .services import safe_media_path

    return safe_media_path(root, name)


def identity(path):
    stat = path.lstat()
    if path.is_symlink() or not stat.st_ino:
        raise ProcessingError("Unverifiable file identity.")
    return [stat.st_dev, stat.st_ino, path.is_dir()]


def source_stamp(root, name):
    path = media_path(root, name)
    stat = path.stat()
    return identity(path) + [stat.st_size, stat.st_mtime_ns]


def allowed_staged(path, staging):
    parts = path.relative_to(staging).parts
    qualities = {"480p", "720p", "1080p"}
    if len(parts) == 1:
        return (parts[0] in qualities and path.is_dir()
                or parts[0] == "thumbnail.jpg" and path.is_file())
    return (len(parts) == 2 and parts[0] in qualities and path.is_file()
            and (parts[1] == "index.m3u8"
                 or re.fullmatch(r"\d{3,}\.ts", parts[1])))


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_receipt(path, data):
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as target:
            json.dump(data, target)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


class AttemptJournal:
    def __init__(self, video, create=True):
        self.root = Path(settings.MEDIA_ROOT).resolve()
        self.video_id = video.pk
        self.attempt = UUID(str(video.processing_attempt_id)).hex
        self.staging = f"private/staging/{video.pk}/{self.attempt}"
        self.final = f"private/hls/{video.pk}"
        self.thumbnail = f"thumbnails/{self.attempt}.jpg"
        self.path = media_path(
            self.root, f"private/attempts/{video.pk}/{self.attempt}.json",
        )
        self.data = self.load_or_create(video, create)

    def load_or_create(self, video, create):
        if self.path.exists():
            data = json.loads(self.path.read_text())
            if (data.get("attempt") != self.attempt
                    or data.get("source") != video.source_file.name
                    or data.get("video_id") != video.pk
                    or data.get("source_stamp") != source_stamp(
                        self.root, video.source_file.name)):
                raise ProcessingError("Attempt journal mismatch.")
            return data
        if not create:
            raise ProcessingError("No attempt journal; inspection required.")
        return self.create(video)

    def create(self, video):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"attempt": self.attempt, "video_id": video.pk,
                "source": video.source_file.name, "phase": "created",
                "source_stamp": source_stamp(self.root,
                                             video.source_file.name),
                "owned": {}}
        with self.path.open("x"):
            pass
        write_receipt(self.path, data)
        return data

    def phase(self, phase):
        self.data["phase"] = phase
        write_receipt(self.path, self.data)

    def reserve_delivery(self):
        guard = self.path.with_suffix(".delivery")
        with guard.open("x") as target:
            target.flush()
            os.fsync(target.fileno())
        sync_directory(guard.parent)

    def record(self, path):
        name = path.relative_to(self.root).as_posix()
        self.check_scope(name)
        self.data["owned"][name] = identity(path)
        write_receipt(self.path, self.data)

    def check_scope(self, name):
        allowed = (name == self.thumbnail or name == self.staging
                   or name.startswith(self.staging + "/")
                   or name == self.final or name.startswith(self.final + "/"))
        if not allowed:
            raise ProcessingError("Journal path outside this attempt.")
        media_path(self.root, name)

    def snapshot(self):
        staging = media_path(self.root, self.staging)
        for path in sorted(staging.rglob("*")):
            if not allowed_staged(path, staging):
                raise ProcessingError("Unexpected staging file; preserved.")
            self.record(path)

    def plan_moves(self):
        self.snapshot()
        for name, proof in list(self.data["owned"].items()):
            suffix = name.removeprefix(self.staging + "/")
            if suffix.split("/")[0] in {"480p", "720p", "1080p"}:
                self.data["owned"][f"{self.final}/{suffix}"] = proof
        self.phase("validated")

    def verify_ownership(self):
        for name, proof in self.data["owned"].items():
            self.check_scope(name)
            path = media_path(self.root, name)
            if path.exists() and identity(path) != proof:
                raise ProcessingError("Ambiguous output ownership.")
        for name in (self.staging, self.final, self.thumbnail):
            self.verify_tree(media_path(self.root, name))

    def verify_tree(self, path):
        candidates = [path] + (list(path.rglob("*")) if path.is_dir() else [])
        for candidate in candidates:
            if not candidate.exists():
                continue
            name = candidate.relative_to(self.root).as_posix()
            proof = self.data["owned"].get(name)
            if proof is None or identity(candidate) != proof:
                raise ProcessingError("Ambiguous output ownership.")

    def cleanup(self):
        self.verify_ownership()
        failures = []
        names = sorted(self.data["owned"], key=lambda n: n.count("/"),
                       reverse=True)
        for name in names:
            path = media_path(self.root, name)
            try:
                self.remove_owned(path)
            except OSError:
                failures.append(name)
        if failures:
            raise ProcessingError("Cleanup incomplete.", failures)
        self.phase("cleaned")

    def remove_owned(self, path):
        if not path.exists():
            return
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink()

    def note_failure(self, error):
        self.data["failure"] = "operation_failed"
        self.data["cleanup_failures"] = list(
            getattr(error, "cleanup_failures", ()),
        )
        write_receipt(self.path, self.data)
