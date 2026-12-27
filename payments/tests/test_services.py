from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from app.exceptions import ConflictError
from payments.gateways.base import (
    PaymentGatewayDefinitiveError,
    PaymentGatewayTransientError,
    PaymentStatusResult,
    PixChargeResult,
)
from payments.models import Payment, PaymentWebhookEvent
from payments.services import (
    PAYMENT_CHARGE_LEASE_SECONDS,
    apply_charge_result,
    create_payment_for_appointment,
    expire_payment,
    expire_unpaid_payments_and_appointments,
    process_payment_webhook,
    reconcile_payment,
    reconcile_stuck_payments,
)
from payments.tests.factories import FakeData
from scheduling.models import Appointment
from scheduling.selectors import list_available_slots


class PaymentServiceTests(TestCase):
    def setUp(self):
        self.fake = FakeData()
        self.company = self.fake.company()
        self.customer = self.fake.user()
        self.other_customer = self.fake.user()
        self.barber = self.fake.barber(self.company)
        self.service = self.fake.service(self.company, price=Decimal("75.90"))
        self.fake.assignment(self.barber, self.service)
        self.appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
        )

    def test_creates_payment_using_service_price(self):
        payment, created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-create-key",
        )

        self.assertTrue(created)
        self.assertEqual(payment.amount, Decimal("75.90"))
        self.assertEqual(payment.appointment, self.appointment)
        self.assertEqual(payment.provider, Payment.Provider.INTERNAL)
        self.assertEqual(payment.payment_method, Payment.Method.PIX)
        self.assertTrue(payment.provider_payment_id.startswith("internal-"))
        self.assertTrue(payment.payment_code)

    def test_returns_same_payment_for_same_idempotency_key(self):
        first_payment, first_created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-same-key",
        )
        second_payment, second_created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-same-key",
        )

        self.assertTrue(first_created)
        self.assertFalse(second_created)
        self.assertEqual(second_payment.id, first_payment.id)
        self.assertEqual(Payment.objects.count(), 1)

    def test_returns_existing_pending_payment_for_same_appointment(self):
        first_payment, first_created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-first-key",
        )
        second_payment, second_created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-second-key",
        )

        self.assertTrue(first_created)
        self.assertFalse(second_created)
        self.assertEqual(second_payment.id, first_payment.id)
        self.assertEqual(Payment.objects.count(), 1)

    def test_rejects_idempotency_key_from_other_user(self):
        create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-private-key",
        )

        with self.assertRaises(ValidationError):
            create_payment_for_appointment(
                self.other_customer,
                self.appointment.id,
                "payment-private-key",
            )

    def test_rejects_cancelled_appointment(self):
        appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.CANCELLED,
        )

        with self.assertRaises(ValidationError):
            create_payment_for_appointment(
                self.customer,
                appointment.id,
                "payment-cancelled-appointment",
            )

    def test_rejects_completed_appointment(self):
        appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.COMPLETED,
        )

        with self.assertRaises(ValidationError):
            create_payment_for_appointment(
                self.customer,
                appointment.id,
                "payment-completed-appointment",
            )

    def test_rejects_appointment_with_paid_payment(self):
        Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PAID,
            idempotency_key="payment-paid-key",
            paid_at=timezone.now(),
        )

        with self.assertRaises(ValidationError):
            create_payment_for_appointment(
                self.customer,
                self.appointment.id,
                "payment-after-paid-key",
            )

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_processes_paid_webhook_once_and_confirms_appointment(
        self,
        confirmation_email_delay_mock,
    ):
        self.appointment.status = Appointment.Status.PENDING
        self.appointment.save(update_fields=["status", "updated_at"])
        payment, _ = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-webhook-key",
        )

        with timezone.override("America/Sao_Paulo"):
            started_at = timezone.now()
            with self.captureOnCommitCallbacks(execute=True):
                event, processed = process_payment_webhook(
                    {
                        "id": "event-1",
                        "provider_payment_id": payment.provider_payment_id,
                        "status": "paid",
                        "type": "payment",
                        "action": "payment.updated",
                    },
                    provider=Payment.Provider.INTERNAL,
                )
            finished_at = timezone.now()

        event.refresh_from_db()
        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertTrue(processed)
        self.assertIsNotNone(event.processed_at)
        self.assertTrue(timezone.is_aware(event.processed_at))
        self.assertGreaterEqual(event.processed_at, started_at)
        self.assertLessEqual(event.processed_at, finished_at)
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertIsNotNone(payment.paid_at)
        self.assertGreaterEqual(payment.paid_at, started_at)
        self.assertLessEqual(payment.paid_at, finished_at)
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)
        confirmation_email_delay_mock.assert_called_once_with(str(self.appointment.id))

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_processes_paid_webhook_across_utc_and_local_date_boundary(
        self,
        confirmation_email_delay_mock,
    ):
        self.appointment.status = Appointment.Status.PENDING
        self.appointment.save(update_fields=["status", "updated_at"])
        payment, _ = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-webhook-tz-boundary-key",
        )
        fixed_now = datetime(2026, 12, 20, 1, 20, 4, tzinfo=dt_timezone.utc)

        with (
            timezone.override("America/Sao_Paulo"),
            patch("payments.services.timezone.now", return_value=fixed_now),
            self.captureOnCommitCallbacks(execute=True),
        ):
            event, processed = process_payment_webhook(
                {
                    "id": "event-tz-boundary",
                    "provider_payment_id": payment.provider_payment_id,
                    "status": "paid",
                    "type": "payment",
                    "action": "payment.updated",
                },
                provider=Payment.Provider.INTERNAL,
            )
            local_processed_date = timezone.localdate(event.processed_at)

        event.refresh_from_db()
        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertTrue(processed)
        self.assertEqual(event.processed_at, fixed_now)
        self.assertEqual(local_processed_date, date(2026, 12, 19))
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertEqual(payment.paid_at, fixed_now)
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)
        confirmation_email_delay_mock.assert_called_once_with(str(self.appointment.id))

    def test_ignores_repeated_webhook_event(self):
        payment, _ = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-duplicated-webhook-key",
        )
        payload = {
            "id": "event-duplicated",
            "provider_payment_id": payment.provider_payment_id,
            "status": "paid",
            "type": "payment",
            "action": "payment.updated",
        }

        process_payment_webhook(payload, provider=Payment.Provider.INTERNAL)
        event, processed = process_payment_webhook(
            payload,
            provider=Payment.Provider.INTERNAL,
        )

        self.assertFalse(processed)
        self.assertEqual(PaymentWebhookEvent.objects.count(), 1)
        self.assertIsNotNone(event.processed_at)

    def test_paid_webhook_does_not_confirm_cancelled_payment(self):
        payment, _ = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-cancelled-webhook-key",
        )
        payment.status = Payment.Status.CANCELLED
        payment.save(update_fields=["status", "updated_at"])
        self.appointment.status = Appointment.Status.CANCELLED
        self.appointment.save(update_fields=["status", "updated_at"])

        event, processed = process_payment_webhook(
            {
                "id": "event-after-local-cancel",
                "provider_payment_id": payment.provider_payment_id,
                "status": "paid",
                "type": "payment",
                "action": "payment.updated",
            },
            provider=Payment.Provider.INTERNAL,
        )

        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertTrue(processed)
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(payment.status, Payment.Status.CANCELLED)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(self.appointment.status, Appointment.Status.CANCELLED)

    def test_rejects_idempotency_key_for_different_appointment(self):
        other_appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
        )
        create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-reused-other-appointment",
        )

        with self.assertRaises(ValidationError) as ctx:
            create_payment_for_appointment(
                self.customer,
                other_appointment.id,
                "payment-reused-other-appointment",
            )
        self.assertIn("idempotency_key", ctx.exception.detail)

    def test_transient_gateway_error_keeps_initiated_and_reuses_idempotency_key(self):
        seen_keys = []
        calls = {"count": 0}

        def fake_create_pix_charge(charge_request):
            seen_keys.append(charge_request.idempotency_key)
            calls["count"] += 1
            if calls["count"] == 1:
                raise PaymentGatewayTransientError()
            return PixChargeResult(
                provider=Payment.Provider.MERCADO_PAGO,
                provider_payment_id="mp-recovered-1",
                status="pending",
                payment_method=Payment.Method.PIX,
                payment_code="pix-recovered-code",
            )

        fake_gateway = MagicMock()
        fake_gateway.create_pix_charge.side_effect = fake_create_pix_charge

        with patch(
            "payments.services.charges.get_payment_gateway", return_value=fake_gateway
        ):
            with self.assertRaises(PaymentGatewayTransientError):
                create_payment_for_appointment(
                    self.customer,
                    self.appointment.id,
                    "payment-transient-key",
                )

            payment = Payment.objects.get(appointment=self.appointment)
            self.assertEqual(payment.status, Payment.Status.INITIATED)
            self.assertEqual(payment.idempotency_key, "payment-transient-key")

            # While lease is active, retry must fail with ConflictError without calling gateway
            with self.assertRaises(ConflictError):
                create_payment_for_appointment(
                    self.customer,
                    self.appointment.id,
                    "different-retry-key",
                )
            self.assertEqual(calls["count"], 1)

            # Once lease expires, retry reuses original payment.idempotency_key
            Payment.objects.filter(id=payment.id).update(
                charge_attempt_started_at=timezone.now()
                - timedelta(seconds=PAYMENT_CHARGE_LEASE_SECONDS + 5)
            )
            recovered, created = create_payment_for_appointment(
                self.customer,
                self.appointment.id,
                "different-retry-key",
            )

        self.assertFalse(created)
        self.assertEqual(recovered.id, payment.id)
        self.assertEqual(recovered.status, Payment.Status.PENDING)
        self.assertEqual(recovered.provider_payment_id, "mp-recovered-1")
        self.assertEqual(seen_keys, ["payment-transient-key", "payment-transient-key"])

    def test_definitive_gateway_error_marks_failed_and_allows_retry(self):
        failing_gateway = MagicMock()
        failing_gateway.create_pix_charge.side_effect = PaymentGatewayDefinitiveError(
            {"provider": "Invalid payer"}
        )

        with patch(
            "payments.services.charges.get_payment_gateway", return_value=failing_gateway
        ):
            with self.assertRaises(PaymentGatewayDefinitiveError):
                create_payment_for_appointment(
                    self.customer,
                    self.appointment.id,
                    "payment-definitive-fail-key",
                )

        failed = Payment.objects.get(idempotency_key="payment-definitive-fail-key")
        self.assertEqual(failed.status, Payment.Status.FAILED)
        self.assertIsNone(failed.charge_attempt_started_at)

        retried, created = create_payment_for_appointment(
            self.customer,
            self.appointment.id,
            "payment-retry-after-fail-key",
        )
        self.assertTrue(created)
        self.assertNotEqual(retried.id, failed.id)
        self.assertEqual(retried.status, Payment.Status.PENDING)

    def test_savepoint_recovers_from_integrity_error_without_aborting_transaction(self):
        from payments.services import _reserve_or_acquire_payment

        existing = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.INTERNAL,
            provider_payment_id="internal-existing",
            idempotency_key="existing-savepoint-key",
        )

        def fail_create_via_real_db_constraint(**kwargs):
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO payments_payment "
                    "(id, user_id, appointment_id, amount, status, provider, "
                    "provider_payment_id, idempotency_key, payment_method, "
                    "checkout_url, payment_code, qr_code_base64, provider_payload, "
                    "created_at, updated_at) VALUES "
                    "(gen_random_uuid(), %s, %s, %s, %s, %s, '', %s, 'pix', "
                    "'', '', '', '{}'::jsonb, NOW(), NOW())",
                    [
                        self.customer.id,
                        self.appointment.id,
                        self.service.price,
                        Payment.Status.INITIATED,
                        Payment.Provider.INTERNAL,
                        "dup-real-constraint-key",
                    ],
                )

        first_calls = {"count": 0}
        real_qs_first = type(Payment.objects.all()).first

        def patched_qs_first(qs):
            if qs.model is Payment:
                first_calls["count"] += 1
                # 1st call: idempotency_key lookup; 2nd call: existing_active_payment
                # Force miss on 2nd call so create() hits the real PG unique constraint.
                if first_calls["count"] == 2:
                    return None
            return real_qs_first(qs)

        with patch.object(type(Payment.objects.all()), "first", patched_qs_first):
            with patch(
                "payments.services.Payment.objects.create",
                side_effect=fail_create_via_real_db_constraint,
            ):
                reserved, created, needs_charge = _reserve_or_acquire_payment(
                    self.customer,
                    self.appointment.id,
                    "new-savepoint-key",
                )

        self.assertFalse(created)
        self.assertFalse(needs_charge)
        self.assertEqual(reserved.id, existing.id)

    def test_webhook_for_initiated_payment_uses_external_reference_and_never_regresses(
        self,
    ):
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.INITIATED,
            provider=Payment.Provider.INTERNAL,
            provider_payment_id="",
            idempotency_key="payment-initiated-race-key",
            charge_attempt_started_at=timezone.now(),
        )

        event, processed = process_payment_webhook(
            {
                "id": "evt-race-1",
                "provider_payment_id": "internal-race-999",
                "external_reference": str(payment.id),
                "status": "paid",
                "type": "payment",
                "action": "payment.updated",
            },
            provider=Payment.Provider.INTERNAL,
        )

        self.assertTrue(processed)
        self.assertIsNotNone(event.processed_at)
        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertEqual(payment.provider_payment_id, "internal-race-999")
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)

        # Late transaction 2 must NEVER regress PAID back to PENDING
        updated = apply_charge_result(
            payment,
            PixChargeResult(
                provider=Payment.Provider.INTERNAL,
                provider_payment_id="internal-race-999",
                status="pending",
                payment_method=Payment.Method.PIX,
                payment_code="late-pix-code",
                qr_code_base64="late-qr",
            ),
        )
        self.assertEqual(updated.status, Payment.Status.PAID)
        self.assertEqual(updated.payment_code, "late-pix-code")
        self.assertEqual(updated.qr_code_base64, "late-qr")


class PaymentConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.fake = FakeData()
        self.company = self.fake.company()
        self.customer = self.fake.user()
        self.barber = self.fake.barber(self.company)
        self.service = self.fake.service(self.company, price=Decimal("60.00"))
        self.fake.assignment(self.barber, self.service)
        self.appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
        )

    def test_concurrent_create_calls_hit_gateway_only_once(self):
        gateway_calls = 0

        def fake_create_pix_charge(charge_request):
            nonlocal gateway_calls
            gateway_calls += 1
            return PixChargeResult(
                provider=Payment.Provider.INTERNAL,
                provider_payment_id=f"internal-{charge_request.payment_id}",
                status="pending",
                payment_method=Payment.Method.PIX,
                payment_code="concurrent-pix-code",
            )

        fake_gateway = MagicMock()
        fake_gateway.create_pix_charge.side_effect = fake_create_pix_charge

        def worker(_):
            try:
                return create_payment_for_appointment(
                    self.customer,
                    self.appointment.id,
                    None,
                )
            except ConflictError:
                return "conflict"
            finally:
                connections.close_all()

        with patch(
            "payments.services.charges.get_payment_gateway", return_value=fake_gateway
        ):
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(worker, range(4)))

        self.assertEqual(Payment.objects.filter(appointment=self.appointment).count(), 1)
        self.assertEqual(gateway_calls, 1)
        created_count = sum(
            1 for item in results if isinstance(item, tuple) and item[1] is True
        )
        self.assertEqual(created_count, 1)

    def test_gateway_charge_runs_outside_atomic_transaction(self):
        in_atomic_flags = []

        def fake_create_pix_charge(charge_request):
            in_atomic_flags.append(connection.in_atomic_block)
            return PixChargeResult(
                provider=Payment.Provider.INTERNAL,
                provider_payment_id=f"internal-{charge_request.payment_id}",
                status="pending",
                payment_method=Payment.Method.PIX,
                payment_code="pix-code",
            )

        fake_gateway = MagicMock()
        fake_gateway.create_pix_charge.side_effect = fake_create_pix_charge

        with patch(
            "payments.services.charges.get_payment_gateway", return_value=fake_gateway
        ):
            payment, created = create_payment_for_appointment(
                self.customer,
                self.appointment.id,
                "payment-outside-tx-key",
            )

        self.assertTrue(created)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(in_atomic_flags, [False])

    def test_reconcile_and_expire_run_gateway_calls_outside_atomic_transaction(self):
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-tx-check-1",
            idempotency_key="mp-tx-check-key",
            expires_at=timezone.now() - timedelta(minutes=5),
        )
        in_atomic_flags = []

        def fake_get_status(provider_payment_id):
            in_atomic_flags.append(connection.in_atomic_block)
            return PaymentStatusResult(
                provider=Payment.Provider.MERCADO_PAGO,
                provider_payment_id=provider_payment_id,
                provider_status="pending",
                paid=False,
                raw_payload={"id": provider_payment_id, "status": "pending"},
            )

        fake_gateway = MagicMock()
        fake_gateway.get_payment_status.side_effect = fake_get_status

        with patch(
            "payments.services.common.get_payment_gateway", return_value=fake_gateway
        ):
            reconcile_outcome = reconcile_payment(payment.id)
            expire_outcome = expire_payment(payment.id)

        self.assertEqual(reconcile_outcome, "pending")
        self.assertEqual(expire_outcome, "expired")
        self.assertEqual(in_atomic_flags, [False, False])

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_concurrent_webhook_and_reconciliation_confirm_once(
        self, email_delay_mock
    ):
        self.appointment.status = Appointment.Status.PENDING
        self.appointment.save(update_fields=["status", "updated_at"])
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-concurrent-confirm-1",
            idempotency_key="mp-concurrent-confirm-key",
        )
        fake_gateway = MagicMock()
        fake_gateway.get_payment_status.return_value = PaymentStatusResult(
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-concurrent-confirm-1",
            provider_status="approved",
            paid=True,
            raw_payload={"id": "mp-concurrent-confirm-1", "status": "approved"},
        )
        fake_gateway.parse_webhook.return_value = MagicMock(
            provider=Payment.Provider.MERCADO_PAGO,
            provider_event_id="evt-concurrent-1",
            provider_payment_id="mp-concurrent-confirm-1",
            event_type="payment",
            action="payment.updated",
            provider_status="approved",
            paid=True,
            paid_at=timezone.now(),
            external_reference=str(payment.id),
            raw_payload={"id": "evt-concurrent-1"},
        )

        def run_reconcile():
            try:
                return reconcile_payment(payment.id)
            finally:
                connections.close_all()

        def run_webhook():
            try:
                return process_payment_webhook(
                    {"id": "evt-concurrent-1"},
                    provider=Payment.Provider.MERCADO_PAGO,
                )
            finally:
                connections.close_all()

        with (
            patch("payments.services.common.get_payment_gateway", return_value=fake_gateway),
            patch(
                "payments.services.webhooks.get_payment_gateway",
                return_value=fake_gateway,
            ),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                f1 = executor.submit(run_reconcile)
                f2 = executor.submit(run_webhook)
                f1.result()
                f2.result()

        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)
        email_delay_mock.assert_called_once_with(str(self.appointment.id))


