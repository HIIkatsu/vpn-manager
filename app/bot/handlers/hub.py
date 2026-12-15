from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from sqlalchemy import select

from app.bot.handlers.profile import _fetch_user_traffic_bytes, format_bytes
from app.bot.keyboards.main import main_inline_keyboard, main_keyboard
from app.core.security import sign_subscription_token
from app.core.settings import settings
from app.db.models import User
from app.services.device_service import MAX_DEVICES, device_count, extra_devices, new_device, reset_cooldown_remaining
from app.services.routing_preferences import rebuild_user_routing_rules

router = Router()
logger = logging.getLogger(__name__)

LABELS = {
    "phone": "📱 Телефон",
    "laptop": "💻 Ноутбук",
    "tv": "📺 ТВ / приставка",
    "tablet": "📟 Планшет",
    "other": "📦 Другое устройство",
}
ROUTE_BUTTONS = {
    "ads_blocked": ("🛡 Реклама", "Реклама заблокирована", "Реклама пропускается"),
    "torrents_blocked": ("🌊 Торренты", "Торренты заблокированы", "Торренты разрешены"),
    "ai_proxy": ("🤖 AI-сервисы", "AI через отдельный выход", "AI через обычный маршрут"),
}


def _sub_url(credential_uuid: str, os_name: str = "android") -> str:
    expires_at = int(time.time()) + settings.SUBSCRIPTION_TOKEN_TTL_SECONDS
    signature = sign_subscription_token(credential_uuid, expires_at)
    return f"https://{settings.WEBHOOK_URL_DOMAIN}/webhook/sub/{credential_uuid}?os={os_name}&exp={expires_at}&sig={signature}"


def _is_active(user: User) -> bool:
    if not user.is_active:
        return False
    if user.sub_end_date is None:
        return True
    end = user.sub_end_date.replace(tzinfo=timezone.utc) if user.sub_end_date.tzinfo is None else user.sub_end_date
    return end > datetime.now(timezone.utc)


def _cabinet_url(user: User) -> str:
    return f"https://{settings.WEBHOOK_URL_DOMAIN}/cabinet/{user.vless_uuid}?os={getattr(user, 'preferred_os', 'android')}"


def home_text(user: User) -> str:
    active = _is_active(user)
    if active:
        status = "🟢 <b>Подключение активно</b>"
    elif user.is_active:
        status = "🟡 <b>Срок подписки истёк</b>"
    else:
        status = "⚪ <b>Подписка не активна</b>"
    if user.sub_end_date:
        end = user.sub_end_date.strftime("%d.%m.%Y")
        until = f"до <b>{end}</b>"
    else:
        until = "<b>без ограничения срока</b>"
    used = format_bytes(int(user.traffic_total_bytes or 0))
    return (
        "⚡ <b>AnKo VPN</b>\n"
        "\n"
        f"<blockquote>{status}\n"
        f"📅 Доступ {until} · 📱 {device_count(user)}/{MAX_DEVICES} устройств\n"
        f"📊 Трафик: <b>{used}</b></blockquote>\n"
        "\n"
        "🇷🇺 Россия — через Москву\n"
        "🌍 Остальной мир — быстрый зарубежный выход\n"
        "\n"
        "<i>Нажмите «Открыть приложение» — там всё управление в одном месте.</i>"
    )


