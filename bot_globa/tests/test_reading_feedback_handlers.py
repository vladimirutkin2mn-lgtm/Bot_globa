"""Quick reading feedback must prove ownership and stay free of user content."""

from collections.abc import AsyncGenerator, Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage, TelegramMethod
from aiogram.methods.base import TelegramType
from aiogram.types import CallbackQuery, Chat, Message
from aiogram.types import User as TelegramUser

from app.bot.reading_feedback_handlers import submit_reading_feedback
from app.bot.reading_return import DISPLAYED_READING
from app.bot.reading_share_handlers import SHARE_PROMPT
from app.db.models import User
from app.providers.analytics import PRODUCT_EVENT_TAXONOMY_VERSION, OracleProductEvent
from app.services.oracle_product_analytics import OracleProductAnalytics


class RecordingSession(AiohttpSession):
    def __init__(self) -> None:
        super().__init__()
        self.methods: list[TelegramMethod[Any]] = []

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        timeout: int | None = None,  # noqa: ASYNC109 -- aiogram session contract
    ) -> TelegramType:
        self.methods.append(method)
        return cast("TelegramType", True)

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,  # noqa: ASYNC109 -- aiogram session contract
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""


class FakeOnboarding:
    def __init__(self) -> None:
        self.user = User(id=uuid4(), telegram_user_id=42, first_name="Reader")

    async def current_user(self, telegram_user_id: int) -> User | None:
        return self.user if telegram_user_id == 42 else None


class FakeHistory:
    def __init__(self, owned: UUID | None, *, full: bool = False) -> None:
        self.owned = owned
        self.full = full

    async def owns_ready(self, user_id: UUID, reading_id: UUID) -> bool:
        return self.owned is not None and reading_id == self.owned

    async def owns_full(self, user_id: UUID, reading_id: UUID) -> bool:
        return self.full and self.owned is not None and reading_id == self.owned

    async def ready_metadata(
        self,
        user_id: UUID,
        reading_ids: tuple[UUID, ...],
    ) -> tuple[SimpleNamespace, ...]:
        if self.owned is None or not reading_ids or reading_ids[0] != self.owned:
            return ()
        status = "full_ready" if self.full else "preview_ready"
        return (SimpleNamespace(status=status),)


class RecordingAnalytics:
    def __init__(self) -> None:
        self.events: list[tuple[str | None, str, Mapping[str, str]]] = []

    async def track(
        self,
        user_id: str | None,
        event: str,
        properties: Mapping[str, str] | None = None,
    ) -> None:
        self.events.append((user_id, event, properties or {}))


@pytest.fixture
async def bot() -> AsyncGenerator[tuple[Bot, RecordingSession], None]:
    session = RecordingSession()
    instance = Bot("123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", session=session)
    yield instance, session
    await instance.session.close()


def _callback(bot: Bot, data: str) -> CallbackQuery:
    actor = TelegramUser(id=42, is_bot=False, first_name="Reader")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=42, type="private"),
        from_user=actor,
        text="result",
    ).as_(bot)
    return CallbackQuery(
        id="callback",
        from_user=actor,
        chat_instance="chat",
        message=message,
        data=data,
    ).as_(bot)


def _answers(session: RecordingSession) -> list[AnswerCallbackQuery]:
    return [method for method in session.methods if isinstance(method, AnswerCallbackQuery)]


def _messages(session: RecordingSession) -> list[SendMessage]:
    return [method for method in session.methods if isinstance(method, SendMessage)]


async def test_paid_hit_records_private_feedback_and_offers_share(
    bot: tuple[Bot, RecordingSession],
) -> None:
    instance, session = bot
    reading_id = uuid4()
    onboarding = FakeOnboarding()
    analytics = RecordingAnalytics()

    await submit_reading_feedback(
        _callback(instance, f"rfb:hit:{reading_id}"),
        onboarding,
        FakeHistory(reading_id, full=True),
        OracleProductAnalytics(analytics),
    )

    assert len(analytics.events) == 1
    user_id, event, properties = analytics.events[0]
    assert user_id == str(onboarding.user.id)
    assert event == OracleProductEvent.READING_FEEDBACK_SUBMITTED.value
    assert properties == {
        "event_version": PRODUCT_EVENT_TAXONOMY_VERSION,
        "reaction_code": "hit",
        "reading_id": str(reading_id),
        "stage_code": "full",
    }
    assert _answers(session)[-1].show_alert is not True
    share = _messages(session)[-1]
    assert share.text == SHARE_PROMPT
    assert share.reply_markup is not None
    assert "Поделиться инсайтом" in str(share.reply_markup)


async def test_free_hit_does_not_offer_share(
    bot: tuple[Bot, RecordingSession],
) -> None:
    instance, session = bot
    reading_id = uuid4()

    await submit_reading_feedback(
        _callback(instance, f"rfb:hit:{reading_id}"),
        FakeOnboarding(),
        FakeHistory(reading_id, full=False),
        OracleProductAnalytics(RecordingAnalytics()),
    )

    assert _messages(session) == []


async def test_feedback_on_someone_elses_reading_is_refused_and_not_recorded(
    bot: tuple[Bot, RecordingSession],
) -> None:
    instance, session = bot
    analytics = RecordingAnalytics()

    await submit_reading_feedback(
        _callback(instance, f"rfb:miss:{uuid4()}"),
        FakeOnboarding(),
        FakeHistory(None),
        OracleProductAnalytics(analytics),
    )

    assert analytics.events == []
    assert _answers(session)[-1].show_alert is True


async def test_a_malformed_feedback_callback_is_refused_without_a_lookup(
    bot: tuple[Bot, RecordingSession],
) -> None:
    instance, session = bot
    analytics = RecordingAnalytics()

    await submit_reading_feedback(
        _callback(instance, "rfb:hit:not-a-reading"),
        FakeOnboarding(),
        FakeHistory(uuid4()),
        OracleProductAnalytics(analytics),
    )

    assert analytics.events == []
    assert _answers(session)[-1].show_alert is True


@pytest.mark.parametrize("stale", [True, False])
async def test_old_result_or_failed_rescue_prompt_cannot_arm_input(
    bot: tuple[Bot, RecordingSession], monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    instance, session = bot
    reading_id = uuid4()
    state = FSMContext(MemoryStorage(), StorageKey(instance.id, 42, 42))
    marker = {DISPLAYED_READING: str(uuid4() if stale else reading_id)}
    await state.set_data(marker)
    onboarding, previews = AsyncMock(), AsyncMock()
    onboarding.current_user.return_value = User(id=uuid4(), privacy_status="active")
    onboarding.analysis_allowed.return_value = True
    previews.restore_reading_preview_after_off_question_once.return_value = True

    async def click() -> None:
        await submit_reading_feedback(
            _callback(instance, f"rfb:miss_off_question:{reading_id}"),
            onboarding,
            FakeHistory(reading_id),
            OracleProductAnalytics(RecordingAnalytics()),
            previews,
            state,
        )

    if stale:
        await click()
        assert "Нажмите" in _messages(session)[-1].text
        assert "прямо здесь" not in _messages(session)[-1].text
    else:
        monkeypatch.setattr(Message, "answer", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            await click()
    assert await state.get_state() is None
    assert await state.get_data() == marker
