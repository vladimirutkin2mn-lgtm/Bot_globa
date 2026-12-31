"""Compare promised details with each preview separately, before persisting a new draft."""

import re
from collections.abc import Iterable

from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.horoscope import AstrologyReadingResult
from app.domain.love_oracle import advises_no_contact
from app.domain.reading_result import ReadingResult, ReadingScenario

PREVIEW_INTERPRETATIONS = 2
REPEATED_DETAIL = "possible_scenarios:repeated_preview"
DEPTH_REPAIR = (
    " Give a specific observable condition that would distinguish the possible outcome "
    "and a different practical step. Do not copy the opening, first interpretation or "
    "step into the scenario or its conditions. Keep the answer self-contained."
)


def _sentences(fields: Iterable[str]) -> set[str]:
    # Match literal repetition, including sentences copied out of a longer paragraph.
    # Keep word order, numbers and negations. No fuzzy similarity or provider calls.
    return {
        " ".join(words)
        for field in fields
        for sentence in re.split(r"[.!?…]+(?=\s|$)|\n+", field)
        if (words := re.findall(r"\w+", sentence.casefold()))
    }


def adds_text(value: str, *shown: str) -> bool:
    return bool(_sentences([value]) - _sentences(shown))


_OPPOSITE = {"можно": "нельзя", "нужно": "не_нужно", "стоит": "не_стоит"}
_OPPOSITE.update({negative: positive for positive, negative in _OPPOSITE.items()})
_RELATIONS = {"ждет", "зовет", "любит", "ищет"}
_ACTIONS = {
    "взять",
    "задать",
    "записать",
    "назначить",
    "написать",
    "начать",
    "обсудить",
    "отложить",
    "откладывать",
    "отменить",
    "отправить",
    "перенести",
    "переносить",
    "предложить",
    "прояснить",
    "сделать",
    "уточнить",
}
_OBJECTS = {
    "вопрос",
    "время",
    "встречу",
    "дату",
    "звонок",
    "ответ",
    "паузу",
    "письмо",
    "разговор",
    "решение",
    "сообщение",
    "срок",
}


_TIMING_OBJECTS = {"встречи", "звонка", "разговора", "созвона"}
_SCHEDULED_EVENTS = {"встречу", "звонок", "разговор", "созвон"}


def _detail_key(sentence: str) -> str:
    # Match one modal, one action and one bounded noun phrase. Never sort a sentence.
    words = sentence.split()
    if len(words) == 3 and words[1].replace("ё", "е") in _RELATIONS:
        return sentence.replace("ё", "е")
    # Preserve the scope of negation: "не стоит" differs from "стоит не".
    words = re.sub(r"\bне (стоит|нужно)\b", r"не_\1", sentence).split()
    if "пожалуй" in words:
        words.remove("пожалуй")
    if len(words) not in (3, 4):
        return sentence
    modal = next((w for w in words if w in _OPPOSITE), None)
    action = next((w for w in words if w in _ACTIONS), None)
    if not modal or not action:
        return sentence
    obj = [w for w in words if w not in (modal, action)]
    if len(words) == 4:
        if len(obj) != 2 or obj[0] not in {"дату", "время"} or obj[1] not in _TIMING_OBJECTS:
            return sentence
        if " ".join(obj) not in sentence:
            return sentence
    elif len(obj) != 1 or obj[0] not in _OBJECTS | _SCHEDULED_EVENTS:
        return sentence
    if action == "прояснить" and obj[0] in {"дату", "время"}:
        action = "уточнить"
    # A proposal to move a meeting does not by itself justify a new paid scenario.
    if action in {"перенести", "переносить", "откладывать"} and obj[0] in _SCHEDULED_EVENTS:
        action = "отложить"
    return f"{modal} {action} {' '.join(obj)}"


def _actor_forms(word: str) -> set[str]:
    # Limited singular accusative alternation (Юля / Юлю, Саша / Сашу).
    ending = {"я": "ю", "ю": "я", "а": "у", "у": "а"}.get(word[-1])
    forms = {word}
    if ending and len(word) >= 3:
        forms.add(word[:-1] + ending)
    if len(word) >= 3 and word[-1] in "бвгджзклмнпрстфхцчшщ":
        forms.add(word + "а")
    elif len(word) >= 4 and word.endswith("а"):
        forms.add(word[:-1])
    return forms


def _unsupported_reversal(key: str, visible: set[str]) -> bool:
    # Keep both claims in the text. A reversal alone cannot substantiate a paid promise.
    modal, _, action = key.partition(" ")
    if modal in _OPPOSITE and action.split(" ", 1)[0] in _ACTIONS:
        return f"{_OPPOSITE[modal]} {action}" in visible
    match key.split():
        case [left, verb, right] if verb in _RELATIONS and left.isalpha() and right.isalpha():
            return any(
                f"{b} {verb} {a}" in visible
                for a in _actor_forms(left)
                for b in _actor_forms(right)
            )
        case _:
            return False


def _new_detail(
    shown: list[str],
    scenarios: list[ReadingScenario],
    step: str,
    interpretations: list[str],
    *,
    require_support: bool = False,
) -> bool:
    details = [step, *interpretations]
    for item in scenarios:
        details.extend([item.scenario, *item.conditions])
    visible = {_detail_key(sentence) for sentence in _sentences(shown)}
    return any(
        key not in visible and not (require_support and _unsupported_reversal(key, visible))
        for key in map(_detail_key, _sentences(details))
    )


def repeats_only_condition(result: ReadingResult) -> bool:
    """Only promise a condition if it adds something beyond the reply, scenario and step."""
    if result.symbols or len(result.possible_scenarios) != 1:
        return False
    scenario = result.possible_scenarios[0]
    known = {
        _detail_key(s)
        for s in _sentences([scenario.scenario, result.opening, result.practical_step])
    }
    return all(_detail_key(s) in known for s in _sentences(scenario.conditions))


def reading_supports_offer(result: ReadingResult, variant: FreePreviewVariant | None) -> bool:
    """A role reversal changes the statement but cannot alone justify an upsell."""
    return reading_adds_detail(result, variant, require_support=True)


def reading_adds_detail(
    result: ReadingResult, variant: FreePreviewVariant | None, *, require_support: bool = False
) -> bool:
    """Check the promised contents, not a different title, disclaimer or follow-up."""
    micro = variant is None
    cards = [item.interpretation for item in result.symbols]
    shown = [result.opening]
    if not micro:
        shown.append(result.title)
        if not cards:
            shown.append(result.uncertainty_note)
    if variant is FreePreviewVariant.COMPLETE:
        shown.extend([result.practical_step, *cards[:1]])
    else:
        if not micro:
            shown.extend(result.patterns[:1])
        if not advises_no_contact(result.opening):
            shown.append(result.possible_scenarios[0].scenario)
    return _new_detail(
        shown,
        result.possible_scenarios,
        result.practical_step,
        cards,
        require_support=require_support,
    )


def horoscope_adds_detail(result: AstrologyReadingResult, *, micro: bool = False) -> bool:
    interpretations = [item.text for item in result.interpretations]
    shown = [result.overview, *interpretations[: 1 if micro else PREVIEW_INTERPRETATIONS]]
    if not micro:
        shown.extend([result.title, *result.themes])
    if not advises_no_contact(result.overview):
        shown.append(result.possible_scenarios[0].scenario)
    return _new_detail(shown, result.possible_scenarios, result.practical_step, interpretations)
