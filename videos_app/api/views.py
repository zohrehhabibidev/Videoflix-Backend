"""Authenticated metadata catalog and private HLS playlist responses."""

from django.http import HttpResponse

from rest_framework.exceptions import NotFound
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from accounts_app.api.authentication import CookieJWTAuthentication
from videos_app.models import Video
from videos_app.utils import playlist_body

from .serializers import VideoCatalogSerializer


class VideoCatalogView(ListAPIView):
    authentication_classes = [CookieJWTAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = VideoCatalogSerializer
    renderer_classes = [JSONRenderer]
    pagination_class = None
    http_method_names = ["get", "options"]
    queryset = Video.objects.filter(
        processing_status=Video.ProcessingStatus.READY,
    ).exclude(thumbnail="").order_by("-created_at", "-pk")


class VideoPlaylistView(APIView):
    authentication_classes = [CookieJWTAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]
    http_method_names = ["get", "options"]

    def get(self, request, movie_id, resolution):
        if not Video.objects.filter(
                pk=movie_id, processing_status="ready").exists():
            raise NotFound()
        response = HttpResponse(
            playlist_body(movie_id, resolution),
            content_type="application/vnd.apple.mpegurl",
        )
        response["Cache-Control"] = "private, no-store"
        return response
