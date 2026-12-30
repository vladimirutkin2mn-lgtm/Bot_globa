"""A price, one available session and an already open reading are different actions."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.reading_offer import confirm_session_keyboard, offer_target
from app.bot.reading_story_checkout_handlers import StoryReadingCheckoutFilter
from app.bot.reading_story_context import target_story_keyboard
from app.bot.reading_story_handlers import _reading_button
from app.db.models import CreditTransaction
from app.domain.reading_checkout_resume import ReadingCheckoutTarget
from app.domain.reading_history import ReadingHistoryChoice
from app.services.credits_service import CreditsService, SpendOutcome
from app.services.monetized_reading import MonetizedReadingService
from app.services.monetized_reading import MonetizedReadingStatus as Status
from app.services.preview_entitlement import ReadingPreviewVisibility as Visibility
from app.services.reading_offer import ReadingAction, ReadingOffers
from app.services.refund_service import RefundRequestOutcome, RefundService
from tests.test_monetized_reading_postgres import PRICE, FailingPromotionStore, _ready_reading
from tests.test_refund_service_postgres import CapabilityGateway, purchase, settings

type Sessions = async_sessionmaker[AsyncSession]


def _click(data: str, markup: InlineKeyboardMarkup | None) -> CallbackQuery:
    return CallbackQuery(
        id="click",
        chat_instance="private",
        from_user=User(id=1, is_bot=False, first_name="Test"),
        message=Message(
            message_id=2,
            date=datetime.now(UTC),
            chat=Chat(id=1, type="private"),
            reply_markup=markup,
        ),
        data=data,
    )


@pytest.mark.parametrize("in_story", [False, True])
async def test_button_matches_intent_even_if_a_quote_is_stale(in_story: bool) -> None:
    for flow in (*MVP_READING_FLOWS, HOROSCOPE_FLOW):
        rid = uuid4()
        story_id = uuid4() if in_story else None
        target = ReadingCheckoutTarget(rid, flow.persona_code, story_id)
        for action, expected in (
            (ReadingAction.BUY, "Купить сеанс — 49 ₽ / 40 ⭐"),
            (ReadingAction.USE_SESSION, "Открыть за 1 сеанс"),
            (ReadingAction.CHECK, "Проверить доступ к разбору"),
        ):
            markup = target_story_keyboard(
                flow.result_keyboard(rid, "49 ₽ / 40 ⭐", action=action), story_id, rid
            )
            button = markup.inline_keyboard[1][0]
            assert button.text == expected and button.callback_data
            assert len(button.callback_data.encode()) <= 64
            click = _click(button.callback_data, markup)
            if action is ReadingAction.USE_SESSION:
                assert button.callback_data == target.callback_data and offer_target(click) is None
            else:
                assert button.callback_data == target.offer_callback
                assert await StoryReadingCheckoutFilter()(click) == {
                    "story_checkout_target": target,
                    "check_only": True,
                }
        old = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✨ Открыть глубокий разбор — 1 ₽", callback_data=target.callback_data
                    )
                ]
            ]
        )
        for previous in (
            old,
            None,
            confirm_session_keyboard(ReadingCheckoutTarget(uuid4(), flow.persona_code)),
        ):
            assert offer_target(_click(target.callback_data, previous)) == target
        assert offer_target(_click(target.callback_data, confirm_session_keyboard(target))) is None
        item = ReadingHistoryChoice(
            rid, flow.persona_code, "decision", "full_ready", datetime.now(UTC)
        )
        assert _reading_button(item).label.startswith("🔓")
        assert not _reading_button(item, selecting=True).label.startswith("🔓")


@pytest.mark.postgres
async def test_buy_button_cannot_spend_newly_granted_sessions_even_concurrently(
    payment_db: Sessions,
) -> None:
    user, store, row = await _ready_reading(payment_db, telegram_user_id=552261)
    uid, rid = user.id, row.id
    ledger = CreditsService(payment_db)
    service = MonetizedReadingService(payment_db, ledger, store, PRICE)
    offers = ReadingOffers(payment_db, PRICE)
    assert await offers.for_preview(uid, rid, Visibility.PREVIEW) is ReadingAction.BUY
    assert (
        await service.unlock_full(rid, uid, allow_new_spend=False)
    ).status is Status.INSUFFICIENT_CREDITS
    await ledger.grant(uid, PRICE, "topup")
    assert await offers.for_preview(uid, rid, Visibility.LOCKED) is ReadingAction.USE_SESSION
    taps = await asyncio.gather(
        *(service.unlock_full(rid, uid, allow_new_spend=False) for _ in range(4))
    )
    assert all(t.status is Status.CONFIRMATION_REQUIRED and t.result is None for t in taps)
    assert await ledger.balance(uid) == PRICE
    assert (
        await service.unlock_full(rid, uuid4(), allow_new_spend=False)
    ).status is Status.NOT_FOUND
    actions = await asyncio.gather(
        service.unlock_full(rid, uid),
        service.unlock_full(rid, uid, allow_new_spend=False),
        service.unlock_full(rid, uid),
    )
    assert sum(a.newly_unlocked for a in actions) == 1
    assert await offers.for_preview(uid, rid, Visibility.FULL) is ReadingAction.REOPEN
    assert (
        await service.unlock_full(rid, uid, allow_new_spend=False)
    ).status is Status.FULL_COMPLETED
    assert await ledger.balance(uid) == 0
    async with payment_db() as session:
        rows = (
            await session.scalars(
                select(CreditTransaction).where(CreditTransaction.reading_id == rid)
            )
        ).all()
        assert [r.amount for r in rows] == [-PRICE]


@pytest.mark.postgres
async def test_refund_reservation_excludes_the_session_from_the_offer(payment_db: Sessions) -> None:
    user_id, order_id = await purchase(payment_db, credits=PRICE)
    offers = ReadingOffers(payment_db, PRICE)
    rid = uuid4()
    assert await offers.for_preview(user_id, rid, Visibility.PREVIEW) is ReadingAction.USE_SESSION
    credits = CreditsService(payment_db)
    assert await credits.balance(user_id, exclude_reserved=True) == PRICE
    refunds = RefundService(payment_db, settings(), {"stripe": CapabilityGateway()})  # type: ignore[dict-item]
    assert (
        await refunds.request_refund(user_id, order_id, PRICE)
    ).outcome is RefundRequestOutcome.CREATED
    assert await offers.for_preview(user_id, rid, Visibility.PREVIEW) is ReadingAction.BUY
    assert await credits.balance(user_id) == PRICE
    assert await credits.balance(user_id, exclude_reserved=True) == 0


@pytest.mark.postgres
async def test_check_can_finish_a_committed_spend_but_never_restart_a_refunded_one(
    payment_db: Sessions,
) -> None:
    user, store, row = await _ready_reading(payment_db, telegram_user_id=552262)
    uid, rid = user.id, row.id
    ledger = CreditsService(payment_db)
    offers = ReadingOffers(payment_db, PRICE)
    await ledger.grant(uid, PRICE, "grant")
    failed = MonetizedReadingService(payment_db, ledger, FailingPromotionStore(store), PRICE)
    prior = (await failed.unlock_full(rid, uid)).retry_after_refund
    assert prior and await offers.for_preview(uid, rid, Visibility.PREVIEW) is ReadingAction.CHECK
    service = MonetizedReadingService(payment_db, ledger, store, PRICE)
    stale = await service.unlock_full(rid, uid, allow_new_spend=False)
    assert stale.retry_after_refund == prior and await ledger.balance(uid) == PRICE
    debit = await ledger.spend_reading(uid, rid, PRICE, retry_after_refund=prior)
    assert debit.outcome is SpendOutcome.SPENT
    assert await offers.for_preview(uid, rid, Visibility.PREVIEW) is ReadingAction.CHECK
    assert (
        await service.unlock_full(rid, uid, allow_new_spend=False)
    ).status is Status.FULL_COMPLETED
    assert await ledger.balance(uid) == 0
