import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.bot.core import bot
from app.core.logging_utils import log_context
from app.db.database import async_session_maker
from app.db.models import OutboxEvent, SubscriptionNotification, User
from app.db.repositories.outbox_repo import OutboxRepository
from app.services.transaction import session_scope
from app.services.xray_manager import XrayManager
from app.services.node_sync import ActivePushDispatcher
from app.services.user_lifecycle import delete_user_with_relations
from app.core.settings import settings
from app.services.subscription_expiry import expire_locked_user
from app.services.admin_console import record_daily_traffic
from app.services.device_service import telegram_id_from_stats_key
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, URLInputFile

logger = logging.getLogger(__name__)

# --- МИКРО-ТАСКА 1: МГНОВЕННАЯ ДОСТАВКА СОБЫТИЙ ---
async def outbox_loop(interval_seconds: int = 5) -> None:
    dispatcher = ActivePushDispatcher()
    while True:
        try:
            delivered, failed = 0, 0
            async with session_scope(async_session_maker) as session:
                repo = OutboxRepository(session)
                events = await repo.claim_pending_batch(limit=50)
                event_snapshots = [{"id": e.id, "event_type": e.event_type, "payload_json": e.payload_json, "last_error": e.last_error} for e in events]

            if not event_snapshots:
                await asyncio.sleep(interval_seconds)
                continue

            outcomes = {}
            for event in event_snapshots:
                try:
                    payload = json.loads(event["payload_json"])

                    target_nodes = [payload["target_node"]] if "target_node" in payload else None

                    # Anti-stale check: verify if the user's UUID in DB matches this event
                    tg_id = payload.get("telegram_id")
                    if tg_id and event["event_type"] in ("xray.add_client", "xray.update_client"):
                        async with async_session_maker() as verify_session:
                            user = (await verify_session.execute(
                                select(User).where(User.telegram_id == int(tg_id))
                            )).scalars().first()
                            if not user or not user.is_active:
                                logger.info(f"User {tg_id} is missing or inactive. Skipping stale outbox event {event['id']}.")
                                outcomes[event["id"]] = (True, None)
                                continue
                            if user.vless_uuid != payload.get("uuid"):
                                logger.warning(
                                    f"Discarding stale outbox event {event['id']} for user {tg_id}: "
                                    f"payload UUID {payload.get('uuid')} != active DB UUID {user.vless_uuid}"
                                )
                                outcomes[event["id"]] = (True, None)
                                continue

                    if event["event_type"] == "xray.add_client":
                        ok, err = await dispatcher.add_client(telegram_id=payload["telegram_id"], uuid=payload["uuid"], event_id=event["id"], target_nodes=target_nodes)
                    elif event["event_type"] == "xray.remove_client":
                        ok, err = await dispatcher.remove_client(telegram_id=payload["telegram_id"], event_id=event["id"], target_nodes=target_nodes)
                    elif event["event_type"] == "xray.update_client":
                        ok, err = await dispatcher.update_client(telegram_id=payload["telegram_id"], uuid=payload["uuid"], event_id=event["id"], target_nodes=target_nodes)
                    else:
                        ok, err = False, f"unsupported event type {event['event_type']}"
                    outcomes[event["id"]] = (ok, err)
                except Exception as exc:
                    with open("/root/node_sync_errors_exc.txt", "a") as f: f.write(f"Exception for event {event['id']}: {exc}\n")
                    outcomes[event["id"]] = (False, str(exc))

            async with session_scope(async_session_maker) as session:
                repo = OutboxRepository(session)
                db_events = (await session.execute(select(OutboxEvent).where(OutboxEvent.id.in_(list(outcomes.keys()))))).scalars().all()
                by_id = {e.id: e for e in db_events}
                for event_id, (ok, err) in outcomes.items():
                    event = by_id.get(event_id)
                    if not event: continue
                    if ok:
                        repo.mark_processed(event)
                        delivered += 1
                    else:
                        repo.mark_failed(event, err or "error")
                        failed += 1

            if failed: logger.warning(f"Outbox delivery: {failed} failed, {delivered} delivered")
        except Exception as exc:
            logger.exception("Outbox Loop Error: %s", exc)
        await asyncio.sleep(interval_seconds)

