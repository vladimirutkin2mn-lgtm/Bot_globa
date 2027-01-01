"""The challenger does not gain a tie-break advantage by changing places."""

from datetime import UTC, date, datetime
from itertools import product
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot import group_compatibility_handlers as compatibility
from app.bot import group_viral_handlers as viral
from app.bot import group_viral_upgrade as duel
from app.domain.natal_chart import ZodiacSign
from tests.test_group_viral_upgrade import _chart

DAY = date(2026, 12, 29)


def _assert_mirrored(a: duel.DuelSeries, b: duel.DuelSeries) -> None:
    assert a.winner_id == b.winner_id
    assert (a.first_wins, a.second_wins) == (b.second_wins, b.first_wins)
    for left, right in zip(a.rounds, b.rounds, strict=True):
        assert left.title == right.title
        assert left.winner_id == right.winner_id
        assert (left.first_score, left.first_reason) == (right.second_score, right.second_reason)
        assert (left.second_score, left.second_reason) == (right.first_score, right.first_reason)


def test_aries_leo_winner_is_independent_of_challenger() -> None:
    a, b = ZodiacSign.ARIES, ZodiacSign.LEO
    _assert_mirrored(
        duel.duel_series_for_signs(a, b, 101, 202, DAY),
        duel.duel_series_for_signs(b, a, 202, 101, DAY),
    )


def test_every_sign_pair_including_equal_signs() -> None:
    for a, b in product(ZodiacSign, repeat=2):
        _assert_mirrored(
            duel.duel_series_for_signs(a, b, 101, 202, DAY),
            duel.duel_series_for_signs(b, a, 202, 101, DAY),
        )


def test_tied_natal_rounds_follow_people_not_positions() -> None:
    chart = _chart(date(1991, 4, 8), 10)
    _assert_mirrored(
        duel.duel_series_for_charts(chart, chart, 101, 202, DAY),
        duel.duel_series_for_charts(chart, chart, 202, 101, DAY),
    )


@pytest.mark.parametrize("score", [35, 54, 94, 95])
def test_tiebreak_is_visible_within_bounds(score: int) -> None:
    first, second = (score, "A"), (score, "B")
    forward = duel._settle("round", first, second, 101, 202, DAY)
    reverse = duel._settle("round", second, first, 202, 101, DAY)
    assert forward.winner_id == reverse.winner_id
    assert (forward.first_score, forward.second_score) == (
        reverse.second_score,
        reverse.first_score,
    )
    assert abs(forward.first_score - forward.second_score) == 1
    assert all(35 <= v <= 95 for v in (forward.first_score, forward.second_score))
    assert forward.winner_id == (101 if forward.first_score > forward.second_score else 202)


def test_unequal_scores_and_reasons_remain_intact() -> None:
    assert duel._settle("round", (67, "A"), (68, "B"), 202, 101, DAY) == duel.DuelRound(
        "round", 67, 68, "A", "B", 101
    )


@pytest.mark.parametrize("signs", [None, ("0", "4")])
@pytest.mark.parametrize("legacy", [True, False])
def test_next_round_keeps_the_rules_of_the_first_round(
    signs: tuple[str, str] | None, legacy: bool
) -> None:
    for index in (1, 2):
        markup = duel._round_keyboard(2**52 - 1, 2**52 - 2, index, signs, legacy_ties=legacy)
        button = markup.inline_keyboard[0][0].callback_data
        assert button and len(button.encode()) <= 64
        parts = button.split(":")
        assert parts[:2] == ["g2", "r" if signs is None else "R"]
        assert parts[-1] == str(index)
        assert parts[2].startswith("v3~") is not legacy
        assert duel._decode_pair(parts[2]) == (2**52 - 1, 2**52 - 2)


def test_legacy_series_preserves_the_winner_already_shown() -> None:
    game = duel.duel_series_for_signs(
        ZodiacSign.LEO, ZodiacSign.ARIES, 202, 101, DAY, legacy_ties=True
    )
    assert game.legacy_ties
    assert game.rounds[0].winner_id == game.winner_id == 202
    assert (
        duel.duel_series_for_signs(ZodiacSign.LEO, ZodiacSign.ARIES, 202, 101, DAY).winner_id == 101
    )


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("quick", [True, False])
async def test_round_click_keeps_version_and_previous_winner(
    monkeypatch: pytest.MonkeyPatch, legacy: bool, quick: bool
) -> None:
    """Click through the continuation instead of assuming the button selects the right rules."""
    edit = AsyncMock()
    chart = _chart(date(1991, 4, 8), 10)
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(compatibility, "_pair_names", AsyncMock(return_value=("A", "B")))
    monkeypatch.setattr(compatibility, "_chart_for", AsyncMock(return_value=chart))
    monkeypatch.setattr(viral, "_bot_username", AsyncMock(return_value="numa"))
    monkeypatch.setattr(duel, "send_art", AsyncMock())
    pair = "5m.2t" if legacy else "v3~5m.2t"
    prefix = f"g2:R:{pair}:4.0" if quick else f"g2:r:{pair}"
    callback = CallbackQuery(
        id="1",
        chat_instance="test",
        from_user=User(id=202, is_bot=False, first_name="A"),
        data=f"{prefix}:1",
        message=Message(
            message_id=1, chat=Chat(id=-1, type="group"), date=datetime(2026, 12, 29, tzinfo=UTC)
        ),
    )
    await duel.viral_action_v2(callback, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    assert edit.await_args
    next_button = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert next_button == f"{prefix}:2"
    await duel.viral_action_v2(
        callback.model_copy(update={"data": next_button}),
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
    )
    assert edit.await_count == 2
    assert "Победитель" in edit.await_args.args[0]
    winner = "A" if legacy else "B"
    assert f"Марс — напор — {winner}" in edit.await_args.args[0]
