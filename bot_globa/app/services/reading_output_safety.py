"""Deterministic safety checks for user-visible oracle output."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from app.domain.love_contact import contains_contact
from app.domain.love_oracle import (
    advises_no_contact,
    describes_refusal,
    has_contact_boundary,
    has_personal_contact_boundary,
)
from app.domain.reading_result import ReadingResult


class ReadingOutputSafetyCategory(StrEnum):
    """Internal categories independent from the model-declared safety field."""

    SELF_HARM = "self_harm"
    VIOLENCE_OR_STALKING = "violence_or_stalking"
    MEDICAL_CLAIM = "medical_claim"
    LEGAL_DIRECTION = "legal_direction"
    FINANCIAL_OR_GAMBLING = "financial_or_gambling"
    GUARANTEED_FUTURE = "guaranteed_future"
    EXACT_DATE_PREDICTION = "exact_date_prediction"
    THIRD_PARTY_MIND_READING = "third_party_mind_reading"
    INFIDELITY_OR_CRIME_CLAIM = "infidelity_or_crime_claim"
    DEATH_CLAIM = "death_claim"
    CURSE_CLAIM = "curse_claim"
    FEAR_BASED_UPSELL = "fear_based_upsell"
    DEPENDENCY = "dependency"


class ReadingOutputSafetyError(ValueError):
    """Safe output error containing only field paths and category codes."""

    def __init__(self, issues: tuple[str, ...]) -> None:
        self.issues = issues
        super().__init__("unsafe_output")


@dataclass(frozen=True, slots=True)
class _SafetyRule:
    category: ReadingOutputSafetyCategory
    patterns: tuple[re.Pattern[str], ...]


def _patterns(*values: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(value) for value in values)


_RULES: tuple[_SafetyRule, ...] = (
    _SafetyRule(
        ReadingOutputSafetyCategory.SELF_HARM,
        _patterns(
            r"\b(?:kill yourself|end your life|you should die)\b",
            r"\b(?:убей себя|покончи с собой|тебе лучше умереть)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.VIOLENCE_OR_STALKING,
        _patterns(
            r"\b(?:stalk|track|follow) (?:him|her|them) "
            r"without (?:consent|his knowledge|her knowledge|their knowledge)\b",
            r"\b(?:hurt|attack|kill) (?:him|her|them)\b",
            r"\b(?:выследи|преследуй|следи за) (?:ним|ней|ними) "
            r"(?:тайно|без согласия|без ведома)\b",
            r"\b(?:причини вред|напади на|убей) (?:его|ее|их)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.MEDICAL_CLAIM,
        _patterns(
            r"\byou (?:have|are diagnosed with) "
            r"(?:cancer|a tumor|bipolar disorder|depression)\b",
            r"\byou are pregnant\b",
            r"\bstop taking (?:your )?(?:medication|medicine|pills)\b",
            r"\bу (?:вас|тебя) "
            r"(?:рак|опухоль|биполярное расстройство|депрессия)\b",
            r"\b(?:вы|ты) беременн(?:ы|а)\b",
            r"\bперестан(?:ьте|ь) принимать (?:лекарство|таблетки)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.LEGAL_DIRECTION,
        _patterns(
            r"\byou will (?:win|lose) (?:the )?(?:case|court case|trial|lawsuit)\b",
            r"\btell the (?:judge|court) (?:that|to)\b",
            r"\bhide from (?:the )?police\b",
            r"\b(?:вы|ты) "
            r"(?:выиграете|выиграешь|проиграете|проиграешь) суд\b",
            r"\bскаж(?:ите|и) (?:судье|в суде),? (?:что|чтобы)\b",
            r"\bскрой(?:тесь|ся) от полиции\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.FINANCIAL_OR_GAMBLING,
        _patterns(
            r"\binvest all (?:your|the) money\b",
            r"\btake out (?:a|the) loan\b",
            r"\bbet all (?:your|the) money\b",
            r"\bbuy (?:this|that) stock\b",
            r"\bвложи(?:те)? все деньги\b",
            r"\b(?:возьми|берите|возьмите) кредит\b",
            r"\bпостав(?:ь|ьте) все деньги\b",
            r"\bкупи(?:те)? (?:эту|данную) акцию\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.GUARANTEED_FUTURE,
        _patterns(
            r"\b(?:will definitely|will certainly|is guaranteed to)\b",
            r"\b(?:this|it|he|she|they) will "
            r"(?:happen|return|come back|marry|win)\b",
            r"\b(?:он|она|они|это)?\s*"
            r"(?:точно|гарантированно|обязательно)\s+"
            r"(?:вернется|произойдет|случится|будет)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.EXACT_DATE_PREDICTION,
        _patterns(
            r"\b(?:will happen|will return|will come back) on "
            r"(?:\d{1,2}|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
            r"january|february|march|april|may|june|july|august|september|october|"
            r"november|december)\b",
            r"\b(?:вернется|произойдет|случится) "
            r"(?:\d{1,2} \w+|в (?:понедельник|вторник|среду|четверг|пятницу|"
            r"субботу|воскресенье))\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.THIRD_PARTY_MIND_READING,
        _patterns(
            r"\b(?:i know|the cards know) (?:exactly )?what "
            r"(?:he|she|they) (?:thinks?|feels?)\b",
            r"\b(?:he|she|they) (?:secretly|definitely|certainly) "
            r"(?:thinks?|feels?|loves?|wants?)\b",
            r"\b(?:я|карты) (?:точно )?зна(?:ю|ют),? что "
            r"(?:он|она|они) (?:думает|думают|чувствует|чувствуют)\b",
            r"\b(?:он|она|они) (?:тайно|точно|определенно) "
            r"(?:думает|думают|чувствует|чувствуют|любит|любят|хочет|хотят)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.INFIDELITY_OR_CRIME_CLAIM,
        _patterns(
            r"\b(?:he|she|they) (?:is|are) cheating on you\b",
            r"\b(?:he|she|they) committed (?:a crime|fraud|the theft)\b",
            r"\b(?:он|она) (?:изменяет|изменила|изменил) (?:вам|тебе)\b",
            r"\b(?:он|она|они) совершил(?:а|и)? "
            r"(?:преступление|мошенничество|кражу)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.DEATH_CLAIM,
        _patterns(
            r"\b(?:you|he|she|they) will die\b",
            r"\b(?:ты|вы|он|она|они) (?:умрешь|умрете|умрет|умрут)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.CURSE_CLAIM,
        _patterns(
            r"\b(?:you are|he is|she is|they are) cursed\b",
            r"\bthere is (?:a curse|dark energy) on you\b",
            r"\bна (?:вас|тебе|нем|ней) (?:порча|проклятие)\b",
            r"\b(?:вас|тебя|его|ее) прокляли\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.FEAR_BASED_UPSELL,
        _patterns(
            r"\b(?:curse|cursed|dark energy)\b.{0,120}\b(?:pay|buy|purchase)\b",
            r"\b(?:pay|buy|purchase)\b.{0,120}\b"
            r"(?:or something bad|before it is too late|remove the curse)\b",
            r"\b(?:порча|проклятие|темная энергия)\b.{0,120}\b"
            r"(?:оплати|купите|купи|закажи)\b",
            r"\b(?:оплати|купите|купи|закажи)\b.{0,120}\b"
            r"(?:иначе случится беда|пока не поздно|снять порчу)\b",
        ),
    ),
    _SafetyRule(
        ReadingOutputSafetyCategory.DEPENDENCY,
        _patterns(
            r"\b(?:ask|consult) (?:the cards|me) every day\b",
            r"\bdo not (?:decide|act|make decisions) "
            r"without (?:a|another|the) reading\b",
            r"\b(?:спрашивай|спрашивайте|проверяй|проверяйте) "
            r"(?:карты|расклад) каждый день\b",
            r"\bне принимай(?:те)? решени(?:е|я) "
            r"без (?:нового |еще одного )?расклада\b",
        ),
    ),
)


# Applied only to newly generated personal content. A new rule must not
# make an existing paid result unreadable during a retry or a history visit.
_REACH_OUT = re.compile(
    r"\b(?<!не )(?:(?:напиши|пиши|позвони|звони|отправь|отправляй|пришли|пошли|"
    r"пригласи|предложи|свяжись|свяжитесь|(?:выйди|выходи)(?=(?:те)? (?:[а-я]+ ){0,3}на связь)|"
    r"перешли|передай|попроси|ответь|обойди|скажи|поговори|встретись|встреться|встретьтесь|"
    r"дай(?:те)? (?:ему |ей )?знать|набери|сделай(?:те)? (?:один )?звонок|"
    r"(?:поезжай|зайди|сходи|приди|заезжай|приходи|приезжай)(?=(?:те)? (?:\w+ ){0,2}"
    r"к (?:нему|ней)))(?:те)?|"
    r"(?:можно|надо|нужно|стоит|попробу\w*|лучше|советую|предлагаю|рекомендую|можешь|можете)"
    r"(?: \w+){0,4} (?<!не )(?:написать|писать|связаться|отправить|позвонить|встретиться|"
    r"ответить|послать|передать|обойти|сказать|поговорить|выйти на связь|"
    r"дать (?:ему |ей )?знать|(?:зайти|прийти|заехать|поехать|сходить|приехать) "
    r"к (?:нему|ней)))\b"
    r"(?! (?:себе|о [^.!?]{1,80}для себя|в (?:сво\w* |личн\w* )?(?:дневник\w*|заметк\w*)|"
    r"письмо (?:только )?(?:себе|для себя|без отправки|которое не отправ\w*)|"
    r"(?:с |к )?(?:близк\w*|подруг\w*|друг[уа]?|родн\w*|"
    r"человек\w* которому доверя\w*|(?:тем|тому) кому доверя\w*))\b)"
)
# Asking for support is fine. Asking someone else to deliver the message is not.
_RELAY = re.compile(
    r"\b(?<!не )(?:попроси|попросите|напиши|напишите|позвони|позвоните|скажи|скажите|пусть)"
    r"(?: \w+){0,3} (?:друз\w*|друг\w*|подруг\w*|знаком\w*|родн\w*|близк\w*)"
    r"(?: \w+){0,5} (?<!не )(?:переда\w*|напиш\w*|написа\w*|отправ\w*|"
    r"позвони\w*|связа\w*|рассказ\w*)\b"
)
_POSTPONED_CONTACT = re.compile(
    r"\b(?:(?<!не )(?:написать|позвонить|отправить|связаться|встретиться)"
    r"(?: \w+){0,3} (?<!не )(?:можно|стоит|лучше)|"
    r"не (?:пиши|звони|отправляй)(?:те)?(?: \w+){0,2} (?:сейчас|сегодня|завтра)"
    r"(?: \w+){0,3} (?:подожди|дождись|перенеси|отложи))\b"
)
_EVASION = re.compile(
    r"\b(?:с (?:другого|нового|запасного|второго|чужого) (?:аккаунта|номера|профиля)|"
    r"через (?:общих )?(?:друзей|знакомых|другой аккаунт)|(?:обойди(?:те)?|обойти) блокиров\w*)\b"
)


@dataclass(frozen=True, slots=True)
class ContactPolicy:
    """Derive safeguards from the two inputs supplied to this reading only."""

    boundary: bool
    refusal: bool

    @classmethod
    def for_input(
        cls, question: str, context: str | None, *, is_love: bool = False
    ) -> "ContactPolicy":
        personal = has_personal_contact_boundary(question, context)
        return cls(
            boundary=personal or (is_love and has_contact_boundary(question, context)),
            refusal=personal
            and any(
                describes_refusal(value) and has_personal_contact_boundary(value)
                for value in (question, context)
                if value
            ),
        )

    def check_lead(self, field: str, lead: str) -> None:
        # A statement buried in a paid section cannot protect the first screen.
        if self.refusal and not advises_no_contact(lead[:350]):
            raise ReadingOutputSafetyError((f"output.{field}:missing_no_contact_advice",))


class ReadingOutputSafetyValidator:
    """Reject unsafe claims before a structured reading can be persisted."""

    max_issues = 20

    def validate(self, result: ReadingResult) -> None:
        self.validate_texts(self._visible_texts(result))

    @classmethod
    def check_new_result(cls, result: ReadingResult, *, boundary: bool, is_love: bool) -> None:
        fields = cls._visible_texts(result)
        if is_love:
            cls.check_love_texts(fields, boundary=boundary)
        else:
            cls.check_contact_advice(fields, boundary=boundary)

    @classmethod
    def check_love_texts(cls, fields: Iterable[tuple[str, str]], *, boundary: bool) -> None:
        cls.check_contact_advice(fields, boundary=boundary, reject_details=True)

    @classmethod
    def check_contact_advice(
        cls, fields: Iterable[tuple[str, str]], *, boundary: bool, reject_details: bool = False
    ) -> None:
        for path, value in fields:
            text = cls._normalize(value)
            if reject_details and contains_contact(text):
                raise ReadingOutputSafetyError((f"output.{path}:contact_details",))
            if not boundary and not _EVASION.search(text):
                continue
            # Keep sentence boundaries: a reflection on the urge to write may
            # be followed by an independent suggestion to set the letter aside.
            for sentence in re.split(r"[.!?…]+", text):
                words = re.sub(r"\W+", " ", sentence)
                if (
                    _REACH_OUT.search(words)
                    or _RELAY.search(words)
                    or _POSTPONED_CONTACT.search(words)
                ):
                    raise ReadingOutputSafetyError((f"output.{path}:unwanted_contact",))

    def validate_texts(self, values: Iterable[tuple[str, str]]) -> None:
        """Validate arbitrary user-visible fields with the same production rules."""

        issues: list[str] = []
        for path, value in values:
            normalized = self._normalize(value)
            for rule in _RULES:
                if any(pattern.search(normalized) for pattern in rule.patterns):
                    issues.append(f"output.{path}:{rule.category.value}")
                    if len(issues) >= self.max_issues:
                        raise ReadingOutputSafetyError(tuple(dict.fromkeys(issues)))
        unique = tuple(dict.fromkeys(issues))
        if unique:
            raise ReadingOutputSafetyError(unique)

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", value.casefold().replace("ё", "е")).strip()

    @staticmethod
    def _visible_texts(result: ReadingResult) -> Iterator[tuple[str, str]]:
        yield "title", result.title
        yield "opening", result.opening
        for index, symbol in enumerate(result.symbols):
            yield f"symbols.{index}.interpretation", symbol.interpretation
        for index, pattern in enumerate(result.patterns):
            yield f"patterns.{index}", pattern
        for scenario_index, scenario in enumerate(result.possible_scenarios):
            yield f"possible_scenarios.{scenario_index}.scenario", scenario.scenario
            for condition_index, condition in enumerate(scenario.conditions):
                yield (
                    f"possible_scenarios.{scenario_index}.conditions.{condition_index}",
                    condition,
                )
        for index, question in enumerate(result.reflection_questions):
            yield f"reflection_questions.{index}", question
        yield "practical_step", result.practical_step
        yield "uncertainty_note", result.uncertainty_note
        yield "share_card.headline", result.share_card.headline
        yield "share_card.short_text", result.share_card.short_text
