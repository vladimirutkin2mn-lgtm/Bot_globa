"""User intent, contrast pairs and navigation costs at the private routing boundary."""

import pytest

from app.bot.horoscope_question import other_practices
from app.bot.personal_oracle_handlers import (
    choose_route,
    needs_route_clarification,
    route_within_practice,
)


@pytest.mark.parametrize(
    ("question", "practice", "topic"),
    [
        ("Когда я тревожусь, то замолкаю", "mystical_psychologist", "self_reflection"),
        ("Тревога мешает мне заснуть", "mystical_psychologist", "self_reflection"),
        ("Как унять тревожные мысли?", "mystical_psychologist", "self_reflection"),
        ("Он отвечает односложно, а потом пишет сам", "love_oracle", "communication"),
        ("Он мой начальник, как ему ответить?", "tarot_reader", "work"),
        ("Бывший коллега зовёт в новый проект", "tarot_reader", "work"),
        ("Вернут ли мне деньги?", "tarot_reader", "work"),
        ("Я люблю свою работу. Пора ли уходить?", "tarot_reader", "work"),
        ("Снова и снова я влюбляюсь в недоступных", "mystical_psychologist", "repeating_pattern"),
        ("Мы будем вместе?", "love_oracle", "choice"),
        ("Сменить город или остаться?", "tarot_reader", "decision"),
        ("Выбери мне Таро на отношения", "tarot_reader", "love"),
        ("Не хочу Таро, хочу личный гороскоп на месяц", "astrologer", "month_forecast"),
        ("Мне не нужен гороскоп, хочу Таро на работу", "tarot_reader", "work"),
        ("Не про любовь, а про карьеру", "tarot_reader", "work"),
    ],
)
def test_clear_input_has_no_extra_step(question: str, practice: str, topic: str) -> None:
    choice = choose_route(question)
    assert choice.flow.persona_code == practice
    assert choice.topic == topic
    assert not needs_route_clarification(question)


def test_explicit_choice_wins_over_inferred_subject() -> None:
    for mode, code in (("love", "love_oracle"), ("tarot", "tarot_reader"), ("astro", "astrologer")):
        selected = route_within_practice("Я тревожусь из-за работы", mode)
        assert selected is not None
        assert selected.flow.persona_code == code


def test_excluded_method_does_not_reappear_on_period_picker() -> None:
    assert other_practices("не таро, а гороскоп") == ()
    assert other_practices("не хочу разбор на картах, можно личный гороскоп на месяц?") == ()
    assert other_practices("хочу гороскоп, таро не нужно") == ()
    assert other_practices("таро или гороскоп") == ("tarot",)
    assert other_practices("таро или гороскоп? всё-таки без таро") == ()
    assert needs_route_clarification("Сделай расклад или гороскоп на неделю")


def test_synthetic_suite_keeps_original_labels_and_tracks_user_effort() -> None:
    from app.research.personal_oracle_routing_eval import ROUTING_CASES
    from app.research.routing_benchmark import routing_cases_v2, score

    cases = routing_cases_v2()
    assert cases[:36] == ROUTING_CASES
    assert len(cases) == len({row.question.casefold() for row in cases}) == 200
    assert len({row.case_id for row in cases}) == 200
    v1 = score(ROUTING_CASES)
    assert v1.labelled_topics == 32
    assert v1.exact >= 30
    v2 = score(cases)
    assert v2.labelled_topics == 193
    assert v2.exact >= 180
    assert v2.first_action >= 190
    assert v2.prompts <= 33  # Baseline on the same 200 questions.


def test_preliminary_choice_does_not_count_as_the_first_action() -> None:
    from app.research.personal_oracle_routing_eval import ROUTING_CASES
    from app.research.routing_benchmark import score

    case = next(row for row in ROUTING_CASES if row.case_id == "mixed-love-work")
    result = score((case,))
    assert result.first_action == 1
    assert result.labelled_topics == 0
    assert result.prompts == 1


