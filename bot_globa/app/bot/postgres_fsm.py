"""Encrypted PostgreSQL FSM storage and distributed aiogram event isolation."""

import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import (
    BaseEventIsolation,
    BaseStorage,
    StateType,
    StorageKey,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.db.fsm_models import TelegramFSMState
from app.services.pending_question_retention import (
    DRAFT_STATES,
    deadline,
    draft_text,
    private_state,
    without_draft,
)
from app.services.sensitive_content import (
    ContentPurpose,
    SensitiveContentCipher,
    SensitiveContentError,
)

logger = logging.getLogger(__name__)


class InvalidFSMDataError(ValueError):
    """Safe error raised when encrypted FSM data is not a JSON object."""


def _thread_id(key: StorageKey) -> int:
    return key.thread_id or 0


def _business_connection_id(key: StorageKey) -> str:
    return key.business_connection_id or ""


def _new_row(
    key: StorageKey,
    *,
    state: str | None = None,
    data_ciphertext: bytes | None = None,
) -> TelegramFSMState:
    return TelegramFSMState(
        bot_id=key.bot_id,
        chat_id=key.chat_id,
        user_id=key.user_id,
        thread_id=_thread_id(key),
        business_connection_id=_business_connection_id(key),
        destiny=key.destiny,
        state=state,
        data_ciphertext=data_ciphertext,
    )


def _lock_id(key: StorageKey, *, domain: bytes) -> int:
    payload = json.dumps(
        [
            key.bot_id,
            key.chat_id,
            key.user_id,
            key.thread_id,
            key.business_connection_id,
            key.destiny,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode()
    digest = hashlib.blake2b(payload, digest_size=8, person=domain).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _matches(key: StorageKey) -> tuple[ColumnElement[bool], ...]:
    return (
        TelegramFSMState.bot_id == key.bot_id,
        TelegramFSMState.chat_id == key.chat_id,
        TelegramFSMState.user_id == key.user_id,
        TelegramFSMState.thread_id == _thread_id(key),
        TelegramFSMState.business_connection_id == _business_connection_id(key),
        TelegramFSMState.destiny == key.destiny,
    )


class PostgresFSMStorage(BaseStorage):
    """Persist state and encrypted JSON data in the application's PostgreSQL database."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: SensitiveContentCipher,
        *,
        retention_days: int = 30,
    ) -> None:
        self._sessions = sessions
        self._cipher = cipher
        self._lifetime = timedelta(days=retention_days)

    async def _lock_write(self, session: AsyncSession, key: StorageKey) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _lock_id(key, domain=b"HSFSMWriteV1")},
        )

    async def _get_row(
        self,
        session: AsyncSession,
        key: StorageKey,
        *,
        for_update: bool = False,
    ) -> TelegramFSMState | None:
        statement = select(TelegramFSMState).where(*_matches(key))
        if for_update:
            statement = statement.with_for_update()
        return cast("TelegramFSMState | None", await session.scalar(statement))

    def _decode_data(self, row: TelegramFSMState | None) -> dict[str, Any]:
        if row is None or row.data_ciphertext is None:
            return {}
        value = self._cipher.decrypt_json(
            ContentPurpose.TELEGRAM_FSM_DATA,
            bytes(row.data_ciphertext),
        )
        if not isinstance(value, dict) or not all(isinstance(item, str) for item in value):
            raise InvalidFSMDataError("FSM data must be a JSON object with string keys")
        return cast("dict[str, Any]", value).copy()

    def _encode_data(self, data: Mapping[str, Any]) -> bytes | None:
        copied = dict(data)
        if not copied:
            return None
        return self._cipher.encrypt_json(ContentPurpose.TELEGRAM_FSM_DATA, copied)

    def _due(self, row: TelegramFSMState) -> bool:
        return (
            private_state(row)
            and row.data_ciphertext is not None
            and (row.draft_expires_at is not None or row.draft_checked_at != row.updated_at)
            and deadline(row, self._lifetime) <= datetime.now(UTC)
        )

    def _expired(self, row: TelegramFSMState, data: Mapping[str, Any]) -> bool:
        return self._due(row) and draft_text(data) is not None

    def _read_data(self, row: TelegramFSMState) -> dict[str, Any] | None:
        # State is loaded before every update, including successful payments.
        # Fail closed on a broken, overdue draft. Never use this fallback for writes.
        try:
            return self._decode_data(row)
        except (SensitiveContentError, InvalidFSMDataError):
            if not self._due(row) or (row.state is not None and row.state not in DRAFT_STATES):
                raise
            logger.warning("pending_question_unreadable")
            return None

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        normalized = state.state if isinstance(state, State) else state
        async with self._sessions.begin() as session:
            await self._lock_write(session, key)
            row = await self._get_row(session, key, for_update=True)
            if row is None:
                if normalized is not None:
                    session.add(_new_row(key, state=normalized))
                return
            if normalized is not None and self._due(row):
                values = self._decode_data(row)
                if draft_text(values) is not None:
                    row.data_ciphertext = self._encode_data(without_draft(values))
                    row.draft_expires_at = None
                    row.draft_checked_at = row.updated_at = datetime.now(UTC)
            row.state = normalized
            if row.state is None and row.data_ciphertext is None:
                await session.delete(row)

    async def get_state(self, key: StorageKey) -> str | None:
        async with self._sessions() as session:
            row = await self._get_row(session, key)
            if row is None:
                return None
            if row.state in DRAFT_STATES and self._due(row):
                if row.draft_expires_at is not None and row.draft_checked_at == row.updated_at:
                    return None
                values = self._read_data(row)
                if values is None or draft_text(values) is not None:
                    return None
            return row.state

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        await self._write_data(key, data, replace=True)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self._sessions() as session:
            row = await self._get_row(session, key)
            if row is None:
                return {}
            values = self._read_data(row)
            if values is None:
                return {}
            if self._expired(row, values):
                return without_draft(values)
            return values

    async def update_data(self, key: StorageKey, data: Mapping[str, Any]) -> dict[str, Any]:
        return await self._write_data(key, data, replace=False)

    async def _write_data(
        self, key: StorageKey, data: Mapping[str, Any], *, replace: bool
    ) -> dict[str, Any]:
        async with self._sessions.begin() as session:
            await self._lock_write(session, key)
            row = await self._get_row(session, key, for_update=True)
            # An unconditional clear must work even if the old envelope is unreadable.
            old = {} if replace and draft_text(data) is None else self._decode_data(row)
            expired = row is not None and self._expired(row, old)
            values = dict(data) if replace else {**old, **data}
            if expired and draft_text(values) == draft_text(old):
                values = without_draft(values)
                if row is not None and row.state in DRAFT_STATES:
                    row.state = None
            if row is None:
                if not values:
                    return {}
                row = _new_row(key)
                session.add(row)
            if private_state(row) and draft_text(values) is not None:
                if draft_text(old) == draft_text(values):
                    row.draft_expires_at = deadline(row, self._lifetime)
                else:
                    row.draft_expires_at = datetime.now(UTC) + self._lifetime
            else:
                row.draft_expires_at = None
            row.draft_checked_at = row.updated_at = datetime.now(UTC)
            row.data_ciphertext = self._encode_data(values)
            if row.state is None and row.data_ciphertext is None:
                await session.delete(row)
            return values.copy()

    async def close(self) -> None:
        """The application owns the shared SQLAlchemy engine lifecycle."""


class PostgresEventIsolation(BaseEventIsolation):
    """Serialize aiogram events for one StorageKey across worker processes."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def lock(self, key: StorageKey) -> AsyncGenerator[None, None]:
        lock_id = _lock_id(key, domain=b"HSFSMEventV1")
        acquired = False
        async with self._engine.connect() as connection:
            try:
                await connection.execute(
                    text("SELECT pg_advisory_lock(:lock_id)"),
                    {"lock_id": lock_id},
                )
                acquired = True
                yield None
            finally:
                if acquired:
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": lock_id},
                    )

    async def close(self) -> None:
        """The application owns the shared SQLAlchemy engine lifecycle."""
