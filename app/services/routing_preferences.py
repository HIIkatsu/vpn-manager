from __future__ import annotations

import asyncio, copy, fcntl, json, logging, os, subprocess
from pathlib import Path

from sqlalchemy import select

from app.db.models import User
from app.services.device_service import device_emails

logger = logging.getLogger(__name__)
XRAY_CONFIG_PATH = Path('/usr/local/etc/xray/config.json')
PREF_KEYS = ('ads_blocked', 'torrents_blocked', 'ai_proxy')
DEFAULTS = {k: True for k in PREF_KEYS}


def pref_enabled(user, key: str) -> bool:
    return bool((getattr(user, 'route_prefs', None) or {}).get(key, DEFAULTS[key]))


def apply_preference_rules(config: dict, allow_ads: list[str], allow_torrents: list[str], ai_direct: list[str]) -> dict:
    """Insert prepend user-specific exceptions for disabled preferences (pure, testable)."""
    rules = config.get('routing', {}).get('rules', [])
    global_rules = [r for r in rules if not str(r.get('_custom_tag', '')).startswith('pref-')]
    ads_rule = next((r for r in global_rules if r.get('outboundTag') == 'block' and 'geosite:category-ads' in (r.get('domain') or [])), None)
    torrent_rule = next((r for r in global_rules if r.get('outboundTag') == 'block' and 'bittorrent' in (r.get('protocol') or [])), None)
    ai_rule = next((r for r in global_rules if r.get('_custom_tag') == 'ai-services-proxy6'), None)
    if (allow_ads and not ads_rule) or (allow_torrents and not torrent_rule) or (ai_direct and not ai_rule):
        raise RuntimeError('Global routing rules needed for user preferences were not found')
    new_rules = []
    if allow_ads:
        new_rules.append({'type': 'field', '_custom_tag': 'pref-ads-allowed', 'user': sorted(set(allow_ads)), 'domain': list(ads_rule['domain']), 'outboundTag': 'direct'})
    if allow_torrents:
        new_rules.append({'type': 'field', '_custom_tag': 'pref-torrents-allowed', 'user': sorted(set(allow_torrents)), 'protocol': list(torrent_rule['protocol']), 'outboundTag': 'direct'})
    if ai_direct:
        new_rules.append({'type': 'field', '_custom_tag': 'pref-ai-direct', 'user': sorted(set(ai_direct)), 'domain': list(ai_rule['domain']), 'outboundTag': 'direct'})
    api_index = next((i for i, r in enumerate(global_rules) if r.get('inboundTag') == ['api'] and r.get('outboundTag') == 'api'), -1)
    if api_index >= 0:
        config['routing']['rules'] = global_rules[:api_index + 1] + new_rules + global_rules[api_index + 1:]
    else:
        config['routing']['rules'] = new_rules + global_rules
    return config


def install_preference_rules(allow_ads: list[str], allow_torrents: list[str], ai_direct: list[str]) -> None:
    """Atomically update the local Xray config, validate it, and restart Xray."""
    lock_path = XRAY_CONFIG_PATH.with_name('.routing-prefs.lock')
    with open(lock_path, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(XRAY_CONFIG_PATH.read_text(encoding='utf-8'))
        apply_preference_rules(config, allow_ads, allow_torrents, ai_direct)
        st = XRAY_CONFIG_PATH.stat()
        tmp = XRAY_CONFIG_PATH.with_name('.config.prefs.json')
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.chmod(tmp, st.st_mode & 0o777); os.chown(tmp, st.st_uid, st.st_gid)
        try:
            subprocess.run(['/usr/local/bin/xray', 'run', '-test', '-config', str(tmp)], check=True, capture_output=True, text=True, timeout=20)
            os.replace(tmp, XRAY_CONFIG_PATH)
            subprocess.run(['systemctl', 'restart', 'xray'], check=True, timeout=20)
        finally:
            if tmp.exists(): tmp.unlink()
    logger.info('Routing preferences applied: ads=%d torrents=%d ai_direct=%d', len(allow_ads), len(allow_torrents), len(ai_direct))


async def rebuild_user_routing_rules(session) -> None:
    users = list((await session.scalars(select(User))).all())
    allow_ads, allow_torrents, ai_direct = [], [], []
    for user in users:
        emails = device_emails(user)
        prefs = getattr(user, 'route_prefs', None) or {}
        if prefs.get('ads_blocked', True) is False: allow_ads.extend(emails)
        if prefs.get('torrents_blocked', True) is False: allow_torrents.extend(emails)
        if prefs.get('ai_proxy', True) is False: ai_direct.extend(emails)
    await asyncio.to_thread(install_preference_rules, allow_ads, allow_torrents, ai_direct)