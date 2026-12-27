import logging
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from app.exceptions import ConflictError
from notifications.tasks import send_appointment_confirmation_email
from payments.gateways import get_payment_gateway
from payments.gateways.base import (
    PaymentGatewayDefinitiveError,
    PaymentGatewayTransientError,
    PixChargeRequest,
)
from payments.models import Payment, PaymentWebhookEvent
from scheduling.models import Appointment

logger = logging.getLogger(__name__)

PAYMENT_CHARGE_LEASE_SECONDS = 25
CHARGE_METADATA_FIELDS = (
    "checkout_url",
    "payment_code",
    "qr_code_base64",
    "expires_at",
)
TERMINAL_PROVIDER_STATUS_MAP = {
    "cancelled": (Payment.Status.CANCELLED, "cancelled"),
    "rejected": (Payment.Status.FAILED, "failed"),
    "charged_back": (Payment.Status.FAILED, "failed"),
    "refunded": (Payment.Status.FAILED, "failed"),
}
EXPIRE_OUTCOME_KEYS = {
    "expired": "expired_payments",
    "confirmed": "confirmed_payments",
    "deferred": "deferred_payments",
    "skipped": "skipped_payments",
}
UNPAYABLE_APPOINTMENT_STATUS_ERRORS = {
    Appointment.Status.CANCELLED: (
        "cancelled",
        "Agendamento cancelado nao pode ser pago.",
    ),
    Appointment.Status.COMPLETED: (
        "completed",
        "Agendamento concluido nao pode ser pago.",
    ),
    Appointment.Status.EXPIRED: (
        "expired",
        "Agendamento expirado nao pode ser pago.",
    ),
}


def build_payment_idempotency_key():
    return f"payment-create-{uuid4()}"


def build_payment_notification_url():
    if not settings.PAYMENT_WEBHOOK_BASE_URL:
        return ""
    return (
        f"{settings.PAYMENT_WEBHOOK_BASE_URL.rstrip('/')}{reverse('payment-webhook')}"
    )


def _parse_uuid(value):
    if not value:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def validate_appointment_payable(appointment):
    error_info = UNPAYABLE_APPOINTMENT_STATUS_ERRORS.get(appointment.status)
    if not error_info:
        return
    status_label, message = error_info
    logger.warning(
        "Payment creation rejected for %s appointment: appointment_id=%s",
        status_label,
        appointment.id,
    )
    raise ValidationError({"appointment": message})


def get_existing_payment_for_idempotency_key(user, appointment_id, idempotency_key):
    if not idempotency_key:
        return None

    payment = (
        Payment.objects.filter(idempotency_key=idempotency_key)
        .select_related("appointment", "appointment__service", "appointment__company")
        .first()
    )
    if not payment:
        return None
    if payment.user_id != user.id:
        logger.warning(
            "Payment idempotency_key rejected due to owner mismatch: user_id=%s payment_id=%s",
            user.id,
            payment.id,
        )
        raise ValidationError({"idempotency_key": "Chave de idempotencia invalida."})
    if str(payment.appointment_id) != str(appointment_id):
        logger.warning(
            "Payment idempotency_key rejected due to appointment mismatch: "
            "user_id=%s payment_id=%s expected_appointment_id=%s received_appointment_id=%s",
            user.id,
            payment.id,
            payment.appointment_id,
            appointment_id,
        )
        raise ValidationError(
            {
                "idempotency_key": (
                    "Chave de idempotencia nao corresponde ao agendamento informado."
                )
            }
        )
    return payment


def _try_acquire_charge_lease(payment_id):
    now = timezone.now()
    lease_expiry = now - timedelta(seconds=PAYMENT_CHARGE_LEASE_SECONDS)
    updated = Payment.objects.filter(
        id=payment_id,
        status=Payment.Status.INITIATED,
    ).filter(
        Q(charge_attempt_started_at__isnull=True)
        | Q(charge_attempt_started_at__lt=lease_expiry)
    ).update(
        charge_attempt_started_at=now,
        updated_at=now,
    )
    return updated == 1


