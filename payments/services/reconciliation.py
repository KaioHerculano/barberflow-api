import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from payments.gateways.base import PaymentGatewayTransientError
from payments.models import Payment
from payments.services.common import (
    TERMINAL_PROVIDER_STATUS_MAP,
    _apply_gateway_metadata_to_pending_locked,
    _apply_paid_status_locked,
    _fetch_gateway_status_for_payment,
    _mark_terminal_status_locked,
    confirm_paid_appointment,
)
from scheduling.models import Appointment

logger = logging.getLogger(__name__)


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
