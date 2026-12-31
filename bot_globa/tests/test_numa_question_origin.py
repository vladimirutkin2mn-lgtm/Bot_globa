"""The request that created the reading decides origin, never the last entry."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import daily_personal_topic_handlers as quick
from app.bot import horoscope_handlers, horoscope_intent
from app.bot.home_question import HOME_QUESTION
from app.bot.numa_runtime_analytics import typed_question
from app.bot.persona_flows import TAROT_FLOW
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.reading_share_handlers import SHARE_INTAKE_KEY
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY
from app.bot.states import DIRECT_MODE_KEY
from app.db.analytics import AnalyticsEvent
from app.providers.analytics import OracleProductEvent
from app.providers.analytics_postgres import PostgresAnalyticsClient
from app.providers.numa_product_analytics import (
    ProductAnalyticsContractError,
    ProductFunnelEvent,
    QuestionOrigin,
    validate_numa_product_event,
)
from app.providers.numa_reading_projection import intake_origin, project_personal_reading_event
from app.services.oracle_product_analytics import OracleProductAnalytics
from tests.test_personal_astrology_question import _chat, _click, _submit
from tests.test_reading_followup_delivery import _message
from tests.test_reading_update import UpdateChat


def _project(persona: str = "tarot_reader") -> dict[str, str]:
    projected = project_personal_reading_event(
        OracleProductEvent.READING_STARTED.value,
        {"persona_code": persona, "reading_id": str(uuid4())},
        {"flow": "personal", "source": "daily_horoscope"},
    )
    assert projected is not None
    return projected[1]


def _capture_origin(creation: AsyncMock, persona: str = "tarot_reader") -> list[str]:
    captured: list[str] = []

    def project(*args: object, **kwargs: object) -> None:
        captured.append(_project(persona)["intake_origin"])

    creation.side_effect = project
    return captured


def test_older_entry_is_not_evidence_for_new_origin() -> None:
    question = _project()
    assert question["source"] == "daily_horoscope"
    assert question["intake_origin"] == "unknown"
    legacy = {key: value for key, value in question.items() if key != "intake_origin"}
    accepted = ProductFunnelEvent.QUESTION_ACCEPTED.value
    assert validate_numa_product_event(accepted, legacy) == legacy
    for bad in (
        {**question, "intake_origin": "personal-sentinel"},
        {**question, "intake_origin": "daily"},
        {**question, "flow": "group"},
    ):
        with pytest.raises(ProductAnalyticsContractError) as exc:
            validate_numa_product_event(accepted, bad)
        assert "sentinel" not in str(exc.value)
    with pytest.raises(ProductAnalyticsContractError):
        validate_numa_product_event(ProductFunnelEvent.ENTRY.value, question)


async def test_origin_is_isolated_even_on_error_and_concurrent_dispatch() -> None:
    async def run(origin: QuestionOrigin) -> str:
        with intake_origin(origin):
            await asyncio.sleep(0)
            return _project("astrologer")["intake_origin"]

    values = await asyncio.gather(*(run(o) for o in QuestionOrigin))
    assert values == ["direct", "daily", "unknown"]
    with pytest.raises(TimeoutError), intake_origin(QuestionOrigin.DAILY):
        raise TimeoutError
    assert _project()["intake_origin"] == "unknown"
    for message in (
        _message("group"),
        _message().model_copy(update={"via_bot": _message().from_user}),
        _message().model_copy(update={"reply_to_message": _message()}),
    ):
        with typed_question(message, QuestionOrigin.DIRECT):
            assert _project()["intake_origin"] == "unknown"


@pytest.mark.parametrize(
    ("draft", "expected"),
    [
        ({HOME_QUESTION: True}, "direct"),
        ({DIRECT_MODE_KEY: "tarot"}, "direct"),
        ({SHARE_INTAKE_KEY: True}, "unknown"),
        ({DIRECT_MODE_KEY: "auto", PENDING_QUESTION_KEY: "earlier"}, "unknown"),
        ({}, "unknown"),
    ],
)
async def test_only_known_intake_can_mark_a_new_message_direct(
    monkeypatch: pytest.MonkeyPatch, draft: dict[str, object], expected: str
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.state.set_data(draft)
    captured = _capture_origin(chat.generate)
    await _submit(chat, AsyncMock(), "Стоит ли мне перейти в смежный проект?")
    assert captured == [expected]
    assert "intake_origin" not in await chat.state.get_data()


@pytest.mark.parametrize("story", [False, True])
async def test_shared_tarot_menu_requires_independent_evidence(
    monkeypatch: pytest.MonkeyPatch, story: bool
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.state.set_data({"topic": "general_forecast"})
    if story:
        await chat.state.update_data({STORY_CONTINUATION_ID_KEY: str(uuid4())})
    captured = _capture_origin(chat.generate)
    await PersonaReadingHandlers(TAROT_FLOW).receive_question(
        _message(), chat.state, chat.onboarding, {}, 30
    )
    assert captured == ["direct" if story else "unknown"]


@pytest.mark.parametrize("mode", ["Учесть прошлый вопрос", "Начать без прошлого вопроса"])
async def test_explicit_history_continuation_is_direct(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    chat = UpdateChat(monkeypatch)
    chat.item = replace(chat.item, topic="general_forecast")
    chat.history.ready_metadata.return_value = (chat.item,)
    action = (await chat.open_result())[mode]
    await chat.choose(action)
    captured = _capture_origin(chat.generate)
    await chat.submit()
    assert captured == ["direct"]


@pytest.mark.parametrize("mode", ["focus", "custom", "typed", "independent"])
async def test_day_topic_alone_does_not_imply_daily(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    chat, services = _chat(monkeypatch)
    monkeypatch.setattr(quick, "show_screen", chat.screen)
    monkeypatch.setattr(horoscope_intent, "show_screen", chat.screen)
    monkeypatch.setattr(horoscope_handlers.HoroscopeHandlers, "_deliver", AsyncMock())
    captured = _capture_origin(services.use_case.create_preview, "astrologer")
    if mode == "independent":
        await chat.state.set_data({"topic": "day_forecast"})
    else:
        await horoscope_intent.remember_horoscope_intent(
            chat.state, horoscope_intent.DAY_FORECAST_INTENT
        )
        assert await horoscope_intent.resume_horoscope_intent(_message(), chat.state)
    if mode == "focus":
        await quick.choose_personal_day_focus(
            _click("astro:day:focus:work"),
            chat.state,
            chat.onboarding,
            services.use_case,
            services.renderer,
            "1 сеанс",
            30,
        )
    else:
        if mode == "custom":
            await quick.ask_custom_personal_day_question(_click("astro:day:custom"), chat.state)
        await horoscope_handlers.HoroscopeHandlers().receive_question(
            _message(),
            chat.state,
            chat.onboarding,
            services.use_case,
            services.renderer,
            "1 сеанс",
            30,
        )
    assert captured == ["direct" if mode == "independent" else "daily"]
    assert _project()["intake_origin"] == "unknown"


async def test_first_accepted_origin_survives_retry_without_leaking_to_next_question(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    client = PostgresAnalyticsClient(payment_db)
    analytics = OracleProductAnalytics(client)
    uid, rid, other = uuid4(), uuid4(), uuid4()
    entry = _project()
    entry.pop("intake_origin")
    await client.track(str(uid), ProductFunnelEvent.ENTRY.value, entry)
    props = {"persona_code": "astrologer", "topic_code": "day_forecast", "reading_id": str(rid)}
    with intake_origin(QuestionOrigin.DIRECT):
        await analytics.track(uid, OracleProductEvent.READING_STARTED, props)
    with intake_origin(QuestionOrigin.DAILY):
        await analytics.track(uid, OracleProductEvent.READING_STARTED, props)
        await analytics.track(uid, OracleProductEvent.READING_PREVIEW_READY, props)
    await analytics.track(
        uid, OracleProductEvent.READING_STARTED, {**props, "reading_id": str(other)}
    )
    async with payment_db() as db:
        rows = (
            await db.scalars(select(AnalyticsEvent).where(AnalyticsEvent.subject_id == str(uid)))
        ).all()
    accepted = [
        e.properties for e in rows if e.event_name == ProductFunnelEvent.QUESTION_ACCEPTED.value
    ]
    assert len(accepted) == 2
    assert {e["entity_id"]: e["intake_origin"] for e in accepted} == {
        str(rid): "direct",
        str(other): "unknown",
    }
    assert all(e["source"] == "daily_horoscope" for e in accepted)
    assert all(
        "intake_origin" not in row.properties
        for row in rows
        if row.event_name != ProductFunnelEvent.QUESTION_ACCEPTED.value
    )
