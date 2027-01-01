"""Leave a question or story intake before an unrelated action is routed."""

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.bot import work_phrase
from app.bot.consent import DESTINATION
from app.bot.daily_keyboards import is_daily_picker
from app.bot.group_recipient import is_game_link
from app.bot.home_question import HOME_QUESTION
from app.bot.horoscope_question import ROUTED_QUESTION
from app.bot.persona_flow import FEEDBACK_NAMESPACE, FOLLOWUP_NAMESPACE
from app.bot.persona_flows import MYSTICAL_PSYCHOLOGIST_FLOW
from app.bot.personal_oracle_handlers import (
    CONSENT_BACK,
    CONSENT_DETAILS,
    PENDING_QUESTION_KEY,
    PERSONAL_QUESTION_RESUME_PREFIXES,
)
from app.bot.public_share_handlers import DAILY_SHARE_ENTRY_PAYLOAD
from app.bot.reading_followup_handlers import CANCEL_PREFIX, CONTEXT_PREFIX, REPLAY_PREFIX
from app.bot.reading_return import DISPLAYED_READING
from app.bot.reading_share_handlers import SHARE_ENTRY_PAYLOAD, SHARE_INTAKE_KEY
from app.bot.reading_story_context import continuation_story_id
from app.bot.reading_update import UPDATE_PREFIX, UPDATE_SOURCE
from app.bot.states import (
    DIRECT_MODE_KEY,
    HoroscopeStates,
    IntakeStates,
    LoveOracleStates,
    MysticalPsychologistStates,
    OnboardingStates,
    ReadingFollowUpStates,
    ReadingUpdateStates,
    TarotStates,
)

# Keep the story only for actions inside the current question or birth-profile step.
_STORY_ACTIONS: dict[str | None, tuple[str, ...]] = {
    OnboardingStates.waiting_for_consent.state: (
        "onboarding:consent:astro",
        "privacy:details:astro",
        "privacy:back:astro",
    ),
    HoroscopeStates.waiting_for_consent.state: ("astro:consent:",),
    HoroscopeStates.waiting_for_birth_date.state: (),
    HoroscopeStates.waiting_for_birth_place.state: ("astro:place:retry",),
    HoroscopeStates.waiting_for_place_choice.state: ("astro:place:pick:", "astro:place:retry"),
    HoroscopeStates.waiting_for_birth_time.state: ("astro:time:unknown",),
    HoroscopeStates.waiting_for_time_choice.state: ("astro:offset:pick:",),
    HoroscopeStates.waiting_for_question.state: (
        "astro:example",
        "astro:day:focus:",
        "astro:day:custom",
    ),
    HoroscopeStates.waiting_for_context.state: ("astro:context:skip",),
    TarotStates.waiting_for_question.state: ("tarot:example",),
    TarotStates.waiting_for_context.state: ("tarot:context:skip",),
    LoveOracleStates.waiting_for_question.state: ("love:example",),
    LoveOracleStates.waiting_for_context.state: ("love:context:skip",),
    MysticalPsychologistStates.waiting_for_question.state: ("psy:example",),
    MysticalPsychologistStates.waiting_for_context.state: ("psy:context:skip",),
}


def _share_payload(message: Message) -> str | None:
    parts = (message.text or message.caption or "").split(maxsplit=1)
    if len(parts) == 2 and parts[0].partition("@")[0] == "/start":
        return parts[1]
    return None


def _card_navigation(message: Message) -> bool:
    # Older cards reuse ordinary menu actions. Telegram returns their title
    # without HTML in the text or the photo caption.
    title = (message.text or message.caption or "").partition("\n")[0]
    return title.replace("<b>", "").replace("</b>", "") in {
        "🌙 Вам прислали тему дня из Numa",
        "✨ Вам прислали карточку Numa",
    }


def _can_open_card(raw_state: str | None, draft: dict[str, Any], *, link: bool) -> bool:
    if draft == {SHARE_INTAKE_KEY: True}:
        return raw_state in {
            None,
            IntakeStates.waiting_for_conversation.state,
            OnboardingStates.waiting_for_consent.state,
        }
    if raw_state is None:
        return draft.keys() <= {HOME_QUESTION, DISPLAYED_READING}
    if raw_state == OnboardingStates.waiting_for_consent.state:
        return draft == {HOME_QUESTION: True}
    # A plain persona prompt can be replaced by an explicit /start link. A
    # story, payment target or other active context must not travel with it.
    return (
        link
        and raw_state
        in {
            TarotStates.waiting_for_question.state,
            LoveOracleStates.waiting_for_question.state,
            MysticalPsychologistStates.waiting_for_question.state,
        }
        and draft.keys() <= {"topic", "question", DIRECT_MODE_KEY}
    )


class FollowUpNavigationMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        raw_state = data.get("raw_state")
        if isinstance(event, CallbackQuery) and event.data in {"menu:daily", "menu:home"}:
            if not isinstance(event.message, Message):
                # No identifiable screen. Never reset a newer draft.
                return None
            if _card_navigation(event.message) and not _can_open_card(
                raw_state, await data["state"].get_data(), link=False
            ):
                await event.answer(
                    "Сначала завершите текущий шаг или отмените его.", show_alert=True
                )
                return None
        if (
            isinstance(event, Message)
            and event.chat.type == "private"
            and (payload := _share_payload(event))
            and payload.startswith(SHARE_ENTRY_PAYLOAD)
        ):
            # A malformed card link must never fall through to the general /start
            # handler, which is allowed to replace an intake.
            if payload not in {SHARE_ENTRY_PAYLOAD, DAILY_SHARE_ENTRY_PAYLOAD}:
                await event.answer("Эта ссылка устарела. Продолжите с текущего экрана.")
                return None
            # The two early private handlers replace the intake only once Telegram
            # accepts the landing. Do not let generic command navigation clear it.
            if not _can_open_card(raw_state, await data["state"].get_data(), link=True):
                await event.answer(
                    "Сначала завершите текущий шаг или отмените его. Затем откройте ссылку снова."
                )
                return None
            return await handler(event, data)
        # The new link and even an old or inaccessible exercise button are never
        # permission to discard a question, consent, checkout or paid follow-up.
        game_link = is_game_link(event)
        if game_link or work_phrase.is_work_phrase_action(event):
            if isinstance(event, CallbackQuery) and (
                not isinstance(event.message, Message) or event.message.chat.type != "private"
            ):
                return None
            current = await data["state"].get_data()
            # New users see the welcome menu in consent state, without a pending decision.
            welcome = raw_state == OnboardingStates.waiting_for_consent.state and current == {
                HOME_QUESTION: True
            }
            idle = raw_state is None and current.keys() <= {HOME_QUESTION, DISPLAYED_READING}
            if not (idle or welcome):
                if isinstance(event, CallbackQuery):
                    await event.answer(work_phrase.BUSY, show_alert=True)
                elif isinstance(event, Message):
                    await event.answer(
                        "Сначала завершите текущий шаг или отмените его."
                        if game_link
                        else work_phrase.BUSY
                    )
                return None
            if game_link or (isinstance(event, CallbackQuery) and event.data == work_phrase.ASK):
                # The private landing prepares its FSM before Telegram confirms delivery.
                try:
                    return await handler(event, data)
                except (TelegramAPIError, TimeoutError):
                    await data["state"].set_state(raw_state)
                    await data["state"].set_data(current)
                    raise
        # These handlers check the live form and their one-use button before
        # changing anything. An older button must not discard a newer draft.
        if isinstance(event, CallbackQuery) and (
            (event.data or "").startswith((CANCEL_PREFIX, CONTEXT_PREFIX, UPDATE_PREFIX))
            or (raw_state is not None and (event.data or "").startswith(REPLAY_PREFIX))
        ):
            return await handler(event, data)
        # Group buttons must reach the existing private-chat handoff. They
        # cannot resume or cancel a personal question from this chat.
        if (
            isinstance(event, CallbackQuery)
            and event.message is not None
            and event.message.chat.type != "private"
            and (event.data or "").startswith(
                (*PERSONAL_QUESTION_RESUME_PREFIXES, "onboarding:consent")
            )
        ):
            return await handler(event, data)
        if (
            isinstance(event, CallbackQuery)
            and (event.data or "").startswith(PERSONAL_QUESTION_RESUME_PREFIXES)
            and raw_state is None
        ):
            await event.answer("Вопрос уже недоступен. Напишите новый после /start.")
            return None
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("onboarding:consent"):
            # A previous generic or practice-specific button must not approve a
            # question after expiry or after a personal prompt replaced that screen.
            state = data.get("state")
            current = await state.get_data() if state is not None else {}
            destination = current.get(DESTINATION)
            if (
                state is None
                or await state.get_state() != OnboardingStates.waiting_for_consent.state
                or DIRECT_MODE_KEY in current
                or SHARE_INTAKE_KEY in current
                or PENDING_QUESTION_KEY in current
                or (destination and event.data != f"onboarding:consent:{destination}")
            ):
                await event.answer("Эта кнопка уже неактуальна. Начните заново с /start.")
                return None
        # Reject expired birth-profile actions before generic navigation retires
        # the current form. Consent to an analysis and to a birth profile differ.
        if isinstance(event, CallbackQuery) and event.data in {
            "astro:consent:grant",
            "astro:consent:decline",
        }:
            if not isinstance(event.message, Message):
                return None
            if event.message.chat.type != "private":
                return await handler(event, data)
            if raw_state != HoroscopeStates.waiting_for_consent.state:
                await event.answer(
                    "Эта кнопка устарела. Текущий шаг не изменился.", show_alert=True
                )
                return None
        # A previous sign picker must not clear an unrelated live form on Back.
        if (
            raw_state is not None
            and isinstance(event, CallbackQuery)
            and event.data in {"menu:daily", "menu:home", "daily:all"}
            and isinstance(event.message, Message)
            and event.message.chat.type == "private"
            and is_daily_picker(event.message.reply_markup)
        ):
            await event.answer("Эта кнопка устарела. Текущий шаг не изменился.", show_alert=True)
            return None
        # A rating on an older result is not a request to leave a pending question,
        # consent step or receipt form. Preserve the displayed result across ratings.
        if (
            isinstance(event, CallbackQuery)
            and event.message is not None
            and event.message.chat.type == "private"
            and (event.data or "").startswith(f"{FEEDBACK_NAMESPACE}:")
            and raw_state is not None
        ):
            await event.answer("Сначала завершите текущий шаг или отмените его.", show_alert=True)
            return None
        command = isinstance(event, Message) and (event.text or "").lstrip().startswith("/")
        if command or isinstance(event, CallbackQuery):
            action = (event.data or "") if isinstance(event, CallbackQuery) else ""
            draft: dict[str, Any] = {}
            if data.get("state") is not None and raw_state in (
                None,
                OnboardingStates.waiting_for_consent.state,
                IntakeStates.waiting_for_conversation.state,
            ):
                draft = await data["state"].get_data()
            if (
                isinstance(event, CallbackQuery)
                and (draft.get(DIRECT_MODE_KEY) or draft.get(DESTINATION)) == "psy"
                and (
                    action in {"psy:example", "psy:context:skip"}
                    or (
                        action.startswith("psy:topic:")
                        and action.removeprefix("psy:topic:")
                        not in MYSTICAL_PSYCHOLOGIST_FLOW.topic_labels
                    )
                )
            ):
                # These actions require an older topic or context screen.
                await event.answer("Эта кнопка уже неактуальна.")
                return None
            home = draft.get(HOME_QUESTION)
            if isinstance(event, CallbackQuery) and (
                (
                    home
                    and (
                        action.startswith(
                            (*PERSONAL_QUESTION_RESUME_PREFIXES, "onboarding:consent")
                        )
                        or action in (CONSENT_DETAILS, CONSENT_BACK)
                    )
                )
                or (DIRECT_MODE_KEY in draft and action.startswith("onboarding:consent"))
            ):
                await event.answer("Эта кнопка уже неактуальна.")
                return None
            after_reading = draft.keys() == {DISPLAYED_READING}
            if home or (after_reading and not action.startswith(f"{FEEDBACK_NAMESPACE}:")):
                # Unknown commands do not revoke the current text prompt.
                await data["state"].clear()
                data["raw_state"] = None
                try:
                    result = await handler(event, data)
                except TelegramAPIError:
                    # A failed invitation must not arm paid input or strand the
                    # user. Restore only the previously displayed result.
                    if (
                        after_reading
                        and action == f"{FOLLOWUP_NAMESPACE}:ask:{draft[DISPLAYED_READING]}"
                        and await data["state"].get_state() is None
                        and not await data["state"].get_data()
                    ):
                        await data["state"].set_data(draft)
                    raise
                if result is UNHANDLED or (after_reading and data.get("duplicate_unlock")):
                    await data["state"].set_state(raw_state)
                    await data["state"].set_data(draft)
                return result
            if raw_state in (
                ReadingFollowUpStates.waiting_for_question.state,
                ReadingUpdateStates.choosing.state,
                ReadingUpdateStates.waiting_for_change.state,
            ):
                leaving = True
            elif raw_state == OnboardingStates.waiting_for_consent.state and UPDATE_SOURCE in draft:
                # Resume the chosen reading only through this practice's consent screens.
                destination = draft.get(DESTINATION)
                leaving = not destination or action not in {
                    f"onboarding:consent:{destination}",
                    f"privacy:details:{destination}",
                    f"privacy:back:{destination}",
                }
            elif command and raw_state in _STORY_ACTIONS:
                # /start and other commands must never be saved as a question or a birthplace.
                leaving = True
            elif action in (CONSENT_DETAILS, CONSENT_BACK):
                # Only the personal consent handler can show or close these details.
                leaving = False
            elif draft.get(SHARE_INTAKE_KEY):
                # A route from an older screen cannot submit a draft before consent.
                leaving = not action.startswith(PERSONAL_QUESTION_RESUME_PREFIXES)
                if not leaving and isinstance(event, CallbackQuery):
                    expected = (
                        action.startswith("oracle:route:")
                        if raw_state == IntakeStates.waiting_for_conversation.state
                        else action.startswith("oracle:consent:auto")
                    )
                    if PENDING_QUESTION_KEY not in draft or not expected:
                        await event.answer("Эта кнопка устарела. Продолжите с текущего экрана.")
                        return None
            elif PENDING_QUESTION_KEY in draft or DIRECT_MODE_KEY in draft:
                # Clarification rebuilds the draft without the original entry marker.
                leaving = not action.startswith(PERSONAL_QUESTION_RESUME_PREFIXES)
            elif raw_state in _STORY_ACTIONS and not action.startswith(_STORY_ACTIONS[raw_state]):
                context = await data["state"].get_data()
                leaving = (
                    UPDATE_SOURCE in context
                    or continuation_story_id(context) is not None
                    or (
                        ROUTED_QUESTION in context
                        and not action.startswith(PERSONAL_QUESTION_RESUME_PREFIXES)
                    )
                )
            else:
                leaving = False
            if leaving:
                await data["state"].clear()
                data["raw_state"] = None
        return await handler(event, data)