@pytest.mark.parametrize(
    "question",
    [
        "Только не Таро, что у Стрельцов по гороскопу сегодня?",
        "Где обычный гороскоп на сегодня?",
        "Что звёзды сулят Овнам?",
    ],
)
async def test_sign_request_offers_public_forecast_before_birth_intake(question: str) -> None:
    from unittest.mock import AsyncMock, patch

    from app.bot.horoscope_question import ask_scope

    choice = choose_route(question)
    assert (choice.flow.persona_code, choice.topic) == ("astrologer", "ask_scope")
    with patch("app.bot.horoscope_question.show_screen", new_callable=AsyncMock) as screen:
        await ask_scope(AsyncMock(), AsyncMock(), question, chosen=False)
    assert screen.await_args is not None
    buttons = screen.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == "daily:all"
    assert all(not str(b.callback_data).endswith(":tarot") for row in buttons for b in row)


@pytest.mark.parametrize(
    ("question", "persona", "topic"),
    [
        ("Кинь карты на нас с мужем, получится ли помириться", "tarot_reader", "love"),
        ("Разложите мне карты на любимого парня", "tarot_reader", "love"),
        ("Он работает в банке. Что он ко мне чувствует?", "love_oracle", "love"),
        ("Хочу личный гороскоп на месяц без асцендента", "astrologer", "month_forecast"),
        ("Хочу личный гороскоп на неделю без карты рождения", "astrologer", "week_forecast"),
        ("Не гадай на картах, дай гороскоп на месяц", "astrologer", "month_forecast"),
        ("Не хочу гадать на Таро, нужен личный гороскоп на месяц", "astrologer", "month_forecast"),
        ("Хочу личный гороскоп на следующие 7 дней", "astrologer", "ask_scope"),
        ("Что звёзды обещают Весам завтра?", "astrologer", "ask_scope"),
    ],
)
def test_practice_and_scope_are_specific_to_the_request(
    question: str, persona: str, topic: str
) -> None:
    choice = choose_route(question)
    assert (choice.flow.persona_code, choice.topic) == (persona, topic)
    assert choice.clarify == (topic == "ask_scope")


@pytest.mark.parametrize("person", ["отцом", "учителем", "тренером"])
def test_contact_by_itself_is_not_a_romantic_signal(person: str) -> None:
    choice = choose_route(f"У нас сложные отношения с {person}. Он мне не пишет")
    assert choice.clarify


def test_affection_cannot_be_inferred_from_workplace_feedback_or_family() -> None:
    assert choose_route("У меня новый руководитель. Ему нравится мой отчёт?").topic == "work"
    assert choose_route("Я работаю с папой. Что он ко мне чувствует?").clarify
    assert choose_route("Почему я боюсь маму?").topic == "self_reflection"
    assert (
        choose_route("Я поссорилась с мамой. Почему я боюсь ей возражать?").topic
        == "self_reflection"
    )


@pytest.mark.parametrize(
    "refusal", ["без расклада таро", "расклад таро не нужен", "не хочу расклад на картах"]
)
def test_a_refused_spread_is_one_expression(refusal: str) -> None:
    assert other_practices(f"{refusal}, покажи гороскоп") == ()


@pytest.mark.parametrize(
    "comparison",
    [
        "Что будет, если соглашусь, а что — если откажусь?",
        "Что изменится, если я откажусь, а если соглашусь?",
        "Что будет, если пойду на встречу? А если не пойду?",
    ],
)
def test_compare_my_options_without_overriding_a_chosen_practice(comparison: str) -> None:
    question = f"Бывший зовёт встретиться, а я то хочу, то нет. {comparison}"
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.topic, choice.clarify) == ("tarot", "decision", False)
    assert route_within_practice(question, "tarot") == choice
    for mode in ("love", "psy"):
        direct = route_within_practice(question, mode)
        assert direct is not None and direct.flow.namespace == mode
    assert choose_route(f"Любовный оракул. {question}").flow.namespace == "love"
    assert choose_route(f"Без Таро. {question}").flow.namespace == "love"


