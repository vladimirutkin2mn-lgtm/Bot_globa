"""The session terms travel with the explicit spend choice, including recovery paths."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, InlineKeyboardMarkup, Message, SuccessfulPayment, User

from app.bot import (
    core_handlers,
    keyboards,
    payment_status_handlers,
    reading_refund_retry,
    reading_story_checkout_handlers,
    subscription_handlers,
    telegram_stars_handlers,
    texts,
)
from app.bot.purchase_notifier import TelegramBuyerNotifier
from app.bot.reading_offer import AFTER_PAYMENT, USE_SESSION
from app.bot.states import PaymentStates
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.domain.reading_checkout_resume import ReadingCheckoutTarget
from app.services.monetized_reading import MonetizedReadingResult
from app.services.monetized_reading import MonetizedReadingStatus as Status
from app.services.telegram_stars_service import TelegramStarsCompletion, stars_payload

_TARGET = ReadingCheckoutTarget(UUID(int=1), "tarot_reader", UUID(int=2))
_RESUME = _TARGET.callback_data


def _assert_terms(text: str) -> None:
    assert text.count("до 3 уточняющих вопросов") == 1
    assert text.count("24 часов с первого открытия полного разбора") == 1


def _assert_offer(
    text: str, markup: InlineKeyboardMarkup, label: str, callback: str | None
) -> None:
    buttons = [b for row in markup.inline_keyboard for b in row if b.text == label]
    if callback is None:
        assert not buttons
        assert "уточняющих вопросов" not in text
        return
    assert [b.callback_data for b in buttons] == [callback]
    _assert_terms(text)


def test_paywall_keeps_price_and_explains_when_the_window_starts() -> None:
    text = texts.PAYWALL.format(price="99 ₽ / 40 ⭐")
    assert "99 ₽ / 40 ⭐" in text
    _assert_terms(text)


async def test_old_price_after_topup_still_needs_a_separate_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = AsyncMock()
    monkeypatch.setattr(reading_story_checkout_handlers, "show_screen", screen)
    service = AsyncMock()
    service.unlock_full.return_value = MonetizedReadingResult(Status.CONFIRMATION_REQUIRED)
    user_id = uuid4()
    await reading_story_checkout_handlers._open(
        MagicMock(), AsyncMock(), _TARGET, user_id, service, None, check_only=True
    )
    service.unlock_full.assert_awaited_once_with(_TARGET.reading_id, user_id, allow_new_spend=False)
    (call,) = screen.await_args_list
    assert "Пока ничего не списано" in call.args[2]
    _assert_offer(call.args[2], call.kwargs["reply_markup"], USE_SESSION, _RESUME)


@pytest.mark.parametrize(
    "status", [Status.TECHNICAL_FAILURE_REFUNDED, Status.TECHNICAL_FAILURE_ALREADY_REFUNDED]
)
async def test_refunded_retry_describes_new_session(
    monkeypatch: pytest.MonkeyPatch, status: Status
) -> None:
    screen, state = AsyncMock(), AsyncMock()
    monkeypatch.setattr(reading_refund_retry, "show_screen", screen)
    result = MonetizedReadingResult(status, retry_after_refund=uuid4())
    assert await reading_refund_retry.offer_retry(
        MagicMock(), state, result, _TARGET, MagicMock(price_credits=1)
    )
    token = state.set_data.await_args.args[0]["refund_retry"]
    assert token.startswith(reading_refund_retry.RETRY_PREFIX)
    (call,) = screen.await_args_list
    _assert_offer(call.args[2], call.kwargs["reply_markup"], USE_SESSION, token)


@pytest.mark.parametrize("resume", [_RESUME, None, "menu:home"])
async def test_hosted_purchase_notice_matches_its_button(resume: str | None) -> None:
    bot = AsyncMock()
    await TelegramBuyerNotifier(bot).notify_purchase(1, 2, resume)
    (call,) = bot.send_message.await_args_list
    assert call.args[1].startswith(texts.PURCHASE_RECEIVED.format(readings=2))
    expected = _RESUME if resume == _RESUME else None
    _assert_offer(call.args[1], call.kwargs["reply_markup"], USE_SESSION, expected)


def _assert_picker(markup: InlineKeyboardMarkup) -> None:
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert ("Выбрать разбор", "menu:readings") in [(b.text, b.callback_data) for b in buttons]
    assert not any(":unlock:" in (b.callback_data or "") for b in buttons)


_ORDER = UUID(int=10)
_OTHER = ReadingCheckoutTarget(_TARGET.reading_id, "tarot_reader", UUID(int=3)).callback_data


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> FSMContext:
    for module in (core_handlers, subscription_handlers, telegram_stars_handlers):
        monkeypatch.setattr(module, "show_screen", AsyncMock())
        monkeypatch.setattr(module, "ensure_consent", AsyncMock(return_value=True))
    return FSMContext(MemoryStorage(), StorageKey(bot_id=5, chat_id=1, user_id=1))


def _button(markup: InlineKeyboardMarkup, prefix: str) -> str:
    return next(
        b.callback_data
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data and b.callback_data.startswith(prefix)
    )


async def _methods(
    state: FSMContext,
    settings: Settings,
    resume: str | None,
    product: str = "reading_single",
    back: InlineKeyboardMarkup | None = None,
) -> InlineKeyboardMarkup:
    settings = settings.model_copy(
        update={
            "billing_enabled": True,
            "stripe_enabled": True,
            "yookassa_enabled": True,
            "subscriptions_enabled": True,
            "telegram_stars_enabled": True,
            "telegram_stars_amount_reading_single": 40,
            "telegram_stars_amount_reading_pack_5": 200,
            "telegram_stars_amount_subscription_monthly": 280,
        }
    )
    catalog = BillingCatalog(settings)
    callback, onboarding = AsyncMock(), AsyncMock()
    callback.from_user = User(id=1, first_name="Test", is_bot=False)
    callback.data = _button(back, "credits:buy:") if back else f"credits:buy:{product}"
    callback.message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        reply_markup=back or keyboards.products_keyboard(catalog, settings, resume_callback=resume),
    )
    onboarding.current_user.return_value = SimpleNamespace(id=uuid4())
    subscription = product == "subscription_monthly"
    if subscription:
        await subscription_handlers.choose_subscription_market(
            callback, state, onboarding, None, catalog, settings, 30
        )
    else:
        await core_handlers.buy_credits(callback, state, onboarding, None, catalog, settings, 30)
    module = subscription_handlers if subscription else core_handlers
    screen = cast("AsyncMock", vars(module)["show_screen"])
    markup = screen.await_args_list[-1].kwargs["reply_markup"]
    for row in markup.inline_keyboard:
        for button in row:
            assert len((button.callback_data or "").encode()) <= 64
    return cast("InlineKeyboardMarkup", markup)


async def _invoice(
    state: FSMContext,
    settings: Settings,
    resume: str | None,
    *,
    product: str = "reading_single",
    order: UUID = _ORDER,
    reused: bool = False,
    methods: InlineKeyboardMarkup | None = None,
    legacy: bool = False,
) -> InlineKeyboardMarkup:
    methods = methods or await _methods(state, settings, resume, product)
    subscription = product == "subscription_monthly"
    callback, onboarding, bot, stars = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    callback.message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        reply_markup=methods,
    )
    callback.from_user = User(id=1, first_name="Test", is_bot=False)
    callback.data = f"credits:stars:{product}" if legacy else _button(methods, "credits:stars:")
    onboarding.current_user.return_value = SimpleNamespace(id=uuid4())
    stars.create_invoice.return_value = SimpleNamespace(
        order_id=order,
        payload=stars_payload(order),
        title="Сеанс",
        price_label="Сеанс",
        amount=40,
        subscription_period=2592000 if subscription else None,
        reused=reused,
    )
    bot.create_invoice_link.return_value = "https://example.test/invoice"
    await telegram_stars_handlers.create_stars_invoice(callback, state, bot, onboarding, stars, 30)
    stars.create_invoice.assert_awaited_once_with(onboarding.current_user.return_value.id, product)
    screen = cast("AsyncMock", vars(telegram_stars_handlers)["show_screen"])
    return cast("InlineKeyboardMarkup", screen.await_args_list[-1].kwargs["reply_markup"])


async def _receipt(
    monkeypatch: pytest.MonkeyPatch,
    state: FSMContext,
    expected: str | None,
    *,
    order: UUID = _ORDER,
    subscription: bool = False,
    renewal: bool = False,
    replay: bool = False,
) -> None:
    screen, stars = AsyncMock(), AsyncMock()
    monkeypatch.setattr(telegram_stars_handlers, "show_screen", screen)
    stars.complete_successful.return_value = TelegramStarsCompletion(
        "already_completed" if replay else "completed", order, 1, subscription
    )
    message = Message(
        message_id=2,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Test", is_bot=False),
        successful_payment=SuccessfulPayment(
            currency="XTR",
            total_amount=40,
            invoice_payload=stars_payload(order),
            telegram_payment_charge_id="test",
            provider_payment_charge_id="",
            is_recurring=True if subscription else None,
            is_first_recurring=True if subscription and not renewal else None,
        ),
    )
    credits = AsyncMock()
    await telegram_stars_handlers.complete_stars_payment(
        message, state, AsyncMock(), stars, credits
    )
    stars.complete_successful.assert_awaited_once()
    assert not credits.mock_calls
    (call,) = screen.await_args_list
    assert call.args[2].startswith("Подписка активна." if subscription else "Оплата подтверждена.")
    markup = call.kwargs["reply_markup"]
    assert markup.inline_keyboard[-1][0].callback_data == "menu:home"
    _assert_offer(call.args[2], markup, USE_SESSION, expected)
    if expected is None:
        _assert_picker(markup)


async def test_stars_preserves_target_on_back_reuse_and_replay(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, settings: Settings
) -> None:
    first = await _invoice(state, settings, _RESUME)
    methods = await _methods(state, settings, None, back=first)
    await _invoice(state, settings, None, reused=True, methods=methods)
    await _receipt(monkeypatch, state, _RESUME)
    await _receipt(monkeypatch, state, _RESUME, replay=True)
    await state.update_data(payment_resume_callback=_OTHER)
    await _receipt(monkeypatch, state, None, replay=True)
    await state.clear()
    await _receipt(monkeypatch, state, None, replay=True)


@pytest.mark.parametrize("product", ["reading_single", "subscription_monthly"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_old_stars_method_does_not_bind_a_new_invoice_to_the_latest_story(
    monkeypatch: pytest.MonkeyPatch,
    state: FSMContext,
    settings: Settings,
    product: str,
    legacy: bool,
) -> None:
    first = await _methods(state, settings, _RESUME, product)
    await _methods(state, settings, _OTHER, product)
    await _invoice(state, settings, None, product=product, methods=first, legacy=legacy)
    await _receipt(monkeypatch, state, None, subscription=product == "subscription_monthly")


async def test_old_stars_method_cannot_inherit_a_reused_invoice(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, settings: Settings
) -> None:
    first = await _methods(state, settings, _RESUME)
    await _invoice(state, settings, _OTHER)
    await _invoice(state, settings, None, methods=first, reused=True)
    await _receipt(monkeypatch, state, None)


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("source", ["current", "old", "legacy"])
async def test_card_target_belongs_to_selected_method_screen(
    state: FSMContext, settings: Settings, receipt: bool, source: str
) -> None:
    first = await _methods(state, settings, _RESUME)
    current = await _methods(state, settings, _OTHER)
    prefix = (
        "credits:offer:reading_single:RU:RUB"
        if receipt
        else "credits:offer:reading_single:INTERNATIONAL:EUR"
    )
    markup = first if source == "old" else current
    callback, onboarding, checkout = AsyncMock(), AsyncMock(), AsyncMock()
    callback.from_user = User(id=1, first_name="Test", is_bot=False)
    callback.message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        reply_markup=markup,
    )
    callback.data = prefix if source == "legacy" else _button(markup, prefix)
    onboarding.current_user.return_value = SimpleNamespace(id=uuid4())
    checkout.create_one_time_checkout.return_value = SimpleNamespace(url="https://example.test/pay")
    await core_handlers.create_production_checkout(
        callback,
        state,
        onboarding,
        checkout,
        settings.model_copy(update={"yookassa_receipts_required": receipt}),
        30,
    )
    if receipt:
        contact = callback.message.model_copy(
            update={"from_user": callback.from_user, "text": "buyer@example.com"}
        )
        await core_handlers.receive_receipt_contact(contact, state, onboarding, checkout, 30)
    (call,) = checkout.create_one_time_checkout.await_args_list
    target = call.kwargs["reading_target"]
    if source == "current":
        assert target.callback_data == _OTHER
    else:
        assert target is None


@pytest.mark.parametrize("same_product", [True, False])
async def test_stars_never_switches_to_another_story_when_paying_an_older_invoice(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, settings: Settings, same_product: bool
) -> None:
    await _invoice(state, settings, _RESUME)
    if same_product:
        await _invoice(state, settings, _OTHER, reused=True)
    else:
        await _invoice(state, settings, _OTHER, product="reading_pack_5", order=UUID(int=11))
    await _receipt(monkeypatch, state, None)
    if not same_product:
        await _receipt(monkeypatch, state, _OTHER, order=UUID(int=11))


@pytest.mark.parametrize("product", ["reading_pack_5", "subscription_monthly"])
async def test_plain_catalog_does_not_inherit_an_older_target(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, settings: Settings, product: str
) -> None:
    await _invoice(state, settings, _RESUME)
    await state.set_state(PaymentStates.waiting_for_receipt_contact)
    await state.update_data(market="RU", currency="RUB", receipt_token="old")
    await _invoice(state, settings, None, product=product, order=UUID(int=11))
    assert await state.get_state() is None
    assert not {"market", "currency", "receipt_token"}.intersection(await state.get_data())
    await _receipt(
        monkeypatch, state, None, order=UUID(int=11), subscription=product == "subscription_monthly"
    )


async def test_subscription_renewal_has_no_direct_spend(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, settings: Settings
) -> None:
    await _invoice(state, settings, _RESUME, product="subscription_monthly")
    await _receipt(monkeypatch, state, _RESUME, subscription=True)
    await _receipt(monkeypatch, state, None, subscription=True, renewal=True)


@pytest.mark.parametrize("resume", [_RESUME, None, "tarot:unlock:invalid"])
async def test_stars_does_not_trust_a_loose_or_malformed_target(
    monkeypatch: pytest.MonkeyPatch, state: FSMContext, resume: str | None
) -> None:
    await state.update_data(payment_resume_callback=resume)
    await _receipt(monkeypatch, state, None)


@pytest.mark.parametrize(
    ("bound", "outcome", "order", "sessions", "expected"),
    [
        (False, None, _ORDER, 1, None),
        (False, "completed", _ORDER, 1, None),
        (True, None, _ORDER, 1, None),
        (True, "pending", _ORDER, 1, None),
        (True, "completed", UUID(int=11), 1, None),
        (True, "completed", _ORDER, 0, None),
        (True, "completed", _ORDER, 1, _RESUME),
    ],
)
async def test_balance_refresh_matches_its_button(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    state: FSMContext,
    bound: bool,
    outcome: str | None,
    order: UUID,
    sessions: int,
    expected: str | None,
) -> None:
    if bound:
        await _invoice(state, settings, _RESUME)
    else:
        await state.update_data(payment_resume_callback=_RESUME)
    module = payment_status_handlers if outcome else core_handlers
    screen, callback = AsyncMock(), AsyncMock()
    monkeypatch.setattr(module, "show_screen", screen)
    monkeypatch.setattr(module, "ensure_consent", AsyncMock(return_value=True))
    callback.message = MagicMock(spec=Message)
    callback.data = "credits:refresh"
    callback.from_user = User(id=1, first_name="Test", is_bot=False)
    credits, onboarding = AsyncMock(), AsyncMock()
    credits.balance.return_value = sessions * settings.reading_full_price_credits
    onboarding.current_user.return_value = SimpleNamespace(id=uuid4())
    args = callback, state, onboarding, credits, BillingCatalog(settings), settings
    if outcome:
        status = AsyncMock()
        status.refresh.return_value = SimpleNamespace(
            status=outcome,
            order_id=order,
            provider="telegram_stars",
            reconciliation_requested=False,
        )
        await payment_status_handlers.balance_with_payment_status(*args, status, 30)
    else:
        await core_handlers.balance_screen(*args, 30)
    credits.balance.assert_awaited_once_with(
        onboarding.current_user.return_value.id, exclude_reserved=True
    )
    (call,) = screen.await_args_list
    if outcome == "completed":
        assert "Последняя оплата зачислена" in call.args[2]
    _assert_offer(call.args[2], call.kwargs["reply_markup"], AFTER_PAYMENT, expected)
    if expected is None:
        _assert_picker(call.kwargs["reply_markup"])
    else:
        assert call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == expected


@pytest.mark.parametrize("destination", ["stars", "active_subscription"])
async def test_changing_payment_method_closes_receipt_form(
    settings: Settings, state: FSMContext, destination: str
) -> None:
    methods = await _methods(state, settings, _RESUME)
    await state.set_state(PaymentStates.waiting_for_receipt_contact)
    await state.update_data(market="RU", currency="RUB", receipt_token="old")
    if destination == "stars":
        await _invoice(state, settings, _RESUME, methods=methods, legacy=True)
    else:
        callback, onboarding, subscriptions = AsyncMock(), AsyncMock(), AsyncMock()
        callback.message = MagicMock(spec=Message)
        callback.from_user = User(id=1, first_name="Test", is_bot=False)
        callback.data = "credits:buy:subscription_monthly"
        onboarding.current_user.return_value = SimpleNamespace(id=uuid4())
        subscriptions.current.return_value = SimpleNamespace(
            id=uuid4(), status="active", current_period_end=None
        )
        await subscription_handlers.choose_subscription_market(
            callback, state, onboarding, subscriptions, BillingCatalog(settings), settings, 30
        )
    assert await state.get_state() is None
    assert not {"market", "currency", "receipt_token"}.intersection(await state.get_data())
