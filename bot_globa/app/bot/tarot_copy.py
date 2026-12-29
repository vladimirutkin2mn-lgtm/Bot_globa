"""Short labels for Numa's frozen layouts. The card catalogue owns the meanings."""

from types import MappingProxyType

from app.domain.tarot import ONE_CARD_SPREAD, THREE_CARD_SPREAD
from app.domain.tarot_spreads import (
    DECISION_FIVE_V1,
    OPEN_QUESTION_FIVE_V1,
    PATTERN_FIVE_V1,
    RELATIONSHIP_FIVE_V1,
    WORK_FIVE_V1,
)

# Match an entire ordered layout, including in the reveal where there is no topic.
# Never infer a new layout from the user's words when reopening an older reading.
SPREAD_TITLES = MappingProxyType(
    {
        ONE_CARD_SPREAD.positions: "Одна карта",
        THREE_CARD_SPREAD.positions: "Три карты",
        RELATIONSHIP_FIVE_V1.positions: "Отношения",
        WORK_FIVE_V1.positions: "Работа и деньги",
        DECISION_FIVE_V1.positions: "Выбор",
        PATTERN_FIVE_V1.positions: "Повторяющийся сценарий",
        OPEN_QUESTION_FIVE_V1.positions: "Общий расклад",
    }
)
POSITION_TITLES = MappingProxyType(
    {
        "main_theme": "Главная тема",
        "current_influence": "Что влияет сейчас",
        "hidden_factor": "Что осталось в тени",
        "next_step": "Возможный следующий шаг",
        "relationship_dynamic": "Что между вами сейчас",
        "bond_or_attraction": "Что сближает",
        "distance_or_friction": "Что отдаляет",
        "unspoken_factor": "Что можно упустить",
        "relationship_direction": "Как может развиваться связь",
        "work_situation": "Что происходит сейчас",
        "opportunity": "Какая возможность открывается",
        "constraint": "Что мешает",
        "available_resource": "На что можно опереться",
        "work_next_step": "Ближайший шаг",
        "decision_core": "Суть выбора",
        "option_a_potential": "Что даёт первый вариант",
        "option_a_cost": "Цена первого варианта",
        "option_b_potential": "Что даёт второй вариант",
        "option_b_cost": "Цена второго варианта",
        "pattern_trigger": "С чего всё начинается",
        "pattern_hidden_need": "Какая потребность за этим стоит",
        "pattern_reinforcement": "Что поддерживает повторение",
        "pattern_break_point": "Где можно прервать круг",
        "pattern_new_response": "Как поступить иначе",
        "central_theme": "Суть вопроса",
        "emerging_influence": "Что набирает силу",
        "fading_influence": "Что отходит на второй план",
        "blind_spot": "Чего можно не заметить",
        "near_term_direction": "Куда может повернуть ситуация",
    }
)
