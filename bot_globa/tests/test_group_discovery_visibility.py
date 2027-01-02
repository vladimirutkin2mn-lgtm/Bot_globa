"""A private invitation should promise only games discoverable from the group menu."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot import group_p1_08 as p1
from app.providers.analytics import AnalyticsClient


async def test_friends_invite_does_not_advertise_hidden_story_games(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = User(id=42, is_bot=False, first_name="Player")
    message = Message(
        message_id=100,
        date=datetime.now(UTC),
        chat=Chat(id=actor.id, type="private"),
        from_user=actor,
    )
    callback = CallbackQuery(
        id="friends",
        from_user=actor,
        message=message,
        data="menu:friends",
        chat_instance="test",
    )
    bot = cast(
        "Bot", SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot")))
    )
    state = cast("FSMContext", object())
    analytics = cast("AnalyticsClient", SimpleNamespace(track=AsyncMock()))
    shown = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(p1, "show_screen", shown)

    await p1.friends_entry(callback, state, analytics)
    first = shown.await_args
    assert first
    await p1.friends_add(callback.model_copy(update={"data": "friends:add"}), bot, state, analytics)
    second = shown.await_args
    assert second

    for screen in (first, second):
        text = screen.args[2].lower()
        assert "прошлую жизнь" not in text
        assert "прошлая жизнь" not in text
        assert "колода" not in text
        assert "колоду" not in text
        assert "совместимост" in text or "астро-дуэл" in text

    assert first.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "friends:add"
    assert (
        second.kwargs["reply_markup"].inline_keyboard[0][0].url
        == "https://t.me/test_bot?startgroup=party"
    )
