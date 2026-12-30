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


@pytest.mark.parametrize(
    ("question", "practice", "topic"),
    [
        ("Как перестать себя грызть за то, что ушла с работы ради учёбы?", "psy", "work"),
        ("Я уволился. Как мне перестать винить себя?", "psy", "work"),
        ("До собеса час, а в голове пусто. Как взять себя в руки?", "psy", "work"),
        ("Скоро собеседование. Как мне успокоиться?", "psy", "work"),
        ("До собеса час, а в голове пусто. Как он пройдёт?", "tarot", "work"),
        ("Он пропал на неделю. Почему я всё время проверяю телефон?", "psy", "repeating_pattern"),
        ("Бывший зовёт. Откуда у меня эти качели?", "psy", "decision"),
        ("Бывший зовёт. Почему я то хочу идти, то нет?", "psy", "decision"),
        ("Бывший зовёт. Почему он то хочет встретиться, то нет?", "love", "boundaries"),
        ("Как ему взять себя в руки после расставания?", "love", "boundaries"),
        ("Хочу Таро. Как перестать корить себя из-за работы?", "tarot", "work"),
        ("Не нужен Внутренний разбор. Как успокоиться перед собесом?", "tarot", "work"),
    ],
)
def test_own_distress_or_an_external_outcome(question: str, practice: str, topic: str) -> None:
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.topic, choice.clarify) == (practice, topic, False)


@pytest.mark.parametrize(
    ("question", "practice"),
    [
        ("Он пропал после свидания, я во всём себя обвиняю. Почему я так делаю?", "psy"),
        ("После ссоры я корю себя. Отчего я так поступаю?", "psy"),
        ("Меня трясёт перед собеседованием. Как мне справиться с тревогой?", "psy"),
        ("Как справиться с волнением перед встречей с начальником?", "psy"),
        ("Собеседование уже завтра. Как он справится с волнением?", "tarot"),
        ("То хочу на встречу, то готова её отменить. Откуда во мне эти качели?", "psy"),
        ("Он зовёт увидеться и исчезает. Почему я начинаю накручивать себя?", "psy"),
        ("Она пишет, когда я отдаляюсь. Главное — почему я виню себя?", "psy"),
        ("Я корю себя за ссору. Почему он не пишет?", "love"),
        ("Я накручиваю себя, но главный вопрос — почему она пишет, когда я отдаляюсь?", "love"),
        ("Я виню себя, но почему он каждый раз пропадает?", "love"),
        ("Внутренний разбор. Я виню себя, но почему он пропадает?", "psy"),
    ],
)
def test_last_question_distinguishes_distress_from_contact(question: str, practice: str) -> None:
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.clarify) == (practice, False)
