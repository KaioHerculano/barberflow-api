import logging
from contextlib import contextmanager
from uuid import uuid4

import redis
from celery import shared_task
from django.conf import settings

from payments.services import (
    expire_unpaid_payments_and_appointments,
    reconcile_stuck_payments,
)

logger = logging.getLogger(__name__)

RECONCILE_LOCK_KEY = "payments:lock:reconcile_stuck_payments"
EXPIRE_LOCK_KEY = "payments:lock:expire_unpaid_payments"

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


@contextmanager
def acquire_redis_lock(lock_key: str, ttl_seconds: int):
    client = None
    token = str(uuid4())
    acquired = False
    try:
        client = redis.Redis.from_url(
            settings.CELERY_BROKER_URL,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        acquired = bool(client.set(lock_key, token, nx=True, ex=ttl_seconds))
        yield acquired
    finally:
        if client is not None:
            if acquired:
                try:
                    client.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
                except Exception:
                    logger.warning(
                        "Failed to release Redis lock: lock_key=%s",
                        lock_key,
                    )
            try:
                client.close()
            except Exception:
                pass


@shared_task(soft_time_limit=110, time_limit=120)
def reconcile_stuck_payments_task():
    with acquire_redis_lock(RECONCILE_LOCK_KEY, ttl_seconds=120) as acquired:
        if not acquired:
            logger.info("Skipping overlapped payment reconciliation run")
            return {"skipped": True, "reason": "lock_active"}

        summary = reconcile_stuck_payments()
        logger.info("Payment reconciliation finished: summary=%s", summary)
        return summary


@shared_task(soft_time_limit=50, time_limit=60)
def expire_unpaid_payments_and_appointments_task():
    with acquire_redis_lock(EXPIRE_LOCK_KEY, ttl_seconds=60) as acquired:
        if not acquired:
            logger.info("Skipping overlapped payment expiration run")
            return {"skipped": True, "reason": "lock_active"}

        summary = expire_unpaid_payments_and_appointments()
        logger.info("Payment expiration finished: summary=%s", summary)
        return summary
