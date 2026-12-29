"""Video API routes."""

from django.urls import path

from .views import VideoCatalogView, VideoPlaylistView


urlpatterns = [
    path("video/", VideoCatalogView.as_view(), name="video-catalog"),
    path("video/<int:movie_id>/<str:resolution>/index.m3u8",
         VideoPlaylistView.as_view(), name="video-playlist"),
]
