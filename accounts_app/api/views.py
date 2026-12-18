"""Public JSON registration; no session or JWT cookie authentication."""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts_app.registration import register_account

from .permissions import RegistrationOriginPermission
from .serializers import RegistrationSerializer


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
