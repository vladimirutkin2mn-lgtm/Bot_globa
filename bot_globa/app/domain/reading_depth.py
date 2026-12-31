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


def _new_detail(
    shown: list[str], scenarios: list[ReadingScenario], step: str, interpretations: list[str]
) -> bool:
    details = [step, *interpretations]
    for item in scenarios:
        details.extend([item.scenario, *item.conditions])
    return bool(_sentences(details) - _sentences(shown))


def reading_adds_detail(result: ReadingResult, variant: FreePreviewVariant | None) -> bool:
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
    return _new_detail(shown, result.possible_scenarios, result.practical_step, cards)


def horoscope_adds_detail(result: AstrologyReadingResult, *, micro: bool = False) -> bool:
    interpretations = [item.text for item in result.interpretations]
    shown = [result.overview, *interpretations[: 1 if micro else PREVIEW_INTERPRETATIONS]]
    if not micro:
        shown.extend([result.title, *result.themes])
    if not advises_no_contact(result.overview):
        shown.append(result.possible_scenarios[0].scenario)
    return _new_detail(shown, result.possible_scenarios, result.practical_step, interpretations)
