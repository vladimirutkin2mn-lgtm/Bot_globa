"""Use the installed compatibility routes, including the sign handoff, and real event keys."""

import asyncio
from collections import Counter
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import (
    chat_scope_handlers,
    group_cjm_v3,
    group_duel_cjm,
    group_handlers,
    group_private_cjm,
    group_social_handlers,
    group_viral_upgrade,
)
from app.bot import group_compatibility_handlers as compatibility
from app.bot.group_runtime import install_group_runtime
from app.db.analytics import AnalyticsEvent
from app.observability.context import (
    current_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from app.providers.analytics_postgres import PostgresAnalyticsClient
from tests.test_group_compatibility import _chart

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]

START = "group_game_started"
DONE = "group_game_completed"
WORK = "gc:c:w:101:101:202"
PAIR = "2t.5m"


async def _counts(db: Sessions) -> Counter[str]:
    async with db() as session:
        events = list(await session.scalars(select(AnalyticsEvent)))
    for event in events:
        assert event.subject_id is None
        assert event.properties == {"source": "group_add", "game": "compatibility"}
    return Counter(event.event_name for event in events)


@pytest.fixture(autouse=True)
def installed_group_router(monkeypatch: pytest.MonkeyPatch) -> None:
    # commands installs the legacy menus at import time. The runtime then patches
    # singleton routers and three modules. Leave the original import state intact
    # for tests of the individual installers, regardless of collection order.
    for observer in (group_handlers.router.message, group_handlers.router.callback_query):
        monkeypatch.setattr(observer, "handlers", observer.handlers.copy())
    for module in (group_cjm_v3, group_duel_cjm, group_private_cjm):
        monkeypatch.setattr(module, "_INSTALL_MARKERS", module._INSTALL_MARKERS.copy())
        for name, value in vars(module).items():
            if name.startswith("_PREVIOUS_"):
                monkeypatch.setattr(module, name, value)
    for owner, name in (
        (compatibility, "_render_compatibility"),
        (group_handlers, "_party_menu_keyboard"),
        (chat_scope_handlers, "GROUP_ENTRY_TEXT"),
        (group_cjm_v3, "_precision_keyboard"),
        (group_viral_upgrade, "_duel_v2"),
        (group_social_handlers, "_party_back"),
    ):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    install_group_runtime()


