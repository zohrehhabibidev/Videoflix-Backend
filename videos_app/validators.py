"""Validate uploaded MP4 content with the existing FFprobe executable."""

import json
import subprocess
import tempfile
from pathlib import Path

from django.core.exceptions import ValidationError


def probe_video(path):
    """Inspect content without decoding, conversion or shell interpolation."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=format_name:format_tags=major_brand:stream=codec_type",
         "-of", "json", str(path)],
        capture_output=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def check_mp4(metadata):
    """Require an MP4 container with an actual video stream."""
    container = metadata.get("format", {})
    formats = container.get("format_name", "").split(",")
    brand = container.get("tags", {}).get("major_brand", "").strip()
    streams = metadata.get("streams", [])
    if "mp4" not in formats or brand == "qt":
        raise ValidationError("Upload a valid MP4 video.")
    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise ValidationError("The MP4 must contain a video stream.")


def inspect_upload(upload):
    """Use a disk-backed temporary copy and restore the caller's position."""
    position = upload.tell()
    try:
        with tempfile.TemporaryDirectory(prefix="vf-probe-") as directory:
            path = Path(directory) / "upload.mp4"
            with path.open("wb") as target:
                for chunk in upload.chunks():
                    target.write(chunk)
            return probe_video(path)
    finally:
        upload.seek(position)


def validate_mp4(upload):
    """Reject renamed non-video content and fail closed if probing fails."""
    if Path(upload.name).suffix.lower() != ".mp4":
        raise ValidationError("Upload an MP4 video.")
    try:
        check_mp4(inspect_upload(upload))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise ValidationError("Unable to validate this MP4 video.") from None