@pytest.mark.parametrize(
    "question",
    [
        "Бывший зовёт на встречу. Что будет, если он придёт, а если не придёт?",
        "Бывший зовёт на встречу. Как он отреагирует, если соглашусь, а если откажусь?",
        "Бывший зовёт на встречу. Что будет, если соглашусь? Он изменился?",
        "Бывший угрожает. Что будет, если соглашусь, а что — если откажусь?",
    ],
)
def test_another_person_or_a_boundary_is_not_a_choice_spread(question: str) -> None:
    assert choose_route(question).flow.namespace == "love"


@pytest.mark.parametrize(
    ("question", "practice"),
    [
        ("Он сам зовёт увидеться, а в день встречи каждый раз исчезает. Почему?", "love"),
        ("Она предлагает встретиться и каждый раз отменяет встречу. Как это понять?", "love"),
        ("Не хочу прогноз на отношения. Что говорят его поступки, если он меня скрывает?", "love"),
        ("Как понять её поведение в наших отношениях?", "love"),
        ("Он прочитал и молчит второй день. Что это значит для наших отношений?", "love"),
        ("Она не отвечает. Что это значит для этих отношений?", "love"),
        ("Мой брат молчит. Что это значит для наших отношений?", "tarot"),
        ("Брат сам зовёт увидеться, но каждый раз исчезает. Почему он так делает?", "tarot"),
        ("Он предлагает встретиться на семейной встрече. Как это понять?", "tarot"),
        ("Коллега сам зовёт увидеться. Почему он каждый раз отменяет встречу?", "tarot"),
        ("Он предлагает встретиться и срывает деловую встречу. Как это понять?", "tarot"),
        ("Отношения с начальником изменились. Что означают его поступки?", "tarot"),
    ],
)
def test_meetings_respect_work_and_family_context(question: str, practice: str) -> None:
    choice = choose_route(question)
    assert choice.flow.namespace == practice
    if practice == "love":
        assert not choice.clarify


@pytest.mark.parametrize(
    "question",
    [
        "Не хочу Таро. Как поговорить с начальником о повышении?",
        "Как поговорить с начальником о повышении? Только без Таро.",
        "Таро я не хочу. Уехать или остаться?",
        "Без расклада. Что меня ждёт?",
        "У меня сложные отношения с начальником. Таро не нужно.",
    ],
)
def test_declined_tarot_is_never_the_automatic_fallback(question: str) -> None:
    choice = choose_route(question)
    assert choice.clarify
    assert choice.flow.namespace != "tarot"


@pytest.mark.parametrize(
    "question",
    [
        "Не хочу сейчас Таро. Как мне решиться на увольнение?",
        "От Таро отказываюсь. Как объяснить коллеге, что не могу выйти вместо него?",
        "От расклада я отказываюсь. Стоит ли переезжать?",
    ],
)
def test_refusal_with_changed_word_order_prevents_a_spread(question: str) -> None:
    assert other_practices(question.casefold()) == ()
    assert choose_route(question).clarify


@pytest.mark.parametrize(
    "question",
    [
        "Личный гороскоп на неделю, пожалуйста. Таро не предлагай.",
        "Таро мне не нужно. Дай личный прогноз на неделю по звёздам.",
        "Таро не предлагайте. Нужен персональный прогноз на эту неделю по звездам.",
    ],
)
def test_declined_tarot_does_not_delay_a_personal_forecast(question: str) -> None:
    choice = choose_route(question)
    assert (choice.flow.namespace, choice.topic, choice.clarify) == (
        "astro",
        "week_forecast",
        False,
    )
    assert other_practices(question.casefold()) == ()