class Game:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, db: Sessions) -> None:
        self.db = db
        self.bot = Bot("123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        self.chart = AsyncMock(return_value=None)
        self.edit = AsyncMock()
        self.answer = AsyncMock()
        self.send = AsyncMock()
        self.cleanup = AsyncMock()
        monkeypatch.setattr(compatibility, "_chart_for", self.chart)
        monkeypatch.setattr(compatibility, "_member_name", AsyncMock(return_value="Player"))
        monkeypatch.setattr(
            self.bot,
            "get_me",
            AsyncMock(
                return_value=User(id=42, is_bot=True, first_name="Numa", username="numa_test")
            ),
        )
        monkeypatch.setattr(CallbackQuery, "answer", self.answer)
        monkeypatch.setattr(Message, "edit_text", self.edit)
        monkeypatch.setattr(Message, "edit_reply_markup", self.cleanup)
        monkeypatch.setattr(group_cjm_v3, "send_art", self.send)
        monkeypatch.setattr(group_viral_upgrade, "send_art", self.send)

    def button(self, prefix: str) -> str:
        assert self.edit.await_args
        keyboard = self.edit.await_args.kwargs["reply_markup"]
        return next(
            str(b.callback_data)
            for row in keyboard.inline_keyboard
            for b in row
            if b.callback_data.startswith(prefix)
        )

    async def click(
        self, actor: int, data: str, *, mid: int = 8001, chat: str = "supergroup"
    ) -> None:
        callback = CallbackQuery(
            id=uuid4().hex,
            chat_instance="synthetic-instance",
            data=data,
            from_user=User(id=actor, is_bot=False, first_name="Test"),
            message=Message(
                message_id=mid, date=datetime.now(UTC), chat=Chat(id=-10012345, type=chat)
            ),
        )
        previous, token = set_correlation_id()
        try:
            await group_handlers.router.propagate_event(
                "callback_query",
                callback,
                bot=self.bot,
                state=AsyncMock(),
                onboarding=AsyncMock(),
                birth_profile_service=AsyncMock(),
                analytics=PostgresAnalyticsClient(self.db),
            )
            assert current_correlation_id() == previous
        finally:
            reset_correlation_id(token)


@pytest.mark.parametrize("with_profiles", [True, False])
async def test_only_initiator_can_read_profiles_or_start(
    payment_db: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    with_profiles: bool,
) -> None:
    game = Game(monkeypatch, payment_db)
    if with_profiles:
        game.chart.return_value = _chart(date(1993, 2, 15), 11)
    for actor in (202, 303):
        await game.click(actor, WORK)
        assert "Ракурс выбирает" in str(game.answer.await_args)
        assert not await _counts(payment_db)
    await game.click(101, WORK, chat="private")
    await game.click(101, f"g3:r:w:{PAIR}", chat="private")
    await game.click(101, "gc:r:w:101:101:202", chat="private")
    await game.click(101, "g3:r:w:2t.2t")
    await game.click(101, "gc:c:?:101:101:202")
    game.chart.assert_not_awaited()
    game.edit.assert_not_awaited()
    assert not await _counts(payment_db)


async def test_full_game_retries_and_new_game_on_a_new_message(
    payment_db: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game = Game(monkeypatch, payment_db)
    game.chart.return_value = _chart(date(1993, 2, 15), 11)
    game.edit.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await game.click(101, WORK)
    assert await _counts(payment_db) == {START: 1}
    game.edit.side_effect = None
    await asyncio.gather(game.click(101, WORK), game.click(101, WORK))
    assert "Рабочая совместимость" in str(game.edit.await_args)
    assert await _counts(payment_db) == {START: 1, DONE: 1}
    await game.click(101, WORK, mid=8002)
    assert await _counts(payment_db) == {START: 2, DONE: 2}
    await game.click(101, "gc:c:t:101:101:202")
    assert await _counts(payment_db) == {START: 3, DONE: 3}


async def test_quick_game_from_lobby_to_ack_and_return(
    payment_db: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game = Game(monkeypatch, payment_db)
    await game.click(101, "gcu:open")
    await game.click(101, game.button("gcu:m:"))
    await game.click(202, game.button("gcu:j:"))
    await game.click(101, game.button("gc:c:w:"))
    assert await _counts(payment_db) == {START: 1}
    first = game.button("g3:z:w:")
    await game.click(202, first)
    assert "выбранный участник" in str(game.answer.await_args)
    await game.click(101, first)
    second = game.button("g3:z:w:")
    await game.click(303, second)
    game.send.assert_not_awaited()
    game.edit.reset_mock()
    game.send.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await game.click(202, second)
    assert await _counts(payment_db) == {START: 1}
    game.edit.assert_not_awaited()
    game.cleanup.assert_not_awaited()
    game.send.side_effect = None
    await game.click(202, second)
    assert "💼 Работа" in str(game.send.await_args)
    assert "Когда удобнее свериться" in str(game.send.await_args)
    assert "Общий балл" in str(game.send.await_args)
    assert "Мне легче работать, когда…" in str(game.send.await_args)
    assert game.send.await_args
    keyboard = game.send.await_args.kwargs["reply_markup"]
    assert [row[0].url for row in keyboard.inline_keyboard[:2]] == [
        "https://t.me/numa_test?start=work_phrase",
        "https://t.me/numa_test?start=game_compatibility_astro",
    ]
    assert await _counts(payment_db) == {START: 1, DONE: 1}
    await game.click(202, second)
    game.chart.reset_mock()
    await game.click(303, f"g3:r:w:{PAIR}", mid=9000)
    game.chart.assert_not_awaited()
    game.chart.return_value = _chart(date(1993, 2, 15), 11)
    await game.click(101, f"g3:r:w:{PAIR}", mid=9000)
    assert "Рабочая совместимость" in str(game.edit.await_args)
    assert await _counts(payment_db) == {START: 1, DONE: 1}


@pytest.mark.parametrize("route", ["g2:z:c", "g3:z:w"])
async def test_only_valid_group_sign_actions_count_and_preserve_old_buttons(
    payment_db: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    game = Game(monkeypatch, payment_db)
    click = f"{route}:{PAIR}:0.x:1:2"
    await game.click(101, f"{route}:{PAIR}:x.x:0:0")
    assert game.button(route) == f"{route}:{PAIR}:0.x:1:0"
    await game.click(202, click, chat="private")
    await game.click(101, click)
    await game.click(202, f"{route}:{PAIR}:0.x:2:2")
    await game.click(202, f"{route}:{PAIR}:0.x:-1:2")
    await game.click(202, f"{route}:{PAIR}:0.3:1:2")
    game.send.assert_not_awaited()
    assert not await _counts(payment_db)
    await game.click(202, click)
    game.send.assert_awaited_once()
    assert await _counts(payment_db) == {DONE: 1}
    await game.click(202, click)
    assert await _counts(payment_db) == {DONE: 1}


async def test_quick_success_without_retry(
    payment_db: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = Game(monkeypatch, payment_db)
    await game.click(101, WORK)
    await game.click(101, game.button("g3:z:w:"))
    await game.click(202, game.button("g3:z:w:"))
    game.send.assert_awaited_once()
    assert await _counts(payment_db) == {START: 1, DONE: 1}


async def test_work_question_stands_alone_when_bot_has_no_username(
    payment_db: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = Game(monkeypatch, payment_db)
    monkeypatch.setattr(
        game.bot, "get_me", AsyncMock(return_value=User(id=42, is_bot=True, first_name="Numa"))
    )
    await game.click(101, WORK)
    await game.click(101, game.button("g3:z:w:"))
    await game.click(202, game.button("g3:z:w:"))
    game.send.assert_awaited_once()
    assert game.send.await_args
    caption = game.send.await_args.args[3]
    assert "Когда удобнее свериться" in caption and "Можно ответить про себя." in caption
    assert "Мне легче работать, когда…" not in caption
    keyboard = game.send.await_args.kwargs["reply_markup"]
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "p108:private:compatibility:astro",
        f"g3:r:w:{PAIR}",
        "group:party:menu",
    ]
    assert await _counts(payment_db) == {START: 1, DONE: 1}
