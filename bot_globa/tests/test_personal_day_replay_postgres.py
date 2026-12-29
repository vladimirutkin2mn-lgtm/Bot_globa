"""The daily preset is a shortcut to the same reading, never an authorization to spend."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.reading_models import Reading, ReadingPrivateContent
from app.domain.horoscope import ASTROLOGY_READING_SCHEMA_VERSION, HoroscopeScope
from app.domain.personal_day import PERSONAL_DAILY_FOCUS_QUESTIONS
from app.services.credits_service import CreditsService, RefundOutcome
from app.services.horoscope_reading import HoroscopePreviewRequest, HoroscopeReadingUseCase
from app.services.monetized_reading import MonetizedReadingService
from app.services.preview_entitlement import PreviewEntitlementService, ReadingPreviewVisibility
from app.services.reading_offer import ReadingAction, ReadingOffers
from app.services.reading_service import OracleReleaseUnavailableError, ReadingService
from tests.test_birth_profile_postgres import _user
from tests.test_horoscope_reading_postgres import (
    GoldenHoroscopeLLM,
    _generation,
    _private_profile,
    _setup,
)
from tests.test_oracle_release_controls_postgres import _controls

pytestmark = pytest.mark.postgres
_DAY = date(2026, 12, 30)


def _preset(focus: str = "work") -> HoroscopePreviewRequest:
    return HoroscopePreviewRequest(
        topic=HoroscopeScope.DAY_FORECAST,
        reference_date=_DAY,
        personal_day_focus=focus,
        question=PERSONAL_DAILY_FOCUS_QUESTIONS[focus],
    )


async def test_concurrent_preset_and_paid_reopen_preserve_one_reading(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, cipher, profiles = await _setup(payment_db, 897610)
    llm = GoldenHoroscopeLLM()
    readings = ReadingService(payment_db, cipher, release_controls=_controls(rate_limit=1))
    use_case = HoroscopeReadingUseCase.from_services(
        readings,
        _generation(payment_db, cipher, profiles, llm),
        entitlements=PreviewEntitlementService(payment_db),
        offers=ReadingOffers(payment_db, 1),
    )
    outcomes = await asyncio.wait_for(
        asyncio.gather(*(use_case.create_preview(user.id, _preset()) for _ in range(6))), timeout=10
    )
    preview = await use_case.create_preview(user.id, _preset())
    assert {o.reading_id for o in outcomes} == {preview.reading_id}
    assert preview.visibility is ReadingPreviewVisibility.PREVIEW
    assert preview.generation.idempotent and len(llm.requests) == 1
    with pytest.raises(OracleReleaseUnavailableError):
        await use_case.create_preview(user.id, _preset("money"))

    credits = CreditsService(payment_db)
    await credits.grant(user.id, 2, "personal-day")
    paid = MonetizedReadingService(
        payment_db, credits, readings, 1, expected_schema=ASTROLOGY_READING_SCHEMA_VERSION
    )
    assert (await paid.unlock_full(preview.reading_id, user.id)).newly_unlocked
    # Source retention must not erase access to the purchased result.
    async with payment_db.begin() as session:
        private = await session.get(ReadingPrivateContent, preview.reading_id)
        assert private is not None
        private.question_ciphertext = private.question_format_version = None
        private.content_delete_after = None
        original = await session.get(Reading, preview.reading_id)
        assert original is not None
        anchor = original.updated_at

    replay = await use_case.create_preview(user.id, _preset())
    assert replay.reading_id == preview.reading_id
    assert replay.action is ReadingAction.REOPEN
    assert replay.visibility is ReadingPreviewVisibility.FULL
    assert replay.generation.facts == preview.generation.facts
    assert replay.generation.result == preview.generation.result
    assert len(llm.requests) == 1 and await credits.balance(user.id) == 1
    async with payment_db() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Reading).where(Reading.user_id == user.id)
            )
            == 1
        )
        assert (
            await session.scalar(select(Reading.updated_at).where(Reading.id == replay.reading_id))
            == anchor
        )


async def test_identity_excludes_free_questions_and_separates_profiles_and_days(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, cipher, profiles = await _setup(payment_db, 897611)
    other = await _user(payment_db, 897612)
    await profiles.grant_consent(other.id)
    await profiles.save(other.id, _private_profile())
    readings = ReadingService(payment_db, cipher)
    llm = GoldenHoroscopeLLM()
    case = HoroscopeReadingUseCase.from_services(
        readings, _generation(payment_db, cipher, profiles, llm)
    )
    custom = replace(_preset(), personal_day_focus=None)
    results = [
        await case.create_preview(user.id, request)
        for request in (
            custom,
            _preset(),
            custom,
            _preset("love"),
            replace(_preset(), reference_date=_DAY + timedelta(days=1)),
        )
    ]
    assert (await case.create_preview(user.id, _preset())).reading_id == results[1].reading_id
    results.append(await case.create_preview(other.id, _preset()))
    await profiles.save(user.id, replace(_private_profile(), birth_date=date(1991, 4, 18)))
    changed = await case.create_preview(user.id, _preset())
    results.append(changed)
    assert (await case.create_preview(user.id, _preset())).reading_id == changed.reading_id
    await readings.delete_owned(changed.reading_id, user.id)
    fresh = await case.create_preview(user.id, _preset())
    results.append(fresh)
    assert (await case.create_preview(user.id, _preset())).reading_id == fresh.reading_id
    await profiles.revoke_consent(user.id)
    with pytest.raises((LookupError, PermissionError)):
        await case.create_preview(user.id, _preset())
    assert len({r.reading_id for r in results}) == len(results) == len(llm.requests)
    assert all(r.generation.result is not None for r in results)


async def test_refund_does_not_reauthorize_or_respend_on_preset(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, cipher, profiles = await _setup(payment_db, 897613)
    readings = ReadingService(payment_db, cipher)
    llm = GoldenHoroscopeLLM()
    case = HoroscopeReadingUseCase.from_services(
        readings,
        _generation(payment_db, cipher, profiles, llm),
        entitlements=PreviewEntitlementService(payment_db),
        offers=ReadingOffers(payment_db, 1),
    )
    preview = await case.create_preview(user.id, _preset())
    credits = CreditsService(payment_db)
    await credits.grant(user.id, 1, "recover-personal-day")
    spend = await credits.spend_reading(user.id, preview.reading_id, 1)
    assert spend.transaction_id is not None
    refund = await credits.refund_reading_if_not_full(
        user.id, preview.reading_id, spend.transaction_id, 1
    )
    assert refund is RefundOutcome.REFUNDED
    again = await case.create_preview(user.id, _preset())
    assert again.reading_id == preview.reading_id and len(llm.requests) == 1
    assert again.action is ReadingAction.CHECK
    assert again.visibility is ReadingPreviewVisibility.PREVIEW
    assert await credits.balance(user.id) == 1
    # A stale full flag cannot override a reversed ledger entry.
    async with payment_db.begin() as session:
        row = await session.get(Reading, preview.reading_id)
        assert row is not None
        row.status, row.access_level = "full_ready", "full"
        row.cost_units, row.full_access_transaction_id = 1, spend.transaction_id
    with pytest.raises((LookupError, PermissionError)):
        await case.create_preview(user.id, _preset())
    assert await credits.balance(user.id) == 1 and len(llm.requests) == 1


async def test_failed_preset_needs_new_admission_even_after_a_concurrent_lookup(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    from tests.test_horoscope_reading_postgres import AlteredChartHoroscopeLLM

    user, cipher, profiles = await _setup(payment_db, 897614)
    blocked = ReadingService(
        payment_db, cipher, release_controls=_controls(daily_cap=4, reservation=4)
    )
    generation = _generation(
        payment_db, cipher, profiles, AlteredChartHoroscopeLLM(), max_repair_attempts=0
    )
    entitlements = PreviewEntitlementService(payment_db)
    case = HoroscopeReadingUseCase.from_services(blocked, generation, entitlements=entitlements)
    failed = await case.create_preview(user.id, _preset())
    assert failed.generation.failure_code is not None
    with pytest.raises(OracleReleaseUnavailableError):
        await case.create_preview(user.id, _preset())
    llm = GoldenHoroscopeLLM()
    recovered = HoroscopeReadingUseCase.from_services(
        ReadingService(payment_db, cipher),
        _generation(payment_db, cipher, profiles, llm),
        entitlements=entitlements,
    )
    # A concurrent lookup found the first draft before it transitioned to failed.
    stale = await recovered.generate_existing_preview(failed.reading_id, user.id, allow_retry=False)
    assert stale.generation.result is None and not llm.requests
    ready = await recovered.create_preview(user.id, _preset())
    assert ready.reading_id != failed.reading_id and len(llm.requests) == 1
    assert ready.visibility is ReadingPreviewVisibility.PREVIEW

    credits = CreditsService(payment_db)
    await credits.grant(user.id, 1, "paid-after-failure")
    paid = MonetizedReadingService(
        payment_db,
        credits,
        ReadingService(payment_db, cipher),
        1,
        expected_schema=ASTROLOGY_READING_SCHEMA_VERSION,
    )
    assert (await paid.unlock_full(ready.reading_id, user.id)).newly_unlocked
    old_button = await recovered.generate_existing_preview(failed.reading_id, user.id)
    assert old_button.generation.result is None
    opened = await recovered.create_preview(user.id, _preset())
    assert opened.reading_id == ready.reading_id
    assert opened.visibility is ReadingPreviewVisibility.FULL
    assert len(llm.requests) == 1 and await credits.balance(user.id) == 0


async def test_refund_and_preset_replay_do_not_deadlock(
    payment_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refund insert needs the owner's FK lock while the replay also locks the reading."""
    from typing import Any

    from app.db.models import User

    user, cipher, profiles = await _setup(payment_db, 897615)
    llm = GoldenHoroscopeLLM()
    credits = CreditsService(payment_db)
    case = HoroscopeReadingUseCase.from_services(
        ReadingService(payment_db, cipher),
        _generation(payment_db, cipher, profiles, llm),
        entitlements=PreviewEntitlementService(payment_db),
        offers=ReadingOffers(payment_db, 1),
    )
    first = await case.create_preview(user.id, _preset())
    await credits.grant(user.id, 1, "preset-overlap")
    spent = await credits.spend_reading(user.id, first.reading_id, 1)
    assert spent.transaction_id is not None

    reading_locked = asyncio.Event()
    owner_locked = asyncio.Event()
    original = AsyncSession.scalar

    async def overlap(session: AsyncSession, *args: Any, **kwargs: Any) -> object:
        result = await original(session, *args, **kwargs)
        if result == user.id or isinstance(result, User):
            owner_locked.set()
        if isinstance(result, Reading) and result.id == first.reading_id:
            reading_locked.set()
            # With the wrong order, pause the refund until the replay owns User.
            await asyncio.wait_for(owner_locked.wait(), timeout=5)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", overlap)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        refund = group.create_task(
            credits.refund_reading_if_not_full(user.id, first.reading_id, spent.transaction_id, 1)
        )
        await reading_locked.wait()
        replay = group.create_task(case.create_preview(user.id, _preset()))

    assert refund.result() is RefundOutcome.REFUNDED
    assert replay.result().reading_id == first.reading_id
    assert replay.result().visibility is ReadingPreviewVisibility.PREVIEW
    assert await credits.balance(user.id) == 1
    assert len(llm.requests) == 1


