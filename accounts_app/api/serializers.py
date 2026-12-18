"""Validate the public registration contract without exposing account state."""

from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers

from accounts_app.models import User


class RegistrationSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    confirmed_password = serializers.CharField(
        write_only=True, trim_whitespace=False,
    )
    privacy_policy = serializers.CharField(
        required=False, write_only=True, allow_blank=True,
    )

    def validate(self, attrs):
        email = User.objects.normalize_email(attrs["email"])
        if attrs["password"] != attrs["confirmed_password"]:
            raise serializers.ValidationError("Invalid registration data.")
        validate_password(attrs["password"], user=User(email=email))
        return {"email": email, "password": attrs["password"]}