@pytest.mark.parametrize(
    "question",
    [
        "Таро или личный прогноз на неделю? Не хочу ошибиться с выбором.",
        "Личный прогноз на неделю или Таро? Не хочу менять работу.",
    ],
)
def test_forecast_comparison_is_not_a_refusal(question: str) -> None:
    choice = choose_route(question)
    assert choice.topic == "ask_scope" and choice.clarify
    assert other_practices(question.casefold()) == ("tarot",)


@pytest.mark.parametrize(
    "question",
    [
        "Хочу прогноз на неделю",
        "Дай личный прогноз на неделю по Таро.",
        "Хочу Таро. Не хочу сейчас менять работу.",
        "Хочу Таро. От повышения отказываюсь, что дальше?",
        "Таро. Не предлагай мне увольняться.",
        "Не хочу личный прогноз на неделю по звёздам, хочу Таро.",
    ],
)
def test_other_refusals_and_a_period_alone_do_not_replace_tarot(question: str) -> None:
    choice = choose_route(question)
    assert choice.flow.namespace == "tarot" and not choice.clarify


@pytest.mark.parametrize(
    "refusal",
    [
        "Не хочу пока Таро",
        "Не хочу пока что Таро",
        "Не предлагайте мне сейчас Таро",
        "Не нужно, пожалуйста, Таро",
        "Таро мне сейчас не нужно",
        "Таро пока мне не надо",
        "Таро я больше не хочу",
        "Таро, пожалуйста, не предлагайте",
        "Таро пока что не хочу",
        "От Таро я пока отказываюсь",
    ],
)
def test_modifiers_in_a_refusal_do_not_restore_tarot(refusal: str) -> None:
    question = f"{refusal}. Стоит ли соглашаться на новую работу?"
    choice = choose_route(question)
    assert choice.clarify and choice.flow.namespace != "tarot"
    forecast = f"Сделайте личный гороскоп на неделю, {refusal}."
    assert other_practices(forecast.casefold()) == ()
    assert choose_route(forecast).topic == "week_forecast"


@pytest.mark.parametrize(
    "question",
    [
        "Таро, пожалуйста. Я сейчас не хочу менять работу.",
        "Таро я пока не хочу менять работу, стоит ли остаться?",
        "Таро, пожалуйста, не хочу ошибиться с выбором.",
        "Таро я больше не хочу менять работу каждый год. Что со мной?",
        "Не хочу пока менять работу. Сделайте расклад Таро.",
        "Таро. От повышения я пока отказываюсь, что сказать начальнику?",
        "Таро или гороскоп? Пока не хочу ошибиться с выбором.",
    ],
)
def test_refusal_has_to_apply_to_the_practice(question: str) -> None:
    assert other_practices(question.casefold()) == ("tarot",)
    choice = choose_route(question)
    if "или гороскоп" in question:
        assert choice.topic == "ask_scope"
    else:
        assert choice.flow.namespace == "tarot" and not choice.clarify


@pytest.mark.parametrize(
    "refusal",
    [
        "Гороскоп мне сейчас не нужен",
        "Гороскоп я пока не хочу",
        "Гороскоп, пожалуйста, не предлагайте",
        "Не хочу пока личный гороскоп",
        "Мне сейчас не нужен гороскоп",
    ],
)
def test_declined_horoscope_does_not_delay_a_requested_spread(refusal: str) -> None:
    choice = choose_route(f"{refusal}. Дайте, пожалуйста, расклад Таро на неделю.")
    assert choice.flow.namespace == "tarot" and not choice.clarify


@pytest.mark.parametrize(
    "question",
    [
        "Таро или гороскоп? Я пока не хочу менять работу.",
        "Таро или гороскоп я сейчас не хочу выбирать вслепую.",
        "Таро или гороскоп, пожалуйста, не хочу ошибиться с выбором.",
    ],
)
def test_refusal_of_a_decision_keeps_both_practices(question: str) -> None:
    choice = choose_route(question)
    assert choice.topic == "ask_scope" and choice.clarify
    assert other_practices(question.casefold()) == ("tarot",)
