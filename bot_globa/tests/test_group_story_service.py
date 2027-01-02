"""PostgreSQL races, the privacy boundary at reveal and restartable delivery."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.group_story import StoryRoom
from app.services.group_story import Board, GroupStoryService, RoomKey
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose

pytestmark = pytest.mark.postgres
_ROOM = RoomKey(-900, 0)
_CIPHER = AESGCMSensitiveContentCipher("story-test-only")
Sessions = async_sessionmaker[AsyncSession]


def _service(sessions: Sessions, clock: Callable[[], datetime]) -> GroupStoryService:
    service = GroupStoryService(sessions, _CIPHER)
    service.clock = clock
    return service


async def _snapshot(sessions: Sessions) -> StoryRoom | None:
    async with sessions() as session:
        return await session.get(StoryRoom, (_ROOM.chat_id, _ROOM.topic_id))


async def _delivered(board: Board) -> int:
    return 0


async def test_simultaneous_starts_restart_consent_and_cleanup(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    published: list[Board] = []

    async def publish(board: Board) -> int:
        published.append(board)
        return 42

    starts = await asyncio.gather(*[service.start(_ROOM, publish) for _ in range(3)])
    assert sorted(starts) == ["busy", "busy", "started"]
    assert len(published) == 1
    token = published[0].token

    async def tap(user: int, choice: str) -> str:
        return await service.act(_ROOM, 42, token, user, choice)

    pair = await asyncio.gather(tap(1, "2"), tap(1, "0"))
    assert sorted(item.split(":")[0] for item in pair) == ["mine", "picked"]
    assert (await tap(2, "1")).startswith("picked")
    assert await tap(2, "yes") == "stale"
    now += timedelta(seconds=60)
    assert await tap(3, "0") == "stale"
    assert await tap(2, "leave") == "stale"
    service = _service(payment_db, lambda: now)
    await asyncio.gather(service.advance(), service.advance())
    row = await _snapshot(payment_db)
    assert row and row.phase == "vote" and row.payload
    data = _CIPHER.decrypt_json(ContentPurpose.GROUP_STORY, row.payload)
    assert isinstance(data, dict)
    assert list(data["players"].values()) == [0, 0]
    assert all(len(player) == 64 for player in data["players"])
    assert await service.deliver_one(_delivered)
    votes = await asyncio.gather(tap(1, "yes"), tap(2, "yes"), tap(1, "yes"))
    assert votes.count("saved") == 1
    deck = await service.deck(_ROOM)
    (handle,) = deck
    assert deck[handle] == 7
    assert await tap(1, "no") == "stale"
    assert not await service.remove(RoomKey(_ROOM.chat_id, 2), handle)
    assert await service.deliver_one(_delivered)
    row = await _snapshot(payment_db)
    assert row and not row.payload
    now += timedelta(days=1)
    await service.advance()
    assert await service.start(_ROOM, publish, previous=(42, token)) == "stale"
    assert await service.deck(_ROOM) == deck
    assert await service.remove(_ROOM, handle)
    assert await _snapshot(payment_db) is None


async def test_deadline_refusal_and_abandoned_message(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    games: list[Board] = []

    async def publish(board: Board) -> int:
        games.append(board)
        return len(games)

    async def tap(user: int, action: str) -> str:
        return await service.act(_ROOM, len(games), games[-1].token, user, action)

    async def missing(board: Board) -> int:
        return -1

    for case in ("expired", "declined", "offline", "missing"):
        assert await service.start(_ROOM, publish) == "started"
        await tap(42, "2")
        await tap(43, "2")
        if case == "missing":
            assert await service.deliver_one(missing)
        else:
            now += timedelta(seconds=380 if case == "offline" else 60)
            await service.advance()
            if case != "offline":
                assert await service.deliver_one(_delivered)
                assert await tap(42, "yes") == "approved"
                if case == "declined":
                    assert await tap(42, "no") == "declined"
                else:
                    now += timedelta(minutes=5)
                    assert await tap(43, "yes") == "stale"
                    await service.advance()
                assert await tap(43, "yes") == "stale"
            assert await service.deliver_one(_delivered)
        state = await _snapshot(payment_db)
        assert state and state.phase == {"offline": "expired", "missing": "unreachable"}.get(
            case, case
        )
        assert not state.deck and state.payload is None and state.edit_at is None
    now += timedelta(days=1)
    await service.advance()
    assert await _snapshot(payment_db) is None


async def test_deletion_revokes_boost_and_cannot_target_new_save(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    games: list[Board] = []
    results: list[Board] = []

    async def publish(board: Board) -> int:
        games.append(board)
        return len(games)

    async def reveal(board: Board) -> int:
        results.append(board)
        return 0

    async def tap(user: int, action: str) -> str:
        return await service.act(_ROOM, len(games), games[-1].token, user, action)

    handle = ""
    for i in range(4):
        assert await service.start(_ROOM, publish, boost=handle if i == 1 else "") == "started"
        await tap(41, "1")
        await tap(42, "1")
        if i == 1:
            assert games[-1].boost
            assert await service.remove(_ROOM, handle)
        now += timedelta(seconds=61)
        await service.advance()
        assert await service.deliver_one(reveal)
        assert not results[-1].boost and results[-1].bonus is None
        if i in (0, 3):
            await tap(41, "yes")
            assert await tap(42, "yes") == "saved"
            if not i:
                (handle,) = await service.deck(_ROOM)
        else:
            await tap(41, "no")
        assert await service.deliver_one(_delivered)
    assert results[0].code == results[-1].code
    assert not await service.remove(_ROOM, handle)
    assert await service.start(_ROOM, publish, boost=handle) == "stale"
    assert list((await service.deck(_ROOM)).values()) == [results[-1].code]


async def test_remove_after_deadline_cannot_rewrite_ending(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    boards: list[Board] = []

    async def collect(board: Board) -> int:
        boards.append(board)
        return 0

    async def publish(board: Board) -> int:
        boards.append(board)
        return 1

    await service.start(_ROOM, publish)
    token = boards[0].token
    for player in (1, 2):
        await service.act(_ROOM, 1, token, player, "0")
    now += timedelta(minutes=1)
    await service.advance()
    await service.deliver_one(_delivered)
    for player in (1, 2):
        await service.act(_ROOM, 1, token, player, "yes")
    await service.deliver_one(_delivered)
    (handle,) = await service.deck(_ROOM)
    await service.start(_ROOM, publish, boost=handle)
    token = boards[-1].token
    for player, action in enumerate(("0", "1", "1")):
        await service.act(_ROOM, 1, token, player, action)
    now += timedelta(seconds=61)
    assert await service.remove(_ROOM, handle)
    await service.advance()
    assert await service.deliver_one(collect)
    assert boards[-1].code == 14 and boards[-1].bonus == 2 and boards[-1].boost == 5
    assert await service.act(_ROOM, 1, token, 1, "yes") == "approved"
    assert await service.deliver_one(collect)
    assert boards[-1].boost == 5 and not await service.deck(_ROOM)


async def test_unreadable_round_cannot_block_other_topics(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    rooms = [RoomKey(_ROOM.chat_id, i) for i in range(3)]
    messages: list[Board] = []

    async def publish(board: Board) -> int:
        messages.append(board)
        return 55

    for key in rooms:
        await service.start(key, publish)
        await service.act(key, 55, messages[-1].token, 22, "1")
    async with payment_db.begin() as session:
        for index in (0, 1):
            room = await session.get(StoryRoom, (_ROOM.chat_id, index))
            assert room
            room.payload = b"bad"
            if index:
                room.deadline = now + timedelta(minutes=2)
    now += timedelta(seconds=61)
    await service.advance()
    while await service.deliver_one(_delivered):
        pass
    async with payment_db() as session:
        for i, phase in enumerate(("unreachable", "unreachable", "short")):
            room = await session.get(StoryRoom, (_ROOM.chat_id, i))
            assert room and room.phase == phase and room.edit_at is None and room.payload is None


async def test_slow_previous_edit_cannot_publish_expired_buttons(payment_db: Sessions) -> None:
    now = datetime.now(UTC)
    service = _service(payment_db, lambda: now)
    boards: list[Board] = []

    async def publish(board: Board) -> int:
        boards.append(board)
        return 99

    async def deliver(board: Board) -> int:
        boards.append(board)
        return 0

    await service.start(_ROOM, publish)
    for i in range(2):
        await service.act(_ROOM, 99, boards[0].token, i, str(i))
    # The deadline crosses after advance() but before this board's turn to edit.
    await service.advance()
    now += timedelta(minutes=1)
    assert await service.deliver_one(deliver)
    assert [b.phase for b in boards] == ["play"]
    assert await service.deliver_one(deliver)
    assert [b.phase for b in boards] == ["play", "vote"]
    assert not await service.deliver_one(deliver)
