# Daily Horoscope v2

## Product contract

Daily Horoscope v2 separates two products that must not be confused:

1. **Mass daily horoscope** — the same twelve-sign digest for everyone on a civil date.
2. **Personal daily forecast** — an Astrologer reading calculated from the user's stored birth profile and that day's transits.

Neither path scrapes or copies a third-party horoscope website.

## Mass daily methodology

The application calculates a geocentric sky snapshot at 12:00 UTC with Astronomy Engine for the supported ten bodies:

- Sun
- Moon
- Mercury
- Venus
- Mars
- Jupiter
- Saturn
- Uranus
- Neptune
- Pluto

The snapshot also contains the supported major inter-planet aspects using the same bounded aspect family used elsewhere in the astrology domain.

The mass digest then applies a deliberately limited **solar-sign** convention:

- the reader's zodiac sign is treated as the first solar sector;
- one close relevant sky aspect supplies the shared theme of the day;
- for each zodiac sign, every transiting body is mapped into its whole-sign solar house;
- the most salient house/body/aspect combination is selected separately for that sign;
- supportive aspects produce opportunity-oriented language, tense aspects produce cautious language, and conjunctions produce a concentrated theme;
- astrology jargon stays under the hood: the user sees a short life-area prediction in plain Russian;
- the complete text fits a single Telegram message, including the heading and footer.

This means all users see the same theme and the same twelve forecasts for a date, but the twelve sign forecasts are no longer one global action copied across different house labels.

This is an astrology product convention, not a natal chart and not a scientifically validated prediction method. It must never be described as individualized astrology.

## Versioned daily snapshot

A valid mass snapshot persisted for `forecast_date` is reused while its sky and methodology versions are current.

The row stores:

- `forecast_date`;
- `sky_version`;
- `methodology_version`;
- canonical `sky_digest`;
- the complete rendered-content payload.

When the product methodology version changes, an older snapshot for the same date is regenerated and atomically replaced. Concurrent workers use a PostgreSQL upsert, so they converge on the same deterministic content for the current version. Ordinary worker restarts do not change a current-version digest.

## Daily edition and delivery

The v2 editorial prompt asks for a brief situation and a different action for
each sign. The v1 prompt remains available. The editor receives up to five past
texts per sign. Validation checks up to 60 previous calendar days for the same
sign and rejects a full line seen under any sign in the previous seven days.
Case, spaces, punctuation and ё/е do not make a line new. Duplicate closing
instructions of four or more words also fail a batch. A shared verb alone does
not invalidate an edition. The checks are lexical and cannot rule out paraphrases.

The formatter counts the complete twelve-sign message in UTF-16 units. A new
batch over 4,096 units uses the existing fallback before persistence. A rejected
batch never triggers a second editor request. For oversized records from before
this check, both views use one short deterministic edition for the same date
and retain the published theme when it fits. This can change the displayed
single-sign text of that legacy issue. Rendering does not write to the database
or call the editor. Scheduled delivery and manual lookup use the same formatter.

## Fallback rotation

The v9 builder has 312 short lines across twelve calculated topics and 16 general
alternatives. Each date and sign sets a stable starting point. A sign prefers
unseen lines from its topic over the last 60 calendar days, including AI-edited
issues. When a pool is exhausted, the least recently used eligible line for that
sign wins. No two signs receive the same line in an issue.

When choices remain, the builder first avoids moving a line between signs in
the last seven days. It then varies action verbs within the same week and issue,
and varies sentence structure from yesterday. These preferences cannot guarantee
different advice when a topic or the available wording repeats. The monthly
fallback headline rotation considers 28 days. Model headlines use seven days.
Both rotate within the calculated aspect group and keep the selected sign texts.

Persisted rows retain the existing AI and fallback methodology labels. A
date-scoped PostgreSQL lock and a second lookup protect shared generation.
Measure fallback frequency as distinct dates using fallback divided by distinct
published dates across both labels. This does not measure views or retries.

For series evaluation count one issue per date. Duplicate dates are invalid.
Fewer than two dates cannot pass a repetition check. The actionability benchmark
recognizes additional whole-word Russian imperatives for both reference and
candidate texts. Re-score both with the same dictionary. Historical scores from
the previous dictionary are not directly comparable.

## Personal daily forecast

The personal CTA uses the existing fact-bound Astrologer pipeline with the versioned scope:

`day_forecast__YYYY_MM_DD`

A personal day bundle contains:

- the user's existing calculated natal facts;
- one sampled transit snapshot for the anchored day;
- transit-to-natal aspects selected by the existing bounded fact service;
- the same fact digest, semantic validation and safety rules as other Astrologer readings.

The LLM may interpret only application-calculated facts. It does not calculate, correct or invent chart positions.

## Privacy and cost

The mass digest needs no birth data and no per-recipient LLM call. One stored snapshot is reused across the audience.

Personal forecasts use the already-consented encrypted birth profile and the existing Astrologer generation path. Mass content must never expose or depend on personal profile data.

## Analytics

Valid measurable funnel events are delivery, explicit screen/CTA interaction, personal forecast generation and downstream purchase/use. Telegram does not provide a reliable message-read receipt, so the product must not claim to measure `daily_read` merely because a message was delivered.