# --- МИКРО-ТАСКА 2: СБОР СТАТИСТИКИ ТРАФИКА ---
async def traffic_stats_loop(interval_seconds: int = 60) -> None:
    xray = XrayManager()
    dispatcher = ActivePushDispatcher()
    while True:
        try:
            local_stats = await xray.get_live_traffic_stats(reset=True)
            remote_stats = await dispatcher.get_stats()

            # Combine local and remote stats
            stats = {}
            for k, v in local_stats.items():
                stats[k] = stats.get(k, 0) + v
            for k, v in remote_stats.items():
                stats[k] = stats.get(k, 0) + v

            if stats:
                from sqlalchemy import update, bindparam
                # Aggregate primary + extra per-device counters into one user. telegram_id=0 is
                # the internal transport identity and must never reach user or daily totals.
                tid_stats = {}
                for stat_key, stat_value in stats.items():
                    tid = telegram_id_from_stats_key(stat_key)
                    if tid is not None and tid != 0:
                        tid_stats[tid] = tid_stats.get(tid, 0) + int(stat_value)
                telegram_ids = list(tid_stats)
                chunk_size = 500
                async with session_scope(async_session_maker) as session:
                    for i in range(0, len(telegram_ids), chunk_size):
                        chunk = telegram_ids[i:i + chunk_size]
                        updates = []
                        for tid in chunk:
                            val = tid_stats.get(tid, 0)
                            if val > 0:
                                updates.append({"tid": tid, "inc": val})
                        if updates:
                            recorded_bytes = 0
                            for u in updates:
                                stmt = update(User).where(User.telegram_id == u["tid"]).values(traffic_total_bytes=User.traffic_total_bytes + u["inc"]).returning(User.id).execution_options(synchronize_session=False)
                                changed = (await session.execute(stmt)).scalar_one_or_none()
                                if changed is not None: recorded_bytes += int(u["inc"])
                            await record_daily_traffic(session, recorded_bytes)
                            await session.commit()
        except Exception as exc:
            logger.exception("Traffic Stats Loop Error: %s", exc)
        await asyncio.sleep(interval_seconds)

