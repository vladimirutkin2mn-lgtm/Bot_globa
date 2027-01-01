"""Offline probes. From bot_globa run PYTHONPATH=. python ../docs/numa/check_group_variation.py."""

import re
from datetime import date, timedelta
from itertools import pairwise, product

from app.bot.group_cjm_v3 import quick_context_text
from app.bot.group_viral_upgrade import duel_series_for_signs, quick_compatibility_for_signs
from app.domain.natal_chart import ZodiacSign
from app.domain.synastry import CompatibilityContext


def score_and_question(
    first: ZodiacSign, second: ZodiacSign, context: CompatibilityContext
) -> tuple[int, str]:
    result = quick_compatibility_for_signs(first, second)
    screen = quick_context_text(
        context=context,
        first_name="А",
        second_name="Б",
        first_sign=first,
        second_sign=second,
        result=result,
        card_name="Карта",
        card_theme="Тема",
    )
    values = re.findall(r"(\d+)%", screen)
    questions = [line for line in screen.splitlines() if line.endswith("?")]
    if values != [str(result.overall)] or len(questions) != 1:
        raise ValueError("Expected the original overall score and one question per topic")
    return result.overall, questions[0]


def main() -> None:
    pairs = list(product(ZodiacSign, repeat=2))
    contexts = list(CompatibilityContext)
    scores: set[int] = set()
    for first, second in pairs:
        row = [score_and_question(first, second, context) for context in contexts]
        pair_scores = {score for score, _ in row}
        if len(pair_scores) != 1 or len({q for _, q in row}) != len(contexts):
            raise ValueError("Expected one shared score and a different question for each topic")
        scores.update(pair_scores)
    print("screens", len(pairs) * len(contexts), "pairs", len(pairs))
    print("pairs with one shared score and", len(contexts), "distinct questions", len(pairs))
    print("distinct overall scores", len(scores))

    dates = [date(2026, 12, 25) + timedelta(days=i) for i in range(7)]
    flipped = different = different_flipped = 0
    same_winner = same_series = adjacent = 0
    for a, b in pairs:
        series = [duel_series_for_signs(a, b, 101, 202, d) for d in dates]
        for original, day in zip(series, dates, strict=True):
            reversed_game = duel_series_for_signs(b, a, 202, 101, day)
            changed = original.winner_id != reversed_game.winner_id
            flipped += changed
            different += a != b
            different_flipped += changed and a != b
        for today, tomorrow in pairwise(series):
            same_winner += today.winner_id == tomorrow.winner_id
            same_series += today == tomorrow
            adjacent += 1
    print("winner changed on reversal", flipped, "/", len(pairs) * len(dates))
    print("different signs only", different_flipped, "/", different)
    print("same winner next day", same_winner, "/", adjacent)
    print("identical series next day", same_series, "/", adjacent)


if __name__ == "__main__":
    main()
