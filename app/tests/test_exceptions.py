import json
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from django.test import SimpleTestCase, override_settings
from rest_framework import status
from rest_framework.exceptions import NotAuthenticated, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from app.exceptions import (
    ConflictError,
    api_handler404,
    api_handler500,
    custom_exception_handler,
)


class _DummyView(APIView):
    pass


class CustomExceptionHandlerTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.request = self.factory.get("/api/v1/test/")
        self.context = {"request": self.request, "view": _DummyView()}

    def test_formats_drf_field_validation_error(self):
        exc = ValidationError({"email": ["Campo obrigatorio."]})
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"]["code"], "validation_error")
        self.assertEqual(
            response.data["error"]["message"],
            "Erro de validacao nos dados enviados.",
        )
        self.assertIn("email", response.data["error"]["details"])

    def test_formats_drf_list_validation_error(self):
        exc = ValidationError(["Horario indisponivel."])
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"]["code"], "validation_error")
        self.assertEqual(response.data["error"]["message"], "Horario indisponivel.")
        self.assertIn("non_field_errors", response.data["error"]["details"])

    def test_formats_django_validation_error_with_message_dict(self):
        exc = DjangoValidationError({"amount": ["Valor deve ser positivo."]})
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"]["code"], "validation_error")
        self.assertIn("amount", response.data["error"]["details"])

    def test_formats_django_validation_error_with_messages_list(self):
        exc = DjangoValidationError("Dados invalidos.")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"]["code"], "validation_error")
        self.assertEqual(response.data["error"]["message"], "Dados invalidos.")

    def test_formats_conflict_error(self):
        exc = ConflictError("This email is already in use")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.data,
            {
                "error": {
                    "code": "conflict",
                    "message": "This email is already in use",
                    "details": None,
                }
            },
        )

    def test_formats_permission_denied_error(self):
        exc = PermissionDenied("Sem permissao.")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data["error"]["code"], "permission_denied")
        self.assertEqual(response.data["error"]["message"], "Sem permissao.")
        self.assertIsNone(response.data["error"]["details"])

    def test_formats_not_authenticated_error(self):
        exc = NotAuthenticated("Credenciais nao fornecidas.")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data["error"]["code"], "not_authenticated")
        self.assertEqual(
            response.data["error"]["message"], "Credenciais nao fornecidas."
        )

    def test_formats_http_404_error(self):
        exc = Http404("Nao encontrado")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data["error"]["code"], "not_found")

    @patch("app.exceptions.logger.exception")
    def test_handles_unexpected_exception_without_leaking_details(
        self, logger_exception_mock
    ):
        exc = RuntimeError("sensitive internal db connection string")
        response = custom_exception_handler(exc, self.context)

        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertEqual(
            response.data,
            {
                "error": {
                    "code": "internal_server_error",
                    "message": "Ocorreu um erro interno inesperado.",
                    "details": None,
                }
            },
        )
        self.assertNotIn("sensitive", str(response.data))
        logger_exception_mock.assert_called_once()


class ApiErrorHandlersTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def test_api_handler404_returns_json_for_api_paths(self):
        request = self.factory.get("/api/v1/companies/barberflow/appointments/string/")
        response = api_handler404(request, Http404("Not found"))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(response.content),
            {
                "error": {
                    "code": "not_found",
                    "message": "Recurso nao encontrado.",
                    "details": None,
                }
            },
        )

    def test_api_handler404_delegates_to_html_outside_api_paths(self):
        request = self.factory.get("/pagina-inexistente/")
        response = api_handler404(request, Http404("Not found"))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(response["Content-Type"].startswith("text/html"))

    def test_api_handler500_returns_json_for_api_paths(self):
        request = self.factory.get("/api/v1/broken/")
        response = api_handler500(request)

        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(response.content),
            {
                "error": {
                    "code": "internal_server_error",
                    "message": "Ocorreu um erro interno inesperado.",
                    "details": None,
                }
            },
        )

    def test_api_handler500_delegates_to_html_outside_api_paths(self):
        request = self.factory.get("/admin/broken/")
        response = api_handler500(request)

        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertTrue(response["Content-Type"].startswith("text/html"))

    @override_settings(DEBUG=False)
    def test_non_uuid_api_route_returns_json_404_when_debug_is_false(self):
        response = self.client.get(
            "/api/v1/companies/barberflow/appointments/nao-e-uuid/"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response.json()["error"]["code"], "not_found")
