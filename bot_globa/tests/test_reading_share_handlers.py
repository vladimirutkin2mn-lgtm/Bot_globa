"""Paid-reading sharing must stay owner-gated, anonymous and attributable to Numa."""

import json
from datetime import UTC, datetime
from html import unescape
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.persona_flows import TAROT_FLOW
from app.bot.reading_share_handlers import (
    MAX_PUBLIC_SHARE_LENGTH,
    SHARE_CONFIRM_PREFIX,
    SHARE_ENTRY_PAYLOAD,
    SHARE_FORMAT,
    SHARE_RENDERER_VERSION,
    _owned_share_card,
    _share_card_from_payload,
    build_telegram_share_url,
    confirm_reading_share,
    preview_reading_share,
    render_public_share,
    render_share_preview,
    share_offer_keyboard,
)
from app.domain.horoscope import (
    AstrologyInterpretation,
    AstrologyReadingResult,
    HoroscopeLimitation,
    HoroscopeScope,
)
from app.domain.reading_result import (
    ReadingResult,
    ReadingSafetyAssessment,
    ReadingScenario,
    ShareCardPayload,
)
from app.repositories.readings import ReadingSource
from app.services.horoscope_storage import serialize_horoscope
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload


def _card(
    short_text: str = "Ситуация меняется не от ожидания, а от одного ясного шага.",
) -> ShareCardPayload:
    return ShareCardPayload(
        headline="Иногда развилка важнее ответа",
        short_text=short_text,
    )


def _reading_payload() -> dict[str, object]:
    result = ReadingResult(
        title="Разбор",
        opening="В ситуации есть напряжение.",
        symbols=[],
        patterns=["Главный паттерн уже виден."],
        possible_scenarios=[
            ReadingScenario(
                scenario="Ситуация станет яснее.",
                conditions=["Появится прямой разговор."],
            )
        ],
        reflection_questions=[],
        practical_step="Сформулировать один прямой вопрос.",
        uncertainty_note="Это один из возможных взглядов.",
        share_card=_card(),
        safety=ReadingSafetyAssessment(high_risk_detected=False, categories=[]),
    )
    return result.model_dump(mode="json")


def _astrology_payload() -> dict[str, object]:
    result = AstrologyReadingResult(
        title="Прогноз на сегодня",
        scope=HoroscopeScope.DAY_FORECAST,
        facts_digest="a" * 64,
        overview="Сегодня полезно не торопить решение.",
        interpretations=[
            AstrologyInterpretation(
                fact_ids=["fact:one"],
                text="Фон дня усиливает внимательность к деталям.",
            )
        ],
        themes=["Спокойный темп."],
        possible_scenarios=[
            ReadingScenario(
                scenario="Решение станет яснее к вечеру.",
                conditions=["Оставить место для новой информации."],
            )
        ],
        reflection_questions=[],
        practical_step="Не принимать решение на автомате.",
        limitations=[
            HoroscopeLimitation.ENTERTAINMENT_ONLY,
            HoroscopeLimitation.NO_CERTAIN_PREDICTION,
        ],
        uncertainty_note="Астрология не определяет события с гарантией.",
        share_card=_card(),
        safety=ReadingSafetyAssessment(high_risk_detected=False, categories=[]),
    )
    return result.model_dump(mode="json")


def test_public_share_uses_fixed_copy_for_both_fields() -> None:
    text = render_public_share(_card())

    assert _card().headline not in text
    assert _card().short_text not in text
    assert "Вопрос для себя" in text
    assert "шаг" in text and "?" in text
    assert text.endswith("— Numa")
    assert "user_question" not in text
    assert "reading_id" not in text


def test_public_share_is_bounded_for_telegram_forwarding() -> None:
    text = render_public_share(_card("а" * 500))

    assert len(text) <= MAX_PUBLIC_SHARE_LENGTH
    assert text.endswith("— Numa")


def test_telegram_share_url_uses_aggregate_referral_without_reading_id() -> None:
    reading_id = uuid4()
    url = build_telegram_share_url("@NumaTestBot", _card())
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "t.me"
    assert parsed.path == "/share/url"
    assert query["url"] == [f"https://t.me/NumaTestBot?start={SHARE_ENTRY_PAYLOAD}"]
    assert "— Numa" in query["text"][0]
    assert str(reading_id) not in url
    assert SHARE_FORMAT == "insight_card_v1"
    assert SHARE_RENDERER_VERSION == "personal_share_v3"


