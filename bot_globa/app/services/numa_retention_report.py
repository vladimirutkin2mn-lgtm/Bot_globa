"""First-week personal reading retention. Only aggregate counts leave PostgreSQL."""

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.providers.numa_product_analytics import NUMA_PRODUCT_EVENT_VERSION

MOSCOW = ZoneInfo("Europe/Moscow")

# Restrict registrations as well as events. A user's first event in a moving
# lookback window is not necessarily their first answer. Keep all three windows
# on the same fully observed cohort and use the recording clock throughout.
_REPORT = text(
    """
    WITH accounts AS (
        SELECT id, id::text AS uid, created_at AS joined, deleted_at
        FROM users WHERE created_at >= :lo AND created_at < :hi
    ), events AS (
        SELECT u.uid, e.created_at AS ts, e.event_name AS kind,
               e.properties ->> 'event_version' AS version,
               e.properties ->> 'source' AS source,
               e.properties ->> 'flow' AS flow,
               e.properties ->> 'test_traffic' AS test,
               e.properties ->> 'delivery_status' AS delivery,
               CASE WHEN pg_input_is_valid(e.properties ->> 'entity_id', 'uuid')
                    THEN CAST(e.properties ->> 'entity_id' AS uuid) END AS rid,
               CASE WHEN e.properties ->> 'intake_origin' = 'direct' THEN 'direct'
                    WHEN e.properties ->> 'intake_origin' = 'daily'
                     AND e.properties ->> 'scenario_version' = 'astrologer_v1' THEN 'daily'
                    ELSE 'unknown' END AS origin
        FROM analytics_events e JOIN accounts u ON e.subject_id = u.uid
        WHERE e.created_at >= :lo AND e.created_at < :hi AND e.created_at >= u.joined
          AND (u.deleted_at IS NULL OR e.created_at < u.deleted_at)
          AND left(e.event_name, 5) = 'numa_'
    ), excluded AS (
        SELECT uid FROM accounts WHERE uid = ANY(CAST(:test_users AS text[]))
        UNION
        SELECT uid FROM events WHERE test = 'true' OR source = 'test_campaign'
        UNION
        SELECT u.uid FROM accounts u JOIN payment_orders o ON o.user_id = u.id
        WHERE o.provider_live_mode IS FALSE AND o.created_at < :hi
    ), personal AS (
        SELECT uid, rid, kind, ts, origin, (ts AT TIME ZONE 'Europe/Moscow')::date AS day
        FROM events e
        WHERE version = :version AND flow = 'personal' AND test = 'false'
          AND source <> 'test_campaign' AND rid IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM excluded x WHERE x.uid = e.uid)
          AND (kind IN ('numa_entry', 'numa_question_accepted')
               OR (kind IN ('numa_free_answer_delivered', 'numa_full_answer_delivered')
                   AND delivery = 'telegram_accepted'))
    ), readings AS (
        SELECT uid, rid,
               min(ts) FILTER (WHERE kind = 'numa_question_accepted') AS asked,
               min(ts) FILTER (WHERE kind <> 'numa_question_accepted') AS answered,
               CASE WHEN count(DISTINCT origin)
                              FILTER (WHERE kind = 'numa_question_accepted') = 1
                    THEN min(origin) FILTER (WHERE kind = 'numa_question_accepted')
                    ELSE 'unknown' END AS origin
        FROM personal WHERE kind <> 'numa_entry' GROUP BY uid, rid
    ), anchors AS (
        SELECT DISTINCT ON (uid) uid, rid, answered AS first_ack,
               (answered AT TIME ZONE 'Europe/Moscow')::date AS d0
        FROM readings WHERE answered IS NOT NULL ORDER BY uid, answered, rid
    ), mature AS (
        SELECT * FROM anchors WHERE d0 + 7 < :until_day
    ), actions AS (
        SELECT m.uid, p.day - m.d0 AS day_number, NULL::text AS origin,
               FALSE AS delivered, FALSE AS after_24h
        FROM mature m JOIN personal p USING (uid)
        WHERE p.kind = 'numa_entry' AND p.day BETWEEN m.d0 + 1 AND m.d0 + 7
        UNION ALL
        SELECT m.uid, (r.asked AT TIME ZONE 'Europe/Moscow')::date - m.d0,
               r.origin, r.answered >= r.asked
                      AND (r.answered AT TIME ZONE 'Europe/Moscow')::date <= m.d0 + 7,
               r.asked >= m.first_ack + interval '24 hours'
        FROM mature m JOIN readings r USING (uid)
        WHERE r.rid <> m.rid
          AND (r.asked AT TIME ZONE 'Europe/Moscow')::date BETWEEN m.d0 + 1 AND m.d0 + 7
    ), windows(label, first_day, last_day) AS (
        VALUES ('d1', 1, 1), ('d7', 7, 7), ('w1', 1, 7)
    ), per_user AS (
        SELECT w.label, a.uid,
               bool_or(a.origin IS NULL) AS entered,
               bool_or(a.origin IS NOT NULL) AS asked,
               bool_or(a.delivered) AS answered,
               bool_or(a.after_24h) AS after_24h,
               count(DISTINCT a.origin) > 1 AS mixed,
               bool_or(a.origin = 'direct') AS direct_q,
               bool_or(a.origin = 'direct' AND a.delivered) AS direct_a,
               bool_or(a.origin = 'daily') AS daily_q,
               bool_or(a.origin = 'daily' AND a.delivered) AS daily_a,
               bool_or(a.origin = 'unknown') AS unknown_q,
               bool_or(a.origin = 'unknown' AND a.delivered) AS unknown_a
        FROM windows w JOIN actions a ON a.day_number BETWEEN w.first_day AND w.last_day
        GROUP BY w.label, a.uid
    ), totals AS (
        SELECT w.label,
               count(*) FILTER (WHERE entered) AS entry_users,
               count(*) FILTER (WHERE entered AND NOT asked) AS entry_without_question_users,
               count(*) FILTER (WHERE asked AND NOT entered) AS question_without_entry_users,
               count(*) FILTER (WHERE asked) AS question_users,
               count(*) FILTER (WHERE answered) AS answer_users,
               count(*) FILTER (WHERE after_24h) AS question_after_24h_users,
               count(*) FILTER (WHERE mixed) AS multiple_origin_users,
               count(*) FILTER (WHERE direct_q) AS direct_question_users,
               count(*) FILTER (WHERE direct_a) AS direct_answer_users,
               count(*) FILTER (WHERE daily_q) AS daily_question_users,
               count(*) FILTER (WHERE daily_a) AS daily_answer_users,
               count(*) FILTER (WHERE unknown_q) AS unknown_question_users,
               count(*) FILTER (WHERE unknown_a) AS unknown_answer_users
        FROM windows w LEFT JOIN per_user USING (label) GROUP BY w.label
    )
    SELECT totals.*,
           (SELECT count(*) FROM accounts) AS new_accounts_raw,
           (SELECT count(*) FROM excluded) AS excluded_marked_accounts,
           (SELECT count(DISTINCT day) FROM personal) AS days_with_personal_signals,
           (SELECT count(*) FROM readings WHERE asked IS NOT NULL) AS personal_starts,
           (SELECT count(*) FROM readings WHERE asked IS NULL AND answered IS NOT NULL)
               AS answers_without_start,
           (SELECT count(*) FROM readings WHERE asked IS NOT NULL AND answered IS NULL)
               AS starts_without_answer,
           (SELECT count(*) FROM readings WHERE answered < asked) AS answers_before_start,
           (SELECT count(*) FROM anchors) AS activated_all,
           (SELECT count(*) FROM mature) AS mature_users
    FROM totals ORDER BY label
    """
)