def home_keyboard(user: User | None = None) -> InlineKeyboardMarkup:
    rows = []
    if user is not None:
        rows.append([InlineKeyboardButton(text="🌐 Открыть приложение", web_app=WebAppInfo(url=_cabinet_url(user)))])
    if user is not None and not _is_active(user):
        rows.append([
            InlineKeyboardButton(text="💳 Продлить подписку", callback_data="menu_subscription"),
            InlineKeyboardButton(text="⚙️ Управление", callback_data="hub_more"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="🚀 Подключить VPN", callback_data="menu_connect"),
            InlineKeyboardButton(text="⚙️ Управление", callback_data="hub_more"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def hub_more_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Устройства", callback_data="hub_devices"),
         InlineKeyboardButton(text="🎛 Маршрутизация", callback_data="hub_routing")],
        [InlineKeyboardButton(text="👤 Профиль", callback_data="menu_profile"),
         InlineKeyboardButton(text="💳 Подписка", callback_data="menu_subscription")],
        [InlineKeyboardButton(text="📡 Статус", callback_data="menu_status"),
         InlineKeyboardButton(text="🆘 Помощь", callback_data="menu_help")],
        [InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="menu_referral"),
         InlineKeyboardButton(text="📖 Инструкция", url="https://neurosmmai.ru/setup")],
        [InlineKeyboardButton(text="🏠 В главное меню", callback_data="hub_home")],
    ])


async def ensure_menu_button(user: User) -> None:
    """Give the user a persistent Telegram menu button that opens the cabinet Web App."""
    try:
        from aiogram.types import MenuButtonWebApp
        from app.bot.core import bot
        await bot.set_chat_menu_button(
            chat_id=user.telegram_id,
            menu_button=MenuButtonWebApp(text="AnKo VPN", web_app=WebAppInfo(url=_cabinet_url(user))),
        )
    except Exception:
        logger.debug("Unable to set chat menu button", exc_info=True)


def devices_text_keyboard(user: User) -> tuple[str, InlineKeyboardMarkup]:
    devices = extra_devices(user)
    total = 1 + len(devices)
    bindings = dict(getattr(user, 'device_bindings', None) or {})
    def mark(uuid_value):
        return '✅ активировано' if bindings.get(str(uuid_value)) else '○ ожидает активации'
    text = (
        "📱 <b>Ваши устройства</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>{total} из {MAX_DEVICES}</b> слотов занято.\n\n"
        f"1. 🔑 Основное устройство · {mark(user.vless_uuid)}\n"
    )
    for i, d in enumerate(devices, start=2):
        text += f"{i}. {d.get('label', 'Устройство')} · {mark(d.get('uuid', ''))}\n"
    text += "\n<i>UUID привязывается к устройству при первом обновлении подписки. Сброс привязки — не чаще 1 раза в 7 дней.</i>"
    rows = []
    for d in devices:
        label = d.get("label", "Устройство").split(" ", 1)[-1]
        rows.append([
            InlineKeyboardButton(text=f"📋 Ссылка · {label}", copy_text={"text": _sub_url(str(d["uuid"]))}),
            InlineKeyboardButton(text="🗑", callback_data=f"hub_device_del:{d['uuid']}"),
        ])
    rows.append([InlineKeyboardButton(text="📋 Основное устройство", copy_text={"text": _sub_url(str(user.vless_uuid))})])
    if total < MAX_DEVICES:
        rows.append([InlineKeyboardButton(text="➕ Добавить устройство", callback_data="hub_device_add")])
    else:
        rows.append([InlineKeyboardButton(text="🔒 Лимит 3 устройства достигнут", callback_data="hub_device_full")])
    rows.append([InlineKeyboardButton(text="🔄 Сбросить привязку устройств", callback_data="hub_device_reset")])
    rows.append([InlineKeyboardButton(text="🏠 В меню", callback_data="hub_home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def add_device_label_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Телефон", callback_data="hub_device_add:phone")],
        [InlineKeyboardButton(text="💻 Ноутбук", callback_data="hub_device_add:laptop")],
        [InlineKeyboardButton(text="📺 ТВ / приставка", callback_data="hub_device_add:tv")],
        [InlineKeyboardButton(text="📟 Планшет", callback_data="hub_device_add:tablet")],
        [InlineKeyboardButton(text="📦 Другое устройство", callback_data="hub_device_add:other")],
        [InlineKeyboardButton(text="← Назад", callback_data="hub_devices")],
    ])


