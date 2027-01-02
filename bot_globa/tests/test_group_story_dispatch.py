"""Play from synthetic Telegram updates through the real dispatcher to a persisted deck."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetChatAdministrators,
    GetMe,
    SendMessage,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.bot.group_story_texts import card_echo, card_text
from app.config import Settings
from app.db.group_story import StoryRoom
from app.db.models import User as Account
from app.services.group_story import GroupStoryService
from app.services.sensitive_content import AESGCMSensitiveContentCipher, decode_configured_key

_GROUP = Chat(id=-4001, type="group")
_FORUM = Chat(id=-1000000002001, type="supergroup", is_forum=True)
_PLAYER = 2**50 + 17


@pytest.mark.postgres
async def test_group_story_dispatch(payment_db: async_sessionmaker[AsyncSession]) -> None:
    # Aiogram's application routers accept only one parent. Run them once in a fresh
    # process connected to this fixture's isolated schema, including the actual FSM.
    async with payment_db() as session:
        schema = await session.scalar(text("SELECT current_schema()"))
    assert isinstance(schema, str) and schema.startswith("payment_test_")
    await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", __name__, schema], check=True, timeout=90
    )


def _button(message: Message, action: str) -> str:
    assert message.reply_markup, message.text
    for row in message.reply_markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            if data and data.split(":")[:2] == ["gl", action]:
                return data
    raise AssertionError((action, message.reply_markup))


class _Telegram:
    """Only group sends, edits of existing messages and private callback ACKs are allowed."""

    def __init__(self, bot: Bot, dp: Dispatcher) -> None:
        self.bot = bot
        self.dp = dp
        self.me = User(id=bot.id, is_bot=True, first_name="Numa", username="numa_test_bot")
        self.now = datetime.now(UTC)
        self.ids = count(1)
        self.shown: list[Message] = []
        self.answers: dict[str, AnswerCallbackQuery] = {}
        self.admins = {_PLAYER: "administrator", _PLAYER + 1: "creator"}
        self.fail_edit = False
        self.fail_ack = False

    async def request(self, bot: Bot, method: object, **_: object) -> object:
        if isinstance(method, GetMe):
            return self.me
        if isinstance(method, GetChatAdministrators):
            assert method.chat_id == _GROUP.id
            return [
                SimpleNamespace(
                    user=User(id=actor, first_name="secret-player", is_bot=False), status=role
                )
                for actor, role in self.admins.items()
            ]
        if isinstance(method, AnswerCallbackQuery):
            assert method.callback_query_id not in self.answers
            assert len(method.text or "") <= 200 and not method.url
            self.answers[method.callback_query_id] = method
            if self.fail_ack:
                self.fail_ack = False
                raise TelegramNetworkError(method=method, message="simulated lost toast")
            return True
        assert isinstance(method, SendMessage | EditMessageText), method
        assert method.chat_id in (_GROUP.id, _FORUM.id)
        assert method.text
        assert "secret-player" not in method.text and str(_PLAYER) not in method.text
        assert len(method.text) <= 4096
        keyboard = method.reply_markup
        if keyboard is not None:
            assert isinstance(keyboard, InlineKeyboardMarkup)
            for row in keyboard.inline_keyboard:
                for button in row:
                    assert button.callback_data and len(button.callback_data.encode()) <= 64
                    assert not button.url and not button.web_app
        if isinstance(method, SendMessage):
            chat = _GROUP if method.chat_id == _GROUP.id else _FORUM
            result = Message(
                message_id=next(self.ids),
                from_user=self.me,
                date=self.now,
                chat=chat,
                message_thread_id=method.message_thread_id,
                is_topic_message=chat.is_forum,
                text=method.text,
                reply_markup=keyboard,
            )
        else:
            original = next(
                m
                for m in reversed(self.shown)
                if m.chat.id == method.chat_id and m.message_id == method.message_id
            )
            if self.fail_edit:
                self.fail_edit = False
                raise TelegramNetworkError(method=method, message="simulated interrupted edit")
            result = original.model_copy(update={"text": method.text, "reply_markup": keyboard})
        self.shown.append(result)
        return result.as_(bot)

    async def command(self, value: str, chat: Chat = _GROUP, thread: int | None = None) -> None:
        message = Message(
            message_id=next(self.ids),
            date=self.now,
            chat=chat,
            is_topic_message=chat.is_forum,
            message_thread_id=thread,
            from_user=User(id=_PLAYER, is_bot=False, first_name="secret-player"),
            text=value,
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(self.ids), message=message))

    async def tap(
        self, screen: Message, action: str, player: int = _PLAYER, *, is_bot: bool = False
    ) -> AnswerCallbackQuery | None:
        query = CallbackQuery(
            id=str(next(self.ids)),
            chat_instance=str(screen.chat.id),
            from_user=User(id=player, is_bot=is_bot, first_name="secret-player"),
            message=screen,
            data=action if action.startswith("gl:") else _button(screen, action),
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(self.ids), callback_query=query))
        return self.answers.get(query.id)

    def restart_service(self) -> None:
        key = Settings().content_encryption_key.get_secret_value()
        service = GroupStoryService(
            async_sessionmaker(self.dp["database_engine"], expire_on_commit=False),
            AESGCMSensitiveContentCipher(decode_configured_key(key)),
        )
        service.clock = lambda: self.now
        self.dp["group_stories"] = service

    async def room(self) -> StoryRoom:
        async with AsyncSession(self.dp["database_engine"]) as session:
            room = await session.get(StoryRoom, (_GROUP.id, 0))
        assert room is not None
        return room

    async def flush(self, seconds: int = 3) -> None:
        from app.bot.group_story_handlers import flush_stories

        self.now += timedelta(seconds=seconds)
        await flush_stories(self.bot, self.dp["group_stories"])


async def _join(tg: _Telegram) -> tuple[Message, Message]:
    await tg.command("вчера на почте приснился кот")
    await tg.command("/pastlife@other_bot")
    await tg.command("/pastlife", Chat(id=_PLAYER, type="private"))
    await tg.command("/deck", Chat(id=-1002, type="channel"))
    assert not tg.shown
    await tg.command("/start@numa_test_bot")
    menu = tg.shown[-1]
    assert menu.reply_markup
    assert [row[0].callback_data for row in menu.reply_markup.inline_keyboard] == [
        "gcu:open",
        "v:o:d",
    ]
    tg.dp["group_stories"].clock = lambda: tg.now
    # Newly rendered menus must reject invented story/deck buttons; old, genuine
    # messages containing the previous menu's buttons still work.
    await tg.tap(menu, "gl:start")
    await tg.tap(menu, "gl:deck")
    old_menu = menu.model_copy(
        update={
            "reply_markup": InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🕰 Прошлая жизнь чата", callback_data="gl:start")],
                    [InlineKeyboardButton(text="🃏 Колода чата", callback_data="gl:deck")],
                    *menu.reply_markup.inline_keyboard,
                ]
            )
        }
    )
    await tg.tap(old_menu.model_copy(update={"reply_markup": None}), "gl:start")
    assert old_menu.from_user
    await tg.tap(
        old_menu.model_copy(update={"from_user": old_menu.from_user.model_copy(update={"id": 91})}),
        "start",
    )
    await tg.tap(old_menu, "start", is_bot=True)
    assert tg.shown == [menu]

    replies = await asyncio.gather(tg.tap(old_menu, "start"), tg.tap(old_menu, "start", 92))
    assert all(replies) and len(tg.shown) == 2
    game = tg.shown[-1]
    assert game.message_id != menu.message_id
    assert all(_button(game, action) for action in ("0", "1", "2", "mine", "leave"))
    # A real token in the wrong context must never add a third player.
    for changes in (
        {"message_id": 8881},
        {"chat": _FORUM, "message_thread_id": 77, "is_topic_message": True},
        {"chat": Chat(id=-1002, type="channel")},
        {"chat": Chat(id=88, type="private")},
    ):
        await tg.tap(game.model_copy(update=changes), "2", 88)
    await tg.tap(game, "gl:0:malformed:extra", 55)
    await tg.tap(game, "gl:0:" + "0" * 24, 55)
    await tg.tap(game, "2", 99, is_bot=True)
    await tg.tap(game, "2", 66)
    await tg.tap(game, "leave", 66)
    await tg.tap(game, "2", 66)
    one, two = await asyncio.gather(tg.tap(game, "0"), tg.tap(game, "1", _PLAYER + 1))
    assert one and two
    await tg.flush()
    active = tg.shown[-1]
    assert active.message_id == game.message_id and active.text != game.text
    assert "Ходов — 2" in (active.text or "")
    before = await tg.tap(active, "mine")
    assert before and before.text
    assert before.text not in (active.text or "")
    await tg.tap(active, "1")
    after = await tg.tap(active, "mine")
    assert after and after.text == before.text
    return old_menu, active


async def _finish_and_vote(tg: _Telegram, game: Message) -> StoryRoom:
    # A failed final edit must be retried on the same board. A second timer
    # tick cannot produce a second ending or a second voting window.
    tg.fail_edit = True
    await tg.flush(60)
    assert not tg.fail_edit and tg.shown[-1] == game
    tg.restart_service()
    prior = len(tg.shown)
    tg.now += timedelta(seconds=30)
    await asyncio.gather(tg.flush(0), tg.flush(0))
    assert len(tg.shown) == prior + 1
    result = tg.shown[-1]
    assert result.message_id == game.message_id
    assert _button(result, "yes") and _button(result, "no")
    assert "кот" in (result.text or "").lower()
    length = len(tg.shown)
    await tg.flush()
    assert len(tg.shown) == length
    await tg.tap(game, "2", 44)
    await tg.tap(result, "no", 44)
    await tg.tap(result, "yes", 44)
    await tg.tap(result, "yes")
    await tg.tap(result, "yes")
    assert not (await tg.room()).deck
    await tg.tap(result, "yes", _PLAYER + 1)
    await tg.flush()
    saved = await tg.room()
    assert len(saved.deck) == 1 and saved.payload is None
    (code,) = saved.deck.values()
    assert code in {7, 14, 21}
    assert card_text(code)[0] in (result.text or "")
    await tg.tap(result, "no")
    assert (await tg.room()).deck == saved.deck
    return saved


async def _boost_then_decline(tg: _Telegram, menu: Message, saved: StoryRoom) -> None:
    (code,) = saved.deck.values()
    tg.fail_ack = True
    assert await tg.tap(menu, "deck")
    assert not tg.fail_ack
    deck = tg.shown[-1]
    assert await tg.tap(deck, "card")
    card = tg.shown[-1]
    assert card.message_id == deck.message_id
    assert await tg.tap(card, "use")
    next_game = tg.shown[-1]
    assert saved.token not in _button(next_game, "0")
    await tg.tap(next_game, f"gl:2:{saved.token}", 77)
    await asyncio.gather(
        *(tg.tap(next_game, choice, player) for player, choice in enumerate(("0", "1", "1"), 20))
    )
    await tg.flush(61)
    boosted = tg.shown[-1]
    assert boosted.text and card_echo(code) in boosted.text
    assert "Карта помогла" in boosted.text and "Все три дела сделаны" in boosted.text
    assert "🐈" not in boosted.text
    await tg.tap(boosted, "yes", 20)
    await tg.tap(boosted, "no", 21)
    await tg.tap(boosted, "yes", 22)
    await tg.tap(boosted, "yes", 21)
    await tg.flush()
    declined = await tg.room()
    assert declined.deck == saved.deck and declined.phase == "declined"


async def _remove(tg: _Telegram, saved: StoryRoom) -> None:
    await tg.command("/deck@numa_test_bot")
    await tg.tap(tg.shown[-1], "card")
    detail = tg.shown[-1]
    await tg.tap(detail, "remove", 44)
    assert tg.shown[-1] == detail
    assert await tg.tap(detail, "remove")
    confirm = tg.shown[-1]
    # Even another admin cannot use a shared confirmation button. The requesting
    # admin must also still have their privileges at the time of deletion.
    await tg.tap(confirm, "confirm", _PLAYER + 1)
    assert (await tg.room()).deck == saved.deck
    del tg.admins[_PLAYER]
    await tg.tap(confirm, "confirm")
    assert (await tg.room()).deck == saved.deck
    tg.admins[_PLAYER] = "administrator"
    await tg.tap(confirm, "confirm")
    assert not (await tg.room()).deck
    length = len(tg.shown)
    await tg.tap(detail, "use")
    assert len(tg.shown) == length


async def _topic_and_retry(tg: _Telegram) -> None:
    await tg.command("/pastlife@numa_test_bot", _FORUM, 17)
    topic = tg.shown[-1]
    assert topic.chat == _FORUM and topic.message_thread_id == 17
    await tg.tap(topic.model_copy(update={"message_thread_id": 18}), "0", 18)
    await tg.tap(topic, "1", 17)
    await tg.flush(61)
    solo = tg.shown[-1]
    assert solo.message_id == topic.message_id
    assert _button(solo, "again")
    assert solo.reply_markup and "gl:yes:" not in solo.reply_markup.model_dump_json()
    assert await tg.tap(solo, "again")
    assert _button(tg.shown[-1], "1") != _button(topic, "1")
    assert tg.shown[-1].message_thread_id == 17
    retry = tg.shown[-1]
    await tg.tap(retry, "0", 17)
    await tg.tap(retry, "1", 18)
    await tg.flush(60)
    vote = tg.shown[-1]
    await tg.tap(vote, "yes", 17)
    tg.now += timedelta(minutes=5)
    await tg.tap(vote, "yes", 18)
    await tg.flush()
    async with AsyncSession(tg.dp["database_engine"]) as session:
        row = await session.get(StoryRoom, (_FORUM.id, 17))
        assert row and row.phase == "expired" and not row.deck and row.payload is None
        assert await session.get(StoryRoom, (_FORUM.id, 18)) is None
        assert await session.scalar(select(Account.id)) is None


async def _main(schema: str) -> None:
    from app.bot.main import close_dispatcher, create_dispatcher
    from app.bot.typography import create_bot

    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"], connect_args={"server_settings": {"search_path": schema}}
    )
    settings = Settings()
    bot = create_bot(settings.telegram_bot_token.get_secret_value())
    dp = create_dispatcher(settings, engine=engine, bot=bot)
    tg = _Telegram(bot, dp)
    try:
        with (
            patch.object(bot.session, "make_request", side_effect=tg.request),
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
        ):
            menu, game = await _join(tg)
            saved = await _finish_and_vote(tg, game)
            await _boost_then_decline(tg, menu, saved)
            await _remove(tg, saved)
            await _topic_and_retry(tg)
    finally:
        await close_dispatcher(dp)
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1]))
