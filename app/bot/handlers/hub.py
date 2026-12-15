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

USER_EMOJI_ID = '6016837680879374460'
AI_EMOJI_ID = '5172522439917175584'

LABELS = {
    "phone": "Телефон",
    "laptop": "Ноутбук",
    "tv": "ТВ / приставка",
    "tablet": "Планшет",
    "other": "Другое устройство",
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
        status = "Подписка активна"
        dot = "🟢"
    elif user.is_active:
        status = "Срок подписки истёк"
        dot = "🟡"
    else:
        status = "Подписка не активна"
        dot = "⚪"
    until = f"до <b>{user.sub_end_date.strftime('%d.%m.%Y')}</b>" if user.sub_end_date else "<b>без ограничения срока</b>"
    used = format_bytes(int(user.traffic_total_bytes or 0))
    return (
        "⚡ <b>AnKo VPN</b>\n"
        "<blockquote>"
        f"{dot} <b>{status}</b>\n"
        f"📅 Доступ {until}\n"
        f"📱 Устройства {device_count(user)}/{MAX_DEVICES}  ·  📊 Трафик {used}"
        "</blockquote>\n"
        "🇷🇺 Российские сервисы — через Москву\n"
        "🌍 Остальной интернет — через быстрый зарубежный выход\n\n"
        "<i>Управление подпиской и устройствами — в приложении.</i>"
    )


def home_keyboard(user: User | None = None) -> InlineKeyboardMarkup:
    rows = []
    if user is not None:
        app_button = InlineKeyboardButton(
            text="🌐 Открыть приложение", web_app=WebAppInfo(url=_cabinet_url(user)), style="primary"
        )
        if _is_active(user):
            rows.append([app_button, InlineKeyboardButton(text="🚀 Подключить", callback_data="menu_connect", style="success")])
        else:
            rows.append([app_button, InlineKeyboardButton(text="💳 Продлить", callback_data="menu_subscription", style="success")])
        rows.append([
            InlineKeyboardButton(text="📱 Устройства", callback_data="hub_devices"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="hub_more"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def hub_more_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛 Маршрутизация", callback_data="hub_routing"),
         InlineKeyboardButton(text="💳 Подписка", callback_data="menu_subscription")],
        [InlineKeyboardButton(text="Профиль", callback_data="menu_profile", icon_custom_emoji_id=USER_EMOJI_ID),
         InlineKeyboardButton(text="📡 Статус", callback_data="menu_status")],
        [InlineKeyboardButton(text="🆘 Помощь", callback_data="menu_help"),
         InlineKeyboardButton(text="📖 Инструкция", url="https://neurosmmai.ru/setup")],
        [InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="menu_referral"),
         InlineKeyboardButton(text="← Назад", callback_data="hub_home")],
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
        return '✅ активирован' if bindings.get(str(uuid_value)) else '⏳ ожидает активации'

    text = (
        "📱 <b>Устройства</b>\n"
        f"<blockquote>{total} из {MAX_DEVICES} · привязка ключей</blockquote>\n"
        f"1. 🔑 Основной ключ — {mark(user.vless_uuid)}\n"
    )
    for i, d in enumerate(devices, start=2):
        text += f"{i}. {d.get('label', 'Устройство')} — {mark(d.get('uuid', ''))}\n"
    text += "\nПри первом обновлении подписки ключ привязывается к устройству. Сброс — не чаще 1 раза в 7 дней."

    rows = []
    primary = InlineKeyboardButton(text="🔑 Основной ключ", copy_text={"text": _sub_url(str(user.vless_uuid))})
    if total < MAX_DEVICES:
        rows.append([primary, InlineKeyboardButton(text="➕ Добавить", callback_data="hub_device_add", style="success")])
    else:
        rows.append([primary, InlineKeyboardButton(text="🔒 Лимит 3/3", callback_data="hub_device_full")])
    for d in devices:
        label = d.get("label", "Устройство").split(" ", 1)[-1]
        rows.append([
            InlineKeyboardButton(text=f"📋 Ключ · {label}", copy_text={"text": _sub_url(str(d["uuid"]))}),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"hub_device_del:{d['uuid']}", style="danger"),
        ])
    rows.append([
        InlineKeyboardButton(text="♻️ Сбросить привязку", callback_data="hub_device_reset"),
        InlineKeyboardButton(text="← В меню", callback_data="hub_home"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def add_device_label_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Телефон", callback_data="hub_device_add:phone"),
         InlineKeyboardButton(text="💻 Ноутбук", callback_data="hub_device_add:laptop")],
        [InlineKeyboardButton(text="📟 Планшет", callback_data="hub_device_add:tablet"),
         InlineKeyboardButton(text="📺 ТВ / приставка", callback_data="hub_device_add:tv")],
        [InlineKeyboardButton(text="📦 Другое", callback_data="hub_device_add:other"),
         InlineKeyboardButton(text="← Назад", callback_data="hub_devices")],
    ])


def routing_text_keyboard(user: User) -> tuple[str, InlineKeyboardMarkup]:
    prefs = dict(getattr(user, "route_prefs", None) or {})
    ads = prefs.get("ads_blocked", True)
    tor = prefs.get("torrents_blocked", True)
    ai = prefs.get("ai_proxy", True)
    text = (
        "🎛 <b>Маршрутизация</b>\n"
        "<blockquote>🇷🇺 Российские сайты → Москва\n"
        "🌍 Остальной интернет → зарубежный выход</blockquote>\n"
        "Переключатели действуют на все устройства и применяются сразу.\n\n"
        "<b>Текущие настройки</b>"
    )
    ads_label = "🛡 Реклама: блок" if ads else "🛡 Реклама: пропуск"
    tor_label = "🌊 Торренты: блок" if tor else "🌊 Торренты: вкл"
    ai_label = "AI: отдельный" if ai else "AI: обычный"
    kb = [
        [InlineKeyboardButton(text=ads_label, callback_data="hub_route:ads_blocked", style="success" if ads else None),
         InlineKeyboardButton(text=tor_label, callback_data="hub_route:torrents_blocked", style="success" if tor else None)],
        [InlineKeyboardButton(text=ai_label, callback_data="hub_route:ai_proxy", style="success" if ai else None, icon_custom_emoji_id=AI_EMOJI_ID),
         InlineKeyboardButton(text="← Назад", callback_data="hub_more")],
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
        "⚙️ <b>Настройки</b>\n\nВыберите раздел.",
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