def _acquire_lease_or_conflict(payment, appointment_id, *, log_in_progress=False):
    if not _try_acquire_charge_lease(payment.id):
        if log_in_progress:
            logger.info(
                "Payment charge already in progress: payment_id=%s appointment_id=%s",
                payment.id,
                appointment_id,
            )
        raise ConflictError(
            "Pagamento ja esta em processamento para este agendamento."
        )
    payment.refresh_from_db()


def _handle_existing_active_payment(payment, appointment_id, log_message):
    if payment.status == Payment.Status.PENDING and payment.provider_payment_id:
        logger.info(
            "%s: payment_id=%s appointment_id=%s",
            log_message,
            payment.id,
            appointment_id,
        )
        return payment, False, False

    if payment.status == Payment.Status.INITIATED:
        _acquire_lease_or_conflict(
            payment,
            appointment_id,
            log_in_progress=True,
        )
        logger.info(
            "Payment charge lease acquired for retry: payment_id=%s appointment_id=%s",
            payment.id,
            appointment_id,
        )
        return payment, False, True

    return payment, False, not bool(payment.provider_payment_id)


def _reserve_or_acquire_payment(user, appointment_id, idempotency_key=None):
    with transaction.atomic():
        payment = get_existing_payment_for_idempotency_key(
            user, appointment_id, idempotency_key
        )
        if payment:
            logger.info(
                "Payment creation idempotent hit: payment_id=%s appointment_id=%s user_id=%s",
                payment.id,
                payment.appointment_id,
                user.id,
            )
            if payment.status == Payment.Status.INITIATED:
                _acquire_lease_or_conflict(payment, payment.appointment_id)
                return payment, False, True
            return payment, False, False

        appointment = get_object_or_404(
            Appointment.objects.select_for_update().select_related(
                "company",
                "service",
                "customer",
            ),
            id=appointment_id,
            customer=user,
            company__is_active=True,
        )
        validate_appointment_payable(appointment)

        existing_active_payment = (
            Payment.objects.select_for_update()
            .filter(
                appointment=appointment,
                status__in=Payment.ACTIVE_STATUSES,
            )
            .select_related(
                "appointment", "appointment__service", "appointment__company"
            )
            .first()
        )
        if existing_active_payment:
            return _handle_existing_active_payment(
                existing_active_payment,
                appointment.id,
                "Payment creation reused existing active payment",
            )

        if Payment.objects.filter(
            appointment=appointment,
            status=Payment.Status.PAID,
        ).exists():
            logger.warning(
                "Payment creation rejected because appointment is already paid: appointment_id=%s",
                appointment.id,
            )
            raise ValidationError(
                {"appointment": "Agendamento ja possui pagamento pago."}
            )

        try:
            with transaction.atomic():
                payment = Payment.objects.create(
                    user=user,
                    appointment=appointment,
                    amount=appointment.service.price,
                    provider=settings.PAYMENT_GATEWAY,
                    status=Payment.Status.INITIATED,
                    charge_attempt_started_at=timezone.now(),
                    idempotency_key=idempotency_key or build_payment_idempotency_key(),
                )
            return payment, True, True
        except IntegrityError:
            payment = (
                Payment.objects.filter(
                    appointment=appointment,
                    status__in=Payment.ACTIVE_STATUSES,
                )
                .select_related(
                    "appointment", "appointment__service", "appointment__company"
                )
                .first()
            )
            if payment:
                return _handle_existing_active_payment(
                    payment,
                    appointment.id,
                    "Payment creation hit IntegrityError; reusing active payment",
                )
            logger.exception(
                "Payment creation failed with IntegrityError: appointment_id=%s",
                appointment.id,
            )
            raise


