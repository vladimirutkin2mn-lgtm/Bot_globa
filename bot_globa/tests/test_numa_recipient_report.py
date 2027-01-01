"""A personal answer needs its own intake and an acknowledged delivery."""

import json
import sys
from dataclasses import asdict
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Update
from sqlalchemy import select, text

from app.bot.game_entry_events import GAME_TARGETS, WORK_ASK, track_game_entry, track_phrase_open
from app.cli import numa_recipient_report as cli
from app.db.analytics import AnalyticsEvent
from app.db.models import PaymentOrder, User
from app.observability.context import (
    current_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from app.observability.settings import ObservabilitySettings
from app.providers.analytics_postgres import PostgresAnalyticsClient
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.numa_recipient_report import RecipientReport, recipient_report
from tests.test_numa_retention_report import (
    DAY,
    FREE,
    FULL,
    MINUTE,
    QUESTION,
    START,
    Sessions,
    _account,
    _event,
)

ENTRY = "numa_recipient_entry"
INSIGHT = {"source": "shared_insight", "campaign_code": "personal_insight_card_v1"}
DAILY = {"source": "shared_daily", "campaign_code": "daily_landing_ack_v1", "flow": "daily"}
WORK = {"source": "group_compatibility", "campaign_code": "work_phrase_ask_v1", "flow": "group"}


async def _run(
    db: Sessions, days: int = 10, *, first: int = 0, exclude: frozenset[str] = frozenset()
) -> RecipientReport:
    async with db() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        return await recipient_report(
            session,
            first_day=(START + first * DAY).date(),
            until_day=(START + days * DAY).date(),
            test_users=exclude,
        )


@pytest.mark.postgres
async def test_first_observed_across_all_sources_and_exact_168h(payment_db: Sessions) -> None:
    assert (await _run(payment_db)).channels["daily_card"].answer_rate is None
    async with payment_db.begin() as s:
        a, b, c, d, e, f = (_account(s, START - DAY) for _ in range(6))
        for user in (a, b, c):
            _event(s, user, DAY, ENTRY, None, **WORK)
        _event(s, a, 2 * DAY, ENTRY, None, **DAILY)
        _event(s, a, 3 * DAY, ENTRY, None, **WORK)
        old = _event(s, a, MINUTE, QUESTION)
        _event(s, a, 2 * MINUTE, FREE, old)
        rid = _event(s, a, DAY + MINUTE, QUESTION)
        _event(s, a, 8 * DAY - MINUTE, FREE, rid)
        _event(s, a, 8 * DAY, FULL, rid, accepted_at="bad")
        _event(s, a, 4 * DAY, FREE, _event(s, a, 3 * DAY, QUESTION))
        # At the right endpoint of the window or without consent, no conversion.
        _event(s, b, 8 * DAY, FREE, _event(s, b, 2 * DAY, QUESTION))
        _event(s, d, 3 * DAY + MINUTE, ENTRY, None, **DAILY)
        _event(s, d, 5 * DAY, FREE, _event(s, d, 4 * DAY, QUESTION))
        _event(s, e, 3 * DAY, ENTRY, None, **INSIGHT)
        er = _event(s, e, 4 * DAY, QUESTION)
        ack = (START + 5 * DAY).astimezone(UTC).isoformat(timespec="microseconds")
        _event(s, e, 6 * DAY, FULL, er, accepted_at=ack)
        _event(s, f, DAY, ENTRY, None, **INSIGHT)
        _event(s, f, DAY, ENTRY, None, **DAILY)
    result = await _run(payment_db)
    work = result.channels["work_question"]
    assert work.route_users == work.first_users == work.mature_users == 3
    assert work.answer_users == work.answered_again == work.with_prior_answer == 1
    assert work.question_users == 2 and work.answer_rate == 1 / 3
    assert result.channels["simultaneous"].mature_users == 1
    daily = result.channels["daily_card"]
    assert daily.route_users == 3 and daily.first_users == daily.pending_users == 1
    assert daily.answer_rate is None and daily.answer_users == 0
    insight = result.channels["insight_card"]
    assert insight.first_observed_answers == 1 and insight.answer_rate == 1
    assert sum(r.first_users for r in result.channels.values()) == 6
    # A later report must not silently reattribute a previous cohort.
    later = await _run(payment_db, first=2)
    assert later.channels["daily_card"].first_users == 1
    assert later.channels["work_question"].first_users == 0
    rendered = json.dumps(asdict(result))
    assert all(str(key) not in rendered for key in (a.id, b.id, old, rid))


@pytest.mark.postgres
async def test_reject_old_missing_cross_user_and_unconfirmed_answers(payment_db: Sessions) -> None:
    async with payment_db.begin() as s:
        a, b = _account(s), _account(s)
        _event(s, a, DAY, ENTRY, None, **INSIGHT)
        _event(s, b, DAY, ENTRY, None, **INSIGHT)
        _event(s, a, 2 * DAY, FREE, _event(s, a, MINUTE, QUESTION))
        rid = _event(s, a, 2 * DAY, QUESTION)
        _event(s, b, 3 * DAY, FREE, rid)
        _event(s, a, 3 * DAY, FREE, rid, flow="daily")
        _event(s, a, 3 * DAY, FREE, rid, delivery_status="confirmed")
        _event(s, a, 3 * DAY, FULL, rid, accepted_at="yesterday")
        _event(s, a, 3 * DAY, FREE, entity_id="broken")
        _event(s, a, 3 * DAY, "numa_free_answer_ready", rid)
        _event(s, a, 3 * DAY, "numa_daily_delivered", rid, delivery_status="telegram_accepted")
        _event(s, b, 3 * DAY, FREE)
        _event(s, b, 3 * DAY, FREE, _event(s, b, 4 * DAY, QUESTION))
        _event(
            s,
            _account(s),
            DAY,
            ENTRY,
            None,
            **{**DAILY, "campaign_code": "daily_public_inline_card_v4"},
        )
        _event(s, _account(s), DAY, ENTRY, None, **{**WORK, "source": "private-sentinel"})
    r = await _run(payment_db)
    assert r.channels["insight_card"].question_users == 2
    assert r.channels["insight_card"].answer_rate == 0
    assert sum(x.first_users for x in r.channels.values()) == 2
    assert "private-sentinel" not in json.dumps(asdict(r))


@pytest.mark.postgres
async def test_exclude_test_accounts_and_keep_nonresponders(payment_db: Sessions) -> None:
    async with payment_db.begin() as s:
        synthetic, sandbox, campaign, listed, declined = (_account(s) for _ in range(5))
        for user in (synthetic, sandbox, campaign, listed, declined):
            _event(s, user, DAY, ENTRY, None, **DAILY)
        _event(s, synthetic, 2 * DAY, QUESTION, test_traffic="true")
        for offset in (MINUTE, DAY):
            _event(s, _account(s), offset, ENTRY, None, **DAILY, test_traffic="true")
        old = _account(s, START - 100 * DAY)
        _event(s, old, -50 * DAY, ENTRY, None, **WORK, test_traffic="true")
        _event(s, old, DAY, ENTRY, None, **DAILY)
        _event(s, campaign, 2 * DAY, QUESTION, source="test_campaign")
        await s.flush()
        s.add(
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
    report = await _run(payment_db, exclude=frozenset({str(listed.id)}))
    assert report.excluded_users == 6
    assert (await _run(payment_db, first=2)).excluded_users == 0
    assert report.channels["daily_card"].mature_users == 1
    assert report.channels["daily_card"].answer_rate == 0
    for days in (0, 50000):
        with pytest.raises(ValueError, match="completed days"):
            await _run(payment_db, days)


@pytest.mark.postgres
async def test_runtime_entries_are_separate_from_anonymous_views(payment_db: Sessions) -> None:
    analytics = PostgresAnalyticsClient(payment_db)
    facade = NumaProductAnalytics(analytics)
    user = uuid4()
    onboarding = AsyncMock()
    onboarding.current_user.return_value = SimpleNamespace(id=user)
    _, token = set_correlation_id("unrelated")
    try:
        for index in (12, 12, 13):
            await track_phrase_open(analytics, Update(update_id=index))
            assert current_correlation_id() == "unrelated"
        for payload in (*GAME_TARGETS, WORK_ASK, WORK_ASK, "unknown"):
            await track_game_entry(onboarding, 1234, facade, payload)
    finally:
        reset_correlation_id(token)
    async with payment_db() as s:
        rows = list(await s.scalars(select(AnalyticsEvent)))
        assert len(rows) == 6
        opens = [r for r in rows if r.subject_id is None]
        entries = [r for r in rows if r.subject_id == str(user)]
        assert len(opens) == 2 and len(entries) == 4
        assert all(r.properties == {"source": "group_add"} for r in opens)
        assert all(r.correlation_id != "unrelated" for r in opens)
        assert all(r.event_name == ENTRY and r.properties["flow"] == "group" for r in entries)
        assert {r.properties["campaign_code"] for r in entries} == {
            f"{code}_v1" for code in (*GAME_TARGETS, WORK_ASK)
        }
        s.add(User(id=user, created_at=START))
        for row in rows:
            row.created_at = START + DAY + (MINUTE if row in entries[1:] else timedelta())
        await s.commit()
    r = await _run(payment_db)
    assert r.anonymous["phrase_opens"] == 2
    assert sum(row.route_users for row in r.channels.values()) == 4
    assert sum(row.first_users for row in r.channels.values()) == 1


async def test_disabled_analytics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli, "get_observability_settings", lambda: ObservabilitySettings(analytics_backend="noop")
    )
    with pytest.raises(SystemExit, match="PostgreSQL analytics"):
        await cli._run(START.date(), None)


def test_failed_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def unavailable() -> None:
        raise RuntimeError("private_connection_detail")

    monkeypatch.setattr(sys, "argv", ["report", "--first-day", "2025-01-01"])
    monkeypatch.setattr(cli, "get_observability_settings", unavailable)
    with pytest.raises(SystemExit):
        cli.main()
    output = capsys.readouterr()
    assert not output.out and "private_connection_detail" not in output.err
