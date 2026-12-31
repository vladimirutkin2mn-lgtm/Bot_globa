"""Grounded paywall hooks built only from already validated oracle output.

The conversion layer may create curiosity, but it must never invent a secret, danger,
third-party feeling or future event merely to increase purchase intent. It receives only
validated scenarios plus application-owned copy and deliberately withholds conditions
that are already part of the paid result.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from app.bot.typography import quote
from app.domain.conversion_experiment import ConversionHookVariant

REPEATED_OFFER = (
    "<i>В рекомендациях нет новых подробностей. После открытия можно задать уточняющие вопросы.</i>"
)


class HookScenario(Protocol):
    """The read-only scenario surface shared by Reading and Astrology results."""

    @property
    def scenario(self) -> str: ...

    @property
    def conditions(self) -> Sequence[str]: ...


@dataclass(frozen=True, slots=True)
class ConversionHookCopy:
    """Persona/spread voice around grounded scenario data."""

    branch_title: str
    single_title: str
    unlock_lines: tuple[str, ...]
    unlock_title: str = "В полном разборе"
    hidden_conditions_line: str = "условия, при которых это возможно"
    alternative_line: str = "другой сценарий и его условия"
    scenario_prefix: str = ""


DEFAULT_READING_HOOK = ConversionHookCopy(
    branch_title="Один из возможных сценариев",
    single_title="Возможный сценарий",
    unlock_lines=("практический шаг",),
)


def render_grounded_hook(
    scenarios: Sequence[HookScenario],
    copy: ConversionHookCopy,
    variant: ConversionHookVariant = ConversionHookVariant.A,
    *,
    details: tuple[str, ...] = (),
    show_scenario: bool = True,
    has_detail: bool = True,
) -> str:
    """Create one of three truth-grounded hook layouts.

    All arms contain exactly the same validated scenario and application-owned promises;
    only the order of emphasis changes. This makes the experiment measurable without
    manufacturing facts, fear or hidden third-party claims.
    """

    if not scenarios:
        raise ValueError("conversion hook requires at least one validated scenario")

    first = scenarios[0]
    title = f"<b>{quote(copy.branch_title if len(scenarios) > 1 else copy.single_title)}</b>"
    scenario = quote(first.scenario)
    if copy.scenario_prefix:
        scenario = f"{quote(copy.scenario_prefix)} {scenario}"
    conditions = (
        [copy.hidden_conditions_line] if first.conditions and copy.hidden_conditions_line else []
    )
    alternative = [copy.alternative_line] if len(scenarios) > 1 else []
    items = [*conditions, *alternative, *details, *copy.unlock_lines]
    if variant is ConversionHookVariant.C:
        items = [*details, *copy.unlock_lines, *conditions, *alternative]
    unlock = [f"<b>{quote(copy.unlock_title)}</b>", *(f"• {quote(line)}" for line in items)]
    if not has_detail:
        unlock = [REPEATED_OFFER]
    if not show_scenario:
        return "\n".join(unlock)
    if variant is ConversionHookVariant.B:
        return "\n".join([*unlock, "", title, scenario])
    return "\n".join([title, scenario, "", *unlock])
