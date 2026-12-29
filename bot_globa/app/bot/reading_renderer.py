"""Render a validated structured reading into bounded Telegram messages.

Persona-neutral behavior, persona-specific wording. Nothing here reads the private source
text — only the already validated result and copy configured for the selected persona.
"""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from app.bot.conversion_hooks import (
    DEFAULT_READING_HOOK,
    ConversionHookCopy,
    render_grounded_hook,
)
from app.bot.typography import quote
from app.domain.conversion_experiment import ConversionHookVariant, FreePreviewVariant
from app.domain.reading import SymbolOrientation
from app.domain.reading_generation import ReadingSymbolContext
from app.domain.reading_result import ReadingResult
from app.services.persona_reading import PersonaPreviewOutcome

TELEGRAM_LIMIT = 4096
TARGET_CHUNK = 3600

REVEAL_TITLE = "Расклад складывается"
REVEAL_CLOSING = "Читаю расклад…"


@dataclass(frozen=True, slots=True)
class ReadingCopy:
    """Persona wording for rendered preview and full-reading views."""

    emoji: str
    full_title_prefix: str
    drawn_symbols_title: str
    result_symbols_title: str
    main_theme_title: str = "Главная тема"
    practical_step_title: str = "Практический шаг"
    uncertainty_title: str = "Важно"
    patterns_title: str = "Паттерны"
    scenarios_title: str = "Возможные сценарии"
    reflection_title: str = "Вопросы для рефлексии"
    hook: ConversionHookCopy = DEFAULT_READING_HOOK
    hook_by_symbol_set: tuple[tuple[str, ConversionHookCopy], ...] = ()
    preview_title: str = "Быстрый взгляд"
    preview_theme_title: str = "Что видно"
    preview_step_title: str = "Небольшой шаг"
    show_uncertainty: bool = False
    conditions_title: str = "Условия"
    session_tip: str = ""


def _append_uncertainty(sections: list[str], result: ReadingResult, copy: ReadingCopy) -> None:
    """Keep the limit of a relationship inference next to the claim in both preview arms."""
    if copy.show_uncertainty and result.uncertainty_note != result.opening:
        sections.append(f"<b>{copy.uncertainty_title}</b>\n{quote(result.uncertainty_note)}")


def render_preview(outcome: PersonaPreviewOutcome, copy: ReadingCopy) -> tuple[str, ...]:
    """Render the stable old-vs-new first free-answer experiment."""

    if outcome.free_preview_variant is FreePreviewVariant.BASELINE:
        return _render_baseline_preview(outcome, copy)
    return _render_complete_preview(outcome, copy)


def _render_complete_preview(
    outcome: PersonaPreviewOutcome,
    copy: ReadingCopy,
) -> tuple[str, ...]:
    """Give one useful answer for free while reserving depth and scenarios for unlock."""
    result = _completed_result(outcome)
    sections = [
        f"{copy.emoji} <b>{copy.preview_title}</b>",
        f"<b>{quote(result.title)}</b>",
        f"<b>{copy.preview_theme_title}:</b>\n{quote(result.opening)}",
    ]
    _append_uncertainty(sections, result, copy)

    if result.symbols:
        names = {context.symbol.position: context.display_name for context in outcome.symbols}
        symbol = result.symbols[0]
        display_name = names.get(symbol.position, symbol.symbol_id)
        sections.append(
            f"<b>Образ:</b>\n"
            f"<b>{quote(display_name)}</b> — {orientation_label(symbol.orientation)}\n"
            f"{quote(symbol.interpretation)}"
        )

    # The practical step and the first card (if any) are already visible here.
    offer = (
        "возможный сценарий и его условия"
        if len(result.possible_scenarios) == 1
        else "возможные сценарии и условия для каждого"
    )
    if len(result.symbols) == 2:
        offer = f"толкование второй карты, {offer}"
    elif len(result.symbols) > 2:
        offer = f"толкование остальных карт, {offer}"
    sections.extend(
        [
            f"<b>{copy.preview_step_title}:</b>\n{quote(result.practical_step)}",
            (
                f"<i>В полном разборе — {offer}. "
                "После открытия можно задать до 3 уточняющих вопросов в течение 24 часов.</i>"
            ),
        ]
    )
    return chunk_sections(tuple(sections))