@dataclass(frozen=True, slots=True)
class RetentionWindow:
    entry_users: int
    entry_without_question_users: int
    question_without_entry_users: int
    question_users: int
    answer_users: int
    question_after_24h_users: int
    multiple_origin_users: int
    direct_question_users: int
    direct_answer_users: int
    daily_question_users: int
    daily_answer_users: int
    unknown_question_users: int
    unknown_answer_users: int
    question_rate: float | None
    answer_rate: float | None


@dataclass(frozen=True, slots=True)
class RetentionReport:
    new_accounts_raw: int
    excluded_marked_accounts: int
    days_with_personal_signals: int
    personal_starts: int
    answers_without_start: int
    starts_without_answer: int
    answers_before_start: int
    activated_all: int
    mature_users: int
    d1: RetentionWindow
    d7: RetentionWindow
    w1: RetentionWindow


async def retention_report(
    session: AsyncSession,
    *,
    first_day: date,
    until_day: date,
    test_users: frozenset[str],
) -> RetentionReport:
    """Use completed Moscow dates [first_day, until_day). Rates are fractions."""
    if not first_day < until_day <= datetime.now(MOSCOW).date():
        raise ValueError("expected completed days in Moscow time")
    result = await session.execute(
        _REPORT,
        {
            "lo": datetime.combine(first_day, time.min, MOSCOW),
            "hi": datetime.combine(until_day, time.min, MOSCOW),
            "until_day": until_day,
            "version": NUMA_PRODUCT_EVENT_VERSION,
            "test_users": sorted(test_users),
        },
    )
    rows = result.mappings().all()
    first = rows[0]
    n = first["mature_users"]
    windows = {
        row["label"]: RetentionWindow(
            **{key: value for key, value in row.items() if key in RetentionWindow.__annotations__},
            question_rate=row["question_users"] / n if n else None,
            answer_rate=row["answer_users"] / n if n else None,
        )
        for row in rows
    }
    return RetentionReport(
        new_accounts_raw=first["new_accounts_raw"],
        excluded_marked_accounts=first["excluded_marked_accounts"],
        days_with_personal_signals=first["days_with_personal_signals"],
        personal_starts=first["personal_starts"],
        answers_without_start=first["answers_without_start"],
        starts_without_answer=first["starts_without_answer"],
        answers_before_start=first["answers_before_start"],
        activated_all=first["activated_all"],
        mature_users=n,
        d1=windows["d1"],
        d7=windows["d7"],
        w1=windows["w1"],
    )
