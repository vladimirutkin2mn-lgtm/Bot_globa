"""The MVP reading flows: namespace, topics and Russian copy for each persona."""

from dataclasses import replace
from types import MappingProxyType

from app.bot.conversion_hooks import ConversionHookCopy
from app.bot.persona_flow import PersonaFlow, PersonaFlowTexts
from app.bot.reading_renderer import ReadingCopy
from app.bot.states import LoveOracleStates, MysticalPsychologistStates, TarotStates
from app.bot.tarot_copy import POSITION_TITLES, SPREAD_TITLES

TAROT_TOPIC_LABELS = MappingProxyType(
    {
        "love": "Отношения",
        "work": "Работа и деньги",
        "decision": "Выбор",
        "repeating_pattern": "Почему это повторяется",
        "general_forecast": "Свой вопрос",
    }
)
TAROT_TOPIC_EXAMPLES = MappingProxyType(
    {
        "love": "Мы стали реже общаться. Что нас сближает, а что отдаляет?",
        "work": "Мне предлагают вести новый проект. На что я могу опереться?",
        "decision": "Остаться в своём городе или переехать? Что я получу и чем рискую?",
        "repeating_pattern": "Я снова откладываю важный разговор. Что поможет выйти из этого круга?",
        "general_forecast": "Готовлюсь к переезду. Что я могу упустить?",
    }
)

LOVE_ORACLE_TOPIC_LABELS = MappingProxyType(
    {
        "love": "Есть ли взаимность",
        "communication": "Написать ли и как ответить",
        "choice": "Куда всё движется",
        "repeating_pattern": "Почему всё повторяется",
        "boundaries": "Свой вопрос",
    }
)
LOVE_ORACLE_TOPIC_EXAMPLES = MappingProxyType(
    {
        "love": "он тепло отвечает, но все встречи предлагаю я. Есть ли взаимность?",
        "communication": "она предложила встретиться, но не назвала день. Как ответить?",
        "choice": "между нами всё неопределённо; куда может двигаться эта история",
        "repeating_pattern": "почему он снова сближается со мной, а потом отдаляется",
        "boundaries": "что мне важно увидеть в этих отношениях прямо сейчас",
    }
)

REFLECTION_HINT = (
    "Опишите своими словами, что вы почувствовали или что хотите понять о себе. "
    "Имена и контакты не нужны."
)

MYSTICAL_PSYCHOLOGIST_TOPIC_LABELS = MappingProxyType(
    {
        "repeating_pattern": "Повторяющийся сценарий",
        "decision": "Внутренний конфликт",
        "work": "Работа",
        "love": "Отношения",
        "self_reflection": "Свой вопрос",
    }
)
MYSTICAL_PSYCHOLOGIST_TOPIC_EXAMPLES = MappingProxyType(
    {
        "repeating_pattern": "я берусь за новое, но отступаю перед первым заметным результатом",
        "decision": "одна часть меня хочет перемен, другая держится за безопасность",
        "work": "после рабочих встреч долго прокручиваю в голове каждое своё слово",
        "love": "почему я молчу о важном, пока напряжение не становится слишком сильным",
        "self_reflection": "какая внутренняя роль сейчас сильнее всего управляет моими решениями",
    }
)


TAROT_DEFAULT_HOOK = ConversionHookCopy(
    branch_title="Один из сценариев расклада",
    single_title="Как может развиваться ситуация",
    unlock_title="В полном раскладе",
    unlock_lines=("следующий шаг по вашему вопросу",),
)
TAROT_SPREAD_HOOKS = tuple(
    (code, replace(TAROT_DEFAULT_HOOK, unlock_title=title))
    for code, title in (
        ("relationship_five_v1", "В раскладе об отношениях"),
        ("work_five_v1", "В раскладе о работе и деньгах"),
        ("decision_five_v1", "В раскладе на выбор"),
        ("pattern_five_v1", "В раскладе о повторяющейся ситуации"),
        ("open_question_five_v1", "В раскладе на ваш вопрос"),
    )
)
LOVE_ORACLE_HOOK = ConversionHookCopy(
    branch_title="Один из возможных поворотов",
    single_title="Как может развиваться общение",
    hidden_conditions_line="по каким признакам это можно заметить",
    alternative_line="что ещё возможно и при каких условиях",
    unlock_lines=("что вы можете сделать со своей стороны",),
)
MYSTICAL_PSYCHOLOGIST_HOOK = ConversionHookCopy(
    branch_title="Один из возможных сценариев",
    single_title="Как может развиваться ситуация",
    unlock_lines=("небольшой шаг, который можно попробовать",),
)


def _reflection_texts(*, welcome: str, unavailable: str) -> PersonaFlowTexts:
    return PersonaFlowTexts(
        welcome=welcome,
        processing="Вопрос принят. Собираю разбор — обычно это занимает до 30 секунд.",
        opening="Открываю сохранённый разбор…",
        already_processing="Этот разбор уже обрабатывается. Откройте его немного позже.",
        unavailable=unavailable,
        failed="Не удалось завершить разбор. Вопрос сохранён, поэтому попытку можно повторить.",
        history_title="Ваши последние готовые разборы:",
        history_empty="Готовых разборов пока нет.",
        history_fallback="Разбор",
        locked="Разбор готов. Откройте полный разбор за {price}.",
        unlock_failed="Не удалось открыть полный разбор. Списание отменено или возвращено.",
        unlock_button="Открыть полный разбор — {price}",
        new_button="Новый разбор",
    )


