import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from app.core.pricing import days_for_payment_amount, VALID_PLAN_DAYS
from app.services.admin_console import build_report
from app.db.repositories.outbox_repo import OutboxRepository


class PricingWhitelistTests(unittest.TestCase):
    def test_exact_plan_prices(self):
        self.assertEqual(days_for_payment_amount(100), 30)
        self.assertEqual(days_for_payment_amount('250.00'), 90)
        self.assertEqual(days_for_payment_amount(Decimal('900.0')), 365)

    def test_arbitrary_amounts_are_rejected(self):
        for amount in (1, 99.99, 249.99, 899.99, 0, -100, None, 'NaN', '100.001'):
            with self.subTest(amount=amount):
                self.assertIsNone(days_for_payment_amount(amount))

    def test_valid_days_set(self):
        self.assertEqual(VALID_PLAN_DAYS, frozenset({30, 90, 365}))


class AdminRevenueTests(unittest.TestCase):
    def test_success_status_is_counted_as_paid(self):
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        payments = [SimpleNamespace(status='success', amount=Decimal('250.00'), created_at=now)]
        report = build_report([], payments, now, 30)
        self.assertEqual(report['paid_count'], 1)
        self.assertIn('250', report['all_revenue'])
        self.assertIn('250', report['revenue'])

    def test_pending_is_not_revenue(self):
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        payments = [SimpleNamespace(status='pending', amount=Decimal('100.00'), created_at=now)]
        report = build_report([], payments, now, 30)
        self.assertEqual(report['paid_count'], 0)


class OutboxRevocationTests(unittest.TestCase):
    def test_remove_event_never_reaches_permanent_failed(self):
        event = SimpleNamespace(event_type='xray.remove_client', attempts=100, status='processing',
                                locked_at=None, retry_at=None, last_error=None)
        repo = OutboxRepository.__new__(OutboxRepository)
        repo.mark_failed(event, 'node down')
        self.assertEqual(event.status, 'pending')
        self.assertIsNotNone(event.retry_at)

    def test_add_event_still_fails_after_max_attempts(self):
        event = SimpleNamespace(event_type='xray.add_client', attempts=100, status='processing',
                                locked_at=None, retry_at=None, last_error=None)
        repo = OutboxRepository.__new__(OutboxRepository)
        repo.mark_failed(event, 'node down')
        self.assertEqual(event.status, 'failed')


if __name__ == '__main__':
    unittest.main()

class SubscriptionExpiryCompatibilityTests(unittest.TestCase):
    def test_expired_signed_link_is_allowed_only_when_requested(self):
        from app.core.security import sign_subscription_token, verify_subscription_token
        signature = sign_subscription_token('user-id', 1)
        self.assertFalse(verify_subscription_token('user-id', 1, signature))
        self.assertTrue(verify_subscription_token('user-id', 1, signature, allow_expired=True))
        self.assertFalse(verify_subscription_token('user-id', 1, '0' * 64, allow_expired=True))

