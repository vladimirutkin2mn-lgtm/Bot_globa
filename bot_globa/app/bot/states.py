"""Transient aiogram FSM hints; durable progress remains in PostgreSQL."""

from aiogram.fsm.state import State, StatesGroup

DIRECT_MODE_KEY = "personal_oracle_mode"


class OnboardingStates(StatesGroup):
    waiting_for_consent = State()


class IntakeStates(StatesGroup):
    waiting_for_conversation = State()
    waiting_for_goal = State()


class PaymentStates(StatesGroup):
    waiting_for_receipt_contact = State()


class DailyHoroscopeStates(StatesGroup):
    waiting_for_timezone_difference = State()


class TarotStates(StatesGroup):
    waiting_for_question = State()
    waiting_for_context = State()
    generating = State()


class LoveOracleStates(StatesGroup):
    waiting_for_question = State()
    waiting_for_context = State()
    generating = State()


class MysticalPsychologistStates(StatesGroup):
    waiting_for_question = State()
    waiting_for_context = State()
    generating = State()


class HoroscopeStates(StatesGroup):
    """The astrologer adds a consented birth-profile intake before the reading itself."""

    waiting_for_consent = State()
    waiting_for_birth_date = State()
    waiting_for_birth_place = State()
    waiting_for_place_choice = State()
    waiting_for_birth_time = State()
    waiting_for_time_choice = State()
    waiting_for_question = State()
    waiting_for_context = State()
    generating = State()


class ReadingFollowUpStates(StatesGroup):
    """Shared by every persona: the follow-up is addressed by reading, not by persona."""

    waiting_for_question = State()


class ReadingStoryStates(StatesGroup):
    """A title draft is transient; stories and links themselves live in PostgreSQL."""

    waiting_for_title = State()


class MemoryStates(StatesGroup):
    waiting_for_correction = State()


class ReadingUpdateStates(StatesGroup):
    """An explicit new reading, separate from an included follow-up."""

    choosing = State()
    waiting_for_change = State()
