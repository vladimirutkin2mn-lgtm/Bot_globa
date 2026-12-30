"""A paid Horoscope reuses the exact preview, including its validated fact bundle."""

from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.reading_models import Reading, ReadingPrivateContent, ReadingSymbol
from app.domain.horoscope import ASTROLOGY_READING_SCHEMA_VERSION, HoroscopeScope
from app.services.credits_service import CreditsService
from app.services.horoscope_reading import HoroscopePreviewRequest, HoroscopeReadingUseCase
from app.services.monetized_reading import MonetizedReadingService, MonetizedReadingStatus
from app.services.persona_reading import READING_RESULT_SCHEMA_VERSION
from app.services.preview_entitlement import PreviewEntitlementService, ReadingPreviewVisibility
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_service import ReadingService
from app.services.sensitive_content import ContentPurpose
from tests.test_horoscope_reading_postgres import GoldenHoroscopeLLM, _generation, _setup
from tests.test_monetized_reading_postgres import _ready_reading
from tests.test_reading_followup_postgres import AnalyticsRecorder, SequenceLLM, answer_payload

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize(
    "scope",
    [
        HoroscopeScope.NATAL_PROFILE,
        HoroscopeScope.DAY_FORECAST,
        HoroscopeScope.WEEK_FORECAST,
        HoroscopeScope.MONTH_FORECAST,
    ],
)
async def test_unlock_and_follow_up_on_the_saved_horoscope(
    payment_db: async_sessionmaker[AsyncSession],
    scope: HoroscopeScope,
) -> None:
    user, cipher, profiles = await _setup(payment_db, 897011)
    readings = ReadingService(payment_db, cipher)
    llm = GoldenHoroscopeLLM()
    followup_llm = SequenceLLM(answer_payload(["title"]))
    followups = ReadingFollowUpService(
        payment_db,
        cipher,
        followup_llm,
        AnalyticsRecorder(),
        "fake",
        "test",
        prompt_version="reading_followup_v2",
    )
    use_case = HoroscopeReadingUseCase.from_services(
        readings,
        _generation(payment_db, cipher, profiles, llm),
        entitlements=PreviewEntitlementService(payment_db),
        followups=followups,
    )
    preview = await use_case.create_preview(
        user.id, HoroscopePreviewRequest(topic=scope, question="Какие привычки полезно замечать?")
    )
    assert preview.session is None
    reading_id = preview.reading_id
    assert preview.generation.result is not None and preview.generation.facts is not None
    credits = CreditsService(payment_db)
    monetized = MonetizedReadingService(
        payment_db, credits, readings, 1, expected_schema=ASTROLOGY_READING_SCHEMA_VERSION
    )
    question = "Что стоит попробовать?"
    assert (
        await followups.ask(reading_id, user.id, question)
    ).status is ReadingFollowUpStatus.NOT_ELIGIBLE
    assert (
        await monetized.unlock_full(reading_id, uuid4())
    ).status is MonetizedReadingStatus.NOT_FOUND
    blocked = await monetized.unlock_full(reading_id, user.id)
    assert blocked.status is MonetizedReadingStatus.INSUFFICIENT_CREDITS
    assert blocked.result is None

    await credits.grant(user.id, 2, "paid-horoscope")
    wrong_route = MonetizedReadingService(
        payment_db, credits, readings, 1, expected_schema=READING_RESULT_SCHEMA_VERSION
    )
    assert (
        await wrong_route.unlock_full(reading_id, user.id)
    ).status is MonetizedReadingStatus.CORRUPTED_RESULT
    assert await credits.balance(user.id) == 2
    unlocked = await monetized.unlock_full(reading_id, user.id)
    assert unlocked.status is MonetizedReadingStatus.FULL_COMPLETED
    assert unlocked.result == preview.generation.result
    assert unlocked.newly_unlocked
    again = await monetized.unlock_full(reading_id, user.id)
    assert again.result == unlocked.result and not again.newly_unlocked
    replay = await use_case.generate_existing_preview(reading_id, user.id)
    assert replay.visibility is ReadingPreviewVisibility.FULL
    assert replay.session is not None and replay.session.remaining == 3
    assert replay.session.expires_at is not None
    assert replay.generation.idempotent
    assert replay.generation.result == unlocked.result
    assert replay.generation.facts == preview.generation.facts

    assert (
        await followups.ask(reading_id, uuid4(), question)
    ).status is ReadingFollowUpStatus.NOT_ELIGIBLE
    answer = await followups.ask(reading_id, user.id, question)
    assert answer.status is ReadingFollowUpStatus.COMPLETED
    assert (await followups.inspect(reading_id, user.id)).remaining_questions == 2
    reopened = await use_case.generate_existing_preview(reading_id, user.id)
    assert reopened.session is not None and reopened.session.remaining == 2
    assert reopened.session.expires_at == replay.session.expires_at
    assert reopened.session.has_replay and reopened.generation.result == replay.generation.result
    assert followup_llm.calls == 1
    prompt = followup_llm.requests[0].user_prompt
    assert preview.generation.result.overview in prompt
    assert "calculated_at_utc" not in prompt and "Amsterdam private birth marker" not in prompt
    assert len(llm.requests) == 1
    assert await credits.balance(user.id) == 1


