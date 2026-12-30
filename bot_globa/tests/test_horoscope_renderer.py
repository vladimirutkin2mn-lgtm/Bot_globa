"""Deterministic renderer tests for fact-bound Horoscope results."""

import json
from datetime import date

import pytest

from app.bot.horoscope_renderer import HoroscopeRenderer, HoroscopeRenderError
from app.bot.reading_renderer import TARGET_CHUNK
from app.bot.typography import quote
from app.domain.horoscope import AstrologyReadingResult, HoroscopeScope
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload


def test_renderer_adds_exact_fact_labels_without_model_authored_positions() -> None:
    bundle = sample_fact_bundle()
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(bundle)))

    rendered = HoroscopeRenderer().render(result, bundle)

    assert rendered.facts_digest == bundle.digest()
    assert "Асцендент" in rendered.text
    assert "17.000°" in rendered.text
    assert result.interpretations[0].text in rendered.text
    assert "1991-04-17" not in rendered.text


def test_full_result_promises_current_story_and_followup_rights() -> None:
    bundle = sample_fact_bundle()
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(bundle)))

    rendered = HoroscopeRenderer().render(result, bundle)

    assert "Мои разборы" in rendered.text
    assert "до 3 уточняющих вопросов" in rendered.text
    assert "24 часов" in rendered.text
    assert "Моих историях" not in rendered.text
    assert "уточнить один момент" not in rendered.text


def test_horoscope_keeps_the_end_of_a_long_escaped_line() -> None:
    bundle = sample_fact_bundle()
    payload = valid_horoscope_payload(bundle)
    overview = "А&Б" * 650 + " — конец обзора"
    payload["overview"] = overview
    result = AstrologyReadingResult.model_validate_json(json.dumps(payload))

    chunks = HoroscopeRenderer().render(result, bundle).chunks()

    assert all(0 < len(chunk) <= TARGET_CHUNK for chunk in chunks)
    assert quote(overview) in "".join(chunks)
    assert "Мои разборы" in chunks[-1]


def test_renderer_refuses_result_bound_to_another_fact_bundle() -> None:
    first = sample_fact_bundle()
    second = sample_fact_bundle(exact_time=False)
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(first)))

    with pytest.raises(HoroscopeRenderError, match="digest"):
        HoroscopeRenderer().render(result, second)


def test_share_card_never_expands_chart_coordinates() -> None:
    bundle = sample_fact_bundle()
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(bundle)))

    share = HoroscopeRenderer.share_text(result)

    assert share == "A reflective pattern\nPause, observe, and choose one reversible next step."
    assert "°" not in share
    assert "Асцендент" not in share


@pytest.mark.parametrize(
    ("scope", "period"),
    [
        (HoroscopeScope.DAY_FORECAST, "30.12.2026"),
        (HoroscopeScope.WEEK_FORECAST, "28.12.2026 – 03.01.2027"),
        (HoroscopeScope.MONTH_FORECAST, "01.12.2026 – 31.12.2026"),
        (HoroscopeScope.NATAL_PROFILE, None),
    ],
)
def test_every_view_shows_the_saved_period_without_recalculation(
    scope: HoroscopeScope, period: str | None
) -> None:
    bundle = sample_fact_bundle(scope, reference_date=date(2026, 12, 30))
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(bundle)))
    renderer = HoroscopeRenderer()
    for render in (renderer.render, renderer.render_preview, renderer.render_micro_preview):
        text = render(result, bundle).text
        if period is None:
            assert "2026" not in text
        else:
            assert text.index(period) < text.index(result.overview)


def test_full_astrology_escapes_the_interpretation_limit_once() -> None:
    bundle = sample_fact_bundle()
    payload = valid_horoscope_payload(bundle)
    note = "Карта <не решает> за вас & не гарантирует события."
    for repeated in (False, True):
        payload["uncertainty_note"] = note
        if repeated:
            payload["overview"] = note
        result = AstrologyReadingResult.model_validate_json(json.dumps(payload))
        full = HoroscopeRenderer().render(result, bundle).text
        assert full.count(quote(note)) == 1 and note not in full