def create_payment_for_appointment(user, appointment_id, idempotency_key=None):
    payment, created, needs_charge = _reserve_or_acquire_payment(
        user, appointment_id, idempotency_key
    )
    if needs_charge:
        payment = ensure_payment_charge(payment)
    if created:
        logger.info(
            "Payment created: payment_id=%s appointment_id=%s provider=%s status=%s",
            payment.id,
            payment.appointment_id,
            payment.provider,
            payment.status,
        )
    return payment, created


def _mark_payment_failed(payment_id):
    with transaction.atomic():
        payment = Payment.objects.select_for_update().filter(id=payment_id).first()
        if not payment or payment.status != Payment.Status.INITIATED:
            return
        _mark_terminal_status_locked(payment, Payment.Status.FAILED)


def ensure_payment_charge(payment):
    if payment.provider_payment_id and payment.status != Payment.Status.INITIATED:
        return payment

    try:
        charge_result = get_payment_gateway().create_pix_charge(
            PixChargeRequest(
                payment_id=str(payment.id),
                idempotency_key=payment.idempotency_key,
                amount=payment.amount,
                description=payment.appointment.service.name,
                payer_email=payment.user.email,
                notification_url=build_payment_notification_url(),
            )
        )
    except PaymentGatewayDefinitiveError:
        logger.warning(
            "Payment gateway definitively rejected charge creation: payment_id=%s appointment_id=%s",
            payment.id,
            payment.appointment_id,
        )
        _mark_payment_failed(payment.id)
        raise
    except PaymentGatewayTransientError:
        logger.warning(
            "Payment gateway transient failure; keeping INITIATED status for safe retry: "
            "payment_id=%s appointment_id=%s",
            payment.id,
            payment.appointment_id,
        )
        raise
    except Exception:
        logger.exception(
            "Payment gateway charge creation failed: payment_id=%s appointment_id=%s",
            payment.id,
            payment.appointment_id,
        )
        raise

    payment = apply_charge_result(payment, charge_result)
    logger.info(
        "Payment gateway charge created: payment_id=%s provider=%s provider_payment_id=%s",
        payment.id,
        payment.provider,
        payment.provider_payment_id,
    )
    return payment


def _fill_missing_charge_fields(payment, source, fields):
    updated = []
    for field in fields:
        value = getattr(source, field)
        current = getattr(payment, field)
        if (current is None or current == "") and value not in (None, ""):
            setattr(payment, field, value)
            updated.append(field)
    return updated


def apply_charge_result(payment, charge_result):
    with transaction.atomic():
        locked_payment = Payment.objects.select_for_update().get(id=payment.id)
        update_fields = ["charge_attempt_started_at", "updated_at"]
        locked_payment.charge_attempt_started_at = None

        if not locked_payment.provider_payment_id:
            locked_payment.provider = charge_result.provider
            locked_payment.provider_payment_id = charge_result.provider_payment_id
            update_fields.extend(["provider", "provider_payment_id"])

        update_fields.extend(
            _fill_missing_charge_fields(
                locked_payment,
                charge_result,
                ("payment_method", *CHARGE_METADATA_FIELDS),
            )
        )

        if locked_payment.status == Payment.Status.INITIATED:
            locked_payment.status = Payment.Status.PENDING
            locked_payment.provider_payload = charge_result.provider_payload
            update_fields.extend(["status", "provider_payload"])
        elif locked_payment.status != Payment.Status.PAID:
            locked_payment.provider_payload = charge_result.provider_payload
            update_fields.append("provider_payload")

        locked_payment.save(update_fields=update_fields)
        return locked_payment


def _locate_payment_for_webhook(webhook_result):
    payment = (
        Payment.objects.filter(
            provider=webhook_result.provider,
            provider_payment_id=webhook_result.provider_payment_id,
        )
        .only("id", "appointment_id")
        .first()
    )
    if payment:
        return payment

    external_ref_uuid = _parse_uuid(webhook_result.external_reference)
    if external_ref_uuid:
        return (
            Payment.objects.filter(id=external_ref_uuid)
            .only("id", "appointment_id")
            .first()
        )
    return None


