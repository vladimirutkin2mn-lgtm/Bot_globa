"""Distinguish an inner reaction from an external event or a requested practice."""

from datetime import UTC, datetime

import pytest
from aiogram.types import Chat, Message

from app.bot.home_question import accepts_question
from app.bot.persona_flows import MYSTICAL_PSYCHOLOGIST_TOPIC_EXAMPLES
from app.bot.personal_oracle_handlers import route_feedback
from app.bot.personal_routing import (
    choose_route,
    has_reflection_context,
    route_from_clarification,
    route_within_practice,
)


def _message(text: str) -> Message:
    return Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=1, type="private"), text=text)


@pytest.mark.parametrize(
    ("example", "topic"),
    [
        ("repeating_pattern", "repeating_pattern"),
        ("decision", "decision"),
        ("work", "work"),
        # The example alone does not tell us who the user is talking to.
        ("love", "self_reflection"),
        ("self_reflection", "self_reflection"),
    ],
)
def test_practice_examples_are_recognized_without_selecting_a_topic(
    example: str, topic: str
) -> None:
    question = MYSTICAL_PSYCHOLOGIST_TOPIC_EXAMPLES[example]
    assert has_reflection_context(question)
    assert accepts_question(_message(question), home=True)
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.topic, choice.clarify) == ("psy", topic, False)


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        ("Внутренний конфликт из-за переезда", "decision"),
        ("Снова откладываю важный разговор", "repeating_pattern"),
        ("Как мне вести себя на собеседовании?", "work"),
        ("Как мы с мужем переживём переезд?", "love"),
        ("Как лучше понять себя?", "self_reflection"),
    ],
)
def test_explicit_reflection_keeps_the_practice_across_topics(question: str, topic: str) -> None:
    direct = route_within_practice(question, "psy")
    assert direct is not None
    assert (direct.flow.namespace, direct.topic, direct.clarify) == ("psy", topic, False)
    assert route_from_clarification(question, "reflection") == direct
    assert choose_route(f"Мне нужен внутренний разбор. {question}") == direct


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        ("Без расклада, отчего я каждый раз сбегаю от близости?", "repeating_pattern"),
        ("Таро не надо, я начинаю дело, а потом сдаюсь", "repeating_pattern"),
        ("Перед собеседованием опять нахожу повод отказаться", "repeating_pattern"),
        ("Почему я так болезненно реагирую на замечания начальника?", "work"),
        ("После планёрки всё ещё прокручиваю в голове разговор", "work"),
        ("Одна часть во мне за, а другая против", "decision"),
        ("Я ревную мужа к коллеге. Почему я так реагирую?", "love"),
        ("Как перестать накручивать себя, когда парень не пишет?", "love"),
        ("Почему меня тянет проверять телефон бывшего?", "love"),
        ("Почему мне так сложно отказать?", "self_reflection"),
        ("Без Любовного оракула. Почему я чувствую вину после ссоры?", "love"),
        ("Не хочу Любовного оракула. Почему я замираю при критике?", "self_reflection"),
        ("Хочу переехать, но боюсь потерять опору", "decision"),
        ("Почему я закрываюсь в отношениях с мужем?", "love"),
        ("Как мне понять себя?", "self_reflection"),
    ],
)
def test_focus_on_own_reaction(question: str, topic: str) -> None:
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.topic, choice.clarify) == ("psy", topic, False)


@pytest.mark.parametrize(
    ("question", "practice"),
    [
        ("Он опять откладывает встречу, почему он не пишет?", "love"),
        ("Почему он раз за разом пропадает после встреч?", "love"),
        ("Хочу понять себя. Как с ним помириться?", "love"),
        ("Ему нужно понять себя, поэтому он не пишет. Что между нами?", "love"),
        ("Он хочет понять себя и перестал писать. Есть ли у нас шанс на отношения?", "love"),
        ("Я хочу понять себя. Есть ли у нас с мужем будущее?", "love"),
        ("Хочу понять себя. Стоит ли брать новую работу?", "tarot"),
        ("Снова на работе та же история", "tarot"),
        ("Почему коллега снова отказывается от встречи?", "tarot"),
        ("Снова предлагают новую работу, соглашаться?", "tarot"),
        ("Любовный оракул. Почему я закрываюсь в отношениях?", "love"),
        ("По натальной карте, почему я боюсь открыться?", "astro"),
        ("Нужен расклад, чтобы понять себя", "tarot"),
        ("Не нужен внутренний разбор. Почему я боюсь ошибок?", "tarot"),
    ],
)
def test_other_intents_do_not_trigger_reflection(question: str, practice: str) -> None:
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.clarify) == (practice, False)


def test_intro_does_not_assume_a_recurring_pattern() -> None:
    once = route_feedback(choose_route("Почему я так реагирую на критику коллег?"))
    repeated = route_feedback(choose_route("Почему я каждый раз отказываюсь в последний момент?"))
    assert "Внутренний разбор" in once and "повтор" not in once
    assert "Внутренний разбор" in repeated and repeated != once
    for text in ("Такое раньше не повторялось. Почему я злюсь?", "Впервые начинаю дело и отступаю"):
        choice = choose_route(text)
        assert (choice.flow.namespace, choice.topic) == ("psy", "self_reflection")
        assert "повтор" not in route_feedback(choice)


@pytest.mark.parametrize(
    "question", ["Мне не нужен внутренний разбор", "Не хочу внутренний разбор"]
)
def test_refusing_a_practice_is_not_a_request(question: str) -> None:
    message = _message(question)
    assert not accepts_question(message, home=True)
    assert not accepts_question(message, home=False)


@pytest.mark.parametrize(
    "question",
    [
        "Я передумала менять работу. Как поговорить об этом с руководителем?",
        "Не хочу Таро, хочу гороскоп на неделю",
        "Почему я отказываюсь от сложных проектов?",
        "Не согласна с мужем. Как это обсудить?",
    ],
)
def test_mixed_or_substantive_questions_are_not_cancellations(question: str) -> None:
    assert accepts_question(_message(question), home=False)