def routing_text_keyboard(user: User) -> tuple[str, InlineKeyboardMarkup]:
    prefs = dict(getattr(user, "route_prefs", None) or {})
    ads = prefs.get("ads_blocked", True)
    tor = prefs.get("torrents_blocked", True)
    ai = prefs.get("ai_proxy", True)
    text = (
        "🎛 <b>Маршрутизация</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "<b>Автоматически</b>\n"
        "🇷🇺 Российские сайты, банки и Госуслуги → <b>Москва</b>\n"
        "🌍 Остальной интернет → быстрый зарубежный выход\n\n"
        "Выберите, что включить. Изменения применяются сразу и действуют на <b>все ваши устройства</b>.\n\n"
        "Текущие настройки:"
    )
    kb = [
        [InlineKeyboardButton(text=f"{'🟢' if ads else '⚪'} Реклама: {'блокировать' if ads else 'не блокировать'}", callback_data="hub_route:ads_blocked")],
        [InlineKeyboardButton(text=f"{'🟢' if tor else '⚪'} Торренты: {'блокировать' if tor else 'разрешить'}", callback_data="hub_route:torrents_blocked")],
        [InlineKeyboardButton(text=f"{'🟢' if ai else '⚪'} AI-сервисы: {'через отдельный выход' if ai else 'через обычный маршрут'}", callback_data="hub_route:ai_proxy")],
        [InlineKeyboardButton(text="← Назад", callback_data="hub_home")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


@router.message(Command("app"))
async def app_command(message: Message, user_service) -> None:
    user = await user_service.get_by_telegram_id(message.from_user.id)
    if not user:
        await message.answer("Отправьте /start, чтобы создать профиль.")
        return
    await ensure_menu_button(user)
    await message.answer(home_text(user), parse_mode="HTML", reply_markup=home_keyboard(user))


@router.callback_query(F.data == "hub_home")
async def hub_home(callback: CallbackQuery, user_service) -> None:
    user = await user_service.get_by_telegram_id(callback.from_user.id)
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    await ensure_menu_button(user)
    await callback.message.edit_text(home_text(user), parse_mode="HTML", reply_markup=home_keyboard(user))
    await callback.answer()


@router.callback_query(F.data == "hub_more")
async def hub_more(callback: CallbackQuery) -> None:
    await callback.message.edit_text(
        "⚙️ <b>Управление</b>\n\nВыберите раздел — всё остальное осталось здесь, чтобы главный экран был чистым.",
        parse_mode="HTML", reply_markup=hub_more_keyboard()
    )
    await callback.answer()


@router.callback_query(F.data == "hub_devices")
async def hub_devices(callback: CallbackQuery, user_service) -> None:
    user = await user_service.get_by_telegram_id(callback.from_user.id)
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    text, kb = devices_text_keyboard(user)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "hub_device_full")
async def hub_device_full(callback: CallbackQuery) -> None:
    await callback.answer("Достигнут лимит 3 устройства. Удалите одно из списка, чтобы добавить новое.", show_alert=True)


@router.callback_query(F.data == "hub_device_reset")
async def hub_device_reset(callback: CallbackQuery, session) -> None:
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id).with_for_update())
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    if not (user.device_bindings or {}):
        await callback.answer("Привязок пока нет — устройства ещё не активировались.", show_alert=True)
        return
    wait = reset_cooldown_remaining(user.device_reset_at)
    if wait.total_seconds() > 0:
        days = (int(wait.total_seconds()) + 86399) // 86400
        await callback.answer(f"Сброс привязки доступен раз в 7 дней. Повторите через {days} дн.", show_alert=True)
        return
    user.device_bindings = {}
    user.device_reset_at = datetime.now(timezone.utc)
    await session.commit()
    text, kb = devices_text_keyboard(user)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer("Привязка сброшена. Следующее обновление подписки на каждом устройстве активирует его ключ заново.", show_alert=True)


@router.callback_query(F.data == "hub_device_add")
async def hub_device_add_menu(callback: CallbackQuery, user_service) -> None:
    user = await user_service.get_by_telegram_id(callback.from_user.id)
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    if device_count(user) >= MAX_DEVICES:
        await callback.answer("Лимит 3 устройства достигнут. Сначала удалите старое устройство.", show_alert=True)
        return
    await callback.message.edit_text(
        "➕ <b>Новое устройство</b>\n\nВыберите тип — для какого устройства создаём отдельный ключ:",
        parse_mode="HTML", reply_markup=add_device_label_keyboard()
    )
    await callback.answer()


