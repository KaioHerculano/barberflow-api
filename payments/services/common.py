import logging
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from notifications.tasks import send_appointment_confirmation_email
from payments.gateways import get_payment_gateway
from payments.models import Payment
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


def _parse_uuid(value):
    if not value:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _fill_missing_charge_fields(payment, source, fields):
    updated = []
    for field in fields:
        value = getattr(source, field)
        current = getattr(payment, field)
        if (current is None or current == "") and value not in (None, ""):
            setattr(payment, field, value)
            updated.append(field)
    return updated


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
    update_fields = [
        "status",
        "charge_attempt_started_at",
        "provider_payload",
        "updated_at",
    ]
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
