"""Authenticated metadata catalog without pagination."""

from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer

from accounts_app.api.authentication import CookieJWTAuthentication
from videos_app.models import Video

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
