"""Send a queued admin message without retrying permanent or ambiguous failures."""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import or_, select, update
from app.db.models import OutboxEvent
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter

async def deliver_admin_notification(bot, payload):
    try:
        await bot.send_message(chat_id=int(payload["telegram_id"]), text=payload["message"], parse_mode=None, request_timeout=15)
        await asyncio.sleep(0.1)
        return True, None
    except (TelegramForbiddenError, TelegramBadRequest):
        return False, "permanent: chat unavailable"
    except TelegramNetworkError:
        # Telegram has no message idempotency key. A timeout can mean delivery succeeded.
        return False, "permanent: delivery unconfirmed; manual review required"
    except TelegramRetryAfter as exc:
        return False, f"rate_limit:{exc.retry_after}"

async def claim_admin_notifications(session, limit=1):
    now = datetime.now(timezone.utc)
    await session.execute(update(OutboxEvent).where(
        OutboxEvent.event_type == "telegram.admin_notification", OutboxEvent.status == "processing",
        OutboxEvent.locked_at.is_not(None), OutboxEvent.locked_at <= now - timedelta(minutes=10)
    ).values(status="failed", locked_at=None, retry_at=None,
             last_error="permanent: delivery unconfirmed; manual review required"))
    events = list((await session.scalars(select(OutboxEvent).where(
        OutboxEvent.event_type == "telegram.admin_notification", OutboxEvent.status == "pending",
        or_(OutboxEvent.retry_at.is_(None), OutboxEvent.retry_at <= now), OutboxEvent.attempts < 5
    ).order_by(OutboxEvent.created_at, OutboxEvent.id).limit(limit).with_for_update(skip_locked=True))).all())
    for event in events:
        event.status = "processing"
        event.attempts += 1
        event.locked_at = now
    await session.flush()
    return [{"id": event.id, "payload": json.loads(event.payload_json)} for event in events]

def finish_admin_notification(event, ok, error):
    now = datetime.now(timezone.utc)
    event.locked_at = None
    if ok:
        event.status = "processed"
        event.processed_at = now
        event.retry_at = None
        event.last_error = None
    else:
        event.last_error = error or "delivery failed"
        terminal = event.attempts >= 5 or (error or "").startswith("permanent:")
        event.status = "failed" if terminal else "pending"
        delay = min(300, 5 * 2 ** max(0, event.attempts - 1))
        if (error or "").startswith("rate_limit:"):
            try:
                delay = max(5, int(error.split(":", 1)[1]))
            except ValueError:
                pass
        event.retry_at = None if terminal else now + timedelta(seconds=delay)

async def admin_notification_loop(interval_seconds=5):
    # Own claims and own pacing; broadcasts cannot hold up VPN provisioning.
    from app.bot.core import bot
    from app.db.database import async_session_maker
    from app.services.transaction import session_scope
    logger = logging.getLogger(__name__)
    while True:
        try:
            async with session_scope(async_session_maker) as session:
                snapshots = await claim_admin_notifications(session)
            if not snapshots:
                await asyncio.sleep(interval_seconds)
                continue
            event = snapshots[0]
            try:
                ok, error = await deliver_admin_notification(bot, event["payload"])
            except Exception:
                ok, error = False, "permanent: delivery unconfirmed; manual review required"
            # Persist each result immediately, before taking the next message.
            async with session_scope(async_session_maker) as session:
                stored = await session.get(OutboxEvent, event["id"])
                if stored and stored.status == "processing":
                    finish_admin_notification(stored, ok, error)
        except Exception:
            logger.exception("Admin notification queue failed")
            await asyncio.sleep(interval_seconds)
