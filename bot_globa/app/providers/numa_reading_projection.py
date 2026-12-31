"""Project existing safe Reading lifecycle events into the P1 Numa funnel.

The projection receives only already allow-listed analytics metadata. It never sees the
question, answer, birth data or Telegram identity.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from uuid import UUID

from app.domain.conversion_experiment import preview_assignment_for_scenario
from app.providers.analytics import OracleProductEvent
from app.providers.numa_product_analytics import (
    NUMA_PRODUCT_EVENT_VERSION,
    ProductFlow,
    ProductFunnelEvent,
    ProductSource,
    QuestionOrigin,
    validate_numa_product_event,
)

_PERSONAL_PERSONAS = frozenset(
    {
        "tarot_reader",
        "love_oracle",
        "mystical_psychologist",
        "astrologer",
    }
)
_ATTRIBUTION_KEYS = (
    "source",
    "conversion_hook",
    "test_traffic",
    "calculation_timezone",
)


_origin: ContextVar[QuestionOrigin] = ContextVar(
    "numa_intake_origin", default=QuestionOrigin.UNKNOWN
)


@contextmanager
def intake_origin(origin: QuestionOrigin) -> Iterator[None]:
    """Bind evidence to this call, without modifying persisted intake or model input."""
    token = _origin.set(origin)
    try:
        yield
    finally:
        _origin.reset(token)


def project_personal_reading_event(
    event: str,
    properties: Mapping[str, str],
    latest_personal_entry: Mapping[str, str] | None = None,
    *,
    subject_id: str | None = None,
) -> tuple[str, dict[str, str]] | None:
    """Return one typed funnel event for a personal Reading transition, if applicable."""

    target = {
        OracleProductEvent.READING_STARTED.value: ProductFunnelEvent.QUESTION_ACCEPTED.value,
        OracleProductEvent.READING_PREVIEW_READY.value: ProductFunnelEvent.FREE_ANSWER_READY.value,
    }.get(event)
    if target is None:
        return None

    persona_code = properties.get("persona_code")
    reading_id = properties.get("reading_id")
    if persona_code not in _PERSONAL_PERSONAS or reading_id is None:
        return None

    user_id = None
    if subject_id is not None:
        with suppress(ValueError):
            user_id = UUID(subject_id)

    # The entry describes intent. Only the reading knows the actual practice.
    scenario = f"{persona_code}_v1"
    projected = {
        "event_version": NUMA_PRODUCT_EVENT_VERSION,
        "entity_id": reading_id,
        "flow": ProductFlow.PERSONAL.value,
        "source": ProductSource.NORMAL_START.value,
        "scenario_version": scenario,
        "experiment_assignment": preview_assignment_for_scenario(user_id, scenario),
        "conversion_hook": "conversion_hook_v1",
        "test_traffic": "false",
        "calculation_timezone": "UTC",
    }
    if latest_personal_entry is not None and latest_personal_entry.get("flow") == "personal":
        for key in _ATTRIBUTION_KEYS:
            value = latest_personal_entry.get(key)
            if value:
                projected[key] = value

    if target == ProductFunnelEvent.QUESTION_ACCEPTED.value:
        # The old source may describe a different visit. Keep both dimensions independent.
        projected["intake_origin"] = _origin.get().value
    return target, validate_numa_product_event(target, projected)
