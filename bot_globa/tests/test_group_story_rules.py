from itertools import product

import pytest

from app.bot.group_story_texts import SCENES, card_echo, card_text
from app.domain.group_story import (
    CARD_COUNT,
    CARDS_PER_SCENE,
    SCENE_COUNT,
    StoryResult,
    card_code,
    resolve_story,
    split_card,
)


@pytest.mark.parametrize(
    ("moves", "plain", "boosted"),
    [
        ((0, 0), StoryResult(5, 2, None), StoryResult(7, 2, 1)),
        ((1, 1), StoryResult(6, 2, None), StoryResult(7, 2, 0)),
        ((2, 2), StoryResult(5, 0, None), StoryResult(7, 0, 1)),
        ((0, 1), StoryResult(7, 2, None), StoryResult(7, 2, None)),
        ((0, 2), StoryResult(7, 1, None), StoryResult(7, 1, None)),
        ((1, 2), StoryResult(7, 0, None), StoryResult(7, 0, None)),
        ((0, 0, 0), StoryResult(1, None, None), StoryResult(5, None, 2)),
        ((1, 1, 1), StoryResult(2, None, None), StoryResult(6, None, 2)),
        ((2, 2, 2), StoryResult(4, None, None), StoryResult(5, None, 0)),
        ((1, 0, 1), StoryResult(3, None, None), StoryResult(7, None, 2)),
        ((2, 2, 0), StoryResult(5, None, None), StoryResult(7, None, 1)),
        ((1, 2, 1), StoryResult(6, None, None), StoryResult(7, None, 0)),
        ((2, 1, 0, 0), StoryResult(7, None, None), StoryResult(7, None, None)),
    ],
)
def test_helpers_only_take_unfinished_tasks(
    moves: tuple[int, ...], plain: StoryResult, boosted: StoryResult
) -> None:
    assert resolve_story(moves, boosted=False) == plain
    assert resolve_story(moves, boosted=True) == boosted
    assert resolve_story(list(reversed(moves)), boosted=True) == boosted


def test_all_endings_are_reachable_and_have_a_distinct_card_and_echo() -> None:
    assert len(SCENES) == SCENE_COUNT == 3
    cards: set[int] = set()
    for scene_id, scene in enumerate(SCENES):
        assert len(scene.endings) == CARDS_PER_SCENE == 7
        assert len(set(scene.choices)) == len(set(scene.cat)) == 3
        for moves in product(range(3), repeat=3):
            result = resolve_story(moves, boosted=False)
            assert result.mask == sum(1 << task for task in set(moves))
            code = card_code(scene_id, result.mask)
            assert split_card(code) == (scene_id, result.mask)
            cards.add(code)
    assert cards == set(range(1, 22))
    assert len({card_text(code)[0] for code in cards}) == CARD_COUNT == 21
    assert len({card_text(code)[1] for code in cards}) == CARD_COUNT
    assert len({card_echo(code) for code in cards}) == CARD_COUNT


def test_saved_card_codes_keep_their_original_meaning() -> None:
    assert card_text(1)[0] == "Вечная очередь"
    assert card_text(7)[0] == "Вечное воскресенье"
    assert card_text(8)[0] == "Почтовый прилив"
    assert card_text(14)[0] == "Море по указу"
    assert card_text(15)[0] == "Дом на дрожжах"
    assert card_text(21)[0] == "Хрустящий месяц"
    assert card_echo(21) == "Звёзды принесли миндаль и закатали рукава."


@pytest.mark.parametrize("moves", [[], [2], [1, -1], [2, 3], [0, False]])
def test_invalid_moves_cannot_create_a_card(moves: list[int]) -> None:
    with pytest.raises(ValueError):
        resolve_story(moves, boosted=True)


@pytest.mark.parametrize(("scene", "mask"), [(-1, 1), (3, 1), (0, 0), (0, 8), (0, True)])
def test_cannot_encode_an_invalid_ending(scene: int, mask: int) -> None:
    with pytest.raises(ValueError):
        card_code(scene, mask)


@pytest.mark.parametrize("code", [-1, 0, 22, True])
def test_invalid_card_cannot_reference_another_ending(code: int) -> None:
    with pytest.raises(ValueError):
        card_text(code)
    with pytest.raises(ValueError):
        card_echo(code)
