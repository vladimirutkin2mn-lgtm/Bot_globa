"""Inline keyboard factories."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import texts
from app.bot.pricing import product_choice_label
from app.bot.reading_offer import AFTER_PAYMENT, USE_SESSION
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.domain.daily_horoscope import DailyHoroscopeMode, daily_horoscope_enabled
from app.domain.products import READING_PURCHASE_CODES, ProductCode, format_user_price
from app.domain.reading_checkout_resume import parse_reading_resume_callback
from app.providers.payments.base import BillingMarket


def onboarding_intro_keyboard() -> InlineKeyboardMarkup:
    """Show useful choices immediately; consent remains just-in-time inside personal flows."""

    return main_menu_keyboard()


def consent_keyboard(destination: str | None = None) -> InlineKeyboardMarkup:
    callback = "onboarding:consent"
    privacy_callback = "menu:privacy"
    back_callback = "menu:home"
    back_label = "← Назад в меню"
    if destination is not None:
        callback = f"{callback}:{destination}"
        privacy_callback = f"privacy:details:{destination}"
        # Reopening menu:psy here would just ask for the same consent again.
        if destination != "psy":
            back_callback = f"menu:{destination}"
            back_label = "← Назад"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Принять и продолжить", callback_data=callback)],
            [InlineKeyboardButton(text="Подробнее", callback_data=privacy_callback)],
            [InlineKeyboardButton(text=back_label, callback_data=back_callback)],
        ]
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Let the user either trust Numa's choice or ask for a specific practice."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✨ Рассказать Numa", callback_data="oracle:auto")],
            [
                InlineKeyboardButton(text="🔮 Таро", callback_data="oracle:tarot"),
                InlineKeyboardButton(text="💞 Любовный оракул", callback_data="oracle:love"),
            ],
            [
                InlineKeyboardButton(text="🌙 Внутренний разбор", callback_data="menu:psy"),
                InlineKeyboardButton(text="🪐 Астрология", callback_data="oracle:astro"),
            ],
            [
                InlineKeyboardButton(text="☀️ Гороскоп на сегодня", callback_data="menu:daily"),
                InlineKeyboardButton(text="📚 Мои разборы", callback_data="menu:readings"),
            ],
            [InlineKeyboardButton(text="⋯ Ещё", callback_data="menu:more")],
        ]
    )


def more_menu_keyboard() -> InlineKeyboardMarkup:
    """Keep utility navigation separate from reading mechanics."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧠 Память", callback_data="menu:memory")],
            [InlineKeyboardButton(text=texts.BALANCE, callback_data="menu:balance")],
            [InlineKeyboardButton(text=texts.PRIVACY, callback_data="menu:privacy")],
            [InlineKeyboardButton(text="← Назад в меню", callback_data="menu:home")],
        ]
    )


def readings_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔮 Таролог", callback_data="tarot:history")],
            [InlineKeyboardButton(text="💞 Любовный оракул", callback_data="love:history")],
            [InlineKeyboardButton(text="🌙 Внутренний разбор", callback_data="psy:history")],
            [InlineKeyboardButton(text="🪐 Астролог", callback_data="astro:history")],
            [InlineKeyboardButton(text="← Назад в меню", callback_data="menu:home")],
        ]
    )


def daily_horoscope_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✨ Что сегодня важно именно для меня?",
                    callback_data="daily:personal",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔮 Задать вопрос о сегодняшнем дне",
                    callback_data="tarot:topic:general_forecast",
                )
            ],
            [InlineKeyboardButton(text="Настройки", callback_data="daily:settings")],
            [InlineKeyboardButton(text="← Назад в меню", callback_data="menu:home")],
        ]
    )


