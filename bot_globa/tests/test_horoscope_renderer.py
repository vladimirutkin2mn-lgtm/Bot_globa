"""Deterministic renderer tests for fact-bound Horoscope results."""

import json

import pytest

from app.bot.horoscope_renderer import HoroscopeRenderer, HoroscopeRenderError
from app.bot.reading_renderer import TARGET_CHUNK
from app.bot.typography import quote
from app.domain.horoscope import AstrologyReadingResult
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