async def test_horoscope_button_cannot_spend_for_an_ordinary_reading(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, readings, ready = await _ready_reading(payment_db, telegram_user_id=897012)
    credits = CreditsService(payment_db)
    await credits.grant(user.id, 1, "wrong-route")
    horoscope = MonetizedReadingService(
        payment_db, credits, readings, 1, expected_schema=ASTROLOGY_READING_SCHEMA_VERSION
    )
    assert (
        await horoscope.unlock_full(ready.id, user.id)
    ).status is MonetizedReadingStatus.CORRUPTED_RESULT
    assert await credits.balance(user.id) == 1


@pytest.mark.parametrize(
    "damage", ["version", "bare", "facts", "reference", "schema", "topic", "ciphertext", "symbols"]
)
async def test_corruption_blocks_spend_and_preserves_a_paid_question(
    payment_db: async_sessionmaker[AsyncSession],
    damage: str,
) -> None:
    user, cipher, profiles = await _setup(payment_db, 897013)
    readings = ReadingService(payment_db, cipher)
    llm = GoldenHoroscopeLLM()
    use_case = HoroscopeReadingUseCase.from_services(
        readings, _generation(payment_db, cipher, profiles, llm)
    )
    preview = await use_case.create_preview(
        user.id,
        HoroscopePreviewRequest(topic=HoroscopeScope.NATAL_PROFILE, question="Что замечать?"),
    )
    reading_id = preview.reading_id
    valid = await readings.load_result(reading_id, user.id)
    assert valid is not None
    damaged = deepcopy(valid)
    result = damaged["result"]
    facts = damaged["facts"]
    assert isinstance(result, dict) and isinstance(facts, dict)
    if damage == "version":
        damaged["envelope_version"] = "unsupported"
    elif damage == "bare":
        damaged = result
    elif damage == "facts":
        facts["natal_engine_version"] = "different"
    elif damage == "reference":
        result["interpretations"][0]["fact_ids"] = ["natal:planet:missing"]

    async def replace_result(*, corrupt: bool) -> None:
        async with payment_db.begin() as session:
            row = await session.get(Reading, reading_id)
            content = await session.get(ReadingPrivateContent, reading_id)
            assert row is not None and content is not None
            row.schema_version = (
                READING_RESULT_SCHEMA_VERSION
                if corrupt and damage == "schema"
                else ASTROLOGY_READING_SCHEMA_VERSION
            )
            row.topic = (
                HoroscopeScope.LOVE.value
                if corrupt and damage == "topic"
                else HoroscopeScope.NATAL_PROFILE.value
            )
            content.result_ciphertext = cipher.encrypt_json(
                ContentPurpose.READING_RESULT, damaged if corrupt else valid
            )
            if corrupt and damage == "ciphertext":
                content.result_ciphertext = b"malformed"
            if damage == "symbols":
                if corrupt:
                    session.add(
                        ReadingSymbol(
                            reading_id=reading_id,
                            ordinal=0,
                            symbol_id="test",
                            position="test",
                            catalog_version="test",
                        )
                    )
                else:
                    await session.execute(
                        delete(ReadingSymbol).where(ReadingSymbol.reading_id == reading_id)
                    )

    credits = CreditsService(payment_db)
    await credits.grant(user.id, 2, "corrupt-horoscope")
    monetized = MonetizedReadingService(payment_db, credits, readings, 1)
    await replace_result(corrupt=True)
    blocked = await monetized.unlock_full(reading_id, user.id)
    assert blocked.status is (
        MonetizedReadingStatus.NOT_FOUND
        if damage == "symbols"
        else MonetizedReadingStatus.CORRUPTED_RESULT
    )
    assert blocked.result is None
    assert await credits.balance(user.id) == 2
    await replace_result(corrupt=False)
    assert (await monetized.unlock_full(reading_id, user.id)).newly_unlocked

    await replace_result(corrupt=True)
    followup_llm = SequenceLLM()
    followups = ReadingFollowUpService(
        payment_db,
        cipher,
        followup_llm,
        AnalyticsRecorder(),
        "fake",
        "test",
        prompt_version="reading_followup_v2",
    )
    answer = await followups.ask(reading_id, user.id, "Что стоит попробовать?")
    assert answer.status is ReadingFollowUpStatus.NOT_ELIGIBLE
    assert (await followups.inspect(reading_id, user.id)).remaining_questions == 3
    assert followup_llm.calls == 0 and len(llm.requests) == 1
    assert await credits.balance(user.id) == 1
