"""Mutation requires stopped worker AND FFmpeg confirmation."""

from django.core.management.base import BaseCommand, CommandError

from videos_app.recovery import recover_video
from videos_app.utils import ProcessingError


def safe_error(error):
    if isinstance(error, ProcessingError):
        failed_paths = ", ".join(error.cleanup_failures)
        suffix = " Failed cleanup: " + failed_paths if failed_paths else ""
        return str(error) + suffix
    return "Recovery refused or incomplete; preserve files and inspect."


class Command(BaseCommand):
    help = "Inspect or explicitly recover one processing attempt."

    def add_arguments(self, parser):
        parser.add_argument("video_id", type=int)
        parser.add_argument("attempt_id", type=str)
        actions = parser.add_mutually_exclusive_group()
        for action in ("finalize", "cleanup", "requeue"):
            actions.add_argument("--" + action, action="store_true")
        parser.add_argument("--worker-and-ffmpeg-stopped", action="store_true")

    def handle(self, *args, **options):
        action = next((name for name in ("finalize", "cleanup", "requeue")
                       if options[name]), "inspect")
        try:
            result = recover_video(
                options["video_id"], options["attempt_id"], action,
                options["worker_and_ffmpeg_stopped"],
            )
        except Exception as error:
            raise CommandError(safe_error(error)) from None
        self.stdout.write(result)