def process_payment_webhook(payload, headers=None, query_params=None, provider=None):
    headers = headers or {}
    query_params = query_params or {}
    resolved_provider = provider or settings.PAYMENT_GATEWAY
    try:
        webhook_result = get_payment_gateway(provider).parse_webhook(
            payload,
            headers,
            query_params,
        )
    except ValidationError:
        logger.warning(
            "Payment webhook rejected during validation: provider=%s",
            resolved_provider,
        )
        raise
    except Exception:
        logger.exception(
            "Unexpected error parsing payment webhook: provider=%s",
            resolved_provider,
        )
        raise

    logger.info(
        "Payment webhook received: provider=%s event_id=%s provider_payment_id=%s event_type=%s action=%s paid=%s",
        webhook_result.provider,
        webhook_result.provider_event_id,
        webhook_result.provider_payment_id,
        webhook_result.event_type,
        webhook_result.action,
        webhook_result.paid,
    )
    with transaction.atomic():
        event, created = PaymentWebhookEvent.objects.get_or_create(
            provider=webhook_result.provider,
            provider_event_id=webhook_result.provider_event_id,
            defaults={
                "provider_payment_id": webhook_result.provider_payment_id,
                "event_type": webhook_result.event_type,
                "action": webhook_result.action,
                "raw_payload": webhook_result.raw_payload,
            },
        )
        if not created and event.processed_at:
            logger.info(
                "Payment webhook ignored as duplicate: provider=%s event_id=%s provider_payment_id=%s",
                webhook_result.provider,
                webhook_result.provider_event_id,
                webhook_result.provider_payment_id,
            )
            return event, False

        payment_ref = _locate_payment_for_webhook(webhook_result)
        if not payment_ref:
            logger.warning(
                "Payment webhook references unknown payment: provider=%s event_id=%s provider_payment_id=%s",
                webhook_result.provider,
                webhook_result.provider_event_id,
                webhook_result.provider_payment_id,
            )
            raise Http404("No Payment matches the given query.")

        Appointment.objects.select_for_update().filter(
            id=payment_ref.appointment_id
        ).first()
        payment = (
            Payment.objects.select_for_update()
            .select_related("appointment")
            .filter(id=payment_ref.id)
            .first()
        )
        if not payment:
            raise Http404("No Payment matches the given query.")

        if webhook_result.paid and payment.status in Payment.ACTIVE_STATUSES:
            _apply_paid_status_locked(
                payment,
                provider=webhook_result.provider,
                provider_payment_id=webhook_result.provider_payment_id,
                paid_at=webhook_result.paid_at,
                raw_payload=webhook_result.raw_payload,
            )
            logger.info(
                "Payment confirmed via webhook: payment_id=%s appointment_id=%s provider=%s event_id=%s",
                payment.id,
                payment.appointment_id,
                webhook_result.provider,
                webhook_result.provider_event_id,
            )
            confirm_paid_appointment(payment.appointment)
        elif webhook_result.paid and payment.status == Payment.Status.PAID:
            payment.provider_payload = webhook_result.raw_payload
            payment.save(update_fields=["provider_payload", "updated_at"])
            logger.info(
                "Payment webhook received for already paid payment: payment_id=%s provider=%s event_id=%s",
                payment.id,
                webhook_result.provider,
                webhook_result.provider_event_id,
            )

        event.provider_payment_id = webhook_result.provider_payment_id
        event.event_type = webhook_result.event_type
        event.action = webhook_result.action
        event.raw_payload = webhook_result.raw_payload
        event.processed_at = timezone.now()
        event.save(
            update_fields=[
                "provider_payment_id",
                "event_type",
                "action",
                "raw_payload",
                "processed_at",
            ]
        )
        return event, True


