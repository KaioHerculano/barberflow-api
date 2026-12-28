import logging
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from app.exceptions import ConflictError
from payments.gateways import get_payment_gateway
from payments.gateways.base import (
    PaymentGatewayDefinitiveError,
    PaymentGatewayTransientError,
    PixChargeRequest,
)
from payments.models import Payment
from payments.services.common import (
    CHARGE_METADATA_FIELDS,
    PAYMENT_CHARGE_LEASE_SECONDS,
    UNPAYABLE_APPOINTMENT_STATUS_ERRORS,
    _fill_missing_charge_fields,
    _mark_terminal_status_locked,
)
from scheduling.models import Appointment

logger = logging.getLogger(__name__)


def build_payment_idempotency_key():
    return f"payment-create-{uuid4()}"


def build_payment_notification_url():
    if not settings.PAYMENT_WEBHOOK_BASE_URL:
        return ""
    return (
        f"{settings.PAYMENT_WEBHOOK_BASE_URL.rstrip('/')}{reverse('payment-webhook')}"
    )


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
