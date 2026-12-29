"""Bounded FFmpeg commands and validation for the local processing service."""

import json
import math
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from time import monotonic

from django.conf import settings
from rest_framework.exceptions import APIException, NotFound

from .validators import check_mp4


QUALITIES = (480, 720, 1080)
BUDGET_SECONDS = 780
FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-xerror",
          "-threads", "1", "-filter_threads", "1"]


class ProcessingError(Exception):
    """Safe failure message; never include command output or source paths."""

    def __init__(self, message, cleanup_failures=()):
        super().__init__(message)
        self.cleanup_failures = tuple(cleanup_failures)


class ProcessingTimeout(ProcessingError):
    pass


class ProcessingBudget:
    def __init__(self):
        self.deadline = monotonic() + BUDGET_SECONDS

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ProcessingTimeout("Video processing budget exceeded.")
        return remaining


def run_command(arguments, budget):
    try:
        result = subprocess.run(
            arguments, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=budget.remaining(),
        )
    except subprocess.TimeoutExpired:
        raise ProcessingTimeout("Video processing budget exceeded.") from None
    except (OSError, subprocess.SubprocessError):
        raise ProcessingError("Media command failed.") from None
    budget.remaining()
    return result.stdout


def probe(path, budget):
    output = run_command([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-show_streams", "-show_format", "-of", "json", str(path),
    ], budget)
    try:
        return json.loads(output)
    except (ValueError, TypeError):
        raise ProcessingError("Invalid media metadata.") from None


def video_stream(metadata):
    for stream in metadata.get("streams", []):
        if stream.get("codec_type") == "video":
            return stream
    raise ProcessingError("Video stream required.")


def display_aspect(stream):
    width, height = int(stream["width"]), int(stream["height"])
    sar = stream.get("sample_aspect_ratio") or "1:1"
    if sar in {"N/A", "0:1"}:
        sar = "1:1"
    aspect = Fraction(width, height) * Fraction(sar.replace(":", "/"))
    rotation = next((item.get("rotation", 0) for item in
                     stream.get("side_data_list", [])
                     if "rotation" in item), 0)
    if int(rotation) % 180:
        aspect = 1 / aspect
    if aspect <= 0:
        raise ProcessingError("Invalid source dimensions.")
    return aspect


def source_metadata(path, budget):
    metadata = probe(path, budget)
    check_mp4(metadata)
    stream = video_stream(metadata)
    duration = float(stream.get("duration") or
                     metadata.get("format", {}).get("duration"))
    if not math.isfinite(duration) or duration <= 0:
        raise ProcessingError("Invalid source duration.")
    audio = any(s.get("codec_type") == "audio" for s in metadata["streams"])
    return {"aspect": display_aspect(stream), "duration": duration,
            "audio": audio}


def encode_quality(source, directory, height, budget):
    directory.mkdir()
    scale = f"scale=trunc({height}*dar/2+0.5)*2:{height},setsar=1"
    run_command(FFMPEG + [
        "-protocol_whitelist", "file", "-f", "mp4", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", scale,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-threads", "1", "-c:a", "aac",
        "-force_key_frames", "expr:gte(t,n_forced*6)", "-sc_threshold", "0",
        "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments", "-hls_segment_type", "mpegts",
        "-hls_segment_filename", str(directory / "%03d.ts"),
        str(directory / "index.m3u8"),
    ], budget)


def create_thumbnail(source, destination, budget):
    run_command(FFMPEG + [
        "-protocol_whitelist", "file", "-f", "mp4", "-i", str(source),
        "-map", "0:v:0", "-frames:v", "1", "-c:v", "mjpeg",
        "-threads", "1", "-update", "1", str(destination),
    ], budget)


