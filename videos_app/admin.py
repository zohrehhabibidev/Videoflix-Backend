from uuid import uuid4

from django import forms
from django.contrib import admin

from .models import Video
from .queueing import register_upload


class VideoAdminForm(forms.ModelForm):
    class Meta:
        model = Video
        fields = ["title", "description", "category", "source_file"]
        widgets = {"source_file": forms.FileInput(attrs={"accept": ".mp4"})}


@admin.register(Video)
class VideoAdmin(admin.ModelAdmin):
    form = VideoAdminForm
    list_display = ("title", "category", "processing_status", "created_at")
    list_filter = ("processing_status", "category")
    search_fields = ("title", "description")
    readonly_fields = (
        "created_at", "processing_status", "processing_attempt_id",
    )

    def save_model(self, request, obj, form, change):
        if change:
            obj.save(update_fields=["title", "description", "category"])
            return
        if not change:
            obj.processing_attempt_id = uuid4()
        super().save_model(request, obj, form, change)
        if not change:
            register_upload(obj, request)

    def get_fields(self, request, obj=None):
        fields = ["title", "description", "category"]
        if obj is None:
            fields.append("source_file")
        return fields + list(self.readonly_fields)

    def has_delete_permission(self, request, obj=None):
        # Owner-approved temporary restriction pending lifecycle decisions.
        return False
