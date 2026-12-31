"""A repeat menu click, a separate question and an accepted answer are distinct."""

import json
import sys
from dataclasses import asdict
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.cli import numa_retention_report as cli
from app.db.analytics import AnalyticsEvent
from app.db.models import PaymentOrder, User
from app.observability.settings import ObservabilitySettings
from app.services.numa_retention_report import MOSCOW, RetentionReport, retention_report

type Sessions = async_sessionmaker[AsyncSession]
START = datetime(2025, 1, 1, tzinfo=MOSCOW)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
ENTRY = "numa_entry"
QUESTION = "numa_question_accepted"
FREE = "numa_free_answer_delivered"
FULL = "numa_full_answer_delivered"


def _account(session: AsyncSession, joined: datetime = START) -> User:
    user = User(id=uuid4(), created_at=joined)
    session.add(user)
    return user


def _event(
    session: AsyncSession,
    user: User,
    offset: timedelta,
    kind: str,
    reading: UUID | None = None,
    **changes: str,
) -> UUID:
    rid = reading or uuid4()
    props = {
        "entity_id": str(rid),
        "event_version": "numa-product-funnel-v1",
        "flow": "personal",
        "source": "normal_start",
        "test_traffic": "false",
        "scenario_version": "astrologer_v1",
    }
    if kind in (FREE, FULL):
        props["delivery_status"] = "telegram_accepted"
    session.add(
        AnalyticsEvent(
            event_name=kind,
            subject_id=str(user.id),
            created_at=START + offset,
            properties={**props, **changes},
            idempotency_key=str(uuid4()),
        )
    )
    return rid


async def _run(
    db: Sessions, days: int = 10, exclude: frozenset[str] = frozenset()
) -> RetentionReport:
    async with db() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        return await retention_report(
            session,
            first_day=START.date(),
            until_day=(START + days * DAY).date(),
            test_users=exclude,
        )


@pytest.mark.postgres
async def test_exact_days_maturity_midnight_and_old_readings(payment_db: Sessions) -> None:
    empty = await _run(payment_db)
    assert empty.mature_users == 0
    assert empty.d1.question_rate is empty.d7.answer_rate is empty.w1.question_rate is None
    async with payment_db.begin() as session:
        user = _account(session)
        old = _event(session, user, MINUTE, QUESTION)
        _event(session, user, DAY - MINUTE, FREE, old)
        _event(session, user, DAY, FULL, old)
        first = _event(
            session,
            user,
            DAY + MINUTE,
            QUESTION,
            intake_origin="direct",
            source="daily_horoscope",
        )
        _event(session, user, DAY + 2 * MINUTE, QUESTION, first, intake_origin="direct")
        _event(session, user, 4 * DAY, FULL, first)
        _event(session, user, 4 * DAY + MINUTE, FREE, first)
        late = _event(session, user, 7 * DAY, QUESTION, intake_origin="daily")
        _event(session, user, 8 * DAY, FULL, late)
        other = _account(session)
        _event(session, other, MINUTE, FREE)
        _event(session, other, 7 * DAY, ENTRY)
        _event(session, other, 7 * DAY, ENTRY)
        _event(session, other, 7 * DAY, "numa_daily_delivered", flow="daily")
        _event(session, other, 7 * DAY, "reading_followup_completed")
        _event(session, other, 8 * DAY, QUESTION)
    immature = await _run(payment_db, 7)
    assert immature.activated_all == 2 and immature.mature_users == 0
    assert immature.d7.question_rate is None
    report = await _run(payment_db, 8)
    assert report.mature_users == 2 and report.personal_starts == 3
    assert report.d1.question_without_entry_users == report.d1.answer_users == 1
    assert report.d1.question_after_24h_users == 0
    assert report.d1.direct_answer_users == 1 and report.d1.daily_question_users == 0
    assert report.d7.question_users == report.d7.entry_without_question_users == 1
    assert report.d7.daily_question_users == 1 and report.d7.answer_users == 0
    assert report.w1.question_rate == report.w1.answer_rate == 0.5
    assert report.w1.question_after_24h_users == report.w1.multiple_origin_users == 1
    assert report.w1.direct_answer_users == 1 and report.w1.daily_answer_users == 0
    assert (await _run(payment_db)).w1 == report.w1