@router.callback_query(F.data.startswith("hub_device_add:"))
async def hub_device_add_create(callback: CallbackQuery, session) -> None:
    kind = callback.data.split(":", 1)[1]
    if kind not in LABELS:
        await callback.answer("Неизвестный тип устройства", show_alert=True)
        return
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id).with_for_update())
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    devices = extra_devices(user)
    if 1 + len(devices) >= MAX_DEVICES:
        await callback.answer("Лимит 3 устройства достигнут. Сначала удалите старое устройство.", show_alert=True)
        return
    device = new_device(LABELS[kind])
    user.extra_devices = devices + [device]
    await session.commit()
    if any(v is False for v in (user.route_prefs or {}).values()):
        try:
            await rebuild_user_routing_rules(session)
        except Exception:
            logger.exception("Failed to refresh routing preferences after adding device")
    text = (
        "✅ <b>Устройство добавлено</b>\n\n"
        f"{device['label']} — отдельный ключ готов.\n\n"
        "Нажмите кнопку ниже, чтобы скопировать ссылку. На устройстве откройте приложение VPN → добавьте подписку → вставьте ссылку из буфера.\n\n"
        "<i>Сервер применит новый ключ в течение ~10 секунд.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Скопировать ссылку устройства", copy_text={"text": _sub_url(str(device["uuid"]))})],
        [InlineKeyboardButton(text="📱 Мои устройства", callback_data="hub_devices")],
        [InlineKeyboardButton(text="🏠 В меню", callback_data="hub_home")],
    ])
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer("Устройство добавлено ✅")


@router.callback_query(F.data.startswith("hub_device_del:"))
async def hub_device_delete(callback: CallbackQuery, session, user_service) -> None:
    device_uuid = callback.data.split(":", 1)[1]
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id).with_for_update())
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    devices = extra_devices(user)
    if not any(d.get("uuid") == device_uuid for d in devices):
        await callback.answer("Устройство уже удалено", show_alert=True)
        return
    user.extra_devices = [d for d in devices if d.get("uuid") != device_uuid]
    bindings = dict(user.device_bindings or {})
    bindings.pop(device_uuid, None)
    user.device_bindings = bindings
    await session.commit()
    if any(v is False for v in (user.route_prefs or {}).values()):
        try:
            await rebuild_user_routing_rules(session)
        except Exception:
            logger.exception("Failed to refresh routing preferences after removing device")
    text, kb = devices_text_keyboard(user)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer("Устройство удалено. Доступ будет отозван в течение ~10 секунд.")


@router.callback_query(F.data == "hub_routing")
async def hub_routing(callback: CallbackQuery, user_service) -> None:
    user = await user_service.get_by_telegram_id(callback.from_user.id)
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    text, kb = routing_text_keyboard(user)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("hub_route:"))
async def hub_route_toggle(callback: CallbackQuery, session) -> None:
    key = callback.data.split(":", 1)[1]
    if key not in ROUTE_BUTTONS:
        await callback.answer("Неизвестная настройка", show_alert=True)
        return
    await callback.answer("Применяю настройку…")
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id).with_for_update())
    if not user:
        return
    prefs = dict(user.route_prefs or {})
    new_value = not bool(prefs.get(key, True))
    old_prefs = dict(prefs)
    prefs[key] = new_value
    user.route_prefs = prefs
    await session.commit()
    try:
        await rebuild_user_routing_rules(session)
    except Exception:
        logger.exception("Failed to apply routing preference %s for user %s", key, user.telegram_id)
        user.route_prefs = old_prefs
        await session.commit()
        await callback.message.answer("Не удалось применить настройку. Попробуйте ещё раз чуть позже.")
        return
    text, kb = routing_text_keyboard(user)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass
