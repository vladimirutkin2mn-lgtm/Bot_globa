"""A first-observed entry cohort, independent of sender intent and last-click attribution."""

from dataclasses import dataclass
from datetime import date, datetime, time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.providers.numa_product_analytics import NUMA_PRODUCT_EVENT_VERSION
from app.services.numa_retention_report import MOSCOW

# One statement, so aggregate game counters and personal cohorts share a snapshot.
# Only allow-listed constants leave SQL. An entry identifies a campaign, NOT a reading.
_REPORT = text(
    """
    WITH routes(channel, flow, source, campaign) AS (
        VALUES
          ('work_question', 'group', 'group_compatibility', 'work_phrase_ask_v1'),
          ('compatibility_love', 'group', 'group_compatibility', 'game_compatibility_love_v1'),
          ('compatibility_astro', 'group', 'group_compatibility', 'game_compatibility_astro_v1'),
          ('duel_astro', 'group', 'group_duel', 'game_duel_astro_v1'),
          ('insight_card', 'personal', 'shared_insight', 'personal_insight_card_v1'),
          ('daily_card', 'daily', 'shared_daily', 'daily_landing_ack_v1')
    ), entries AS (
        SELECT u.id AS account, e.subject_id AS uid, r.channel, min(e.created_at) AS entered
        FROM analytics_events e JOIN routes r
          ON e.properties->>'source' = r.source AND e.properties->>'flow' = r.flow
          AND e.properties->>'campaign_code' = r.campaign
        JOIN users u ON u.id::text = e.subject_id
        WHERE e.event_name = 'numa_recipient_entry'
          AND e.created_at >= u.created_at AND e.created_at < :hi
          AND (u.deleted_at IS NULL OR e.created_at < u.deleted_at)
          AND e.properties->>'event_version' = :version
          AND e.properties->>'test_traffic' IN ('true', 'false')
          AND pg_input_is_valid(e.properties->>'entity_id', 'uuid')
        GROUP BY u.id, e.subject_id, r.channel
    ), excluded AS (
        SELECT uid FROM entries WHERE uid = ANY(CAST(:test_users AS text[]))
        UNION
        SELECT e.subject_id FROM analytics_events e JOIN entries ON entries.uid = e.subject_id
        WHERE e.created_at < :hi AND left(e.event_name, 5) = 'numa_'
          AND (e.properties->>'test_traffic' = 'true' OR e.properties->>'source' = 'test_campaign')
        UNION
        SELECT uid FROM entries JOIN payment_orders o ON o.user_id = entries.account
        WHERE o.provider_live_mode IS FALSE AND o.created_at < :hi
    ), first_seen AS (
        SELECT uid, min(entered) AS first_ts FROM entries GROUP BY uid
    ), eligible AS (
        SELECT uid, channel, entered, first_ts
        FROM entries e JOIN first_seen USING (uid)
        WHERE NOT EXISTS (SELECT 1 FROM excluded x WHERE x.uid = e.uid)
    ), cohort AS (
        SELECT uid, first_ts, first_ts + interval '168 hours' AS deadline,
               CASE WHEN count(*) > 1 THEN 'simultaneous' ELSE min(channel) END AS channel
        FROM eligible WHERE entered = first_ts AND first_ts >= :lo GROUP BY uid, first_ts
    ), signals AS (
        SELECT c.uid, CAST(e.properties->>'entity_id' AS uuid) AS rid, e.event_name AS kind,
               CASE WHEN e.event_name = 'numa_full_answer_delivered'
                    THEN CASE WHEN pg_input_is_valid(e.properties->>'accepted_at', 'timestamptz')
                               AND e.properties->>'accepted_at'
                                   LIKE '____-__-__T__:__:__.______+00:00'
                              THEN CAST(e.properties->>'accepted_at' AS timestamptz) END
                    ELSE e.created_at END AS ts
        FROM cohort c JOIN analytics_events e ON e.subject_id = c.uid
        JOIN users u ON u.id::text = c.uid
        WHERE e.created_at >= u.created_at AND e.created_at < :hi
          AND (u.deleted_at IS NULL OR e.created_at < u.deleted_at)
          AND e.properties->>'event_version' = :version AND e.properties->>'flow' = 'personal'
          AND e.properties->>'test_traffic' = 'false'
          AND pg_input_is_valid(e.properties->>'entity_id', 'uuid')
          AND (e.event_name = 'numa_question_accepted'
            OR (e.event_name IN ('numa_free_answer_delivered', 'numa_full_answer_delivered')
                AND e.properties->>'delivery_status' = 'telegram_accepted'))
    ), readings AS (
        SELECT uid, rid,
               min(ts) FILTER (WHERE kind = 'numa_question_accepted') AS asked,
               min(ts) FILTER (WHERE kind <> 'numa_question_accepted') AS answered
        FROM signals GROUP BY uid, rid
    ), outcomes AS (
        SELECT c.uid, c.channel, c.deadline <= :hi AS mature,
               bool_or(r.answered < c.first_ts) IS TRUE AS prior_answer,
               bool_or(r.asked >= c.first_ts AND r.asked < c.deadline) IS TRUE AS question,
               bool_or(r.asked >= c.first_ts AND r.answered >= r.asked
                        AND r.answered < c.deadline) IS TRUE AS answer
        FROM cohort c LEFT JOIN readings r USING (uid)
        GROUP BY c.uid, c.channel, c.first_ts, c.deadline
    ), channels AS (
        SELECT channel FROM routes UNION ALL SELECT 'simultaneous'
    ), anonymous AS (
        SELECT count(*) FILTER (WHERE event_name = 'group_work_phrase_opened') AS phrase_opens,
               count(*) FILTER (WHERE event_name = 'group_game_started'
                   AND properties->>'game' = 'compatibility') AS compatibility_starts,
               count(*) FILTER (WHERE event_name = 'group_game_completed'
                   AND properties->>'game' = 'compatibility') AS compatibility_results,
               count(*) FILTER (WHERE event_name = 'group_game_started'
                   AND properties->>'game' = 'duel') AS duel_starts,
               count(*) FILTER (WHERE event_name = 'group_game_completed'
                   AND properties->>'game' = 'duel') AS duel_results,
               count(*) FILTER (WHERE event_name = 'group_to_private_clicked'
                   AND properties->>'game' = 'compatibility') AS compatibility_link_requests,
               count(*) FILTER (WHERE event_name = 'group_to_private_clicked'
                   AND properties->>'game' = 'duel') AS duel_link_requests
        FROM analytics_events
        WHERE created_at >= :lo AND created_at < :hi AND subject_id IS NULL
          AND properties->>'source' = 'group_add'
          AND event_name IN ('group_work_phrase_opened', 'group_game_started',
                             'group_game_completed', 'group_to_private_clicked')
    )
    SELECT ch.channel,
           (SELECT count(*) FROM eligible e WHERE e.channel = ch.channel
             AND e.entered >= :lo) AS route_users,
           count(o.uid) AS first_users, count(*) FILTER (WHERE mature) AS mature,
           count(*) FILTER (WHERE mature AND question) AS questions,
           count(*) FILTER (WHERE mature AND answer) AS answers,
           count(*) FILTER (WHERE mature AND prior_answer) AS prior_users,
           count(*) FILTER (WHERE mature AND prior_answer AND answer) AS prior_answers,
           (SELECT count(*) FROM excluded JOIN first_seen USING (uid)
            WHERE first_ts >= :lo) AS excluded_users,
           (SELECT row_to_json(a) FROM anonymous a) AS anonymous
    FROM channels ch LEFT JOIN outcomes o USING (channel)
    GROUP BY ch.channel ORDER BY ch.channel
    """
)


