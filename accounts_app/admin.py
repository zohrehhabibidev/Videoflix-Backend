from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .forms import AccountChangeForm, AccountCreationForm
from .models import User


@admin.register(User)
class AccountAdmin(UserAdmin):
    add_form = AccountCreationForm
    form = AccountChangeForm
    list_display = ("email", "username", "is_active", "is_staff")
    search_fields = ("email", "username")
    ordering = ("email",)
    add_fieldsets = (
        (None, {"fields": ("email", "username", "password1", "password2")}),
    )
