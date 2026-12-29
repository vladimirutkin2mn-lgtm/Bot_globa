"""Allow-listed package-resource loader for versioned reading follow-up prompt packs."""

from dataclasses import dataclass
from importlib.resources import files

KNOWN_READING_FOLLOWUP_PROMPT_VERSIONS = frozenset(
    {"reading_followup_v1", "reading_followup_v2", "reading_followup_v3"}
)


# A relationship-specific instruction for the existing session contract.
# No previous messages are fetched here. The session opt-in controls the payload.
LOVE_FOLLOWUP_GUIDANCE = (
    "\nВ Любовном оракуле сопоставь новое событие с конкретным признаком из разбора. "
    "Если есть новые сведения, назови, что изменилось и что пока неизвестно. "
    "Не додумывай прошлое. Различай отклик и самостоятельную инициативу. "
    "Если человек просит помочь с ответом и контакт уместен, предложи одну "
    "короткую фразу без давления. При отказе от общения, блокировке или угрозах "
    "не предлагай писать, встречаться, передавать сообщения или обходить запрет. "
    "Не включай в ответ контактные данные."
)


class ReadingFollowUpPromptNotFoundError(ValueError):
    pass


@dataclass(frozen=True)
class ReadingFollowUpPromptSet:
    version: str
    system: str
    request: str
    repair: str


def load_reading_followup_prompts(version: str) -> ReadingFollowUpPromptSet:
    if version not in KNOWN_READING_FOLLOWUP_PROMPT_VERSIONS or "/" in version or ".." in version:
        raise ReadingFollowUpPromptNotFoundError("Unknown reading follow-up prompt version")
    root = files("app.prompts").joinpath(version)
    try:
        return ReadingFollowUpPromptSet(
            version,
            *(
                root.joinpath(name).read_text("utf-8")
                for name in ("system.md", "request.md", "repair.md")
            ),
        )
    except (FileNotFoundError, ModuleNotFoundError) as error:
        raise ReadingFollowUpPromptNotFoundError(
            "Reading follow-up prompt resources unavailable"
        ) from error
