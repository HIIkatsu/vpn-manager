from __future__ import annotations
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