def test_share_action_is_post_feedback_not_permanently_in_full_result() -> None:
    reading_id = uuid4()
    offer = share_offer_keyboard(reading_id)
    offer_buttons = [button for row in offer.inline_keyboard for button in row]

    assert [button.text for button in offer_buttons].count("✨ Показать карточку") == 1
    share = next(button for button in offer_buttons if button.text == "✨ Показать карточку")
    assert share.callback_data == f"rfs:preview:{reading_id}"
    assert len(share.callback_data or "") <= 64

    for flow in (TAROT_FLOW, HOROSCOPE_FLOW):
        buttons = [
            button.text
            for row in flow.full_result_keyboard(reading_id).inline_keyboard
            for button in row
        ]
        assert "✨ Показать карточку" not in buttons


def test_both_personal_result_schemas_recover_the_same_share_contract() -> None:
    assert _share_card_from_payload(_reading_payload()) == _card()
    assert _share_card_from_payload(_astrology_payload()) == _card()


class FakeHistory:
    def __init__(self, owned: bool) -> None:
        self.owned = owned

    async def owns_full(self, user_id: UUID, reading_id: UUID) -> bool:
        return self.owned


class FakeReadings:
    def __init__(self, payload: dict[str, object] | None) -> None:
        self.payload = payload
        self.loads = 0
        self.source: ReadingSource | None = ReadingSource("Как мне выбрать время?", None)
        self.source_loads = 0

    async def load_source(self, reading_id: UUID, user_id: UUID) -> ReadingSource | None:
        self.source_loads += 1
        return self.source

    async def load_result(self, reading_id: UUID, user_id: UUID) -> dict[str, object] | None:
        self.loads += 1
        return self.payload


async def test_share_card_requires_owned_full_reading_before_decrypting_result() -> None:
    readings = FakeReadings(_reading_payload())

    denied = await _owned_share_card(
        uuid4(),
        uuid4(),
        FakeHistory(False),  # type: ignore[arg-type]
        readings,  # type: ignore[arg-type]
    )
    assert denied is None
    assert readings.loads == readings.source_loads == 0

    allowed = await _owned_share_card(
        uuid4(),
        uuid4(),
        FakeHistory(True),  # type: ignore[arg-type]
        readings,  # type: ignore[arg-type]
    )
    assert allowed is not None and allowed != _card()
    assert allowed.headline in render_public_share(_card())
    assert allowed.short_text in render_public_share(_card())
    assert readings.loads == 1


@pytest.mark.parametrize(
    "source",
    [
        None,
        ReadingSource("Иногда развилка важнее ответа", None),
        ReadingSource("В чём дело?", "Вчера мы записали ОДНОГО ясного ШАГА в ежедневник"),
        ReadingSource("В чём дело?", "ОТ ОЖИДАНИЯ"),
    ],
)
async def test_unsafe_or_unverifiable_card_is_not_shared(source: ReadingSource | None) -> None:
    readings = FakeReadings(_reading_payload())
    readings.source = source
    assert (
        await _owned_share_card(
            uuid4(),
            uuid4(),
            FakeHistory(True),  # type: ignore[arg-type]
            readings,  # type: ignore[arg-type]
        )
        is None
    )


