"""Local persistent storage without a public URL for private files."""

from uuid import uuid4

from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class PrivateVideoStorage(FileSystemStorage):
    def url(self, name):
        raise ValueError("Private video files have no public URL.")


def original_path(instance, filename):
    return f"private/originals/{uuid4().hex}.mp4"


def thumbnail_path(instance, filename):
    return f"thumbnails/{uuid4().hex}.jpg"
