"""Video API routes."""

from django.urls import path

from .views import VideoCatalogView


urlpatterns = [
    path("video/", VideoCatalogView.as_view(), name="video-catalog"),
]
