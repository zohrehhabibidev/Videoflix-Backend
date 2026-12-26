from django.db import models

from .storage import PrivateVideoStorage, original_path, thumbnail_path
from .validators import validate_mp4


class Video(models.Model):
    class ProcessingStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    title = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    source_file = models.FileField(
        upload_to=original_path, storage=PrivateVideoStorage(),
        validators=[validate_mp4],
    )
    thumbnail = models.FileField(upload_to=thumbnail_path, blank=True)
    processing_attempt_id = models.UUIDField(
        null=True, blank=True, editable=False,
    )
    processing_status = models.CharField(
        max_length=10, choices=ProcessingStatus.choices,
        default=ProcessingStatus.PENDING,
    )

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return self.title
