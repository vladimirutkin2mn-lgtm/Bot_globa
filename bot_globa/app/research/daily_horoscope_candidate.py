"""Editable research entry point. The initial control mirrors the deployed daily builder."""

from dataclasses import replace
from datetime import date

from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_sky import DailyHoroscopeSnapshot

RESEARCH_CANDIDATE_VERSION = "v8-baseline"


def build_candidate_daily_horoscope(forecast_date: date) -> DailyHoroscopeSnapshot:
    """Start experiments from the current no-history baseline without duplicating its copy."""

    baseline = build_editorial_daily_horoscope(forecast_date)
    return replace(baseline, methodology_version=f"autoresearch-{RESEARCH_CANDIDATE_VERSION}")