async def test_first_followup_and_paid_preset_replay_do_not_deadlock(
    payment_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reservation inserts a row with foreign keys to user and reading."""
    from typing import Any

    from app.db.models import User
    from app.services.reading_followup import ReadingFollowUpService
    from tests.test_reading_followup_postgres import AnalyticsRecorder, SlowLLM

    user, cipher, profiles = await _setup(payment_db, 897621)
    llm = GoldenHoroscopeLLM()
    readings = ReadingService(payment_db, cipher)
    case = HoroscopeReadingUseCase.from_services(
        readings,
        _generation(payment_db, cipher, profiles, llm),
        entitlements=PreviewEntitlementService(payment_db),
        offers=ReadingOffers(payment_db, 1),
    )
    first = await case.create_preview(user.id, _preset())
    credits = CreditsService(payment_db)
    await credits.grant(user.id, 1, "first-followup-overlap")
    paid = MonetizedReadingService(
        payment_db, credits, readings, 1, expected_schema=ASTROLOGY_READING_SCHEMA_VERSION
    )
    assert (await paid.unlock_full(first.reading_id, user.id)).newly_unlocked
    followups = ReadingFollowUpService(
        payment_db, cipher, SlowLLM(), AnalyticsRecorder(), "fake", "fake-model"
    )

    reading_locked = asyncio.Event()
    owner_locked = asyncio.Event()
    original = AsyncSession.scalar

    async def overlap(session: AsyncSession, *args: Any, **kwargs: Any) -> object:
        result = await original(session, *args, **kwargs)
        if result == user.id or isinstance(result, User):
            owner_locked.set()
        if (
            isinstance(result, Reading)
            and result.id == first.reading_id
            and not reading_locked.is_set()
        ):
            reading_locked.set()
            # With the wrong order the replay now holds User while waiting on Reading.
            await asyncio.wait_for(owner_locked.wait(), timeout=5)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", overlap)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        reserve = group.create_task(
            followups._reserve(first.reading_id, user.id, "Что стоит обдумать?")
        )
        await reading_locked.wait()
        replay = group.create_task(case.create_preview(user.id, _preset()))

    assert reserve.result().claim_id is not None
    assert replay.result().reading_id == first.reading_id
    assert replay.result().visibility is ReadingPreviewVisibility.FULL
    assert await credits.balance(user.id) == 0
    assert len(llm.requests) == 1