async def test_confirm_only_shares_the_exact_current_preview() -> None:
    reading_id = uuid4()
    card = _card("< & > " + "а" * 480)
    payload = _reading_payload()
    payload["share_card"] = card.model_dump(mode="json")
    readings = FakeReadings(payload)
    actor = User(id=42, is_bot=False, first_name="Test")
    sent = AsyncMock()
    bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="NumaTestBot")))
    onboarding = SimpleNamespace(current_user=AsyncMock(return_value=SimpleNamespace(id=uuid4())))
    analytics = SimpleNamespace(track=AsyncMock())

    with patch.object(CallbackQuery, "answer", AsyncMock()), patch.object(Message, "answer", sent):
        group = CallbackQuery(
            id="test",
            chat_instance="group",
            from_user=actor,
            data=f"rfs:preview:{reading_id}",
            message=Message(
                message_id=1, date=datetime.now(UTC), chat=Chat(id=-100, type="supergroup")
            ),
        )
        await preview_reading_share(group, onboarding, FakeHistory(True), readings, analytics)
        group = group.model_copy(update={"data": f"{SHARE_CONFIRM_PREFIX}{reading_id}"})
        await confirm_reading_share(group, bot, onboarding, FakeHistory(True), readings, analytics)
        sent.assert_not_awaited()
        onboarding.current_user.assert_not_awaited()
        assert readings.loads == readings.source_loads == 0

    async def confirm(text: str) -> Any:
        sent.reset_mock()
        cb = CallbackQuery(
            id="test",
            chat_instance="chat",
            from_user=actor,
            data=f"{SHARE_CONFIRM_PREFIX}{reading_id}",
            message=Message(
                message_id=1,
                date=datetime.now(UTC),
                text=text,
                chat=Chat(id=actor.id, type="private"),
            ),
        )
        with (
            patch.object(CallbackQuery, "answer", AsyncMock()),
            patch.object(Message, "answer", sent),
        ):
            await confirm_reading_share(
                cb,
                bot,
                onboarding,
                FakeHistory(True),
                readings,
                analytics,
            )
        sent.assert_awaited_once()
        assert sent.await_args is not None
        return sent.await_args.kwargs.get("reply_markup")

    stale = await confirm("Текст прошлой версии")
    assert not any(button.url for row in stale.inline_keyboard for button in row)
    analytics.track.assert_not_awaited()
    bot.get_me.assert_not_awaited()
    preview = unescape(render_share_preview(card))
    assert render_public_share(card) in preview
    assert card.short_text not in preview
    ready = await confirm(preview)
    url = ready.inline_keyboard[0][0].url
    assert parse_qs(urlparse(url).query)["text"] == [render_public_share(card)]
    analytics.track.assert_awaited_once()

    readings.source = None
    assert await confirm(preview) is None
    analytics.track.assert_awaited_once()


@pytest.mark.parametrize(
    "text",
    [
        "Напишите @someone_test",
        "Не забудьте о +7 (000) 000 00 00",
        "Контакт — demo@example.org",
        "Вспомните 15.07.1997",
        "Посмотрите https://example.org",
        "Сайт example.xyz",
        "Не торопите Ивана Петрова",
        "Узнайте, что думает Станислав",
    ],
)
async def test_card_does_not_forward_contacts_dates_or_copied_names(text: str) -> None:
    payload = _reading_payload()
    payload["share_card"] = _card(text).model_dump(mode="json")
    readings = FakeReadings(payload)
    readings.source = ReadingSource("Куда мне идти?", "Вчера Станислав встретил Ивана Петрова")
    assert (
        await _owned_share_card(
            uuid4(),
            uuid4(),
            FakeHistory(True),  # type: ignore[arg-type]
            readings,  # type: ignore[arg-type]
        )
        is None
    )


def test_storage_envelope_exposes_only_the_card_with_matching_facts() -> None:
    facts = sample_fact_bundle()
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(facts)))
    stored = serialize_horoscope(result, facts)
    assert _share_card_from_payload(stored) == result.share_card
    stored["result"] = result.model_copy(update={"facts_digest": "0" * 64}).model_dump(mode="json")
    assert _share_card_from_payload(stored) is None
    stored["envelope_version"] = "unknown"
    assert _share_card_from_payload(stored) is None


@pytest.mark.parametrize(
    ("question", "text"),
    [
        ("Анна?", "Анна колеблется"),
        ("Иван вернётся?", "Иван не обязан отвечать"),
        ("Что думает ИВАН ПЕТРОВ?", "Что решит Иван Петров"),
        ("ян смит?", "Ян Смит думает по-другому"),
    ],
)
async def test_card_does_not_copy_short_identifying_fragments(question: str, text: str) -> None:
    payload = _reading_payload()
    payload["share_card"] = _card(text).model_dump(mode="json")
    readings = FakeReadings(payload)
    readings.source = ReadingSource(question, None)
    assert (
        await _owned_share_card(
            uuid4(),
            uuid4(),
            FakeHistory(True),  # type: ignore[arg-type]
            readings,  # type: ignore[arg-type]
        )
        is None
    )


