"""Paused delivery, late consent, day boundaries and one shared manual snapshot."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.daily_entry_handlers import daily_horoscope_entry
from app.bot.daily_horoscope import render_compact_daily_horoscope
from app.bot.daily_snapshot_handlers import selected_sign_from_shared_snapshot
from app.db.models import User
from app.domain.daily_horoscope import DailyHoroscopeMode
from app.domain.natal_chart import ZodiacSign
from app.services.daily_horoscope import DailyHoroscopePreferenceService
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.onboarding import CURRENT_CONSENT_VERSION
from tests.test_daily_horoscope_handlers import (
    FakeOnboarding,
    FakePreferences,
    RecordingSession,
    _callback,
    _copy,
    _state,
)
from tests.test_daily_horoscope_postgres import _user

type Sessions = async_sessionmaker[AsyncSession]

MORNING = datetime(2026, 8, 13, 3, tzinfo=UTC)  # 08:00 in Yekaterinburg.


@pytest.mark.postgres
@pytest.mark.parametrize("late_minutes", [5, 60, 15 * 60, 16 * 60 + 1])
async def test_late_consent_never_starts_a_catch_up(
    payment_db: Sessions, late_minutes: int
) -> None:
    user = await _user(payment_db, 982001, consent=None)
    service = DailyHoroscopePreferenceService(payment_db)
    await service.ensure_default(user.id, now=MORNING - timedelta(minutes=1))
    await service.set_moscow_time_difference(user.id, 2, now=MORNING - timedelta(minutes=1))
    now = MORNING + timedelta(minutes=late_minutes)
    async with payment_db.begin() as session:
        owner = await session.get(User, user.id)
        assert owner
        owner.consent_version = CURRENT_CONSENT_VERSION
        owner.consent_accepted_at = now
    assert await service.claim_due(now=now) is None
    assert (await service.current(user.id)).next_delivery_at == MORNING + timedelta(days=1)
    tomorrow = await service.claim_due(now=MORNING + timedelta(days=1))
    assert tomorrow and tomorrow.delivery_date.day == 14


@pytest.mark.postgres
async def test_midnight_restart_skips_old_days_but_still_serves_another_zone(
    payment_db: Sessions,
) -> None:
    service = DailyHoroscopePreferenceService(payment_db)
    late = await _user(payment_db, 982002)
    pending = await _user(payment_db, 982003)
    now = MORNING - timedelta(hours=8)
    await service.ensure_default(late.id, now=now - timedelta(days=2))
    await service.ensure_default(pending.id, now=now - timedelta(days=1))
    await service.set_moscow_time_difference(late.id, 2, now=now - timedelta(days=2))
    await service.set_moscow_time_difference(pending.id, 10, now=now - timedelta(days=1))
    claim = await service.claim_due(now=now)
    assert claim and claim.user_id == pending.id
    assert await service.claim_due(now=now) is None
    assert (await service.current(late.id)).next_delivery_at == MORNING
    assert await service.reserve_send(claim, now=now)


@pytest.mark.postgres
@pytest.mark.parametrize("expire", [False, True])
async def test_final_send_fences_a_slow_snapshot_and_revoked_consent(
    payment_db: Sessions, expire: bool
) -> None:
    service = DailyHoroscopePreferenceService(payment_db)
    user = await _user(payment_db, 982004)
    await service.ensure_default(user.id, now=MORNING - timedelta(minutes=1))
    await service.set_moscow_time_difference(user.id, 2, now=MORNING - timedelta(minutes=1))
    before = MORNING + timedelta(minutes=59, seconds=59)
    claim = await service.claim_due(now=before)
    assert claim is not None
    if not expire:
        async with payment_db.begin() as session:
            owner = await session.get(User, user.id)
            assert owner
            owner.consent_version = None
    assert not await service.reserve_send(claim, now=before + timedelta(seconds=int(expire)))


async def test_sign_choice_and_menu_reuse_the_same_delivery_snapshot_after_opt_out() -> None:
    session = RecordingSession()
    bot = Bot("123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", session=session)
    preferences = FakePreferences(DailyHoroscopeMode.DISABLED)
    onboarding = FakeOnboarding()
    onboarding.user.consent_version = None
    snapshots = AsyncMock()
    today = MORNING.date()
    shared = replace(build_editorial_daily_horoscope(today), theme="Тема именно из базы")
    snapshots.get_or_create.return_value = shared
    expected = render_compact_daily_horoscope(shared, ZodiacSign.ARIES)
    try:
        args = (_state(bot), onboarding, preferences, snapshots)
        with patch("app.bot.daily_snapshot_handlers.datetime") as clock:
            clock.now.return_value = MORNING
            await selected_sign_from_shared_snapshot(_callback(bot, "daily:sign:aries"), *args)
            assert _copy(session)[-1] == expected
            await daily_horoscope_entry(_callback(bot, "menu:daily"), *args)
        assert _copy(session)[-1] == expected
        assert snapshots.get_or_create.await_count == 2
        snapshots.get_or_create.assert_awaited_with(today)
        assert preferences.mode is DailyHoroscopeMode.DISABLED
    finally:
        await bot.session.close()


@pytest.mark.postgres
async def test_a_changed_sign_replaces_the_claim_then_opt_out_blocks_retry(
    payment_db: Sessions,
) -> None:
    service = DailyHoroscopePreferenceService(payment_db)
    user = await _user(payment_db, 982005)
    await service.ensure_default(user.id, now=MORNING - timedelta(minutes=1))
    await service.set_moscow_time_difference(user.id, 2, now=MORNING - timedelta(minutes=1))
    claim = await service.claim_due(now=MORNING)
    assert claim is not None
    await service.set_zodiac_sign(user.id, ZodiacSign.ARIES, now=MORNING)
    assert not await service.reserve_send(claim, now=MORNING)
    changed = await service.claim_due(now=MORNING)
    assert changed is not None and changed.claim_id != claim.claim_id
    assert await service.reserve_send(changed, now=MORNING)
    assert await service.retry_allowed(changed, now=MORNING)
    await service.configure(user.id, DailyHoroscopeMode.DISABLED, now=MORNING)
    assert not await service.retry_allowed(changed, now=MORNING)
    manual = await service.set_zodiac_sign(user.id, ZodiacSign.PISCES, now=MORNING)
    assert manual.mode is DailyHoroscopeMode.DISABLED and manual.next_delivery_at is None
    assert await service.claim_due(now=MORNING + timedelta(days=1)) is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    "reason",
    [
        "restart",
        "expired",
        "disabled",
        "revoked",
        "timezone",
        "retry",
        "retry_daily",
        "retry_timezone",
    ],
)
async def test_evening_question_never_follows_a_stale_or_revoked_delivery(
    payment_db: Sessions, reason: str
) -> None:
    service = DailyHoroscopePreferenceService(payment_db)
    user = await _user(payment_db, 982006)
    await service.ensure_default(user.id, now=MORNING - timedelta(minutes=1))
    await service.set_moscow_time_difference(user.id, 2, now=MORNING - timedelta(minutes=1))
    await service.set_feedback_enabled(user.id, True, now=MORNING)
    claim = await service.claim_due(now=MORNING)
    assert claim is not None and await service.reserve_send(claim, now=MORNING)
    assert await service.complete(claim, now=MORNING)
    if reason == "restart":
        assert await service.claim_feedback_due(now=MORNING + timedelta(hours=16)) is None
        return
    last = MORNING + timedelta(hours=13, minutes=29, seconds=59)
    prompt = await service.claim_feedback_due(now=last)
    assert prompt is not None
    if reason.startswith("retry"):
        assert await service.reserve_feedback_prompt(prompt, now=last)
        assert await service.feedback_retry_allowed(prompt, now=last)
        if reason == "retry_daily":
            await service.configure(user.id, DailyHoroscopeMode.DISABLED, now=last)
            await service.configure(user.id, DailyHoroscopeMode.MORNING, now=last)
        elif reason == "retry_timezone":
            await service.set_moscow_time_difference(user.id, 3, now=last)
            await service.set_moscow_time_difference(user.id, 2, now=last)
        else:
            await service.set_feedback_enabled(user.id, False, now=last)
            await service.set_feedback_enabled(user.id, True, now=last)
        assert not await service.feedback_retry_allowed(prompt, now=last)
        assert await service.claim_feedback_due(now=last) is None
        return
    if reason == "disabled":
        await service.configure(user.id, DailyHoroscopeMode.DISABLED, now=last)
    elif reason == "revoked":
        async with payment_db.begin() as session:
            owner = await session.get(User, user.id)
            assert owner
            owner.consent_version = None
    elif reason == "timezone":
        await service.set_moscow_time_difference(user.id, 6, now=last)
    else:
        last += timedelta(seconds=1)
    assert not await service.reserve_feedback_prompt(prompt, now=last)


@pytest.mark.postgres
@pytest.mark.parametrize("first", ["sign", "timezone", "feedback"])
async def test_manual_preferences_do_not_subscribe_a_legacy_account(
    payment_db: Sessions, first: str
) -> None:
    service = DailyHoroscopePreferenceService(payment_db)
    user = await _user(payment_db, 982007)
    before = MORNING - timedelta(minutes=1)
    assert (await service.current(user.id)).next_delivery_at is None
    if first == "sign":
        saved = await service.set_zodiac_sign(user.id, ZodiacSign.ARIES, now=before)
        assert saved.zodiac_sign is ZodiacSign.ARIES
    elif first == "timezone":
        saved = await service.set_moscow_time_difference(user.id, 2, now=before)
    else:
        saved = await service.set_feedback_enabled(user.id, True, now=before)
        assert saved.feedback_enabled
    assert saved.next_delivery_at is None
    await service.ensure_default(user.id, now=before)
    assert (await service.current(user.id)).next_delivery_at is None
    assert await service.claim_due(now=MORNING) is None
    assert await service.claim_due(now=MORNING + timedelta(hours=2)) is None
    enabled = await service.configure(user.id, DailyHoroscopeMode.MORNING, now=before)
    assert enabled.next_delivery_at is not None
