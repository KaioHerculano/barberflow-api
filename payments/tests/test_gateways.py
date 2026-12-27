import hashlib
import hmac
import io
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError

from payments.gateways.base import (
    PaymentGatewayDefinitiveError,
    PaymentGatewayTransientError,
    PixChargeRequest,
)
from payments.gateways.internal import InternalPaymentGateway
from payments.gateways.mercado_pago import MercadoPagoPaymentGateway
from payments.models import Payment
from payments.tests.factories import FakeHTTPResponse


class MercadoPagoGatewayTests(TestCase):
    @override_settings(
        MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test",
        MERCADO_PAGO_WEBHOOK_SECRET="secret",
    )
    def test_creates_pix_charge_mapping_provider_response(self):
        response_payload = {
            "id": 123456,
            "status": "pending",
            "date_of_expiration": "2026-07-26T12:00:00-04:00",
            "point_of_interaction": {
                "transaction_data": {
                    "ticket_url": "https://mercadopago.test/ticket",
                    "qr_code": "pix-code",
                    "qr_code_base64": "base64-code",
                }
            },
        }
        gateway = MercadoPagoPaymentGateway()

        with self.patch_urlopen(response_payload) as urlopen_mock:
            result = gateway.create_pix_charge(
                PixChargeRequest(
                    payment_id="payment-id",
                    idempotency_key="idempotency-key",
                    amount=Decimal("50.00"),
                    description="Servico",
                    payer_email="cliente@example.com",
                    notification_url="https://api.test/api/v1/payments/webhook/",
                )
            )

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(result.provider, Payment.Provider.MERCADO_PAGO)
        self.assertEqual(result.provider_payment_id, "123456")
        self.assertEqual(result.checkout_url, "https://mercadopago.test/ticket")
        self.assertEqual(result.payment_code, "pix-code")
        self.assertEqual(result.qr_code_base64, "base64-code")
        self.assertEqual(request.headers["X-idempotency-key"], "idempotency-key")

    @override_settings(
        MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test",
        MERCADO_PAGO_WEBHOOK_SECRET="secret",
    )
    def test_validates_webhook_signature_and_fetches_provider_payment(self):
        gateway = MercadoPagoPaymentGateway()
        data_id = "123456"
        request_id = "request-id"
        timestamp = "1704908010"
        manifest = f"id:{data_id};request-id:{request_id};ts:{timestamp};"
        signature = hmac.new(
            b"secret",
            msg=manifest.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()
        headers = {
            "x-signature": f"ts={timestamp},v1={signature}",
            "x-request-id": request_id,
        }
        response_payload = {
            "id": 123456,
            "status": "approved",
            "external_reference": "payment-uuid-123",
            "date_approved": "2026-07-26T12:00:00-04:00",
        }

        with self.patch_urlopen(response_payload):
            result = gateway.parse_webhook(
                {
                    "id": "event-id",
                    "type": "payment",
                    "action": "payment.updated",
                    "data": {"id": data_id},
                },
                headers,
                {},
            )

        self.assertTrue(result.paid)
        self.assertEqual(result.provider_payment_id, data_id)
        self.assertEqual(result.provider_status, "approved")
        self.assertEqual(result.external_reference, "payment-uuid-123")

    @override_settings(
        MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test",
        MERCADO_PAGO_WEBHOOK_SECRET="secret",
    )
    def test_rejects_invalid_webhook_signature(self):
        gateway = MercadoPagoPaymentGateway()

        with self.assertRaises(ValidationError):
            gateway.parse_webhook(
                {
                    "id": "event-id",
                    "type": "payment",
                    "action": "payment.updated",
                    "data": {"id": "123456"},
                },
                {
                    "x-signature": "ts=1704908010,v1=invalid",
                    "x-request-id": "request-id",
                },
                {},
            )

    def patch_urlopen(self, payload):
        return patch(
            "payments.gateways.mercado_pago.urlopen",
            return_value=FakeHTTPResponse(payload),
        )

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_classifies_422_as_definitive_gateway_error(self):
        gateway = MercadoPagoPaymentGateway()
        http_error = HTTPError(
            url="https://api.mercadopago.com/v1/payments",
            code=422,
            msg="Unprocessable Entity",
            hdrs=None,
            fp=io.BytesIO(b'{"message": "Invalid payer email"}'),
        )

        with patch(
            "payments.gateways.mercado_pago.urlopen",
            side_effect=http_error,
        ):
            with self.assertRaises(PaymentGatewayDefinitiveError):
                gateway.create_pix_charge(
                    PixChargeRequest(
                        payment_id="payment-id",
                        idempotency_key="idempotency-key",
                        amount=Decimal("50.00"),
                        description="Servico",
                        payer_email="invalid@example.com",
                        notification_url="https://api.test/api/v1/payments/webhook/",
                    )
                )

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_classifies_500_as_transient_gateway_error(self):
        gateway = MercadoPagoPaymentGateway()
        http_error = HTTPError(
            url="https://api.mercadopago.com/v1/payments",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(b'{"message": "temporary error"}'),
        )

        with patch(
            "payments.gateways.mercado_pago.urlopen",
            side_effect=http_error,
        ):
            with self.assertRaises(PaymentGatewayTransientError):
                gateway.create_pix_charge(
                    PixChargeRequest(
                        payment_id="payment-id",
                        idempotency_key="idempotency-key",
                        amount=Decimal("50.00"),
                        description="Servico",
                        payer_email="cliente@example.com",
                        notification_url="https://api.test/api/v1/payments/webhook/",
                    )
                )

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_classifies_url_error_and_timeout_as_transient_gateway_error(self):
        gateway = MercadoPagoPaymentGateway()
        charge_request = PixChargeRequest(
            payment_id="payment-id",
            idempotency_key="idempotency-key",
            amount=Decimal("50.00"),
            description="Servico",
            payer_email="cliente@example.com",
            notification_url="https://api.test/api/v1/payments/webhook/",
        )

        for error in (URLError("network down"), TimeoutError("timed out")):
            with patch(
                "payments.gateways.mercado_pago.urlopen",
                side_effect=error,
            ):
                with self.assertRaises(PaymentGatewayTransientError):
                    gateway.create_pix_charge(charge_request)

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_get_payment_status_maps_statuses_and_returns_none_on_404(self):
        gateway = MercadoPagoPaymentGateway()

        for provider_status, expected_paid in (
            ("approved", True),
            ("pending", False),
            ("cancelled", False),
            ("rejected", False),
        ):
            payload = {
                "id": 998877,
                "status": provider_status,
                "external_reference": "payment-uuid-1",
                "date_approved": "2026-07-26T12:00:00-04:00",
                "date_of_expiration": "2026-07-26T12:30:00-04:00",
                "point_of_interaction": {
                    "transaction_data": {
                        "ticket_url": "https://mp.test/ticket",
                        "qr_code": "pix-qr-code",
                        "qr_code_base64": "qr-base64",
                    }
                },
            }
            with self.patch_urlopen(payload):
                result = gateway.get_payment_status("998877")

            self.assertIsNotNone(result)
            self.assertEqual(result.provider_payment_id, "998877")
            self.assertEqual(result.provider_status, provider_status)
            self.assertEqual(result.paid, expected_paid)
            self.assertEqual(result.external_reference, "payment-uuid-1")
            self.assertEqual(result.payment_code, "pix-qr-code")

        not_found_error = HTTPError(
            url="https://api.mercadopago.com/v1/payments/998877",
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=io.BytesIO(b'{"message": "Payment not found"}'),
        )
        with patch(
            "payments.gateways.mercado_pago.urlopen",
            side_effect=not_found_error,
        ):
            self.assertIsNone(gateway.get_payment_status("998877"))

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_get_payment_status_raises_transient_error_on_500_or_timeout(self):
        gateway = MercadoPagoPaymentGateway()
        server_error = HTTPError(
            url="https://api.mercadopago.com/v1/payments/998877",
            code=500,
            msg="Server Error",
            hdrs=None,
            fp=io.BytesIO(b"{}"),
        )

        for error in (server_error, TimeoutError("timed out")):
            with patch(
                "payments.gateways.mercado_pago.urlopen",
                side_effect=error,
            ):
                with self.assertRaises(PaymentGatewayTransientError):
                    gateway.get_payment_status("998877")

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_find_payment_by_external_reference_prefers_approved_and_handles_empty(
        self,
    ):
        gateway = MercadoPagoPaymentGateway()
        search_payload = {
            "results": [
                {
                    "id": 111,
                    "status": "cancelled",
                    "external_reference": "pay-1",
                },
                {
                    "id": 222,
                    "status": "approved",
                    "external_reference": "pay-1",
                    "date_approved": "2026-07-26T12:00:00-04:00",
                },
            ]
        }

        with self.patch_urlopen(search_payload) as urlopen_mock:
            result = gateway.find_payment_by_external_reference("pay-1")

        request = urlopen_mock.call_args.args[0]
        self.assertIn("external_reference=pay-1", request.full_url)
        self.assertIsNotNone(result)
        self.assertEqual(result.provider_payment_id, "222")
        self.assertTrue(result.paid)

        with self.patch_urlopen({"results": []}):
            self.assertIsNone(gateway.find_payment_by_external_reference("pay-empty"))

    @override_settings(MERCADO_PAGO_ACCESS_TOKEN="APP_USR-test")
    def test_find_payment_by_external_reference_raises_transient_error_on_500(self):
        gateway = MercadoPagoPaymentGateway()
        server_error = HTTPError(
            url="https://api.mercadopago.com/v1/payments/search",
            code=503,
            msg="Service Unavailable",
            hdrs=None,
            fp=io.BytesIO(b"{}"),
        )

        with patch(
            "payments.gateways.mercado_pago.urlopen",
            side_effect=server_error,
        ):
            with self.assertRaises(PaymentGatewayTransientError):
                gateway.find_payment_by_external_reference("pay-1")

    def test_internal_gateway_status_lookups_return_none(self):
        gateway = InternalPaymentGateway()

        self.assertIsNone(gateway.get_payment_status("internal-123"))
        self.assertIsNone(gateway.find_payment_by_external_reference("pay-123"))
