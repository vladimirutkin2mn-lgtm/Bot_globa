"""Replaceable rate limiter behavior."""

from app.bot.rate_limit import FixedWindowRateLimiter


def test_rate_limiter_rejects_burst_and_recovers_after_window() -> None:
    limiter = FixedWindowRateLimiter(limit=2, window_seconds=10)
    assert limiter.allow(123, now=0)
    assert limiter.allow(123, now=1)
    assert not limiter.allow(123, now=2)
    assert limiter.allow(123, now=11)


def test_rate_limiter_is_scoped_per_user() -> None:
    limiter = FixedWindowRateLimiter(limit=1, window_seconds=10)
    assert limiter.allow(1, now=0)
    assert not limiter.allow(1, now=0)
    assert limiter.allow(2, now=0)


async def test_group_withdrawals_keep_a_separate_bounded_budget() -> None:
    from unittest.mock import AsyncMock, patch

    from aiogram.types import CallbackQuery, User

    from app.bot.rate_limit import RateLimitMiddleware

    limiter = RateLimitMiddleware(FixedWindowRateLimiter(limit=1))
    handle = AsyncMock()
    actor = User(id=23, first_name="Player", is_bot=False)
    with patch.object(CallbackQuery, "answer", new_callable=AsyncMock) as limited:
        for index, action in enumerate(("mine", "mine", "leave", "no", "no", "no", "no", "no")):
            event = CallbackQuery(
                id=str(index), chat_instance="test", from_user=actor, data=f"gl:{action}:token"
            )
            await limiter(handle, event, {})
    assert [call.args[0].id for call in handle.await_args_list] == ["0", "2", "3", "4", "5", "6"]
    assert limited.await_count == 2
