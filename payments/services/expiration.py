import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from payments.gateways.base import PaymentGatewayTransientError
from payments.models import Payment
from payments.services.common import (
    EXPIRE_OUTCOME_KEYS,
    _apply_paid_status_locked,
    _fetch_gateway_status_for_payment,
    _mark_terminal_status_locked,
    confirm_paid_appointment,
)
from scheduling.models import Appointment

logger = logging.getLogger(__name__)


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