def read_playlist(directory):
    lines = (directory / "index.m3u8").read_text().splitlines()
    required = {"#EXTM3U", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-ENDLIST"}
    if (not required.issubset(lines) or lines[0] != "#EXTM3U"
            or lines[-1] != "#EXT-X-ENDLIST"):
        raise ProcessingError("Incomplete VOD playlist.")
    return lines


def playlist_segments(directory, duration):
    lines = read_playlist(directory)
    names = [line for line in lines if line and not line.startswith("#")]
    if not names or len(set(names)) != len(names):
        raise ProcessingError("Invalid segment list.")
    if any(not re.fullmatch(r"\d{3,}\.ts", name) for name in names):
        raise ProcessingError("Unsafe segment filename.")
    validate_playlist_tags(lines, names, duration)
    if {p.name for p in directory.iterdir()} != set(names) | {"index.m3u8"}:
        raise ProcessingError("Unexpected or missing output files.")
    return [directory / name for name in names]


def validate_playlist_tags(lines, names, duration):
    lengths = [float(line.split(":")[1].rstrip(",")) for line in lines
               if line.startswith("#EXTINF:")]
    targets = [int(line.split(":")[1]) for line in lines
               if line.startswith("#EXT-X-TARGETDURATION:")]
    if any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        raise ProcessingError("Unexpected master playlist.")
    if len(lengths) != len(names) or len(targets) != 1:
        raise ProcessingError("Invalid playlist durations.")
    if any(not math.isfinite(n) or n <= 0 for n in lengths):
        raise ProcessingError("Invalid segment duration.")
    if targets[0] < round(max(lengths)) or abs(sum(lengths) - duration) > 1:
        raise ProcessingError("Incomplete playlist duration.")


def decode(path, budget):
    run_command(FFMPEG + [
        "-protocol_whitelist", "file", "-err_detect", "explode",
        "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
        "-threads", "1", "-f", "null", "-",
    ], budget)


def validate_segment(path, height, source, budget):
    metadata = probe(path, budget)
    stream = video_stream(metadata)
    expected_width = int(height * source["aspect"] / 2 + Fraction(1, 2)) * 2
    actual = (stream["height"], stream["width"], stream["codec_name"],
              stream["pix_fmt"], stream.get("sample_aspect_ratio", "1:1"))
    if actual != (height, expected_width, "h264", "yuv420p", "1:1"):
        raise ProcessingError("Invalid encoded video properties.")
    audio = [s for s in metadata["streams"] if s["codec_type"] == "audio"]
    if bool(audio) != source["audio"] or any(s["codec_name"] != "aac"
                                           for s in audio):
        raise ProcessingError("Invalid encoded audio properties.")
    decode(path, budget)


def validate_outputs(staging, source, budget, thumbnail=None):
    for height in QUALITIES:
        directory = staging / f"{height}p"
        for path in playlist_segments(directory, source["duration"]):
            validate_segment(path, height, source, budget)
        decode(directory / "index.m3u8", budget)
    thumbnail = thumbnail or staging / "thumbnail.jpg"
    if video_stream(probe(thumbnail, budget))["codec_name"] != "mjpeg":
        raise ProcessingError("Invalid JPEG thumbnail.")
    decode(thumbnail, budget)
    budget.remaining()


def manifest_directory(movie_id, resolution):
    from .services import safe_media_path

    if resolution not in {f"{height}p" for height in QUALITIES}:
        raise NotFound()
    root = Path(settings.MEDIA_ROOT).resolve()
    try:
        return safe_media_path(root, f"private/hls/{movie_id}/{resolution}")
    except ProcessingError:
        raise NotFound() from None


def manifest_lines(directory):
    from .services import safe_media_path

    try:
        path = safe_media_path(directory, "index.m3u8")
        if not path.is_file():
            raise NotFound()
        return read_playlist(directory)
    except (FileNotFoundError, NotADirectoryError, ProcessingError,
            UnicodeError, IndexError):
        raise NotFound() from None
    except OSError:
        raise APIException("Manifest unavailable.") from None


def protected_lines(lines, movie_id, resolution):
    result = []
    for line in lines:
        if line and not line.startswith("#"):
            if not re.fullmatch(r"[0-9]{3,}\.ts", line):
                raise NotFound()
            line = f"/api/video/{movie_id}/{resolution}/{line}/"
        elif "URI=" in line.upper():
            raise NotFound()
        result.append(line)
    if not any(line.startswith("/api/video/") for line in result):
        raise NotFound()
    return "\n".join(result) + "\n"


def playlist_body(movie_id, resolution):
    directory = manifest_directory(movie_id, resolution)
    return protected_lines(manifest_lines(directory), movie_id, resolution)