def daily_feedback_keyboard(forecast_date: str) -> InlineKeyboardMarkup:
    """Collect one low-friction usefulness signal for a specific forecast date."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Да, пригодился",
                    callback_data=f"daily:feedback:useful:{forecast_date}",
                ),
                InlineKeyboardButton(
                    text="Нет, не пригодился",
                    callback_data=f"daily:feedback:not_useful:{forecast_date}",
                ),
            ]
        ]
    )


def daily_settings_keyboard(
    current: DailyHoroscopeMode | None = None, *, consent_required: bool = False
) -> InlineKeyboardMarkup:
    """Offer one delivery switch plus the user's local-time and feedback settings."""

    enabled = daily_horoscope_enabled(current or DailyHoroscopeMode.MORNING)
    toggle_mode = DailyHoroscopeMode.DISABLED if enabled else DailyHoroscopeMode.MORNING
    toggle_label = "Отключить ежедневный гороскоп" if enabled else "Включить ежедневный гороскоп"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=toggle_label,
                    callback_data=f"daily:set:{toggle_mode.value}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Изменить часовой пояс",
                    callback_data="daily:timezone",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🌙 Вечерний вопрос о прогнозе",
                    callback_data="daily:feedback-settings",
                )
            ],
            [InlineKeyboardButton(text="← Назад к гороскопу", callback_data="menu:daily")],
        ]
    )
    if consent_required:
        keyboard.inline_keyboard.insert(
            0, [InlineKeyboardButton(text="Открыть условия", callback_data="daily:terms")]
        )
    return keyboard


def daily_feedback_settings_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    """Offer an explicit opt-in/out for the optional evening usefulness prompt."""

    action = "off" if enabled else "on"
    label = "Отключить вечерний вопрос" if enabled else "Включить вечерний вопрос"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"daily:feedback-setting:{action}",
                )
            ],
            [InlineKeyboardButton(text="← Назад к настройкам", callback_data="daily:settings")],
        ]
    )


def daily_timezone_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="← Назад к настройкам", callback_data="daily:settings")]
        ]
    )


def privacy_keyboard(destination: str | None = None) -> InlineKeyboardMarkup:
    return_callback = "privacy:menu" if destination is None else f"privacy:back:{destination}"
    return_label = "← Назад в меню" if destination is None else "← Назад к согласию"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Удалить аккаунт", callback_data="privacy:delete_all")],
            [InlineKeyboardButton(text=return_label, callback_data=return_callback)],
        ]
    )


def privacy_confirmation_keyboard(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Да, удалить безвозвратно", callback_data=action)],
            [InlineKeyboardButton(text="← Назад", callback_data="privacy:cancel")],
        ]
    )


def _reading_picker() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="Выбрать разбор", callback_data="menu:readings")


def products_keyboard(
    catalog: BillingCatalog,
    settings: Settings,
    *,
    resume_callback: str | None = None,
    has_subscription: bool = False,
    choose_reading: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if choose_reading and resume_callback is None:
        rows.append([_reading_picker()])
    if has_subscription:
        rows.append(
            [InlineKeyboardButton(text="Моя подписка", callback_data="subscription:refresh")]
        )
    direct_unlock = resume_callback is not None
    for code in READING_PURCHASE_CODES:
        if code is ProductCode.SUBSCRIPTION_MONTHLY and (
            has_subscription or not settings.subscriptions_enabled
        ):
            continue
        rows.append(
            [
                InlineKeyboardButton(
                    text=product_choice_label(
                        catalog,
                        code,
                        settings,
                        direct_unlock=direct_unlock and code is ProductCode.READING_SINGLE,
                    ),
                    callback_data=f"credits:buy:{code.value}",
                )
            ]
        )
    if resume_callback is not None:
        rows.insert(
            0 if choose_reading else len(rows),
            [InlineKeyboardButton(text=AFTER_PAYMENT, callback_data=resume_callback)],
        )
    else:
        rows.append([InlineKeyboardButton(text="Обновить доступ", callback_data="credits:refresh")])
    rows.append([InlineKeyboardButton(text="← Назад в меню", callback_data="report:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reading_resume_callback(keyboard: InlineKeyboardMarkup | None) -> str | None:
    """Recover the concrete reading a paywall was opened for, without exposing it in checkout."""

    if keyboard is None:
        return None
    for row in keyboard.inline_keyboard:
        for button in row:
            callback = button.callback_data
            target = parse_reading_resume_callback(callback)
            if target is not None:
                return target.callback_data
    return None


def payment_success_keyboard(resume_callback: str | None = None) -> InlineKeyboardMarkup:
    """Return a buyer to the thing they paid to unlock before offering generic navigation."""

    rows: list[list[InlineKeyboardButton]] = []
    target = parse_reading_resume_callback(resume_callback)
    if target is not None:
        rows.append([InlineKeyboardButton(text=USE_SESSION, callback_data=target.callback_data)])
    elif resume_callback is None:
        rows.append([_reading_picker()])
    rows.append([InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _checkout_callback(action: str, token: str | None) -> str:
    return f"{action}:{token}" if token else action


def payment_methods_back_button(
    product_code: str, token: str | None = None
) -> InlineKeyboardButton:
    """Return from a provider-specific step to the methods for the same purchase."""

    return InlineKeyboardButton(
        text="← Назад к способам оплаты",
        callback_data=_checkout_callback(f"credits:buy:{product_code}", token),
    )


def checkout_keyboard(
    url: str, product_code: str, token: str | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть оплату", url=url)],
            [InlineKeyboardButton(text="Обновить доступ", callback_data="credits:refresh")],
            [payment_methods_back_button(product_code, token)],
        ]
    )


def payment_market_keyboard(
    product_code: str,
    *,
    catalog: BillingCatalog,
    settings: Settings,
    recurring: bool = False,
    token: str | None = None,
) -> InlineKeyboardMarkup:
    """Offer only the routes that can actually complete this purchase."""

    rows: list[list[InlineKeyboardButton]] = []
    if not settings.permits_new_checkout():
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="← Назад к пакетам", callback_data="menu:balance")]
            ]
        )
    if settings.telegram_stars_enabled:
        stars = catalog.resolve_product_offer(product_code, BillingMarket.TELEGRAM, "XTR")
        if stars.amount_minor > 0:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"Telegram Stars · {stars.amount_minor} ⭐",
                        callback_data=_checkout_callback(f"credits:stars:{product_code}", token),
                    )
                ]
            )
    card_token = None if recurring else token
    if settings.yookassa_enabled and (not recurring or settings.yookassa_recurring_enabled):
        ru = catalog.resolve_product_offer(product_code, BillingMarket.RU, "RUB")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Россия · {format_user_price(ru.amount_minor, ru.currency)}",
                    callback_data=_checkout_callback(
                        f"credits:offer:{product_code}:RU:RUB", card_token
                    ),
                )
            ]
        )
    if settings.stripe_enabled:
        for currency in ("EUR", "USD"):
            offer = catalog.resolve_product_offer(
                product_code, BillingMarket.INTERNATIONAL, currency
            )
            price = format_user_price(offer.amount_minor, offer.currency)
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"Stripe · {price}",
                        callback_data=_checkout_callback(
                            f"credits:offer:{product_code}:INTERNATIONAL:{currency}", card_token
                        ),
                    )
                ]
            )
    rows.append([InlineKeyboardButton(text="← Назад к пакетам", callback_data="menu:balance")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def has_payment_routes(keyboard: InlineKeyboardMarkup) -> bool:
    """Report whether a market keyboard opens a checkout rather than only going back."""

    return any(
        button.callback_data is not None
        and button.callback_data.startswith(("credits:offer:", "credits:stars:"))
        for row in keyboard.inline_keyboard
        for button in row
    )


def receipt_contact_keyboard(product_code: str, token: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [payment_methods_back_button(product_code, token)],
            [InlineKeyboardButton(text="Отменить покупку", callback_data="credits:receipt:cancel")],
        ]
    )


def checkout_creating_keyboard(product_code: str, token: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Обновить статус",
                    callback_data=_checkout_callback(f"credits:buy:{product_code}", token),
                )
            ],
            [payment_methods_back_button(product_code, token)],
        ]
    )


def checkout_unavailable_keyboard(
    product_code: str,
    market: str,
    currency: str,
    token: str | None = None,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Повторить",
                    callback_data=_checkout_callback(
                        f"credits:offer:{product_code}:{market}:{currency}", token
                    ),
                )
            ],
            [payment_methods_back_button(product_code, token)],
            [InlineKeyboardButton(text="← Назад к пакетам", callback_data="menu:balance")],
        ]
    )


def back_to_balance_keyboard() -> InlineKeyboardMarkup:
    """A dead end needs one way forward: back to the current prices and routes."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="← Назад к оплате", callback_data="menu:balance")],
        ]
    )
