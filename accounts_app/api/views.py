"""Public JSON account endpoints with endpoint-specific origin policies."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.exceptions import ObjectDoesNotExist
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from accounts_app.activation import activate_account
from accounts_app.login import login_account
from accounts_app.password_reset import (
    confirm_password_reset, request_password_reset,
)
from accounts_app.registration import register_account

from .cookies import delete_auth_cookies, set_login_cookies, set_token_cookie
from .permissions import LoginOriginPermission, RegistrationOriginPermission
from .serializers import (
    LoginSerializer, PasswordConfirmSerializer, PasswordResetSerializer,
    RegistrationSerializer,
)


class PasswordResetView(APIView):
    authentication_classes = []
    permission_classes = [RegistrationOriginPermission]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(
            request, response, *args, **kwargs,
        )
        response["Cache-Control"] = "no-store"
        return response

    def post(self, request):
        serializer = PasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request_password_reset(**serializer.validated_data)
        return Response({
            "detail": "An email has been sent to reset your password.",
        })


class PasswordConfirmView(PasswordResetView):
    def post(self, request, uidb64, token):
        serializer = PasswordConfirmSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
            confirm_password_reset(uidb64, token, **serializer.validated_data)
        except (ValidationError, DjangoValidationError):
            return Response({
                "detail": "Please check your inputs or request a new link.",
            }, status=400)
        return Response({
            "detail": "Your Password has been successfully reset.",
        })


class RefreshCookieView(APIView):
    """Validate refresh credentials independently of the access cookie."""

    authentication_classes = []
    permission_classes = [LoginOriginPermission]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def post(self, request):
        raw_token = request.COOKIES.get("refresh_token")
        if not raw_token:
            return Response({"detail": "Refresh token required."}, status=400)
        try:
            return self.token_response(RefreshToken(raw_token))
        except (TokenError, AuthenticationFailed, ObjectDoesNotExist,
                ValueError, TypeError):
            return Response({"detail": "Invalid refresh token."}, status=401)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(
            request, response, *args, **kwargs,
        )
        response["Cache-Control"] = "no-store"
        return response

    def token_response(self, refresh):
        JWTAuthentication().get_user(refresh)
        access = refresh.access_token
        response = Response({
            "detail": "Token refreshed", "access": str(access),
        })
        return set_token_cookie(response, "access_token", access)


class LogoutView(RefreshCookieView):
    def post(self, request):
        response = super().post(request)
        return delete_auth_cookies(response)

    def token_response(self, refresh):
        refresh.blacklist()
        return Response({
            "detail": "Logout successful! All tokens will be deleted. "
                      "Refresh token is now invalid.",
        })


class ActivationView(APIView):
    authentication_classes = []
    permission_classes = [RegistrationOriginPermission]
    renderer_classes = [JSONRenderer]
    http_method_names = ["get", "options"]

    def get(self, request, uidb64, token):
        try:
            activate_account(uidb64, token)
        except DjangoValidationError:
            response = Response({"message": "Activation failed."}, status=400)
        else:
            response = Response({"message": "Account successfully activated."})
        response["Cache-Control"] = "no-store"
        return response


class LoginView(APIView):
    authentication_classes = []
    permission_classes = [LoginOriginPermission]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
            user, access, refresh = login_account(
                **serializer.validated_data, request=request,
            )
        except (ValidationError, AuthenticationFailed):
            return Response(
                {"detail": "Please check your inputs and try again."},
                status=400,
            )
        return login_response(user, access, refresh)


def login_response(user, access, refresh):
    response = Response({
        "detail": "Login successful",
        "user": {"id": user.pk, "username": user.email},
    })
    response["Cache-Control"] = "no-store"
    return set_login_cookies(response, access, refresh)


class RegistrationView(APIView):
    authentication_classes = []
    permission_classes = [RegistrationOriginPermission]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def post(self, request):
        serializer = RegistrationSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
            payload, created = register_account(**serializer.validated_data)
        except (ValidationError, DjangoValidationError):
            return Response(
                {"detail": "Please check your inputs and try again."},
                status=400,
            )
        return Response(payload, status=201 if created else 200)
