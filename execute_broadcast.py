
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from app.db.database import async_session_maker
from app.db.models.user import User
from app.core.settings import settings
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("broadcast")

BROADCAST_TEXT = """🛠 <b>Связь полностью восстановлена!</b>

Уважаемые пользователи, сегодня могли наблюдаться временные сложности с подключением и обновлением конфигураций из-за нестабильности сетевых маршрутов и блокировок со стороны операторов.

Мы провели масштабные работы: полностью перестроили сетевые шлюзы, оптимизировали маршруты и устранили сбои. Теперь подключение и обновление работают быстро и стабильно — в том числе через мобильный интернет! 🚀

🎁 <b>Бонус за ожидание:</b>
Мы ценим ваше доверие и приносим искренние извинения за доставленные неудобства. В качестве компенсации мы добавили <b>+4 дня</b> к вашей активной подписке!

💡 <i>Если у вас в приложении профили всё ещё не обновились, просто нажмите кнопку <b>«Обновить подписку»</b> в приложении (Happ, v2rayNG, Streisand, Hiddify).</i>

Спасибо, что вы с нами! ❤️
<i>Команда AnKo VPN</i>"""

async def run_broadcast():
    bot = Bot(token=settings.BOT_TOKEN)
    now = datetime.now(timezone.utc)
    
    extended_count = 0
    sent_count = 0
    blocked_count = 0
    failed_count = 0

    async with async_session_maker() as session:
        res = await session.execute(
            select(User).where(User.is_active == True).order_by(User.id)
        )
        users = res.scalars().all()
        
        # 1. Extend subscriptions by 4 days for users with active sub
        logger.info("=== STEP 1: EXTENDING SUBSCRIPTIONS (+4 DAYS) ===")
        for u in users:
            if u.telegram_id <= 0:
                continue
            if u.sub_end_date is not None and u.sub_end_date > now:
                old_date = u.sub_end_date
                u.sub_end_date = u.sub_end_date + timedelta(days=4)
                extended_count += 1
                logger.info(f"Extended User ID {u.id} (TG {u.telegram_id}, @{u.username}): {old_date} -> {u.sub_end_date}")

        await session.commit()
        logger.info(f"Committed extension for {extended_count} users.")

        # 2. Broadcast message to all active users
        logger.info("=== STEP 2: SENDING BROADCAST MESSAGES ===")
        for u in users:
            if u.telegram_id <= 0:
                logger.info(f"Skipping system user ID {u.id} (TG {u.telegram_id})")
                continue

            try:
                await bot.send_message(
                    chat_id=u.telegram_id,
                    text=BROADCAST_TEXT,
                    parse_mode=ParseMode.HTML
                )
                sent_count += 1
                logger.info(f"[SUCCESS] Sent to TG {u.telegram_id} (@{u.username})")
                await asyncio.sleep(0.15) # avoid flooding
            except TelegramRetryAfter as e:
                logger.warning(f"Flood control: sleeping {e.retry_after}s...")
                await asyncio.sleep(e.retry_after + 1)
                try:
                    await bot.send_message(chat_id=u.telegram_id, text=BROADCAST_TEXT, parse_mode=ParseMode.HTML)
                    sent_count += 1
                    logger.info(f"[SUCCESS-RETRY] Sent to TG {u.telegram_id} (@{u.username})")
                except Exception as ex:
                    logger.error(f"[FAILED] TG {u.telegram_id}: {ex}")
                    failed_count += 1
            except TelegramForbiddenError:
                logger.warning(f"[BLOCKED] TG {u.telegram_id} (@{u.username}) blocked the bot")
                blocked_count += 1
            except TelegramBadRequest as e:
                logger.warning(f"[BAD_REQUEST] TG {u.telegram_id} (@{u.username}): {e}")
                failed_count += 1
            except Exception as e:
                logger.error(f"[ERROR] TG {u.telegram_id} (@{u.username}): {e}")
                failed_count += 1

    await bot.session.close()

    logger.info("=== BROADCAST SUMMARY ===")
    logger.info(f"Subscriptions extended (+4 days): {extended_count}")
    logger.info(f"Messages sent successfully: {sent_count}")
    logger.info(f"Blocked by user: {blocked_count}")
    logger.info(f"Failed / Not found: {failed_count}")

if __name__ == "__main__":
    asyncio.run(run_broadcast())