@pytest.mark.postgres
async def test_owner_and_reading_must_match_and_legacy_sources_remain_unknown(
    payment_db: Sessions,
) -> None:
    async with payment_db.begin() as session:
        a, b, c = (_account(session) for _ in range(3))
        for user in (a, b, c):
            _event(session, user, MINUTE, FULL)
        _event(session, a, DAY, ENTRY)
        old = _event(session, a, DAY + MINUTE, QUESTION, source="daily_horoscope")
        _event(session, b, DAY + 2 * MINUTE, FREE, old)
        _event(session, a, DAY + 2 * MINUTE, FULL)
        _event(session, a, DAY + 3 * MINUTE, FREE, old, delivery_status="failed")
        retry = _event(session, b, 7 * DAY, QUESTION)
        _event(session, b, 7 * DAY + MINUTE, FREE, retry)
        _event(session, b, 7 * DAY + 2 * MINUTE, FULL, retry)
        prior = _event(session, c, 2 * MINUTE, QUESTION)
        _event(session, c, DAY, FULL, prior)
        _event(session, c, DAY, QUESTION, flow="group")
        _event(session, c, DAY, QUESTION, entity_id="bad")
        _event(session, c, DAY, QUESTION, event_version="unknown")
    r = await _run(payment_db)
    assert r.mature_users == 3 and r.w1.question_users == 2
    assert r.answers_without_start == 5 and r.starts_without_answer == 1
    assert r.w1.unknown_question_users == 2 and r.w1.unknown_answer_users == 1
    assert r.w1.direct_question_users == r.w1.daily_question_users == 0
    assert r.d1.entry_users == 1 and r.d1.entry_without_question_users == 0
    assert r.d1.answer_users == 0 and r.d7.answer_users == 1
    assert r.w1.question_rate == 2 / 3 and r.w1.answer_rate == 1 / 3
    rendered = json.dumps(asdict(r))
    assert all(str(value) not in rendered for value in (a.id, b.id, c.id, old, retry))


@pytest.mark.postgres
async def test_exclude_whole_test_accounts_and_keep_original_cohort(payment_db: Sessions) -> None:
    async with payment_db.begin() as session:
        marked, campaign, sandbox, listed, deleted = (_account(session) for _ in range(5))
        for user in (marked, campaign, sandbox, listed, deleted):
            _event(session, user, MINUTE, FREE)
            _event(session, user, 7 * DAY, QUESTION)
        _event(session, marked, 2 * DAY, ENTRY, test_traffic="true", flow="daily")
        _event(session, campaign, 2 * DAY, ENTRY, source="test_campaign")
        _event(session, _account(session, START - DAY), DAY, FULL)
        _event(session, _account(session, START + 10 * DAY), 10 * DAY, FULL)
        _event(session, _account(session, START + DAY), MINUTE, FREE)
        deleted.privacy_status = "deleted"
        deleted.deleted_at = START + 2 * DAY
        await session.flush()
        session.add(
            PaymentOrder(
                id=uuid4(),
                user_id=sandbox.id,
                provider="test",
                product_code="test",
                credits=1,
                amount_minor=1,
                currency="RUB",
                provider_live_mode=False,
                created_at=START + 2 * DAY,
            )
        )
    r = await _run(payment_db, exclude=frozenset({str(listed.id)}))
    assert r.new_accounts_raw == 6 and r.excluded_marked_accounts == 4
    assert r.mature_users == r.activated_all == 1
    assert r.d7.question_rate == 0 and r.w1.answer_rate == 0
    assert r.days_with_personal_signals == 1


@pytest.mark.postgres
async def test_invalid_dates_and_missing_or_conflicting_facts(payment_db: Sessions) -> None:
    for days in (0, -1, 50000):
        with pytest.raises(ValueError, match="completed days"):
            await _run(payment_db, days)
    async with payment_db.begin() as session:
        user = _account(session)
        _event(session, user, MINUTE, FREE)
        rid = _event(session, user, DAY, FULL)
        _event(session, user, DAY + MINUTE, QUESTION, rid, intake_origin="direct")
        _event(session, user, DAY + 2 * MINUTE, QUESTION, rid, intake_origin="daily")
        _event(
            session,
            user,
            7 * DAY,
            QUESTION,
            intake_origin="daily",
            scenario_version="tarot_reader_v1",
        )
    r = await _run(payment_db)
    assert r.answers_before_start == 1 and r.w1.unknown_question_users == 1
    assert r.w1.answer_users == r.w1.multiple_origin_users == 0
    assert r.d7.daily_question_users == 0 and r.d7.unknown_question_users == 1


async def test_cli_refuses_disabled_analytics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli, "get_observability_settings", lambda: ObservabilitySettings(analytics_backend="noop")
    )
    with pytest.raises(SystemExit, match="PostgreSQL analytics"):
        await cli._run(START.date(), None)


def test_cli_does_not_print_database_or_account_details(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unavailable() -> None:
        raise RuntimeError("private_connection_detail")

    monkeypatch.setattr(sys, "argv", ["report", "--first-day", "2025-01-01"])
    monkeypatch.setattr(cli, "get_observability_settings", unavailable)
    with pytest.raises(SystemExit) as caught:
        cli.main()
    captured = capsys.readouterr()
    assert caught.value.code == 2
    assert not captured.out
    assert "private_connection_detail" not in captured.err
    assert "Traceback" not in captured.err
