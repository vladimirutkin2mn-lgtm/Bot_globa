"""Card links in the actual dispatcher. No live Telegram, model or payment calls."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Message, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import public_share_handlers as daily
from app.bot import reading_share_handlers as insight
from app.bot import texts
from app.bot.horoscope_handlers import HoroscopeQuestionServices
from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.states import (
    HoroscopeStates,
    OnboardingStates,
    PaymentStates,
    ReadingFollowUpStates,
    TarotStates,
)
from app.config import Settings
from app.db.analytics import AnalyticsEvent
from app.domain.birth_profile import BirthProfileConsentStatus
from app.domain.natal_chart import ZodiacSign
from app.providers.analytics_postgres import PostgresAnalyticsClient
from app.providers.numa_product_analytics import ProductFlow, ProductSource
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.numa_reading_funnel_signal import consume_free_answer_signal
from app.services.onboarding import OnboardingStep
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import FakePreferences, RecordingSession, _state
from tests.test_reading_session_display import _astro


@pytest.mark.postgres
async def test_two_recipients_and_repeated_entry_per_campaign(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    analytics = NumaProductAnalytics(PostgresAnalyticsClient(payment_db))
    bot = Bot(Settings().telegram_bot_token.get_secret_value(), session=RecordingSession())
    onboarding = AsyncMock()
    try:
        for actor in (42, 43):
            user_id = uuid4()
            onboarding.start.return_value = SimpleNamespace(id=user_id), OnboardingStep.CONSENT
            message = Message(
                message_id=1,
                date=datetime.now(UTC),
                from_user=User(id=actor, is_bot=False, first_name="Reader"),
                chat=Chat(id=actor, type="private"),
            ).as_(bot)
            # The legacy campaign may have been recorded before a failed send.
            await daily._track_recipient_entry(
                analytics,
                user_id,
                flow=ProductFlow.DAILY,
                source=ProductSource.SHARED_DAILY,
                scenario_version=daily.DAILY_SHARE_SCENARIO,
                campaign_code="daily_public_inline_card_v4",
            )
            for handler in (
                daily.open_daily_share_referral,
                daily.open_paid_share_referral_with_attribution,
            ):
                for _ in range(2):
                    await handler(message, _state(bot), onboarding, analytics)
            async with payment_db() as session:
                rows = list(
                    await session.scalars(
                        select(AnalyticsEvent).where(AnalyticsEvent.subject_id == str(user_id))
                    )
                )
            assert len(rows) == 3
            assert all(row.event_name == "numa_recipient_entry" for row in rows)
            assert {
                (row.properties["campaign_code"], row.properties["source"]) for row in rows
            } == {
                ("daily_landing_ack_v1", "shared_daily"),
                ("daily_public_inline_card_v4", "shared_daily"),
                ("personal_insight_card_v1", "shared_insight"),
            }
    finally:
        await bot.session.close()


def test_both_links_through_recipient_question_and_delivery() -> None:
    # Routers can only be attached to one dispatcher.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, first_name="Reader", is_bot=False)
    state = _state(bot)
    recipient = SimpleNamespace(id=uuid4())
    onboarding, analytics, profiles, use_case, snapshots = (AsyncMock() for _ in range(5))
    onboarding.current_user.return_value = recipient
    onboarding.start.return_value = recipient, OnboardingStep.CONSENT
    onboarding.analysis_allowed.return_value = False
    profiles.consent_state.return_value = SimpleNamespace(status=BirthProfileConsentStatus.GRANTED)
    profiles.load.return_value = object()
    snapshots.get_or_create.side_effect = lambda day: day
    daily_preferences = FakePreferences()
    astro = HoroscopeQuestionServices(
        profiles, use_case, HoroscopeRenderer(), "49 ₽", AsyncMock(), AsyncMock()
    )

    async def send(
        value: str,
        *,
        click: bool = False,
        chat_id: int = 42,
        caption: str | None = None,
        vanished: bool = False,
        inline: bool = False,
    ) -> str:
        message = Message(
            message_id=len(session.methods) + 1,
            date=datetime.now(UTC),
            from_user=actor,
            chat=Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
            text=None if caption else value,
            caption=caption,
        ).as_(bot)
        event = (
            CallbackQuery(
                id="action",
                chat_instance="test",
                data=value,
                from_user=actor,
                message=InaccessibleMessage(chat=message.chat, message_id=1)
                if vanished
                else message,
            ).as_(bot)
            if click
            else message
        )
        if inline:
            event = CallbackQuery(
                id="action",
                chat_instance="test",
                data=value,
                from_user=actor,
                inline_message_id="expired",
            ).as_(bot)
        index = len(session.methods)
        await dp.propagate_event(
            "callback_query" if click else "message",
            event,
            **dict(
                dp.workflow_data,
                bot=bot,
                state=state,
                raw_state=await state.get_state(),
                onboarding=onboarding,
                numa_product_analytics=analytics,
                oracle_analytics=astro.analytics,
                privacy_retention_days=30,
                daily_horoscopes=daily_preferences,
                daily_snapshots=snapshots,
                birth_profile_service=profiles,
                horoscope_questions=astro,
                horoscope_use_case=use_case,
                horoscope_renderer=astro.renderer,
                reading_full_price_label=astro.price_label,
            ),
        )
        return "\n".join(shown_texts(session.methods[index:]))

    def button(prefix: str) -> str:
        markup = getattr(session.methods[-1], "reply_markup", None)
        assert markup
        for row in markup.inline_keyboard:
            for item in row:
                if item.callback_data and item.callback_data.startswith(prefix):
                    return str(item.callback_data)
        raise AssertionError(prefix)

    def delivered(question: str, topic: str) -> None:
        use_case.create_preview.assert_awaited_once()
        uid, request = use_case.create_preview.await_args.args
        assert uid == recipient.id
        assert request.question == question and request.topic.value == topic
        assert request.context is None and request.continuation_reading_id is None
        signal = consume_free_answer_signal()
        assert signal and signal.user_id == uid
        assert signal.reading_id == use_case.create_preview.return_value.reading_id
        use_case.reset_mock()

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(
                bot,
                "me",
                return_value=User(id=bot.id, first_name="Bot", is_bot=True, username="numa_test"),
            ),
        ):
            for link, module in (("/start share_day", daily), ("/start share", insight)):
                assert "Вам прислали" not in await send(link, chat_id=-100)
                assert not await send(link, chat_id=43)
                for pending in (
                    OnboardingStates.waiting_for_consent,
                    PaymentStates.waiting_for_receipt_contact,
                    ReadingFollowUpStates.waiting_for_question,
                    HoroscopeStates.waiting_for_birth_place,
                    None,
                ):
                    draft: dict[str, object] = (
                        {PENDING_QUESTION_KEY: "черновик"}
                        if pending
                        else {"payment_resume_screen": {}}
                    )
                    await state.set_data(draft)
                    await state.set_state(pending)
                    assert "завершите текущий шаг" in await send(link)
                    assert "завершите текущий шаг" in await send(
                        link.replace("/start", "/start@numa_test")
                    )
                    for bad_link in (link + " ", link + "_extra"):
                        assert "ссылка устарела" in await send(bad_link)
                    for action, previous_caption in (
                        ("menu:daily", "🌙 Вам прислали тему дня из Numa\n\nПрошлая версия"),
                        ("menu:home", insight.SHARE_LANDING),
                    ):
                        assert not await send(action, click=True, caption=previous_caption)
                        assert not await send(action, click=True, vanished=True)
                    assert await state.get_state() == (pending.state if pending else None)
                    assert await state.get_data() == draft
                onboarding.start.assert_not_awaited()
                for form in (None, TarotStates.waiting_for_question):
                    previous = {"topic": "work"} if form else {}
                    await state.set_data(previous)
                    await state.set_state(form)
                    with (
                        patch.object(module, "show_screen", side_effect=TimeoutError),
                        pytest.raises(TimeoutError),
                    ):
                        await send(link)
                    assert await state.get_state() == (form.state if form else None)
                    assert await state.get_data() == previous
                    analytics.track.assert_not_awaited()
                landing = await send(link)
                assert "Вам прислали" in landing
                analytics.track.assert_awaited_once()
                assert texts.MAIN_MENU in await send(
                    button("menu:home"), click=True, caption=landing
                )
                onboarding.reset_mock()
                analytics.reset_mock()
            use_case.create_preview.assert_not_awaited()

            # An analytics outage must not interrupt the recipient's own reading.
            analytics.track.side_effect = TimeoutError
            assert insight.SHARE_LANDING in await send("/start share")
            # The card invites a question. None of the earlier consent buttons
            # belongs to this prompt. The new question must still reach its own consent.
            before = await state.get_data()
            for action in (
                "onboarding:consent",
                "onboarding:consent:love",
                "onboarding:consent:astro",
                "onboarding:consent:tarot",
                "onboarding:consent:psy",
                "astro:consent:grant",
                "astro:consent:decline",
            ):
                await send(action, click=True)
                assert await state.get_data() == before
                assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            onboarding.accept_consent.assert_not_awaited()
            weekly = "Хочу астрологический прогноз на неделю по работе"
            await send(weekly)
            accept = button("oracle:consent:auto:")
            pending_question = await state.get_data()
            assert pending_question[PENDING_QUESTION_KEY] == weekly
            for action in ("astro:consent:grant", "astro:consent:decline", "onboarding:consent"):
                await send(action, click=True)
                assert await state.get_data() == pending_question
                assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            for action in ("astro:consent:grant", "astro:consent:decline"):
                for missing in ("inline", "vanished"):
                    assert not await send(
                        action,
                        click=True,
                        inline=missing == "inline",
                        vanished=missing == "vanished",
                    )
                    assert await state.get_data() == pending_question
                    assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            onboarding.accept_consent.assert_not_awaited()
            profiles.grant_consent.assert_not_awaited()
            use_case.create_preview.assert_not_awaited()
            use_case.create_preview.return_value = _astro()
            onboarding.analysis_allowed.return_value = True
            assert await send(accept, click=True)
            delivered(weekly, "week_forecast")

            analytics.track.side_effect = None
            assert daily.DAILY_SHARE_LANDING in await send("/start@numa_test share_day")
            assert "Какой у вас знак" in await send(
                button("menu:daily"), click=True, caption=daily.DAILY_SHARE_LANDING
            )
            assert "Овен" in await send(button("daily:sign:aries"), click=True)
            assert daily_preferences.zodiac_sign is ZodiacSign.ARIES
            assert daily.DAILY_SHARE_LANDING in await send("/start share_day")
            assert "Овен" in await send(button("menu:daily"), click=True)
            assert consume_free_answer_signal() is None
            await send(button("daily:personal"), click=True)
            await send(button("astro:day:custom"), click=True)
            use_case.create_preview.return_value = _astro()
            today = "На что сегодня обратить внимание на встрече?"
            assert await send(today)
            delivered(today, "day_forecast")
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