def _render_baseline_preview(
    outcome: PersonaPreviewOutcome,
    copy: ReadingCopy,
) -> tuple[str, ...]:
    """Keep the baseline layout and its single fixed hook variant."""

    result = _completed_result(outcome)
    sections = [
        f"{copy.emoji} <b>{copy.preview_title}</b>",
        f"<b>{quote(result.title)}</b>",
    ]
    if outcome.symbols:
        drawn = "\n".join(
            f"{index}. <b>{quote(context.display_name)}</b> — "
            f"{orientation_label(context.symbol.orientation)}"
            for index, context in enumerate(outcome.symbols, start=1)
        )
        sections.append(f"<b>{copy.drawn_symbols_title}</b>\n{drawn}")
    theme = quote(result.opening)
    if result.patterns and result.patterns[0] != result.opening:
        theme = f"{quote(result.patterns[0])}\n\n{theme}"
    sections.append(f"<b>{copy.main_theme_title}:</b> {theme}")
    _append_uncertainty(sections, result, copy)
    sections.append(_locked_hook(result, copy, outcome.symbol_set_code, ConversionHookVariant.A))
    return chunk_sections(tuple(sections))


def render_micro_preview(outcome: PersonaPreviewOutcome, copy: ReadingCopy) -> tuple[str, ...]:
    """Give later readings one compact signal without repeating the full free answer."""

    result = _completed_result(outcome)
    insight = result.patterns[0] if result.patterns else result.opening
    sections = [f"{copy.emoji} <b>{copy.preview_title}</b>"]
    if outcome.symbols:
        drawn = ", ".join(quote(context.display_name) for context in outcome.symbols)
        sections.append(f"<b>Карты:</b> {drawn}")
    sections.append(f"<b>{copy.main_theme_title}</b> — {quote(insight)}")
    if result.possible_scenarios:
        label = _micro_scenario_label(
            outcome.conversion_variant, multiple=len(result.possible_scenarios) > 1
        )
        sections.append(f"<b>{label}</b>\n{quote(result.possible_scenarios[0].scenario)}")
    sections.append("<i>В полном разборе — условия и практический шаг.</i>")
    return chunk_sections(tuple(sections))


def render_full(outcome: PersonaPreviewOutcome, copy: ReadingCopy) -> tuple[str, ...]:
    """Reveal every validated interpretation section after a paid entitlement."""
    result = _completed_result(outcome)
    sections = [
        f"{copy.emoji} <b>Глубокий разбор · {copy.full_title_prefix}: {quote(result.title)}</b>",
        quote(result.opening),
    ]

    names = {context.symbol.position: context.display_name for context in outcome.symbols}
    symbol_sections = [
        f"{index}. <b>{quote(names.get(symbol.position, symbol.symbol_id))}</b> — "
        f"{orientation_label(symbol.orientation)}\n{quote(symbol.interpretation)}"
        for index, symbol in enumerate(result.symbols, start=1)
    ]
    if symbol_sections:
        sections.append(f"<b>{copy.result_symbols_title}</b>\n\n" + "\n\n".join(symbol_sections))
    if result.patterns:
        sections.append(
            f"<b>{copy.patterns_title}:</b>\n"
            + "\n".join(f"• {quote(value)}" for value in result.patterns)
        )

    _append_uncertainty(sections, result, copy)
    scenarios = [
        "<b>Сценарий {index}:</b> {scenario}\n{label}:\n{conditions}".format(
            index=index,
            label=copy.conditions_title,
            scenario=quote(scenario.scenario),
            conditions="\n".join(f"  • {quote(value)}" for value in scenario.conditions),
        )
        for index, scenario in enumerate(result.possible_scenarios, start=1)
    ]
    if scenarios:
        sections.append(f"<b>{copy.scenarios_title}:</b>\n\n" + "\n\n".join(scenarios))
    if result.reflection_questions:
        sections.append(
            f"<b>{copy.reflection_title}:</b>\n"
            + "\n".join(f"• {quote(value)}" for value in result.reflection_questions)
        )
    sections.append(f"<b>{copy.practical_step_title}:</b>\n{quote(result.practical_step)}")
    if copy.session_tip:
        sections.append(copy.session_tip)
    sections.append(
        "Разбор сохранён в «Моих разборах». В течение 24 часов после открытия полного "
        "разбора можно задать до 3 уточняющих вопросов — Numa продолжит с уже известным "
        "контекстом."
    )
    return chunk_sections(tuple(sections))


def _micro_scenario_label(variant: ConversionHookVariant, *, multiple: bool) -> str:
    """Keep the existing conversion cohort alive with only a one-line wording change."""

    return {
        ConversionHookVariant.A: "Одна из линий:" if multiple else "Возможный сценарий",
        ConversionHookVariant.B: "Здесь есть развилка:" if multiple else "Как это может сложиться",
        ConversionHookVariant.C: "Если смотреть вперёд:",
    }[variant]


