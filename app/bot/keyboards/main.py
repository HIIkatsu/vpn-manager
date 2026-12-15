from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

DOC_URL = "https://telegra.ph/Politika-konfidencialnosti-05-31-52"
SUPPORT_URL = "https://t.me/ankovpn_support_bot"

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚀 Подключить VPN")],
        [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="💳 Подписка")],
        [KeyboardButton(text="📖 Инструкция")],
    ],
    resize_keyboard=True,
    is_persistent=True
)

main_inline_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Подключить VPN", callback_data="menu_connect"),
         InlineKeyboardButton(text="📱 Устройства", callback_data="hub_devices")],
        [InlineKeyboardButton(text="👤 Профиль", callback_data="menu_profile"),
         InlineKeyboardButton(text="💳 Подписка", callback_data="menu_subscription")],
        [InlineKeyboardButton(text="🎛 Маршрутизация", callback_data="hub_routing"),
         InlineKeyboardButton(text="📡 Статус", callback_data="menu_status")],
        [InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="menu_referral"),
         InlineKeyboardButton(text="🆘 Помощь", callback_data="menu_help")],
        [InlineKeyboardButton(text="📖 Инструкция", url="https://neurosmmai.ru/setup"),
         InlineKeyboardButton(text="📜 Правила", url=DOC_URL)],
    ]
)

os_select_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="📱 Android", callback_data="os_android"),
            InlineKeyboardButton(text="🍎 iOS", callback_data="os_ios"),
        ],
        [
            InlineKeyboardButton(text="🪟 Windows", callback_data="os_windows"),
            InlineKeyboardButton(text="💻 macOS", callback_data="os_macos"),
        ],
        # Теперь эта кнопка вызывает отдельный хендлер, а не просто "назад"
        [InlineKeyboardButton(text="⏭ Пропустить / В главное меню", callback_data="skip_os_select")],
    ]
)
