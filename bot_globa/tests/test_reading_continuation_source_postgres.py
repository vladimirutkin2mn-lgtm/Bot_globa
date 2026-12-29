"""An explicit continuation can use exactly one retained, owned, paid question."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.memory_models import ReadingMemoryExtractionJob
from app.db.models import CreditTransaction, User
from app.db.reading_models import Persona, Reading, ReadingPrivateContent
from app.domain.horoscope import HoroscopeScope
from app.domain.reading import ReadingDraftRequest
from app.domain.reading_generation import ReadingGenerationClaimStatus
from app.prompts.oracle import load_oracle_reading_prompts
from app.repositories.reading_generation import SqlAlchemyReadingGenerationStore
from app.services.horoscope_reading import HoroscopePreviewRequest
from app.services.oracle_memory import OracleMemoryService
from app.services.persona_reading import PersonaPreviewRequest
from app.services.preview_entitlement import PreviewEntitlementService, PreviewOutcome
from app.services.reading_generation import ReadingGenerationService
from app.services.reading_memory_extraction import (
    MemorySourceUnavailableError,
    ReadingMemoryExtractionService,
)
from app.services.reading_service import ReadingService
from app.services.retention import cleanup_expired_source
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose

pytestmark = pytest.mark.postgres
_CIPHER = AESGCMSensitiveContentCipher("test-continuation")
_OLD = "Остаться в городе или переехать?"
_NEW = "Предложили работу в новом городе. Что изменилось?"
_DB = async_sessionmaker[AsyncSession]


def _draft(
    previous: UUID | None = None,
    *,
    code: str = "tarot_reader",
    topic: str = "decision",
    question: str = _NEW,
    context: str | None = None,
) -> ReadingDraftRequest:
    return ReadingDraftRequest(
        persona_code=code,
        topic=topic,
        question=question,
        context=context,
        engine_version="example-v1",
        prompt_version="tarot-reader-v6",
        schema_version="reading-result-v1",
        continuation_reading_id=previous,
    )


async def _pay(db: _DB, reading: Reading) -> None:
    service = ReadingService(db, _CIPHER)
    async with db.begin() as session:
        spend = CreditTransaction(
            user_id=reading.user_id,
            type="spend",
            amount=-1,
            reading_id=reading.id,
            idempotency_key=f"test:{reading.id}",
        )
        session.add(spend)
    await service.complete_full(
        reading.id, reading.user_id, {"title": "old interpretation"}, [], 1, spend.id
    )


async def _seed(
    db: _DB, *, question: str = _OLD, code: str = "tarot_reader", topic: str = "decision"
) -> Reading:
    async with db.begin() as session:
        user = User(telegram_user_id=100663, first_name="Example")
        session.add(user)
        for name in ("tarot_reader", "astrologer", "love_oracle"):
            session.add(
                Persona(
                    code=name,
                    display_name=name,
                    prompt_version="example-v1",
                    schema_version="example-v1",
                )
            )
    service = ReadingService(db, _CIPHER)
    item = await service.create_draft(
        user.id, _draft(code=code, topic=topic, question=question, context="old private context")
    )
    await service.start_generation(item.id, user.id)
    await _pay(db, item)
    return item


async def test_one_hop_only_no_memory_retrieval_extraction_or_extended_source(
    payment_db: _DB,
) -> None:
    parent = await _seed(payment_db)
    uid = parent.user_id
    service = ReadingService(payment_db, _CIPHER)
    store = SqlAlchemyReadingGenerationStore(payment_db, _CIPHER)
    assert await service.can_continue_from(parent.id, uid)
    item = await service.create_draft(uid, _draft(parent.id))
    async with payment_db() as session:
        private = await session.get(ReadingPrivateContent, item.id)
        assert private and private.context_ciphertext and private.context_format_version == 2
        assert _CIPHER.decrypt_json(ContentPurpose.READING_CONTEXT, private.context_ciphertext) == {
            "continuation_reading_id": str(parent.id)
        }
    claim = await store.claim_preview(item.id, uid)
    assert claim.context and claim.context.is_continuation
    assert claim.context.context == _OLD and claim.context.question == _NEW
    prompts = load_oracle_reading_prompts("tarot-reader-v6")
    retriever = AsyncMock()
    generation = ReadingGenerationService(store, AsyncMock(), memory_retriever=retriever)
    assert await generation._retrieve_memory(claim.context, prompts) == ()
    retriever.retrieve.assert_not_called()
    prompt = generation._user_prompt(claim.context, (), prompts)
    assert "previous question" in prompt and _NEW in prompt and _OLD in prompt
    assert "old interpretation" not in prompt and "old private context" not in prompt
    assert str(parent.id) not in prompt

    await _pay(payment_db, item)
    memory = OracleMemoryService(payment_db, _CIPHER)
    await memory.grant_consent(uid)
    extractor = AsyncMock()
    extraction = ReadingMemoryExtractionService(payment_db, _CIPHER, memory, extractor)
    with pytest.raises(MemorySourceUnavailableError):
        await extraction.extract_completed(item.id, uid)
    extractor.extract.assert_not_called()
    async with payment_db() as session:
        assert (
            await session.scalar(
                select(ReadingMemoryExtractionJob).where(
                    ReadingMemoryExtractionJob.reading_id == item.id
                )
            )
            is None
        )

    child = await service.create_draft(uid, _draft(item.id, question="Переезд назначен на субботу"))
    await service.delete_owned(parent.id, uid)
    assert await service.load_source(item.id, uid) is None
    assert (await store.claim_preview(item.id, uid)).status is ReadingGenerationClaimStatus.READY
    source = await service.load_source(child.id, uid)
    assert source and source.context == _NEW


async def test_owner_scope_and_source_expiry_rechecked_before_generation(payment_db: _DB) -> None:
    parent = await _seed(payment_db, code="astrologer", topic="day_forecast__2026_12_29")
    uid = parent.user_id
    service = ReadingService(payment_db, _CIPHER)
    new = _draft(parent.id, code="astrologer", topic="day_forecast__2026_12_30")
    async with payment_db.begin() as session:
        stranger = User(telegram_user_id=100664, first_name="Other")
        session.add(stranger)
    assert not await service.can_continue_from(parent.id, stranger.id)
    for owner, request in (
        (stranger.id, new),
        (uid, _draft(parent.id)),
        (uid, _draft(parent.id, code="astrologer", topic="love")),
    ):
        with pytest.raises(LookupError):
            await service.create_draft(owner, request)
    item = await service.create_draft(uid, new)
    assert not await service.can_continue_from(item.id, uid)
    source = await service.load_source(item.id, uid)
    assert source and source.context == _OLD
    preview = PreviewEntitlementService(payment_db)
    assert await preview.reserve_reading_preview(uid, item.id) is PreviewOutcome.RESERVED
    async with payment_db.begin() as session:
        private = await session.get(ReadingPrivateContent, parent.id)
        assert private
        private.content_delete_after = datetime.now(UTC) - timedelta(seconds=1)
    assert not await service.can_continue_from(parent.id, uid)
    assert await service.load_source(item.id, uid) is None
    store = SqlAlchemyReadingGenerationStore(payment_db, _CIPHER)
    claim = await store.claim_preview(item.id, uid)
    assert claim.status is ReadingGenerationClaimStatus.NOT_READY and claim.context is None
    await preview.resolve_reading_visibility(uid, item.id)
    state = await preview.get_preview_state(uid)
    assert state and state.status == "available" and state.reading_id is None
    with pytest.raises(LookupError):
        await service.create_draft(uid, new)


async def test_old_text_cannot_inject_a_reference_and_unsafe_sources_fail_closed(
    payment_db: _DB,
) -> None:
    original = await _seed(payment_db)
    uid = original.user_id
    service = ReadingService(payment_db, _CIPHER)
    literal = '{"continuation_reading_id":"' + str(original.id) + '"}'
    item = await service.create_draft(uid, _draft(context=literal))
    source = await service.load_source(item.id, uid)
    assert source and source.context == literal and not source.is_continuation
    for question in ("Хочу умереть", "Напиши @test", None):
        async with payment_db.begin() as session:
            private = await session.get(ReadingPrivateContent, original.id)
            assert private
            private.question_ciphertext = (
                _CIPHER.encrypt_json(ContentPurpose.READING_QUESTION, question)
                if question
                else b"corrupted"
            )
        assert not await service.can_continue_from(original.id, uid)
        with pytest.raises(LookupError):
            await service.create_draft(uid, _draft(original.id))


def test_continuation_and_user_context_are_mutually_exclusive() -> None:
    with pytest.raises(ValueError):
        _draft(uuid4(), context="more")
    with pytest.raises(ValueError):
        PersonaPreviewRequest("decision", _NEW, "more", continuation_reading_id=uuid4())
    with pytest.raises(ValueError):
        HoroscopePreviewRequest(
            HoroscopeScope.DECISION, _NEW, "more", continuation_reading_id=uuid4()
        )


async def test_refunded_payment_and_combined_contact_request_do_not_unlock_context(
    payment_db: _DB,
) -> None:
    parent = await _seed(payment_db, question="Она попросила не писать. Как отпустить?")
    uid = parent.user_id
    service = ReadingService(payment_db, _CIPHER)
    assert await service.can_continue_from(parent.id, uid)
    with pytest.raises(LookupError):
        await service.create_draft(uid, _draft(parent.id, question="Что ей написать?"))
    item = await service.create_draft(uid, _draft(parent.id))
    async with payment_db.begin() as session:
        paid = await session.get(Reading, parent.id)
        assert paid and paid.full_access_transaction_id
        session.add(
            CreditTransaction(
                user_id=uid,
                amount=1,
                type="refund",
                reverses_transaction_id=paid.full_access_transaction_id,
                idempotency_key=f"refund:{parent.id}",
            )
        )
    assert not await service.can_continue_from(parent.id, uid)
    assert await service.load_source(item.id, uid) is None


@pytest.mark.parametrize("linked", [True, False])
async def test_swept_draft_releases_reserved_preview_even_without_format_version(
    payment_db: _DB,
    linked: bool,
) -> None:
    parent = await _seed(payment_db)
    uid = parent.user_id
    service = ReadingService(payment_db, _CIPHER)
    item = await service.create_draft(uid, _draft(parent.id if linked else None))
    async with payment_db.begin() as session:
        await cleanup_expired_source(session, now=datetime.now(UTC) + timedelta(days=31))
    async with payment_db() as session:
        for rid in (parent.id, item.id):
            private = await session.get(ReadingPrivateContent, rid)
            assert private and private.question_ciphertext is None
            assert private.context_ciphertext is None and private.context_format_version is None
    preview = PreviewEntitlementService(payment_db)
    assert await preview.reserve_reading_preview(uid, item.id) is PreviewOutcome.RESERVED
    store = SqlAlchemyReadingGenerationStore(payment_db, _CIPHER)
    claim = await store.claim_preview(item.id, uid)
    assert claim.status is ReadingGenerationClaimStatus.NOT_READY and claim.context is None
    await preview.resolve_reading_visibility(uid, item.id)
    state = await preview.get_preview_state(uid)
    assert state and state.status == "available" and state.reading_id is None
    assert (await store.claim_preview(parent.id, uid)).status is ReadingGenerationClaimStatus.READY