def _locked_hook(
    result: ReadingResult,
    copy: ReadingCopy,
    symbol_set_code: str | None,
    variant: ConversionHookVariant,
) -> str:
    hook = copy.hook
    if symbol_set_code is not None:
        hook = next(
            (candidate for code, candidate in copy.hook_by_symbol_set if code == symbol_set_code),
            hook,
        )
    details: tuple[str, ...] = ()
    if result.symbols:
        details = ("толкование карты" if len(result.symbols) == 1 else "толкование каждой карты",)
    return render_grounded_hook(result.possible_scenarios, hook, variant, details=details)


def reveal_progress(revealed: int, total: int) -> str:
    if not 0 <= revealed <= total:
        raise ValueError("revealed symbols are outside the spread")
    return "▰" * revealed + "▱" * (total - revealed)


def render_reveal(
    copy: ReadingCopy,
    symbols: Sequence[ReadingSymbolContext],
    revealed: int,
) -> str:
    if not 0 < revealed <= len(symbols):
        raise ValueError("revealed symbols are outside the spread")
    drawn = "\n".join(
        f"{index}. <b>{quote(context.display_name)}</b> — "
        f"{orientation_label(context.symbol.orientation)}"
        for index, context in enumerate(symbols[:revealed], start=1)
    )
    return (
        f"{copy.emoji} <b>{REVEAL_TITLE}</b>\n"
        f"{reveal_progress(revealed, len(symbols))}\n\n"
        f"{drawn}\n\n"
        f"<i>{REVEAL_CLOSING}</i>"
    )


# Only the renderer emits tags. Model and user text has already passed through quote().
# Keep escaped characters, flags and common emoji sequences intact at hard breaks.
_TOKEN = re.compile(
    r"</?[a-z-]+>|&(?:[a-z]+|#[0-9]+|#x[\da-fA-F]+);|\n\n|[\U0001f1e6-\U0001f1ff]{2}"
    r"|.(?:[\u0300-\u036f\ufe0e\ufe0f\u20e3\U0001f3fb-\U0001f3ff]|\u200d[^<&]){0,32}",
    re.DOTALL,
)


def _units(text: str) -> int:
    # Include raw markup in the budget so the plain-text fallback also fits.
    return len(text.encode("utf-16-le")) // 2


def _split_long_section(text: str) -> Iterator[str]:
    """Prefer paragraphs, lines and words, then split even an unbroken line losslessly."""
    start = 0
    tags: tuple[str, ...] = ()
    while start < len(text):
        prefix = "".join(tags)
        # Reserve the matching closing tag as soon as a tag opens.
        size = 2 * len(prefix) + len(tags)
        end, reopen = start, tags
        priority = -1
        for match in _TOKEN.finditer(text, start):
            token = match[0]
            if token.startswith("</"):
                tags = tags[:-1]
            elif token.startswith("<"):
                tags = (*tags, token)
                size += 2 * len(token) + 1
                continue
            else:
                size += _units(token)
            if size > TARGET_CHUNK:
                break

            # A heading alone is a poor break when the next line spans a whole message.
            rank = 0
            if size >= TARGET_CHUNK // 2 and token.isspace():
                rank = 1 + token.count("\n")
            if rank >= priority or match.end() == len(text):
                end, reopen, priority = match.end(), tags, rank

        if end == start:
            raise ValueError("reading markup exceeds the Telegram limit")
        suffix = "".join(f"</{tag[1:]}" for tag in reversed(reopen))
        if text[start:end].strip():
            yield prefix + text[start:end] + suffix
        start, tags = end, reopen


def chunk_text(text: str) -> tuple[str, ...]:
    return chunk_sections((text,))


def chunk_sections(sections: tuple[str, ...]) -> tuple[str, ...]:
    """Pack complete HTML sections, splitting oversized ones for fresh and saved results."""
    chunks: list[str] = []
    current = ""
    for section in sections:
        if not section.strip():
            continue
        candidate = section if not current else f"{current}\n\n{section}"
        if _units(candidate) <= TARGET_CHUNK:
            current = candidate
        elif _units(section) <= TARGET_CHUNK:
            chunks.append(current)
            current = section
        else:
            chunks.extend(_split_long_section(candidate))
            current = chunks.pop()
    if current:
        chunks.append(current)
    if not chunks:
        raise ValueError("reading render produced no chunks")
    return tuple(chunks)


def _completed_result(outcome: PersonaPreviewOutcome) -> ReadingResult:
    result = outcome.generation.result
    if result is None:
        raise ValueError("rendering requires a completed structured result")
    return result


def orientation_label(orientation: SymbolOrientation) -> str:
    return "перевёрнутая" if orientation is SymbolOrientation.REVERSED else "прямая"
