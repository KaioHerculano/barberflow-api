from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase

from payments.tasks import (
    EXPIRE_LOCK_KEY,
    RECONCILE_LOCK_KEY,
    acquire_redis_lock,
    expire_unpaid_payments_and_appointments_task,
    reconcile_stuck_payments_task,
)


class PaymentTaskTests(SimpleTestCase):
    def test_celery_beat_schedule_registers_payment_tasks(self):
        self.assertIn("reconcile-stuck-payments", settings.CELERY_BEAT_SCHEDULE)
        self.assertIn(
            "expire-unpaid-payments-and-appointments",
            settings.CELERY_BEAT_SCHEDULE,
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["reconcile-stuck-payments"]["task"],
            "payments.tasks.reconcile_stuck_payments_task",
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["expire-unpaid-payments-and-appointments"][
                "task"
            ],
            "payments.tasks.expire_unpaid_payments_and_appointments_task",
        )

    def test_acquire_redis_lock_acquires_and_releases_even_on_exception(self):
        redis_client = MagicMock()
        redis_client.set.return_value = True

        with patch("payments.tasks.redis.Redis.from_url", return_value=redis_client):
            with self.assertRaises(RuntimeError):
                with acquire_redis_lock("payments:lock:test", ttl_seconds=30) as acquired:
                    self.assertTrue(acquired)
                    raise RuntimeError("boom")

        redis_client.set.assert_called_once()
        redis_client.eval.assert_called_once()
        redis_client.close.assert_called_once()

    def test_acquire_redis_lock_does_not_release_when_not_acquired(self):
        redis_client = MagicMock()
        redis_client.set.return_value = False

        with patch("payments.tasks.redis.Redis.from_url", return_value=redis_client):
            with acquire_redis_lock("payments:lock:test", ttl_seconds=30) as acquired:
                self.assertFalse(acquired)

        redis_client.eval.assert_not_called()
        redis_client.close.assert_called_once()

    @patch("payments.tasks.reconcile_stuck_payments")
    def test_reconcile_task_runs_when_lock_acquired_and_skips_when_busy(
        self, reconcile_mock
    ):
        reconcile_mock.return_value = {"processed": 2, "paid": 1}
        redis_client = MagicMock()
        redis_client.set.side_effect = [True, False]

        with patch("payments.tasks.redis.Redis.from_url", return_value=redis_client):
            first = reconcile_stuck_payments_task()
            second = reconcile_stuck_payments_task()

        self.assertEqual(first, {"processed": 2, "paid": 1})
        self.assertEqual(second, {"skipped": True, "reason": "lock_active"})
        reconcile_mock.assert_called_once()
        self.assertEqual(redis_client.set.call_args_list[0].args[0], RECONCILE_LOCK_KEY)

    @patch("payments.tasks.expire_unpaid_payments_and_appointments")
    def test_expire_task_runs_when_lock_acquired_and_skips_when_busy(
        self, expire_mock
    ):
        expire_mock.return_value = {"expired_payments": 1, "expired_appointments": 1}
        redis_client = MagicMock()
        redis_client.set.side_effect = [True, False]

        with patch("payments.tasks.redis.Redis.from_url", return_value=redis_client):
            first = expire_unpaid_payments_and_appointments_task()
            second = expire_unpaid_payments_and_appointments_task()

        self.assertEqual(first, {"expired_payments": 1, "expired_appointments": 1})
        self.assertEqual(second, {"skipped": True, "reason": "lock_active"})
        expire_mock.assert_called_once()
        self.assertEqual(redis_client.set.call_args_list[0].args[0], EXPIRE_LOCK_KEY)
