"""Public JSON account endpoints with endpoint-specific origin policies."""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts_app.activation import activate_account
from accounts_app.login import login_account
from accounts_app.registration import register_account

from .cookies import set_login_cookies
from .permissions import LoginOriginPermission, RegistrationOriginPermission
from .serializers import LoginSerializer, RegistrationSerializer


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
