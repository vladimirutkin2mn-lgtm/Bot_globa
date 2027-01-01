"""Count accepted challenges and delivered scores, using the installed group router."""

import asyncio
from collections import Counter
from datetime import date

import pytest
from sqlalchemy import select

from app.db.analytics import AnalyticsEvent
from tests import test_group_compatibility_events as game_cases
from tests.test_group_compatibility import _chart
from tests.test_group_compatibility_events import (
    DONE,
    PAIR,
    START,
    Game,
    Sessions,
)

pytestmark = pytest.mark.postgres
installed_group_router = game_cases.installed_group_router

CHALLENGE = "v:d:2t"
RETRY = f"v:D:{PAIR}"
FULL = f"g2:r:{PAIR}"
QUICK = f"g2:R:{PAIR}:0.2"


async def _counts(game: Game) -> Counter[str]:
    async with game.db() as session:
        events = list(await session.scalars(select(AnalyticsEvent)))
    for event in events:
        assert event.subject_id is None
        assert event.properties == {"source": "group_add", "game": "duel"}
    return Counter(event.event_name for event in events)


@pytest.fixture
def duel(payment_db: Sessions, monkeypatch: pytest.MonkeyPatch) -> Game:
    return Game(monkeypatch, payment_db)


async def test_invalid_challenges_and_retries_do_not_start(duel: Game) -> None:
    await duel.click(101, CHALLENGE)
    assert "Нужен соперник" in str(duel.answer.await_args)
    assert not await _counts(duel)
    await duel.click(202, CHALLENGE, chat="private")
    await duel.click(202, "v:d:0")
    await duel.click(303, RETRY)
    await duel.click(101, "v:D:2t.2t")
    duel.chart.assert_not_awaited()
    duel.edit.assert_not_awaited()
    assert not await _counts(duel)


async def test_missing_charts_are_not_a_completed_duel(duel: Game) -> None:
    await duel.click(101, f"{FULL}:2")
    assert "Натальная карта пока не готова" in str(duel.answer.await_args)
    duel.edit.assert_not_awaited()
    assert not await _counts(duel)


@pytest.mark.parametrize("prefix", [FULL, QUICK])
async def test_invalid_rounds_rejected_before_reading_profiles(duel: Game, prefix: str) -> None:
    await duel.click(303, f"{prefix}:2")
    await duel.click(101, f"{prefix}:2", chat="private")
    await duel.click(101, f"{prefix.replace(PAIR, '2t.2t')}:2")
    for index in ("-1", "0", "3", "02"):
        await duel.click(202, f"{prefix}:{index}")
    duel.chart.assert_not_awaited()
    duel.edit.assert_not_awaited()
    duel.send.assert_not_awaited()
    assert not await _counts(duel)


@pytest.mark.parametrize("with_profiles", [True, False])
async def test_one_start_and_one_delivered_winner_even_after_failures(
    duel: Game, with_profiles: bool
) -> None:
    if with_profiles:
        duel.chart.return_value = _chart(date(1993, 2, 15), 11)
    duel.edit.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await duel.click(202, CHALLENGE)
    duel.cleanup.assert_not_awaited()
    assert await _counts(duel) == {START: 1}
    duel.edit.side_effect = None
    await asyncio.gather(duel.click(202, CHALLENGE), duel.click(202, CHALLENGE))
    if not with_profiles:
        await duel.click(101, duel.button("g2:z:d:"))
        await duel.click(202, duel.button("g2:z:d:"))
    assert "раунд 1/3" in str(duel.edit.await_args)
    await duel.click(101, duel.button("g2:"))
    assert "раунд 2/3" in str(duel.edit.await_args)
    last = duel.button("g2:")
    duel.edit.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await duel.click(202, last)
    duel.send.assert_not_awaited()
    assert await _counts(duel) == {START: 1}
    duel.edit.side_effect = None
    duel.send.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await duel.click(202, last)
    assert "Победитель" in str(duel.edit.await_args)
    assert await _counts(duel) == {START: 1, DONE: 1}
    assert "group:party:menu" in str(duel.cleanup.await_args)
    duel.send.side_effect = None
    await asyncio.gather(duel.click(101, last), duel.click(202, last))
    assert "p108:private:duel:astro" in str(duel.send.await_args)
    assert await _counts(duel) == {START: 1, DONE: 1}
    await duel.click(202, CHALLENGE, mid=8002)
    assert await _counts(duel) == {START: 2, DONE: 1}


async def test_old_buttons_can_resume_without_starting_again(duel: Game) -> None:
    await duel.click(101, RETRY)
    await duel.click(101, f"g2:q:d:{PAIR}:x.x")
    first = duel.button("g2:z:d:")
    await duel.click(202, first)
    assert "выбранный участник" in str(duel.answer.await_args)
    await duel.click(101, first)
    await duel.click(202, duel.button("g2:z:d:"))
    await duel.click(202, duel.button("g2:R:"))
    assert not await _counts(duel)
    await duel.click(101, duel.button("g2:R:"))
    assert await _counts(duel) == {DONE: 1}