class PaymentReconciliationAndExpirationTests(TestCase):
    def setUp(self):
        self.fake = FakeData()
        self.company = self.fake.company()
        self.customer = self.fake.user()
        self.barber = self.fake.barber(self.company)
        self.service = self.fake.service(self.company)
        self.fake.assignment(self.barber, self.service)
        self.appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.PENDING,
        )

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_reconcile_initiated_approved_confirms_payment_and_appointment(
        self, email_delay_mock
    ):
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.INITIATED,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="",
            idempotency_key="reconcile-init-approved-key",
            charge_attempt_started_at=timezone.now() - timedelta(minutes=5),
        )
        Payment.objects.filter(id=payment.id).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )

        fake_gateway = MagicMock()
        fake_gateway.find_payment_by_external_reference.return_value = (
            PaymentStatusResult(
                provider=Payment.Provider.MERCADO_PAGO,
                provider_payment_id="mp-found-1",
                provider_status="approved",
                paid=True,
                paid_at=timezone.now(),
                raw_payload={"id": "mp-found-1", "status": "approved"},
            )
        )

        with patch(
            "payments.services.common.get_payment_gateway", return_value=fake_gateway
        ):
            with self.captureOnCommitCallbacks(execute=True):
                summary = reconcile_stuck_payments()

        payment.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertEqual(summary["paid"], 1)
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertEqual(payment.provider_payment_id, "mp-found-1")
        self.assertIsNone(payment.charge_attempt_started_at)
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)
        email_delay_mock.assert_called_once_with(str(self.appointment.id))

    def test_reconcile_initiated_pending_promotes_to_pending_and_missing_marks_failed(
        self,
    ):
        init_pending = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.INITIATED,
            provider=Payment.Provider.MERCADO_PAGO,
            idempotency_key="reconcile-init-pending-key",
            charge_attempt_started_at=timezone.now() - timedelta(minutes=5),
        )
        other_appointment = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.PENDING,
        )
        init_missing = Payment.objects.create(
            user=self.customer,
            appointment=other_appointment,
            amount=self.service.price,
            status=Payment.Status.INITIATED,
            provider=Payment.Provider.MERCADO_PAGO,
            idempotency_key="reconcile-init-missing-key",
            charge_attempt_started_at=timezone.now() - timedelta(minutes=20),
        )
        Payment.objects.filter(id=init_missing.id).update(
            created_at=timezone.now() - timedelta(minutes=20)
        )

        def fake_find_by_ref(payment_id):
            if str(payment_id) == str(init_pending.id):
                return PaymentStatusResult(
                    provider=Payment.Provider.MERCADO_PAGO,
                    provider_payment_id="mp-pending-1",
                    provider_status="pending",
                    paid=False,
                    payment_code="qr-code-recovered",
                    raw_payload={"id": "mp-pending-1", "status": "pending"},
                )
            return None

        fake_gateway = MagicMock()
        fake_gateway.find_payment_by_external_reference.side_effect = fake_find_by_ref

        with patch(
            "payments.services.common.get_payment_gateway", return_value=fake_gateway
        ):
            summary = reconcile_stuck_payments()

        init_pending.refresh_from_db()
        init_missing.refresh_from_db()
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(init_pending.status, Payment.Status.PENDING)
        self.assertEqual(init_pending.payment_code, "qr-code-recovered")
        self.assertEqual(init_missing.status, Payment.Status.FAILED)

    def test_reconcile_handles_cancelled_rejected_and_isolates_transient_errors(self):
        p_error = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-err-1",
            idempotency_key="reconcile-err-key",
        )
        appt2 = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.PENDING,
        )
        p_cancelled = Payment.objects.create(
            user=self.customer,
            appointment=appt2,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-cancel-1",
            idempotency_key="reconcile-cancel-key",
        )
        appt3 = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.PENDING,
        )
        p_rejected = Payment.objects.create(
            user=self.customer,
            appointment=appt3,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-reject-1",
            idempotency_key="reconcile-reject-key",
        )
        Payment.objects.filter(id__in=[p_error.id, p_cancelled.id, p_rejected.id]).update(
            updated_at=timezone.now() - timedelta(minutes=10)
        )

        def fake_status(provider_payment_id):
            if provider_payment_id == "mp-err-1":
                raise PaymentGatewayTransientError()
            if provider_payment_id == "mp-cancel-1":
                return PaymentStatusResult(
                    provider=Payment.Provider.MERCADO_PAGO,
                    provider_payment_id="mp-cancel-1",
                    provider_status="cancelled",
                    paid=False,
                    raw_payload={"status": "cancelled"},
                )
            return PaymentStatusResult(
                provider=Payment.Provider.MERCADO_PAGO,
                provider_payment_id="mp-reject-1",
                provider_status="rejected",
                paid=False,
                raw_payload={"status": "rejected"},
            )

        fake_gateway = MagicMock()
        fake_gateway.get_payment_status.side_effect = fake_status

        with patch(
            "payments.services.common.get_payment_gateway", return_value=fake_gateway
        ):
            summary = reconcile_stuck_payments()

        p_error.refresh_from_db()
        p_cancelled.refresh_from_db()
        p_rejected.refresh_from_db()
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["cancelled"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(p_error.status, Payment.Status.PENDING)
        self.assertEqual(p_cancelled.status, Payment.Status.CANCELLED)
        self.assertEqual(p_rejected.status, Payment.Status.FAILED)

    def test_expire_unpaid_payments_and_abandoned_appointments_releases_slots(self):
        from scheduling.models import WorkingHour

        target_date = timezone.localdate() + timedelta(days=2)
        WorkingHour.objects.create(
            company=self.company,
            weekday=target_date.weekday(),
            start_time=datetime(2026, 7, 24, 9, 0).time(),
            end_time=datetime(2026, 7, 24, 10, 0).time(),
        )
        appt_with_expired_pix = Appointment.objects.create(
            company=self.company,
            customer=self.customer,
            barber=self.barber,
            service=self.service,
            appointment_date=target_date,
            start_time=datetime(2026, 7, 24, 9, 0).time(),
            end_time=datetime(2026, 7, 24, 9, 30).time(),
            status=Appointment.Status.PENDING,
        )
        expired_payment = Payment.objects.create(
            user=self.customer,
            appointment=appt_with_expired_pix,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.INTERNAL,
            provider_payment_id="internal-expired-1",
            idempotency_key="expire-pix-key",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        # Abandoned appointment without any Payment
        Appointment.objects.filter(id=self.appointment.id).update(
            created_at=timezone.now() - timedelta(minutes=45)
        )

        # Slot 09:00 is blocked before expiration
        slots_before = list_available_slots(
            self.company, self.barber, self.service, target_date
        )
        self.assertNotIn({"start_time": "09:00", "end_time": "09:30"}, slots_before)

        summary = expire_unpaid_payments_and_appointments()
        # Running a second time is idempotent
        second_summary = expire_unpaid_payments_and_appointments()

        expired_payment.refresh_from_db()
        appt_with_expired_pix.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertEqual(summary["expired_payments"], 1)
        self.assertEqual(summary["expired_appointments"], 1)
        self.assertEqual(second_summary["expired_payments"], 0)
        self.assertEqual(second_summary["expired_appointments"], 0)
        self.assertEqual(expired_payment.status, Payment.Status.EXPIRED)
        self.assertEqual(appt_with_expired_pix.status, Appointment.Status.EXPIRED)
        self.assertEqual(self.appointment.status, Appointment.Status.EXPIRED)

        # Slot 09:00 is available again after expiration
        slots_after = list_available_slots(
            self.company, self.barber, self.service, target_date
        )
        self.assertIn({"start_time": "09:00", "end_time": "09:30"}, slots_after)

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_expire_confirms_approved_mp_payment_and_defers_on_transient_error(
        self, email_delay_mock
    ):
        approved_payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-paid-before-expire",
            idempotency_key="mp-paid-before-expire-key",
            expires_at=timezone.now() - timedelta(minutes=2),
        )
        appt2 = self.fake.appointment(
            self.company,
            self.customer,
            self.barber,
            self.service,
            status=Appointment.Status.PENDING,
        )
        deferred_payment = Payment.objects.create(
            user=self.customer,
            appointment=appt2,
            amount=self.service.price,
            status=Payment.Status.PENDING,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-transient-before-expire",
            idempotency_key="mp-transient-before-expire-key",
            expires_at=timezone.now() - timedelta(minutes=2),
        )

        def fake_status(provider_payment_id):
            if provider_payment_id == "mp-paid-before-expire":
                return PaymentStatusResult(
                    provider=Payment.Provider.MERCADO_PAGO,
                    provider_payment_id="mp-paid-before-expire",
                    provider_status="approved",
                    paid=True,
                    paid_at=timezone.now(),
                    raw_payload={"id": "mp-paid-before-expire", "status": "approved"},
                )
            raise PaymentGatewayTransientError()

        fake_gateway = MagicMock()
        fake_gateway.get_payment_status.side_effect = fake_status

        with patch(
            "payments.services.common.get_payment_gateway", return_value=fake_gateway
        ):
            with self.captureOnCommitCallbacks(execute=True):
                summary = expire_unpaid_payments_and_appointments()

        approved_payment.refresh_from_db()
        self.appointment.refresh_from_db()
        deferred_payment.refresh_from_db()
        appt2.refresh_from_db()
        self.assertEqual(summary["confirmed_payments"], 1)
        self.assertEqual(summary["deferred_payments"], 1)
        self.assertEqual(summary["expired_payments"], 0)
        self.assertEqual(approved_payment.status, Payment.Status.PAID)
        self.assertEqual(self.appointment.status, Appointment.Status.CONFIRMED)
        self.assertEqual(deferred_payment.status, Payment.Status.PENDING)
        self.assertEqual(appt2.status, Appointment.Status.PENDING)
        email_delay_mock.assert_called_once_with(str(self.appointment.id))

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_reconcile_payment_locks_appointment_before_payment(
        self, email_delay_mock
    ):
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-lock-order-reconcile",
            status=Payment.Status.PENDING,
            idempotency_key="lock-order-reconcile-key",
        )
        fake_gateway = MagicMock()
        fake_gateway.get_payment_status.return_value = PaymentStatusResult(
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-lock-order-reconcile",
            provider_status="approved",
            paid=True,
            paid_at=timezone.now(),
            external_reference=str(payment.id),
            raw_payload={"id": "mp-lock-order-reconcile", "status": "approved"},
        )

        lock_order = []
        orig_appt_sfu = Appointment.objects.select_for_update
        orig_payment_sfu = Payment.objects.select_for_update

        def track_appt_sfu(*args, **kwargs):
            lock_order.append("Appointment")
            return orig_appt_sfu(*args, **kwargs)

        def track_payment_sfu(*args, **kwargs):
            lock_order.append("Payment")
            return orig_payment_sfu(*args, **kwargs)

        with (
            patch(
                "payments.services.common.get_payment_gateway",
                return_value=fake_gateway,
            ),
            patch.object(
                Appointment.objects,
                "select_for_update",
                side_effect=track_appt_sfu,
            ),
            patch.object(
                Payment.objects,
                "select_for_update",
                side_effect=track_payment_sfu,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            outcome = reconcile_payment(payment.id)

        self.assertEqual(outcome, "paid")
        self.assertEqual(lock_order, ["Appointment", "Payment"])
        email_delay_mock.assert_called_once_with(str(self.appointment.id))

    @patch("payments.services.send_appointment_confirmation_email.delay")
    def test_process_payment_webhook_locks_appointment_before_payment(
        self, email_delay_mock
    ):
        payment = Payment.objects.create(
            user=self.customer,
            appointment=self.appointment,
            amount=self.service.price,
            provider=Payment.Provider.MERCADO_PAGO,
            provider_payment_id="mp-lock-order-webhook",
            status=Payment.Status.PENDING,
            idempotency_key="lock-order-webhook-key",
        )
        fake_gateway = MagicMock()
        fake_gateway.parse_webhook.return_value = MagicMock(
            provider=Payment.Provider.MERCADO_PAGO,
            provider_event_id="evt-lock-order-1",
            provider_payment_id="mp-lock-order-webhook",
            event_type="payment",
            action="payment.updated",
            provider_status="approved",
            paid=True,
            paid_at=timezone.now(),
            external_reference=str(payment.id),
            raw_payload={"id": "evt-lock-order-1"},
        )

        lock_order = []
        orig_appt_sfu = Appointment.objects.select_for_update
        orig_payment_sfu = Payment.objects.select_for_update

        def track_appt_sfu(*args, **kwargs):
            lock_order.append("Appointment")
            return orig_appt_sfu(*args, **kwargs)

        def track_payment_sfu(*args, **kwargs):
            lock_order.append("Payment")
            return orig_payment_sfu(*args, **kwargs)

        with (
            patch(
                "payments.services.webhooks.get_payment_gateway",
                return_value=fake_gateway,
            ),
            patch.object(
                Appointment.objects,
                "select_for_update",
                side_effect=track_appt_sfu,
            ),
            patch.object(
                Payment.objects,
                "select_for_update",
                side_effect=track_payment_sfu,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            _, processed = process_payment_webhook(
                {"id": "evt-lock-order-1"},
                provider=Payment.Provider.MERCADO_PAGO,
            )

        self.assertTrue(processed)
        self.assertEqual(lock_order, ["Appointment", "Payment"])
        email_delay_mock.assert_called_once_with(str(self.appointment.id))