# --- МИКРО-ТАСКА 3: ОЧИСТКА И УДАЛЕНИЕ ИСТЕКШИХ ---
async def expiry_loop(interval_seconds: int = 60) -> None:
    dispatcher = ActivePushDispatcher()
    while True:
        try:
            now = datetime.now(timezone.utc)
            async with async_session_maker() as session:
                expired_rows = (await session.execute(select(User).where(User.is_active.is_(True), User.sub_end_date < now))).scalars().all()
                expired_snapshots = [{"id": user.id, "telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid} for user in expired_rows]

                deadline = now - timedelta(days=7)
                delete_rows = (await session.execute(select(User).where(User.is_active.is_(False), User.sub_end_date < deadline))).scalars().all()
                delete_snapshots = [{"id": user.id, "telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid} for user in delete_rows]

            for delete, snapshots in ((False, expired_snapshots), (True, delete_snapshots)):
                for candidate in snapshots:
                    async with session_scope(async_session_maker) as session:
                        processed = await expire_locked_user(session, dispatcher, candidate["id"], datetime.now(timezone.utc), delete=delete)
                    if processed:
                        message = "Ваш профиль удалён после 7 дней без продления. Создайте профиль заново в боте." if delete else "Срок действия подписки завершён. Продлите подписку через меню бота."
                        try:
                            await bot.send_message(chat_id=int(processed["telegram_id"]), text=message, parse_mode=None, request_timeout=15)
                        except Exception:
                            pass

        except Exception as exc:
            logger.exception("Expiry Loop Error: %s", exc)
        await asyncio.sleep(interval_seconds)

# --- МИКРО-ТАСКА 4: ИДЕМПОТЕНТНЫЕ УВЕДОМЛЕНИЯ ---
def _ensure_aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

def _notification_type_for_hours_left(hours_left: float) -> str | None:
    if 48 < hours_left <= 72: return "3_days"
    if 12 < hours_left <= 36: return "24_hours"
    if 0 < hours_left <= 12: return "0_days"
    return None

async def _claim_subscription_notification(user: dict, notify_type: str, now: datetime) -> int | None:
    async with async_session_maker() as session:
        try:
            marker = await session.scalar(select(SubscriptionNotification).where(
                SubscriptionNotification.user_id == user["id"],
                SubscriptionNotification.notify_type == notify_type,
                SubscriptionNotification.sub_end_date == user["sub_end_date"]
            ))
            stale_processing_cutoff = now - timedelta(minutes=10)

            if marker is None:
                marker = SubscriptionNotification(user_id=user["id"], notify_type=notify_type, sub_end_date=user["sub_end_date"], status="processing", locked_at=now)
                session.add(marker)
            elif marker.status == "sent": return None
            elif marker.status == "processing" and marker.locked_at and _ensure_aware(marker.locked_at) > stale_processing_cutoff: return None
            elif marker.retry_at and _ensure_aware(marker.retry_at) > now: return None
            else:
                marker.status = "processing"
                marker.locked_at = now
            await session.commit()
            return marker.id
        except IntegrityError:
            await session.rollback()
            return None

async def _finalize_subscription_notification(marker_id: int, *, sent: bool, error: str | None = None) -> None:
    async with async_session_maker() as session:
        marker = await session.get(SubscriptionNotification, marker_id)
        if marker is None: return
        now = datetime.now(timezone.utc)
        marker.locked_at = None
        if sent:
            marker.status = "sent"
            marker.sent_at = now
            marker.last_error = None
            marker.retry_at = None
        else:
            marker.status = "pending"
            marker.last_error = (error or "telegram send failed")[:4000]
            marker.retry_at = now + timedelta(minutes=30)
        await session.commit()

async def notification_loop(interval_seconds: int = 3600) -> None:
    IMAGE_URL = "https://telegra.ph/file/18a2872bc9dafb527a054.png"
    while True:
        try:
            now = datetime.now(timezone.utc)
            max_end_date = now + timedelta(hours=72)
            async with async_session_maker() as session:
                active_users = (await session.execute(
                    select(User).where(
                        User.is_active.is_(True),
                        User.sub_end_date.is_not(None),
                        User.sub_end_date <= max_end_date,
                        User.sub_end_date > now
                    )
                )).scalars().all()
                snapshots = [{"id": u.id, "telegram_id": u.telegram_id, "vless_uuid": u.vless_uuid, "sub_end_date": _ensure_aware(u.sub_end_date)} for u in active_users]

            for user in snapshots:
                hours_left = (user["sub_end_date"] - now).total_seconds() / 3600
                if hours_left <= 0: continue

                notify_type = _notification_type_for_hours_left(hours_left)
                if not notify_type: continue

                marker_id = await _claim_subscription_notification(user, notify_type, now)
                if marker_id is None: continue

                try:
                    sub_id = str(user["telegram_id"])[-6:]
                    end_msk = (user["sub_end_date"] + timedelta(hours=3)).strftime("%d.%m.%Y %H:%M")
                    d_left, h_left = int(hours_left // 24), int(hours_left % 24)
                    time_str = f"{d_left} дн. {h_left} ч." if d_left > 0 else f"{h_left} ч."

                    msg = (f"⏰ <b>Подписка #{sub_id} почти закончилась</b>\n"
                           f"Осталось совсем немного — <b>{time_str}</b>\n"
                           f"📅 Дата отключения: <code>{end_msk} (МСК)</code>\n"
                           f"Позаботьтесь об этом заранее — продлите подписку, и интернет будет работать без пауз 💙")

                    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💰 Оплатить подписку", url="https://t.me/ankovpn_bot?start=pay")]])

                    try:
                        await bot.send_photo(chat_id=int(user["telegram_id"]), photo=URLInputFile(IMAGE_URL), caption=msg, parse_mode="HTML", reply_markup=kb)
                    except Exception:
                        await bot.send_message(chat_id=int(user["telegram_id"]), text=msg, parse_mode="HTML", reply_markup=kb)

                    await _finalize_subscription_notification(marker_id, sent=True)
                except Exception as exc:
                    await _finalize_subscription_notification(marker_id, sent=False, error=str(exc))
        except Exception as exc:
            logger.exception("Notification Loop Error: %s", exc)
        await asyncio.sleep(interval_seconds)

# --- МИКРО-ТАСКА 5: REMOTE FULL SYNC ---
async def remote_full_sync_loop(interval_seconds: int = 60) -> None:
    """
    Фоновый процесс (RAM Injector), который каждые interval_seconds минут
    проталкивает всех активных пользователей во все удаленные ноды.
    Это гарантирует, что если удаленный сервер пропустил событие,
    или был перезагружен (и Xray RAM очистился), он получит ключи.
    """
    import time
    logger.info(f"Started remote_full_sync_loop with interval {interval_seconds}s")
    dispatcher = ActivePushDispatcher()

    # Даем системе время на загрузку перед первым запуском
    await asyncio.sleep(10)

    while True:
        try:
            async with async_session_maker() as session:
                users = (await session.execute(select(User).where(User.is_active.is_(True)))).scalars().all()

            # Вместо спама update, просто проверим доступность
            # XrayConfigMutator теперь сам надежен, поэтому full_sync можно оставить как fallback
            pass # We don't spam updates anymore, outbox isolated queues solve this reliably.

        except Exception as e:
            logger.error(f"Remote full sync error: {e}")

        await asyncio.sleep(interval_seconds)