@pytest.mark.parametrize(
    ("origin", "private"),
    [
        ("symbol", "На втором пути придётся отложить переезд в Казань до осени"),
        ("memory", "В прошлом году мы потеряли семейный архив"),
        ("condition", "Партнёр сможет вернуться лишь после окончания стажировки"),
    ],
    ids=["fifth-card", "memory", "private-condition"],
)
async def test_private_model_output_never_reaches_owner_preview_or_recipient(
    origin: str, private: str
) -> None:
    from app.bot.reading_share_handlers import router
    from app.providers.analytics import OracleProductEvent

    payload = _reading_payload()
    payload["symbols"] = [
        {
            "symbol_id": f"card_{number}",
            "position": f"position_{number}",
            "orientation": "upright",
            "interpretation": private
            if origin == "symbol" and number == 5
            else "Образ для размышления.",
        }
        for number in range(1, 6)
    ]
    if origin == "condition":
        payload["possible_scenarios"] = [{"scenario": "Другой путь.", "conditions": [private]}]
    # A model can echo private details in either field, including ones known only from
    # memory. The public renderer cannot infer their origin from the source question.
    card = (
        ShareCardPayload(headline=private, short_text="Образ для размышления.")
        if origin == "memory"
        else _card(private)
    )
    payload["share_card"] = card.model_dump(mode="json")
    readings = FakeReadings(payload)
    reading_id = uuid4()
    actor = User(id=42, is_bot=False, first_name="Test")
    history = FakeHistory(True)
    analytics = AsyncMock()
    bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="NumaTestBot")))
    onboarding = SimpleNamespace(current_user=AsyncMock(return_value=SimpleNamespace(id=uuid4())))

    async def click(data: str, text: str) -> tuple[str, Any]:
        cb = CallbackQuery(
            id="test",
            chat_instance="chat",
            from_user=actor,
            data=data,
            message=Message(
                message_id=1,
                date=datetime.now(UTC),
                text=text,
                chat=Chat(id=actor.id, type="private"),
            ),
        )
        with (
            patch.object(CallbackQuery, "answer", AsyncMock()),
            patch.object(Message, "answer", AsyncMock()) as sent,
        ):
            await router.propagate_event(
                "callback_query",
                cb,
                bot=bot,
                onboarding=onboarding,
                reading_history=history,
                reading_service=readings,
                oracle_analytics=analytics,
            )
        sent.assert_awaited_once()
        assert sent.await_args is not None
        return unescape(sent.await_args.args[0]), sent.await_args.kwargs.get("reply_markup")

    preview, keyboard = await click(f"rfs:preview:{reading_id}", "Показать карточку")
    current = keyboard.inline_keyboard[0][0].callback_data
    assert len(current.encode()) <= 64
    _, ready = await click(current, preview)
    query = parse_qs(urlparse(ready.inline_keyboard[0][0].url).query)
    assert query["url"] == ["https://t.me/NumaTestBot?start=share"]
    assert query["text"][0] in preview
    assert private not in (preview + str(query))
    assert private not in render_public_share(card)
    assert private not in unescape(render_share_preview(card))
    assert private not in str(parse_qs(urlparse(build_telegram_share_url("Bot", card)).query))
    assert [call.args[1] for call in analytics.track.await_args_list] == [
        OracleProductEvent.SHARE_PREVIEWED,
        OracleProductEvent.SHARE_CONFIRMED,
    ]
    for call in analytics.track.await_args_list:
        assert call.args[2] == {
            "share_format": SHARE_FORMAT,
            "renderer_version": SHARE_RENDERER_VERSION,
        }

    # A pre-upgrade confirmation is not consent, even with identical visible text.
    renewed, refresh = await click(f"rfs:confirm:{reading_id}", preview)
    assert renewed == preview
    assert refresh.inline_keyboard[0][0].callback_data == current
    assert not any(b.url for row in refresh.inline_keyboard for b in row)
    history.owned = False
    assert (await click(current, renewed))[1] is None
    assert (await click(f"rfs:preview:{reading_id}", ""))[1] is None
    assert analytics.track.await_count == 2
    bot.get_me.assert_awaited_once()
