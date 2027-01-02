"""Resolve one shared story from the current players' choices only."""

from collections.abc import Sequence
from dataclasses import dataclass

SCENE_COUNT = 3
CARDS_PER_SCENE = 7  # All non-empty subsets of the three tasks.
CARD_COUNT = SCENE_COUNT * CARDS_PER_SCENE


@dataclass(frozen=True, slots=True)
class StoryResult:
    mask: int
    cat: int | None
    bonus: int | None


def resolve_story(choices: Sequence[int], *, boosted: bool) -> StoryResult:
    """The cat helps a pair first. A chosen card can then cover one more task."""
    if len(choices) < 2:
        raise ValueError("A story requires at least two players")
    mask = 0
    for choice in choices:
        if type(choice) is not int or choice not in range(3):
            raise ValueError("Unknown story choice")
        mask |= 1 << choice

    # Helpers have the same priority and cannot cover the same task twice.
    missing = [task for task in (2, 0, 1) if not mask & (1 << task)]
    cat = missing.pop(0) if len(choices) == 2 else None
    bonus = missing.pop(0) if boosted and missing else None
    for task in (cat, bonus):
        if task is not None:
            mask |= 1 << task
    return StoryResult(mask, cat, bonus)


def card_code(scene: int, mask: int) -> int:
    """Persistent, one-based code. Keep the scene order and task bits stable."""
    if type(scene) is not int or scene not in range(SCENE_COUNT):
        raise ValueError("Unknown story scene")
    if type(mask) is not int or not 1 <= mask <= CARDS_PER_SCENE:
        raise ValueError("Unknown story ending")
    return scene * CARDS_PER_SCENE + mask


def split_card(code: int) -> tuple[int, int]:
    if type(code) is not int or not 1 <= code <= CARD_COUNT:
        raise ValueError("Unknown story card")
    scene, offset = divmod(code - 1, CARDS_PER_SCENE)
    return scene, offset + 1
