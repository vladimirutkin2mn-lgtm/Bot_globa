"""PostgreSQL coverage for the independent encrypted Reading domain."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Analysis, AnalysisPrivateContent, User
from app.db.reading_models import Persona, Reading, ReadingPrivateContent, ReadingSymbol
from app.deployment import DeploymentSettings
from app.domain.reading import (
    InvalidReadingTransitionError,
    ReadingDraftRequest,
    ReadingStatus,
    ReadingSymbolInput,
    SymbolOrientation,
)
from app.domain.reading_generation import ReadingGenerationClaimStatus
from app.repositories.reading_generation import SqlAlchemyReadingGenerationStore
from app.services.credits_service import CreditsService
from app.services.reading_service import PersonaUnavailableError, ReadingService
from app.services.retention import RetentionResult, cleanup_expired_source
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from app.workers.maintenance import run_once

pytestmark = pytest.mark.postgres


async def _seed(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[User, User, Persona]:
    async with sessions.begin() as session:
        owner = User(telegram_user_id=880001, first_name="Owner")
        stranger = User(telegram_user_id=880002, first_name="Stranger")
        persona = Persona(
            code="tarot_reader",
            display_name="Таролог",
            prompt_version="tarot-v1",
            schema_version="reading-result-v1",
        )
        session.add_all((owner, stranger, persona))
        await session.flush()
        return owner, stranger, persona


def _request(*, persona_code: str = "tarot_reader") -> ReadingDraftRequest:
    return ReadingDraftRequest(
        persona_code=persona_code,
        topic="decision",
        question="Что мне сейчас важно увидеть?",
        context="Я выбираю между двумя рабочими предложениями.",
        engine_version="reading-v1",
        prompt_version="tarot-v1",
        schema_version="reading-result-v1",
        cost_units=0,
    )


def _symbols() -> list[ReadingSymbolInput]:
    return [
        ReadingSymbolInput(
            symbol_id="major_02",
            position="current_influence",
            orientation=SymbolOrientation.REVERSED,
            catalog_version="tarot-v1",
        ),
        ReadingSymbolInput(
            symbol_id="major_06",
            position="next_step",
            orientation=SymbolOrientation.UPRIGHT,
            catalog_version="tarot-v1",
        ),
    ]


async def test_reading_lifecycle_encrypts_content_and_purges_on_delete(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    cipher = AESGCMSensitiveContentCipher("reading-postgres-test-key-material")
    service = ReadingService(payment_db, cipher, retention_days=7)

    reading = await service.create_draft(owner.id, _request())
    assert reading.status == ReadingStatus.DRAFT.value
    assert await service.load_source(reading.id, owner.id) is not None

    async with payment_db() as session:
        private = await session.get(ReadingPrivateContent, reading.id)
        assert private is not None
        assert private.question_ciphertext is not None
        assert b"important" not in private.question_ciphertext
        assert "Что мне".encode() not in private.question_ciphertext
        assert private.context_ciphertext is not None
        assert "рабочими".encode() not in private.context_ciphertext

    await service.start_generation(reading.id, owner.id)
    result: dict[str, object] = {
        "title": "Выбор",
        "practical_step": "Сравнить обратимость решений",
    }
    preview = await service.complete_preview(reading.id, owner.id, result, _symbols())
    assert preview.status == ReadingStatus.PREVIEW_READY.value
    assert preview.access_level == "preview"
    assert await service.load_result(reading.id, owner.id) == result

    credits = CreditsService(payment_db)
    await credits.grant(owner.id, 1, "reading-service-paid-grant")
    spent = await credits.spend_reading(owner.id, reading.id, 1)
    assert spent.transaction_id is not None
    full = await service.promote_full_access(reading.id, owner.id, 1, spent.transaction_id)
    assert full.status == ReadingStatus.FULL_READY.value
    assert full.access_level == "full"
    assert full.cost_units == 1
    assert full.full_access_transaction_id == spent.transaction_id
    assert await service.load_result(reading.id, owner.id) == result

    deleted = await service.delete_owned(reading.id, owner.id)
    assert deleted.status == ReadingStatus.DELETED.value
    assert await service.load_source(reading.id, owner.id) is None
    assert await service.load_result(reading.id, owner.id) is None

    async with payment_db() as session:
        stored = await session.get(Reading, reading.id)
        private = await session.get(ReadingPrivateContent, reading.id)
        symbol_count = await session.scalar(
            select(func.count())
            .select_from(ReadingSymbol)
            .where(ReadingSymbol.reading_id == reading.id)
        )
        assert stored is not None and stored.deleted_at is not None
        assert private is not None and private.content_deleted_at is not None
        assert private.question_ciphertext is None
        assert private.context_ciphertext is None
        assert private.result_ciphertext is None
        assert symbol_count == 0


async def test_reading_ownership_and_persona_availability_are_enforced(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, stranger, _ = await _seed(payment_db)
    cipher = AESGCMSensitiveContentCipher("reading-ownership-test-key-material")
    service = ReadingService(payment_db, cipher)
    reading = await service.create_draft(owner.id, _request())

    assert await service.load_source(reading.id, stranger.id) is None
    with pytest.raises(LookupError, match="owned reading not found"):
        await service.start_generation(reading.id, stranger.id)
    with pytest.raises(PersonaUnavailableError):
        await service.create_draft(owner.id, _request(persona_code="disabled_oracle"))

    async with payment_db.begin() as session:
        disabled = Persona(
            code="disabled_oracle",
            display_name="Disabled",
            prompt_version="disabled-v1",
            schema_version="reading-result-v1",
            enabled=False,
        )
        session.add(disabled)
    with pytest.raises(PersonaUnavailableError):
        await service.create_draft(owner.id, _request(persona_code="disabled_oracle"))


async def test_failed_generation_can_retry_but_ready_reading_cannot_restart(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    service = ReadingService(
        payment_db,
        AESGCMSensitiveContentCipher("reading-retry-test-key-material"),
    )
    reading = await service.create_draft(owner.id, _request())

    await service.start_generation(reading.id, owner.id)
    failed = await service.fail_generation(reading.id, owner.id, "provider_timeout")
    assert failed.status == ReadingStatus.FAILED.value
    assert failed.failure_code == "provider_timeout"

    await service.start_generation(reading.id, owner.id)
    ready = await service.complete_preview(
        reading.id,
        owner.id,
        {"title": "Retry succeeded"},
        _symbols(),
    )
    assert ready.status == ReadingStatus.PREVIEW_READY.value

    with pytest.raises(InvalidReadingTransitionError):
        await service.start_generation(reading.id, owner.id)


async def test_duplicate_symbol_positions_are_rejected_atomically(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    service = ReadingService(
        payment_db,
        AESGCMSensitiveContentCipher("reading-symbol-test-key-material"),
    )
    reading = await service.create_draft(owner.id, _request())
    await service.start_generation(reading.id, owner.id)
    duplicate = [
        ReadingSymbolInput(
            symbol_id="major_01",
            position="same_position",
            catalog_version="tarot-v1",
        ),
        ReadingSymbolInput(
            symbol_id="major_02",
            position="same_position",
            catalog_version="tarot-v1",
        ),
    ]

    with pytest.raises(ValueError, match="duplicate reading symbol position"):
        await service.complete_preview(reading.id, owner.id, {"title": "Invalid"}, duplicate)

    async with payment_db() as session:
        stored = await session.get(Reading, reading.id)
        private = await session.get(ReadingPrivateContent, reading.id)
        assert stored is not None and stored.status == ReadingStatus.GENERATING.value
        assert private is not None and private.result_ciphertext is None


async def test_reading_expiry_blocks_reuse_and_sweeps_only_due_sources(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    cipher = AESGCMSensitiveContentCipher("test-retention-reading")
    service = ReadingService(payment_db, cipher)
    expired = await service.create_draft(owner.id, _request())
    current = await service.create_draft(owner.id, _request())
    cutoff = datetime.now(UTC)
    async with payment_db.begin() as session:
        private = await session.get(ReadingPrivateContent, expired.id)
        assert private is not None
        private.content_delete_after = cutoff

    # A late sweep must not let a retry use the original question in the meantime.
    assert await service.load_source(expired.id, owner.id) is None
    store = SqlAlchemyReadingGenerationStore(payment_db, cipher)
    claim = await store.claim_preview(expired.id, owner.id)
    assert claim.status is ReadingGenerationClaimStatus.NOT_READY
    async with payment_db() as session:
        assert await cleanup_expired_source(session, now=cutoff, dry_run=True) == RetentionResult(
            1, 0
        )
        private = await session.get(ReadingPrivateContent, expired.id)
        assert private is not None and private.question_ciphertext and private.context_ciphertext
    async with payment_db() as session:
        assert await cleanup_expired_source(session, now=cutoff) == RetentionResult(1, 1)
    async with payment_db() as session:
        private = await session.get(ReadingPrivateContent, expired.id)
        assert private is not None and private.question_ciphertext is None
        assert private.context_ciphertext is None
        assert private.question_format_version is None and private.context_format_version is None
        assert private.content_delete_after is None
        assert await cleanup_expired_source(session, now=cutoff) == RetentionResult(0, 0)
    assert await service.load_source(current.id, owner.id) is not None


async def test_concurrent_reading_sweeps_partition_the_batch(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    service = ReadingService(payment_db, AESGCMSensitiveContentCipher("test-retention-race"))
    drafts = [await service.create_draft(owner.id, _request()) for _ in range(2)]
    cutoff = datetime.now(UTC) + timedelta(days=31)

    async def second_worker(first_ids: tuple[UUID, ...]) -> None:
        assert len(first_ids) == 1
        async with payment_db() as session:
            result = await cleanup_expired_source(session, now=cutoff, batch_size=2)
            assert result == RetentionResult(1, 1)
            locked = await session.get(ReadingPrivateContent, first_ids[0])
            assert locked is not None and locked.question_ciphertext is not None

    async with asyncio.timeout(10), payment_db() as session:
        result = await cleanup_expired_source(
            session, now=cutoff, batch_size=1, after_lock=second_worker
        )
        assert result == RetentionResult(1, 1)
    for draft in drafts:
        assert await service.load_source(draft.id, owner.id) is None


async def test_maintenance_shares_one_budget_and_skips_busy_readings(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, _ = await _seed(payment_db)
    service = ReadingService(payment_db, AESGCMSensitiveContentCipher("mixed-retention-test"))
    draft = await service.create_draft(owner.id, _request())
    async with payment_db.begin() as session:
        legacy = Analysis(user_id=owner.id, status="draft", intake_step="complete")
        session.add(legacy)
        await session.flush()
        source = await session.get(ReadingPrivateContent, draft.id)
        assert source is not None
        source.content_delete_after = datetime.now(UTC)
        session.add(
            AnalysisPrivateContent(
                analysis_id=legacy.id,
                source_ciphertext=b"expired",
                source_delete_after=datetime.now(UTC),
            )
        )
    config = DeploymentSettings(maintenance_batch_size=1)
    assert (await run_once(payment_db, config)).retention == RetentionResult(1, 1)
    async with asyncio.timeout(10), payment_db.begin() as session:
        old = await session.get(Analysis, legacy.id)
        assert old is not None and old.status == "deleted"
        await session.get(Reading, draft.id, with_for_update=True)
        source = await session.get(ReadingPrivateContent, draft.id)
        assert source is not None and source.question_ciphertext is not None
        assert (await run_once(payment_db, config)).retention == RetentionResult(0, 0)
    assert (await run_once(payment_db, config)).retention == RetentionResult(1, 1)