def confirm_paid_appointment(appointment):
    if appointment.status == Appointment.Status.CONFIRMED:
        return appointment
    if appointment.status != Appointment.Status.PENDING:
        logger.warning(
            "Paid appointment could not be confirmed: appointment_id=%s status=%s",
            appointment.id,
            appointment.status,
        )
        raise ValidationError({"appointment": "Agendamento nao pode ser confirmado."})

    appointment.status = Appointment.Status.CONFIRMED
    appointment.save(update_fields=["status", "updated_at"])
    logger.info(
        "Appointment confirmed after payment: appointment_id=%s",
        appointment.id,
    )
    transaction.on_commit(
        lambda: send_appointment_confirmation_email.delay(str(appointment.id))
    )
    return appointment


def cancel_pending_payments_for_appointment(appointment):
    return Payment.objects.filter(
        appointment=appointment,
        status__in=Payment.ACTIVE_STATUSES,
    ).update(
        status=Payment.Status.CANCELLED,
        charge_attempt_started_at=None,
        updated_at=timezone.now(),
    )


def _apply_paid_status_locked(
    payment, *, provider, provider_payment_id, paid_at, raw_payload
):
    payment.provider = provider
    payment.provider_payment_id = payment.provider_payment_id or provider_payment_id
    payment.status = Payment.Status.PAID
    payment.paid_at = paid_at or timezone.now()
    payment.provider_payload = raw_payload
    payment.charge_attempt_started_at = None
    payment.save(
        update_fields=[
            "provider",
            "provider_payment_id",
            "status",
            "paid_at",
            "provider_payload",
            "charge_attempt_started_at",
            "updated_at",
        ]
    )


def _apply_gateway_metadata_to_pending_locked(payment, status_result):
    update_fields = ["status", "charge_attempt_started_at", "provider_payload", "updated_at"]
    payment.status = Payment.Status.PENDING
    payment.charge_attempt_started_at = None
    payment.provider_payload = status_result.raw_payload
    update_fields.extend(
        _fill_missing_charge_fields(
            payment,
            status_result,
            ("provider_payment_id", *CHARGE_METADATA_FIELDS),
        )
    )
    payment.save(update_fields=update_fields)


def _fetch_gateway_status_for_payment(payment):
    gateway = get_payment_gateway(payment.provider)
    if payment.provider_payment_id:
        return gateway.get_payment_status(payment.provider_payment_id)
    return gateway.find_payment_by_external_reference(str(payment.id))


def _mark_terminal_status_locked(locked_payment, target_status, raw_payload=None):
    update_fields = ["status", "charge_attempt_started_at", "updated_at"]
    locked_payment.status = target_status
    locked_payment.charge_attempt_started_at = None
    if raw_payload is not None:
        locked_payment.provider_payload = raw_payload
        update_fields.append("provider_payload")
    locked_payment.save(update_fields=update_fields)


def _reconcile_missing_at_gateway_locked(locked_payment):
    grace_cutoff = timezone.now() - timedelta(
        minutes=settings.PAYMENT_INITIATED_GRACE_MINUTES
    )
    if (
        locked_payment.status == Payment.Status.INITIATED
        and locked_payment.created_at <= grace_cutoff
    ):
        _mark_terminal_status_locked(locked_payment, Payment.Status.FAILED)
        logger.info(
            "Initiated payment marked as failed after grace window: payment_id=%s",
            locked_payment.id,
        )
        return "failed"
    return "pending"


def _apply_reconciliation_status_locked(locked_payment, status_result):
    if status_result is None:
        return _reconcile_missing_at_gateway_locked(locked_payment)

    if status_result.paid:
        _apply_paid_status_locked(
            locked_payment,
            provider=status_result.provider,
            provider_payment_id=status_result.provider_payment_id,
            paid_at=status_result.paid_at,
            raw_payload=status_result.raw_payload,
        )
        logger.info(
            "Payment reconciled as paid: payment_id=%s appointment_id=%s",
            locked_payment.id,
            locked_payment.appointment_id,
        )
        confirm_paid_appointment(locked_payment.appointment)
        return "paid"

    if status_result.provider_status in {"pending", "in_process"}:
        if locked_payment.status == Payment.Status.INITIATED:
            _apply_gateway_metadata_to_pending_locked(locked_payment, status_result)
            logger.info(
                "Initiated payment reconciled to pending: payment_id=%s",
                locked_payment.id,
            )
        return "pending"

    terminal = TERMINAL_PROVIDER_STATUS_MAP.get(status_result.provider_status)
    if terminal:
        target_status, outcome = terminal
        _mark_terminal_status_locked(
            locked_payment,
            target_status,
            raw_payload=status_result.raw_payload,
        )
        logger.info(
            "Payment reconciled as %s: payment_id=%s provider_status=%s",
            outcome,
            locked_payment.id,
            status_result.provider_status,
        )
        return outcome

    return "skipped"


