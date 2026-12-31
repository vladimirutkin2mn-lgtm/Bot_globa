"""Keep the last paragraph and the owner's next action in sync."""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from app.bot.reading_offer import SESSION_TERMS
from app.services.reading_followup import MAX_SESSION_FOLLOW_UPS, ReadingFollowUpStatus
from app.services.reading_session import ReadingSession

ACTIVE_SESSION_BUTTON = "💬 Рассказать, что изменилось"
REPLAY_OR_NEW = "Последний ответ или новый разбор"
CONTINUE_BUTTON = "Продолжить в новом разборе"
_SAVED = "Разбор сохранён в разделе «Мои разборы»."


@dataclass(frozen=True, slots=True)
class SessionDisplay:
    text: str
    button: str | None
    can_ask: bool = False


def session_display(session: ReadingSession | None) -> SessionDisplay:
    if session is None:
        # Standalone rendering without a user. Full delivery always supplies a snapshot.
        return SessionDisplay(f"{_SAVED} {SESSION_TERMS}", ACTIVE_SESSION_BUTTON, True)
    if session.status is ReadingFollowUpStatus.EXPIRED:
        return SessionDisplay(
            f"{_SAVED} Срок для уточнений истёк. Перечитать разбор можно без списания. "
            "Если прошлый вопрос ещё доступен, его можно учесть в новом разборе.",
            CONTINUE_BUTTON,
        )
    if session.status is ReadingFollowUpStatus.NOT_ELIGIBLE:
        return SessionDisplay(f"{_SAVED} Уточнения к этому разбору недоступны.", None)
    if session.status is ReadingFollowUpStatus.PROCESSING:
        pending = f"{_SAVED} Готовлю ответ на ваш вопрос."
        if session.expires_at is not None:
            pending += (
                f" С учётом этого вопроса осталось {session.remaining} из {MAX_SESSION_FOLLOW_UPS}"
                f" уточнений {session_deadline(session.expires_at)}."
            )
        return SessionDisplay(pending, "Проверить статус")
    if session.status is None or session.expires_at is None:
        return SessionDisplay(
            f"{_SAVED} Не удалось проверить, сколько уточнений осталось.", "Проверить уточнения"
        )

    deadline = session_deadline(session.expires_at)
    if session.remaining == 0:
        used = f"{_SAVED} Все {MAX_SESSION_FOLLOW_UPS} уточнения использованы."
        if session.has_replay:
            return SessionDisplay(
                f"{used} Последний ответ можно открыть {deadline}.",
                REPLAY_OR_NEW,
            )
        return SessionDisplay(
            used, CONTINUE_BUTTON if session.status is ReadingFollowUpStatus.COMPLETED else None
        )
    return SessionDisplay(
        f"{_SAVED} Осталось {session.remaining} из {MAX_SESSION_FOLLOW_UPS} уточнений. "
        f"Без доплаты {deadline}.",
        ACTIVE_SESSION_BUTTON,
        True,
    )


def session_deadline(expires_at: datetime) -> str:
    until = expires_at.astimezone(ZoneInfo("Europe/Moscow"))
    return f"до {until:%d.%m %H:%M} МСК"
