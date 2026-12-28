"""Public read-only metadata for available videos."""

from rest_framework import serializers

from videos_app.models import Video


class VideoCatalogSerializer(serializers.ModelSerializer):
    thumbnail_url = serializers.SerializerMethodField()

    class Meta:
        model = Video
        fields = (
            "id", "created_at", "title", "description", "thumbnail_url",
            "category",
        )
        read_only_fields = fields

    def get_thumbnail_url(self, video):
        return self.context["request"].build_absolute_uri(video.thumbnail.url)
