"""Serialize one shared game per chat/topic, independent of Telegram delivery."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from secrets import token_hex

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.group_story import StoryRoom
from app.domain.group_story import SCENE_COUNT, card_code, resolve_story
from app.services.sensitive_content import (
    ContentPurpose,
    FingerprintingSensitiveContentCipher,
    SensitiveContentError,
)

logger = logging.getLogger(__name__)

_SCOPE = ContentPurpose.GROUP_STORY
PLAY_TIME = timedelta(minutes=1)
VOTE_TIME = timedelta(minutes=5)
_REPLAY_TIME = timedelta(hours=24)
_LIVE = ("play", "vote")
_LEFT = -1


@dataclass(frozen=True, slots=True)
class RoomKey:
    chat_id: int
    topic_id: int


@dataclass(slots=True)
class _Round:
    # Per-round fingerprints only. At reveal, replace moves with consent flags.
    players: dict[str, int] = field(default_factory=dict)
    boost: str = ""
    boost_code: int | None = None
    counts: list[int] = field(default_factory=list)
    code: int = 0
    cat: int | None = None
    bonus: int | None = None


@dataclass(frozen=True, slots=True)
class Board:
    """Only public fields may cross the rendering boundary."""

    key: RoomKey
    token: str
    message_id: int
    scene: int
    phase: str
    players: int
    approvals: int
    boost: int | None
    counts: tuple[int, ...]
    code: int
    cat: int | None
    bonus: int | None


def _board(room: StoryRoom, game: _Round) -> Board:
    return Board(
        RoomKey(room.chat_id, room.topic_id),
        room.token,
        room.message_id,
        room.scene,
        room.phase,
        sum(value != _LEFT for value in game.players.values()),
        sum(game.players.values()) if room.phase == "vote" else 0,
        game.boost_code,
        tuple(game.counts),
        game.code,
        game.cat,
        game.bonus,
    )


def _finish(room: StoryRoom, game: _Round, phase: str, now: datetime) -> None:
    game.players.clear()
    room.phase = phase
    room.deadline = now + _REPLAY_TIME


def _expire(room: StoryRoom, game: _Round, now: datetime) -> None:
    """Reveal at the original deadline. Downtime cannot prolong personal data retention."""
    assert room.deadline is not None
    if room.phase == "play":
        moves = [v for v in game.players.values() if v != _LEFT]
        if len(moves) < 2:
            _finish(room, game, "short", now)
            return
        result = resolve_story(moves, boosted=game.boost_code is not None)
        game.cat, game.bonus = result.cat, result.bonus
        game.code = card_code(room.scene, result.mask)
        game.counts = [moves.count(i) for i in range(3)]
        if game.code in room.deck.values():
            _finish(room, game, "known", now)
            return
        game.players = {k: 0 for k, v in game.players.items() if v != _LEFT}
        room.phase = "vote"
        room.deadline += VOTE_TIME
    if room.deadline <= now:
        _finish(room, game, "expired", now)


class GroupStoryService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: FingerprintingSensitiveContentCipher,
    ) -> None:
        self._sessions = sessions
        self._cipher = cipher
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def _read(self, room: StoryRoom) -> _Round | None:
        # One damaged envelope must not roll back other rooms or block the edit queue.
        try:
            if room.payload is not None:
                value = self._cipher.decrypt_json(_SCOPE, room.payload)
                if isinstance(value, dict):
                    return _Round(**value)
        except (SensitiveContentError, TypeError):
            pass
        logger.warning("group_story_state_unreadable")
        room.phase = "unreachable"
        room.deadline = self.clock() + _REPLAY_TIME
        room.payload = room.edit_at = None
        return None

    def _write(self, room: StoryRoom, game: _Round, now: datetime) -> None:
        room.payload = self._cipher.encrypt_json(_SCOPE, asdict(game))
        # Coalesce bursts of taps and respect a previous retry-after.
        if room.edit_at is None:
            room.edit_at = now

    def confirmation(self, key: RoomKey, message_id: int, handle: str, user_id: int) -> str:
        return self._cipher.fingerprint_json(
            _SCOPE, ["delete", key.chat_id, key.topic_id, message_id, handle, user_id]
        )[:20]

    async def deck(self, key: RoomKey) -> dict[str, int]:
        async with self._sessions() as session:
            room = await session.get(StoryRoom, (key.chat_id, key.topic_id))
            return dict(room.deck) if room else {}

    async def remove(self, key: RoomKey, handle: str) -> bool:
        async with self._sessions.begin() as session:
            room = await session.get(StoryRoom, (key.chat_id, key.topic_id), with_for_update=True)
            if not room or handle not in room.deck:
                return False
            if room.phase == "play" and (game := self._read(room)):
                now = self.clock()
                # The deadline, not the worker tick, determines whether the card helped.
                if room.deadline and room.deadline <= now:
                    _expire(room, game, now)
                    self._write(room, game, now)
                elif game.boost == handle:
                    game.boost, game.boost_code = "", None
                    self._write(room, game, now)
            room.deck = {k: v for k, v in room.deck.items() if k != handle}
            if not room.deck and room.phase == "idle":
                await session.delete(room)
            return True

    async def start(
        self,
        key: RoomKey,
        publish: Callable[[Board], Awaitable[int]],
        *,
        previous: tuple[int, str] | None = None,
        boost: str = "",
    ) -> str:
        # Serialize concurrent /pastlife and button starts through first publication.
        # A failed send rolls back. A stray keyboard without its committed ID is inert.
        async with self._sessions.begin() as session:
            if not previous and not boost:
                await session.execute(
                    insert(StoryRoom)
                    .values(
                        chat_id=key.chat_id,
                        topic_id=key.topic_id,
                        deck={},
                        phase="idle",
                        scene=-1,
                        token="",
                        message_id=0,
                        failures=0,
                    )
                    .on_conflict_do_nothing()
                )
            room = await session.get(StoryRoom, (key.chat_id, key.topic_id), with_for_update=True)
            if not room or (boost and boost not in room.deck):
                return "stale"
            if previous and previous != (room.message_id, room.token):
                return "stale"
            if room.phase in _LIVE or room.edit_at:
                return "busy"
            if previous and (room.deadline is None or room.deadline <= self.clock()):
                return "stale"
            room.token = token_hex(12)
            room.scene = (room.scene + 1) % SCENE_COUNT
            room.phase = "play"
            room.failures = 0
            game = _Round(boost=boost, boost_code=room.deck.get(boost))
            room.payload = self._cipher.encrypt_json(_SCOPE, asdict(game))
            room.message_id = await publish(_board(room, game))
            room.deadline = self.clock() + PLAY_TIME
            return "started"

    async def act(
        self, key: RoomKey, message_id: int, token: str, user_id: int, action: str
    ) -> str:
        async with self._sessions.begin() as session:
            room = await session.get(StoryRoom, (key.chat_id, key.topic_id), with_for_update=True)
            if not room or (room.token, room.message_id) != (token, message_id):
                return "stale"
            now = self.clock()
            if room.phase not in _LIVE or not room.deadline or room.deadline <= now:
                return "stale"
            game = self._read(room)
            if not game:
                return "stale"
            actor = self._cipher.fingerprint_json(_SCOPE, ["move", token, user_id])
            value = game.players.get(actor)
            if room.phase == "play":
                if value == _LEFT:
                    return "left"
                if action in ("0", "1", "2"):
                    if value is not None:
                        return f"mine:{room.scene}:{value}"
                    game.players[actor] = int(action)
                    reply = f"picked:{room.scene}:{action}"
                elif action in ("mine", "leave"):
                    if value is None:
                        return "choose"
                    if action == "mine":
                        return f"mine:{room.scene}:{value}"
                    game.players[actor] = _LEFT
                    reply = "left"
                else:
                    return "stale"
            elif value is None:
                return "spectator"
            elif action == "no":
                _finish(room, game, "declined", now)
                reply = "declined"
            elif action == "yes":
                if value:
                    return "approved"
                game.players[actor] = 1
                reply = "approved"
                if all(game.players.values()):
                    room.deck = {**room.deck, token_hex(12): game.code}
                    _finish(room, game, "saved", now)
                    reply = "saved"
            else:
                return "stale"
            self._write(room, game, now)
            return reply

    async def advance(self) -> None:
        """Commit deadlines and erase votes even when Telegram is unavailable."""
        async with self._sessions.begin() as session:
            rooms = await session.scalars(
                select(StoryRoom)
                .where(StoryRoom.deadline <= self.clock())
                .order_by(StoryRoom.deadline)
                .limit(100)
                .with_for_update(skip_locked=True)
            )
            for room in rooms:
                now = self.clock()
                if room.phase in _LIVE:
                    game = self._read(room)
                    if not game:
                        continue
                    _expire(room, game, now)
                    self._write(room, game, now)
                elif room.deck:
                    room.token, room.message_id, room.phase = "", 0, "idle"
                    room.deadline = room.payload = room.edit_at = None
                else:
                    await session.delete(room)

    async def deliver_one(self, edit: Callable[[Board], Awaitable[int]]) -> bool:
        """Lock one dirty board through its bounded edit, so older edits cannot win.

        The transport returns zero on success, a retry delay or -1 for an unreachable
        message. All retries target the original Telegram message, including after restart.
        """
        async with self._sessions.begin() as session:
            room = await session.scalar(
                select(StoryRoom)
                .where(StoryRoom.edit_at <= self.clock())
                .order_by(StoryRoom.edit_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if not room:
                return False
            game = self._read(room)
            if not game:
                return True
            now = self.clock()
            if room.phase in _LIVE and room.deadline and room.deadline <= now:
                # A preceding edit may have blocked past the deadline. Commit the
                # transition before delivery instead of redisplaying expired buttons.
                _expire(room, game, now)
                self._write(room, game, now)
                return True
            delay = await edit(_board(room, game))
            now = self.clock()
            if delay > 0:
                room.failures += 1
                if room.failures < 8:
                    room.edit_at = now + timedelta(seconds=max(delay, 2**room.failures))
                    return True
            if delay:
                _finish(room, game, "unreachable", now)
            room.edit_at = None
            room.failures = 0
            if room.phase not in _LIVE:
                room.payload = None
            return True