def reconcile_payment(payment_id):
    payment = (
        Payment.objects.filter(id=payment_id)
        .select_related("appointment")
        .first()
    )
    if (
        not payment
        or payment.provider != Payment.Provider.MERCADO_PAGO
        or payment.status not in Payment.ACTIVE_STATUSES
    ):
        return "skipped"

    status_result = _fetch_gateway_status_for_payment(payment)

    with transaction.atomic():
        Appointment.objects.select_for_update().filter(
            id=payment.appointment_id
        ).first()
        locked_payment = (
            Payment.objects.select_for_update()
            .select_related("appointment")
            .filter(id=payment.id)
            .first()
        )
        if not locked_payment or locked_payment.status not in Payment.ACTIVE_STATUSES:
            logger.info(
                "Payment reconciliation skipped; status already finalized: payment_id=%s",
                payment.id,
            )
            return "skipped"
        return _apply_reconciliation_status_locked(locked_payment, status_result)


def reconcile_stuck_payments(batch_size=None):
    limit = batch_size or settings.PAYMENT_TASK_BATCH_SIZE
    cutoff = timezone.now() - timedelta(
        seconds=settings.PAYMENT_RECONCILE_MIN_AGE_SECONDS
    )
    candidate_ids = list(
        Payment.objects.filter(provider=Payment.Provider.MERCADO_PAGO)
        .filter(
            Q(
                status=Payment.Status.INITIATED,
                charge_attempt_started_at__isnull=True,
                created_at__lte=cutoff,
            )
            | Q(
                status=Payment.Status.INITIATED,
                charge_attempt_started_at__lte=cutoff,
            )
            | Q(
                status=Payment.Status.PENDING,
                updated_at__lte=cutoff,
            )
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )

    summary = {
        "processed": 0,
        "paid": 0,
        "pending": 0,
        "cancelled": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
    }
    for payment_id in candidate_ids:
        try:
            outcome = reconcile_payment(payment_id)
            summary["processed"] += 1
            summary[outcome] = summary.get(outcome, 0) + 1
        except PaymentGatewayTransientError:
            summary["errors"] += 1
            logger.warning(
                "Payment reconciliation deferred due to transient gateway error: payment_id=%s",
                payment_id,
            )
        except Exception:
            summary["errors"] += 1
            logger.exception(
                "Unexpected error reconciling payment: payment_id=%s",
                payment_id,
            )
    return summary


def _confirm_payment_if_paid_at_gateway(payment):
    if payment.provider != Payment.Provider.MERCADO_PAGO:
        return None

    try:
        status_result = _fetch_gateway_status_for_payment(payment)
    except PaymentGatewayTransientError:
        logger.warning(
            "Payment expiration deferred due to transient gateway error: payment_id=%s",
            payment.id,
        )
        return "deferred"

    if not status_result or not status_result.paid:
        return None

    with transaction.atomic():
        Appointment.objects.select_for_update().filter(
            id=payment.appointment_id
        ).first()
        locked_payment = (
            Payment.objects.select_for_update()
            .select_related("appointment")
            .filter(id=payment.id)
            .first()
        )
        if not locked_payment or locked_payment.status not in Payment.ACTIVE_STATUSES:
            return "skipped"
        _apply_paid_status_locked(
            locked_payment,
            provider=status_result.provider,
            provider_payment_id=status_result.provider_payment_id,
            paid_at=status_result.paid_at,
            raw_payload=status_result.raw_payload,
        )
        logger.info(
            "Payment confirmed instead of expired: payment_id=%s appointment_id=%s",
            locked_payment.id,
            locked_payment.appointment_id,
        )
        confirm_paid_appointment(locked_payment.appointment)
        return "confirmed"


def _expire_payment_and_appointment_locked(payment):
    with transaction.atomic():
        appointment = (
            Appointment.objects.select_for_update()
            .filter(id=payment.appointment_id)
            .first()
        )
        locked_payment = (
            Payment.objects.select_for_update()
            .filter(id=payment.id)
            .first()
        )
        if not locked_payment or locked_payment.status not in Payment.ACTIVE_STATUSES:
            return "skipped"

        _mark_terminal_status_locked(locked_payment, Payment.Status.EXPIRED)

        if appointment and appointment.status == Appointment.Status.PENDING:
            has_other_paid_or_active = (
                Payment.objects.filter(appointment=appointment)
                .filter(
                    Q(status=Payment.Status.PAID)
                    | Q(status__in=Payment.ACTIVE_STATUSES)
                )
                .exists()
            )
            if not has_other_paid_or_active:
                appointment.status = Appointment.Status.EXPIRED
                appointment.save(update_fields=["status", "updated_at"])

        logger.info(
            "Payment expired: payment_id=%s appointment_id=%s",
            locked_payment.id,
            locked_payment.appointment_id,
        )
        return "expired"


def expire_payment(payment_id):
    payment = (
        Payment.objects.filter(id=payment_id)
        .select_related("appointment")
        .first()
    )
    if not payment or payment.status not in Payment.ACTIVE_STATUSES:
        return "skipped"

    gateway_outcome = _confirm_payment_if_paid_at_gateway(payment)
    if gateway_outcome is not None:
        return gateway_outcome

    return _expire_payment_and_appointment_locked(payment)


def _expire_abandoned_appointments(appointment_cutoff, limit, now):
    abandoned_ids = list(
        Appointment.objects.filter(
            status=Appointment.Status.PENDING,
            created_at__lte=appointment_cutoff,
            payments__isnull=True,
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )
    if not abandoned_ids:
        return 0

    with transaction.atomic():
        updated = Appointment.objects.filter(
            id__in=abandoned_ids,
            status=Appointment.Status.PENDING,
            payments__isnull=True,
        ).update(status=Appointment.Status.EXPIRED, updated_at=now)
        if updated:
            logger.info(
                "Expired abandoned pending appointments without payment: count=%s",
                updated,
            )
        return updated


def expire_unpaid_payments_and_appointments(batch_size=None):
    limit = batch_size or settings.PAYMENT_TASK_BATCH_SIZE
    now = timezone.now()
    payment_cutoff = now - timedelta(minutes=settings.PAYMENT_RESERVATION_TTL_MINUTES)
    appointment_cutoff = now - timedelta(
        minutes=settings.APPOINTMENT_PENDING_TTL_MINUTES
    )

    expired_payment_ids = list(
        Payment.objects.filter(status__in=Payment.ACTIVE_STATUSES)
        .filter(
            Q(expires_at__isnull=False, expires_at__lte=now)
            | Q(expires_at__isnull=True, created_at__lte=payment_cutoff)
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )

    summary = {
        "expired_payments": 0,
        "confirmed_payments": 0,
        "deferred_payments": 0,
        "skipped_payments": 0,
        "expired_appointments": 0,
        "errors": 0,
    }
    for payment_id in expired_payment_ids:
        try:
            outcome = expire_payment(payment_id)
            summary_key = EXPIRE_OUTCOME_KEYS.get(outcome, "skipped_payments")
            summary[summary_key] += 1
        except Exception:
            summary["errors"] += 1
            logger.exception(
                "Unexpected error expiring payment: payment_id=%s",
                payment_id,
            )

    summary["expired_appointments"] = _expire_abandoned_appointments(
        appointment_cutoff, limit, now
    )
    return summary
