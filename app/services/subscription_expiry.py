"""Serialize expiry with renewal using the same PostgreSQL user row lock."""
import asyncio
from datetime import timedelta, timezone
from sqlalchemy import select
from app.db.models import User
from app.services.user_lifecycle import delete_user_with_relations

async def expire_locked_user(session, dispatcher, user_id, now, *, delete=False):
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True))
    if user is None or user.sub_end_date is None:
        return None
    end = user.sub_end_date if user.sub_end_date.tzinfo else user.sub_end_date.replace(tzinfo=timezone.utc)
    deadline = now - timedelta(days=7) if delete else now
    if end >= deadline or (user.is_active if delete else not user.is_active):
        return None
    # A stale snapshot must never remove a renewed user. Keep the row locked across
    # the bounded, idempotent external removal and the database state transition.
    removed, error = await asyncio.wait_for(dispatcher.remove_client(
        telegram_id=user.telegram_id, event_id=f"{'delete' if delete else 'expire'}:{user.id}"
    ), timeout=20)
    if not removed:
        return None
    snapshot = {"id": user.id, "telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid}
    if delete:
        await delete_user_with_relations(session, user)
    else:
        user.is_active = False
    # If commit fails, the next expiry pass repeats the idempotent removal.
    # Renewal of a previously expired client always enqueues restoration.
    await session.flush()
    return snapshot
