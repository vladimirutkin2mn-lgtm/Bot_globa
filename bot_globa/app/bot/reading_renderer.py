"""Render a validated structured reading into bounded Telegram messages.

Persona-neutral behavior, persona-specific wording. Nothing here reads the private source
text — only the already validated result and copy configured for the selected persona.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

from app.bot.conversion_hooks import (
    DEFAULT_READING_HOOK,
    REPEATED_OFFER,
    ConversionHookCopy,
    render_grounded_hook,
)
from app.bot.reading_offer import SESSION_TERMS
from app.bot.reading_session import session_display
from app.bot.typography import quote
from app.domain.conversion_experiment import ConversionHookVariant, FreePreviewVariant
from app.domain.love_oracle import advises_no_contact
from app.domain.reading import SymbolOrientation
from app.domain.reading_depth import adds_text, reading_supports_offer, repeats_only_condition
from app.domain.reading_generation import ReadingSymbolContext
from app.domain.reading_result import ReadingResult
from app.services.persona_reading import PersonaPreviewOutcome
from app.services.reading_offer import ReadingAction

TELEGRAM_LIMIT = 4096
TARGET_CHUNK = 3600

NO_CONTACT_OFFER = "<i>В полном разборе — что можно сделать самостоятельно.</i>"

# Only replace a standalone description of an image. A qualifier attached to
# the same sentence may carry a separate warning and must survive verbatim.
_METAPHOR_NOTE = re.compile(
    r"^(?:[^.!?…\n;:,]{1,80} [—–-] (?:образ|метафора)\b"
    r"|(?:образ|метафора) [^.!?…\n;:,]{1,80} [—–-] )"
    r"[^.!?…\n;:]{0,180}?\bне диагноз\b(?: (?:твоим|вашим) [а-яё-]+)?(?:[.!?…]+|$)",
    re.IGNORECASE,
)

REVEAL_TITLE = "Открываю карты"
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
    micro_opening_title: str = ""
    show_uncertainty: bool = False
    plain_preview_limit: str = ""
    conditions_title: str = "Условия"
    session_tip: str = ""
    position_titles: Mapping[str, str] = field(default_factory=dict)
    spread_titles: Mapping[tuple[str, ...], str] = field(default_factory=dict)


def _heading(title: str, copy: ReadingCopy, symbols: Sequence[ReadingSymbolContext]) -> str:
    layout = copy.spread_titles.get(tuple(item.symbol.position for item in symbols))
    suffix = f" · {quote(layout)}" if layout else ""
    return f"{copy.emoji} <b>{title}{suffix}</b>"


def _card_line(
    copy: ReadingCopy, index: int, position: str, name: str, orientation: SymbolOrientation
) -> str:
    role = copy.position_titles.get(position)
    prefix = f"<b>{quote(role)}</b>\n" if role else ""
    return f"{index}. {prefix}<b>{quote(name)}</b> — {orientation_label(orientation)}"


def _drawn_cards(copy: ReadingCopy, symbols: Sequence[ReadingSymbolContext]) -> str:
    return "\n\n".join(
        _card_line(copy, index, item.symbol.position, item.display_name, item.symbol.orientation)
        for index, item in enumerate(symbols, start=1)
    )


def _append_uncertainty(
    sections: list[str], result: ReadingResult, copy: ReadingCopy, *, preview: bool = True
) -> None:
    """A preview may not include the pattern that explains a named metaphor."""
    note = result.uncertainty_note
    if not copy.show_uncertainty or note == result.opening:
        return
    if preview and copy.plain_preview_limit:
        note = _METAPHOR_NOTE.sub(copy.plain_preview_limit, note, count=1)
    sections.append(f"<b>{copy.uncertainty_title}</b>\n{quote(note)}")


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
        _heading(copy.preview_title, copy, outcome.symbols),
        f"<b>{quote(result.title)}</b>",
        f"<b>{copy.preview_theme_title}:</b>\n{quote(result.opening)}",
    ]
    _append_uncertainty(sections, result, copy)

    if result.symbols:
        names = {context.symbol.position: context.display_name for context in outcome.symbols}
        symbol = result.symbols[0]
        display_name = names.get(symbol.position, symbol.symbol_id)
        role = copy.position_titles.get(symbol.position)
        heading = f"<b>{quote(role)}</b>" if role else "<b>Образ:</b>"
        sections.append(
            f"{heading}\n"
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
    invitation = f"В полном разборе — {offer}. "
    if repeats_only_condition(result):
        invitation = "В полном разборе можно перечитать ответ и задать уточняющие вопросы. "
    if advises_no_contact(result.opening):
        invitation = (
            "В полном разборе — толкование остальных карт. " if len(result.symbols) > 1 else ""
        )
    if adds_text(result.practical_step, result.opening):
        sections.append(f"<b>{copy.preview_step_title}:</b>\n{quote(result.practical_step)}")
    if not reading_supports_offer(result, FreePreviewVariant.COMPLETE):
        return preview_chunks((*sections, REPEATED_OFFER), outcome.action)
    sections.append(
        f"<i>{invitation}Карточка уже есть в «Моих разборах». "
        "Открытую полную версию можно перечитать без повторного списания.</i>"
    )
    return preview_chunks(tuple(sections), outcome.action)


def preview_chunks(sections: tuple[str, ...], action: ReadingAction) -> tuple[str, ...]:
    """Keep terms intact in the last message, directly above the action."""
    if action in (ReadingAction.BUY, ReadingAction.USE_SESSION):
        sections = (*sections, f"<i>{SESSION_TERMS}</i>")
    return chunk_sections(sections)


def _render_baseline_preview(
    outcome: PersonaPreviewOutcome,
    copy: ReadingCopy,
) -> tuple[str, ...]:
    """Keep the same free fields and fixed hook, with the answer before the card list."""

    result = _completed_result(outcome)
    sections = [
        _heading(copy.preview_title, copy, outcome.symbols),
        f"<b>{quote(result.title)}</b>",
    ]
    theme = quote(result.opening)
    if result.patterns and adds_text(result.patterns[0], result.opening):
        theme += f"\n\n{quote(result.patterns[0])}"
    sections.append(f"<b>{copy.main_theme_title}:</b> {theme}")
    _append_uncertainty(sections, result, copy)
    if outcome.symbols:
        drawn = _drawn_cards(copy, outcome.symbols)
        sections.append(f"<b>{copy.drawn_symbols_title}</b>\n{drawn}")
    sections.append(_locked_hook(result, copy, outcome.symbol_set_code, ConversionHookVariant.A))
    return preview_chunks(tuple(sections), outcome.action)


def render_micro_preview(outcome: PersonaPreviewOutcome, copy: ReadingCopy) -> tuple[str, ...]:
    """Give later readings one compact signal without repeating the full free answer."""

    result = _completed_result(outcome)
    protect_lead = advises_no_contact(result.opening)
    title = copy.micro_opening_title or copy.main_theme_title
    sections = [_heading(copy.preview_title, copy, outcome.symbols)]
    sections.append(f"<b>{title}</b> — {quote(result.opening)}")
    if outcome.symbols:
        drawn = " · ".join(
            f"{quote(item.display_name)} "
            f"{'↓' if item.symbol.orientation is SymbolOrientation.REVERSED else '↑'}"
            for item in outcome.symbols
        )
        sections.append(f"<b>Карты:</b> {drawn}\n<i>↑ прямая · ↓ перевёрнутая</i>")
    scenario = result.possible_scenarios[0].scenario
    if not protect_lead and adds_text(scenario, result.opening):
        label = _micro_scenario_label(
            outcome.conversion_variant, multiple=len(result.possible_scenarios) > 1
        )
        sections.append(f"<b>{label}</b>\n{quote(scenario)}")
    if not reading_supports_offer(result, None):
        sections.append(REPEATED_OFFER)
    elif protect_lead:
        sections.append(NO_CONTACT_OFFER)
    elif repeats_only_condition(result):
        sections.append("<i>В полном разборе — практический шаг.</i>")
    else:
        sections.append("<i>В полном разборе — условия и практический шаг.</i>")
    return preview_chunks(tuple(sections), outcome.action)


def render_full(outcome: PersonaPreviewOutcome, copy: ReadingCopy) -> tuple[str, ...]:
    """Reveal every validated interpretation section after a paid entitlement."""
    result = _completed_result(outcome)
    if result.symbols and copy.position_titles:
        header = _heading(copy.full_title_prefix, copy, outcome.symbols)
        title = f"{header}\n\n<b>{quote(result.title)}</b>"
    else:
        title = (
            f"{copy.emoji} <b>Глубокий разбор · {copy.full_title_prefix}: {quote(result.title)}</b>"
        )
    sections = [title, quote(result.opening)]

    names = {context.symbol.position: context.display_name for context in outcome.symbols}
    symbol_sections = [
        _card_line(
            copy,
            index,
            symbol.position,
            names.get(symbol.position, symbol.symbol_id),
            symbol.orientation,
        )
        + f"\n{quote(symbol.interpretation)}"
        for index, symbol in enumerate(result.symbols, start=1)
    ]
    if symbol_sections:
        sections.append(f"<b>{copy.result_symbols_title}</b>\n\n" + "\n\n".join(symbol_sections))
    if result.patterns:
        label = copy.patterns_title if len(result.symbols) != 1 else copy.main_theme_title
        sections.append(
            f"<b>{label}:</b>\n" + "\n".join(f"• {quote(value)}" for value in result.patterns)
        )

    _append_uncertainty(sections, result, copy, preview=False)
    scenarios = []
    for index, scenario in enumerate(result.possible_scenarios, start=1):
        number = f"<b>Сценарий {index}:</b> "
        if result.symbols and len(result.possible_scenarios) == 1:
            number = ""
        conditions = "\n".join(f"  • {quote(value)}" for value in scenario.conditions)
        scenarios.append(
            f"{number}{quote(scenario.scenario)}\n{copy.conditions_title}:\n{conditions}"
        )
    if scenarios:
        sections.append(f"<b>{copy.scenarios_title}:</b>\n\n" + "\n\n".join(scenarios))
    if result.reflection_questions:
        sections.append(
            f"<b>{copy.reflection_title}:</b>\n"
            + "\n".join(f"• {quote(value)}" for value in result.reflection_questions)
        )
    sections.append(f"<b>{copy.practical_step_title}:</b>\n{quote(result.practical_step)}")
    if result.symbols and not copy.show_uncertainty and result.uncertainty_note != result.opening:
        sections.append(f"<b>{copy.uncertainty_title}</b>\n{quote(result.uncertainty_note)}")
    display = session_display(outcome.session)
    if copy.session_tip and display.can_ask:
        sections.append(copy.session_tip)
    sections.append(display.text)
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
    has_detail = reading_supports_offer(result, FreePreviewVariant.BASELINE)
    if advises_no_contact(result.opening):
        return NO_CONTACT_OFFER if has_detail else REPEATED_OFFER
    hook = copy.hook
    if symbol_set_code is not None:
        hook = next(
            (candidate for code, candidate in copy.hook_by_symbol_set if code == symbol_set_code),
            hook,
        )
    details: tuple[str, ...] = ()
    if result.symbols:
        details = ("толкование карты" if len(result.symbols) == 1 else "толкование каждой карты",)
    if repeats_only_condition(result):
        hook = replace(hook, hidden_conditions_line="", unlock_lines=("практический шаг",))
    return render_grounded_hook(
        result.possible_scenarios,
        hook,
        variant,
        details=details,
        has_detail=has_detail,
        show_scenario=adds_text(
            result.possible_scenarios[0].scenario, result.opening, *result.patterns[:1]
        ),
    )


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
    drawn = _drawn_cards(copy, symbols[:revealed])
    header = _heading(REVEAL_TITLE, copy, symbols)
    return (
        f"{header}\n"
        f"{reveal_progress(revealed, len(symbols))}  {revealed} из {len(symbols)}\n\n"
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
