import logging

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from payments.gateways import get_payment_gateway
from payments.models import Payment, PaymentWebhookEvent
from payments.services.common import (
    _apply_paid_status_locked,
    _parse_uuid,
    confirm_paid_appointment,
)
from scheduling.models import Appointment

logger = logging.getLogger(__name__)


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
