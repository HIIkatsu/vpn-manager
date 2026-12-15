from __future__ import annotations
from datetime import datetime, timedelta, timezone
import hashlib
import re
from uuid import uuid4

MAX_DEVICES = 3


def extra_devices(user) -> list[dict]:
    return list(getattr(user, 'extra_devices', None) or [])


def device_count(user) -> int:
    return 1 + len(extra_devices(user))


def device_emails(user) -> list[str]:
    emails = [str(user.telegram_id)]
    emails.extend(f"{user.telegram_id}__device_{d['uuid']}" for d in extra_devices(user))
    return emails


def new_device(label: str) -> dict:
    return {'uuid': str(uuid4()), 'label': label}


def telegram_id_from_stats_key(key: object) -> int | None:
    """Map both primary and per-device Xray emails back to one user."""
    prefix = str(key).split('__device_', 1)[0]
    if not prefix.isdigit():
        return None
    return int(prefix)


def _normalize_ua(user_agent: str) -> str:
    value = (user_agent or '').strip().lower()
    value = re.sub(r'\b\d+(?:\.\d+)*\b', ' ', value)
    value = value.replace('/', ' ')
    return re.sub(r'\s+', ' ', value).strip()


def fingerprint_from_headers(headers) -> str | None:
    """Prefer a client-provided HWID; otherwise use a stable, hashed User-Agent fingerprint.

    IP addresses are intentionally not used: mobile networks change them constantly.
    """
    for name in ('x-hwid', 'x-device-id', 'x-deviceid', 'x-client-id'):
        value = (headers.get(name) or '').strip()
        if value:
            return 'hwid:' + hashlib.sha256(value.encode()).hexdigest()[:32]
    normalized = _normalize_ua(headers.get('user-agent') or '')
    if not normalized:
        return None
    return 'ua:' + hashlib.sha256(normalized.encode()).hexdigest()[:32]


DEVICE_RESET_COOLDOWN = timedelta(days=7)


def reset_cooldown_remaining(last_reset, now=None) -> timedelta:
    if last_reset is None:
        return timedelta(0)
    if last_reset.tzinfo is None:
        last_reset = last_reset.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(DEVICE_RESET_COOLDOWN - (now - last_reset), timedelta(0))