TAROT_FLOW = PersonaFlow(
    persona_code="tarot_reader",
    namespace="tarot",
    states=TarotStates,
    topic_labels=TAROT_TOPIC_LABELS,
    topic_examples=TAROT_TOPIC_EXAMPLES,
    texts=PersonaFlowTexts(
        welcome=(
            "🔮 Таролог\n\n"
            "У каждой из пяти карт свой вопрос. Например, в раскладе на выбор первая карта "
            "покажет суть решения, а ещё две пары — возможности и цену каждого варианта.\n\n"
            "Выберите тему для расклада. Это развлекательная практика для размышления."
        ),
        processing="Вопрос принят. Фиксирую карты и собираю расклад…",
        opening="Открываю сохранённый расклад…",
        already_processing="Этот расклад уже обрабатывается. Откройте его немного позже.",
        unavailable="Таролог временно недоступен. Начните новый расклад позже.",
        failed="Не удалось завершить интерпретацию. Карты сохранены, поэтому попытку можно повторить.",
        history_title="Ваши последние готовые расклады:",
        history_empty="Готовых раскладов пока нет.",
        history_fallback="Расклад",
        locked="Расклад готов. Откройте полный разбор за {price}.",
        unlock_failed="Не удалось открыть полный расклад. Списание отменено или возвращено.",
        unlock_button="Открыть полный разбор — {price}",
        new_button="Новый расклад",
    ),
    copy=ReadingCopy(
        emoji="🔮",
        position_titles=POSITION_TITLES,
        spread_titles=SPREAD_TITLES,
        full_title_prefix="Полный расклад",
        drawn_symbols_title="Ваш расклад:",
        result_symbols_title="Что говорит каждая карта:",
        main_theme_title="Что показывает расклад",
        practical_step_title="Что можно сделать сейчас",
        uncertainty_title="О чём пока рано судить",
        patterns_title="Как карты связаны между собой",
        scenarios_title="Куда может повернуть ситуация",
        reflection_title="На что стоит ответить себе",
        hook=TAROT_DEFAULT_HOOK,
        hook_by_symbol_set=TAROT_SPREAD_HOOKS,
    ),
)

LOVE_ORACLE_FLOW = PersonaFlow(
    persona_code="love_oracle",
    namespace="love",
    states=LoveOracleStates,
    topic_labels=LOVE_ORACLE_TOPIC_LABELS,
    topic_examples=LOVE_ORACLE_TOPIC_EXAMPLES,
    texts=_reflection_texts(
        welcome=(
            "💞 Любовный оракул\n\n"
            "Посмотрим, что видно по поступкам и где пока остаются догадки. "
            "Выберите тему. Переписку лучше пересказать своими словами без имён и контактов."
        ),
        unavailable="Любовный оракул временно недоступен. Начните новый разбор позже.",
    ),
    copy=ReadingCopy(
        emoji="💞",
        full_title_prefix="Любовный оракул",
        preview_title="Любовный оракул",
        preview_theme_title="Что видно по вашему рассказу",
        preview_step_title="Что можно сделать сейчас",
        show_uncertainty=True,
        conditions_title="На что обратить внимание",
        session_tip="Если что-то изменилось, расскажите об этом в уточнении. Сопоставим новое событие с этим разбором.",
        drawn_symbols_title="Опоры разбора:",
        result_symbols_title="Разбор по частям:",
        main_theme_title="Что между вами сейчас",
        practical_step_title="Ваш следующий шаг",
        uncertainty_title="Что пока неизвестно",
        patterns_title="На чём основан разбор",
        scenarios_title="Как может развиваться эта история",
        reflection_title="Что стоит спросить себя",
        hook=LOVE_ORACLE_HOOK,
    ),
)

MYSTICAL_PSYCHOLOGIST_FLOW = PersonaFlow(
    persona_code="mystical_psychologist",
    namespace="psy",
    states=MysticalPsychologistStates,
    topic_labels=MYSTICAL_PSYCHOLOGIST_TOPIC_LABELS,
    topic_examples=MYSTICAL_PSYCHOLOGIST_TOPIC_EXAMPLES,
    texts=_reflection_texts(
        welcome=(
            "🌙 Внутренний разбор\n\n"
            "Напишите сразу, что произошло и как вы отреагировали, или выберите тему ниже.\n\n"
            "Например, «После рабочих встреч долго прокручиваю в голове каждое своё слово».\n\n"
            "Предложу возможное объяснение вашей реакции. "
            "Это не диагноз и не замена терапии."
        ),
        unavailable="Внутренний разбор временно недоступен. Начните новый разбор позже.",
    ),
    copy=ReadingCopy(
        emoji="🌙",
        full_title_prefix="Разбор внутреннего сценария",
        preview_title="Внутренний разбор",
        preview_theme_title="Возможное объяснение",
        micro_opening_title="Возможное объяснение",
        plain_preview_limit="По такому описанию нельзя поставить диагноз.",
        show_uncertainty=True,
        drawn_symbols_title="Опоры рефлексии:",
        result_symbols_title="Разбор по частям:",
        main_theme_title="Какой сценарий здесь виден",
        practical_step_title="Маленький эксперимент",
        uncertainty_title="Что важно учесть",
        patterns_title="Какие роли здесь сталкиваются",
        scenarios_title="Как сценарий меняется при разных условиях",
        reflection_title="Вопросы, которые могут открыть слепую зону",
        hook=MYSTICAL_PSYCHOLOGIST_HOOK,
    ),
)

MVP_READING_FLOWS: tuple[PersonaFlow, ...] = (
    TAROT_FLOW,
    LOVE_ORACLE_FLOW,
    MYSTICAL_PSYCHOLOGIST_FLOW,
)
