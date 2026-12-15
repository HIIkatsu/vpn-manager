import unittest
from types import SimpleNamespace

from app.services.device_service import device_count, device_emails, fingerprint_from_headers, reset_cooldown_remaining, telegram_id_from_stats_key
from app.services.routing_preferences import apply_preference_rules


def sample_config():
    return {
        'routing': {'rules': [
            {'type': 'field', 'inboundTag': ['api'], 'outboundTag': 'api'},
            {'type': 'field', 'outboundTag': 'block', 'domain': ['geosite:category-ads']},
            {'type': 'field', 'outboundTag': 'block', 'protocol': ['bittorrent']},
            {'type': 'field', '_custom_tag': 'ai-services-proxy6', 'outboundTag': 'ai-proxy-us', 'domain': ['domain:gemini.google.com']},
            {'type': 'field', 'outboundTag': 'direct', 'domain': ['domain:example.com']},
        ]}
    }


class DeviceLimitTests(unittest.TestCase):
    def test_primary_counts_as_first_device_and_every_device_has_unique_email(self):
        user = SimpleNamespace(telegram_id=12345, extra_devices=[
            {'uuid': 'aaa', 'label': 'Телефон'}, {'uuid': 'bbb', 'label': 'Ноутбук'}])
        self.assertEqual(device_count(user), 3)
        self.assertEqual(device_emails(user), ['12345', '12345__device_aaa', '12345__device_bbb'])

    def test_stats_keys_aggregate_back_to_user(self):
        self.assertEqual(telegram_id_from_stats_key('12345'), 12345)
        self.assertEqual(telegram_id_from_stats_key('12345__device_bbb'), 12345)
        self.assertIsNone(telegram_id_from_stats_key('0xdeadbeef'))
        self.assertIsNone(telegram_id_from_stats_key('tg_temp_public'))


class RoutingPreferenceTests(unittest.TestCase):
    def test_defaults_leave_global_rules_untouched(self):
        before = sample_config()
        after = apply_preference_rules(sample_config(), [], [], [])
        self.assertEqual(after, before)

    def test_ads_exception_is_before_global_block_and_removed_on_next_rebuild(self):
        after = apply_preference_rules(sample_config(), ['12345', '12345__device_aaa'], [], [])
        rules = after['routing']['rules']
        self.assertEqual(rules[0]['outboundTag'], 'api')
        self.assertEqual(rules[1]['_custom_tag'], 'pref-ads-allowed')
        self.assertEqual(rules[1]['user'], ['12345', '12345__device_aaa'])
        self.assertEqual(rules[1]['outboundTag'], 'direct')
        again = apply_preference_rules(after, [], ['12345'], ['12345'])
        tags = [r.get('_custom_tag', '') for r in again['routing']['rules']]
        self.assertNotIn('pref-ads-allowed', tags)
        self.assertEqual(tags.count('pref-torrents-allowed'), 1)
        self.assertEqual(tags.count('pref-ai-direct'), 1)

    def test_toggle_off_and_on_is_reversible(self):
        after = apply_preference_rules(sample_config(), [], [], ['12345'])
        self.assertTrue(any(r.get('_custom_tag') == 'pref-ai-direct' for r in after['routing']['rules']))
        back = apply_preference_rules(after, [], [], [])
        self.assertEqual(back, sample_config())


if __name__ == '__main__':
    unittest.main()


class FingerprintBindingTests(unittest.TestCase):
    def test_hwid_wins_and_is_stable(self):
        a = fingerprint_from_headers({'x-hwid': 'DEVICE-A', 'user-agent': 'foo'})
        b = fingerprint_from_headers({'x-hwid': 'DEVICE-A', 'user-agent': 'bar'})
        c = fingerprint_from_headers({'x-hwid': 'DEVICE-B', 'user-agent': 'foo'})
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a.startswith('hwid:'))

    def test_ua_ignores_version_changes(self):
        a = fingerprint_from_headers({'user-agent': 'HiddifyNext/2.5.7 (linux; x64)'})
        b = fingerprint_from_headers({'user-agent': 'hiddifynext 2.6.0 (linux; x64)'})
        self.assertEqual(a, b)
        self.assertTrue(a.startswith('ua:'))

    def test_different_client_is_other_fingerprint(self):
        a = fingerprint_from_headers({'user-agent': 'HiddifyNext/2.5.7 (android)'})
        b = fingerprint_from_headers({'user-agent': 'v2rayNG/1.9.16 (android)'})
        self.assertNotEqual(a, b)

    def test_empty_headers_do_not_bind(self):
        self.assertIsNone(fingerprint_from_headers({}))


class DeviceResetCooldownTests(unittest.TestCase):
    def test_first_reset_allowed(self):
        from datetime import timedelta
        self.assertEqual(reset_cooldown_remaining(None), timedelta(0))

    def test_reset_blocked_for_seven_days(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        recent = now - timedelta(days=2)
        old = now - timedelta(days=8)
        self.assertGreater(reset_cooldown_remaining(recent, now), timedelta(days=4))
        self.assertEqual(reset_cooldown_remaining(old, now), timedelta(0))