@dataclass(frozen=True, slots=True)
class RecipientChannel:
    route_users: int
    first_users: int
    pending_users: int
    mature_users: int
    question_users: int
    answer_users: int
    answer_rate: float | None
    with_prior_answer: int
    answered_again: int
    first_observed_answers: int


@dataclass(frozen=True, slots=True)
class RecipientReport:
    anonymous: dict[str, int]
    excluded_users: int
    channels: dict[str, RecipientChannel]


async def recipient_report(
    session: AsyncSession, *, first_day: date, until_day: date, test_users: frozenset[str]
) -> RecipientReport:
    """First eligible entry in retained history, then a complete half-open 168-hour window."""
    if not first_day < until_day <= datetime.now(MOSCOW).date():
        raise ValueError("expected completed days in Moscow time")
    result = await session.execute(
        _REPORT,
        {
            "lo": datetime.combine(first_day, time.min, MOSCOW),
            "hi": datetime.combine(until_day, time.min, MOSCOW),
            "version": NUMA_PRODUCT_EVENT_VERSION,
            "test_users": sorted(test_users),
        },
    )
    rows = result.mappings().all()
    channels = {}
    for row in rows:
        mature = row["mature"]
        channels[row["channel"]] = RecipientChannel(
            route_users=row["route_users"],
            first_users=row["first_users"],
            pending_users=row["first_users"] - mature,
            mature_users=mature,
            question_users=row["questions"],
            answer_users=row["answers"],
            answer_rate=row["answers"] / mature if mature else None,
            with_prior_answer=row["prior_users"],
            answered_again=row["prior_answers"],
            first_observed_answers=row["answers"] - row["prior_answers"],
        )
    return RecipientReport(rows[0]["anonymous"], rows[0]["excluded_users"], channels)
