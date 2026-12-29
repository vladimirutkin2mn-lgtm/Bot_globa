"""Public, cacheable visual assets used by Numa share flows."""

import re
from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response

from app.services.daily_horoscope_snapshot import DailyShareThemeReader
from app.services.daily_share_card import (
    DAILY_SHARE_V9_ROUTE,
    DAILY_SHARE_V9_THUMBNAIL_ROUTE,
    daily_share_theme_hash,
    render_daily_share_card,
    render_daily_share_thumbnail,
    supported_daily_share_date,
)

router = APIRouter()

DAILY_SHARE_CARD_ROUTE = "/public/share/numa-daily-v1.jpg"
DAILY_SHARE_DYNAMIC_LEGACY_ROUTE = "/public/share/numa-daily-v3/{forecast_date}.jpg"
DAILY_SHARE_DYNAMIC_V5_ROUTE = "/public/share/numa-daily-v5/{forecast_date}.jpg"
DAILY_SHARE_DYNAMIC_V6_ROUTE = "/public/share/numa-daily-v6/{forecast_date}.jpg"
DAILY_SHARE_DYNAMIC_PREVIOUS_ROUTE = "/public/share/numa-daily-v7/{forecast_date}.jpg"
DAILY_SHARE_DYNAMIC_ROUTE = "/public/share/numa-daily-v8/{forecast_date}.jpg"
DAILY_SHARE_THUMBNAIL_ROUTE = "/public/share/numa-daily-v8/{forecast_date}-thumb.jpg"
# Keep older endpoints for old Telegram previews and already shared messages.
DAILY_SHARE_CARD_PATH = (
    Path(__file__).resolve().parents[1] / "bot" / "assets" / "scenes" / "E-02.jpg"
)


@router.get(
    DAILY_SHARE_CARD_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card",
    response_class=FileResponse,
)
async def numa_daily_share_card() -> FileResponse:
    """Return the stable legacy Numa share visual."""

    return FileResponse(
        DAILY_SHARE_CARD_PATH,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


def _jpeg_response(payload: bytes) -> Response:
    return Response(
        content=payload,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Length": str(len(payload)),
            "X-Content-Type-Options": "nosniff",
        },
    )


def _render_dynamic_daily_share_card(forecast_date: date) -> Response:
    if not supported_daily_share_date(forecast_date):
        raise HTTPException(status_code=404)
    return _jpeg_response(render_daily_share_card(forecast_date))


def _render_dynamic_daily_share_thumbnail(forecast_date: date) -> Response:
    if not supported_daily_share_date(forecast_date):
        raise HTTPException(status_code=404)
    return _jpeg_response(render_daily_share_thumbnail(forecast_date))


@router.get(
    DAILY_SHARE_DYNAMIC_LEGACY_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card_v3",
    response_class=Response,
)
def numa_daily_share_card_v3(forecast_date: date) -> Response:
    """Keep previously shared v3 links reachable."""

    return _render_dynamic_daily_share_card(forecast_date)


@router.get(
    DAILY_SHARE_DYNAMIC_V5_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card_v5",
    response_class=Response,
)
def numa_daily_share_card_v5(forecast_date: date) -> Response:
    """Keep previously shared v5 links reachable."""

    return _render_dynamic_daily_share_card(forecast_date)


@router.get(
    DAILY_SHARE_DYNAMIC_V6_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card_v6",
    response_class=Response,
)
def numa_daily_share_card_v6(forecast_date: date) -> Response:
    """Keep previously shared v6 links reachable."""

    return _render_dynamic_daily_share_card(forecast_date)


@router.get(
    DAILY_SHARE_DYNAMIC_PREVIOUS_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card_v7",
    response_class=Response,
)
def numa_daily_share_card_v7(forecast_date: date) -> Response:
    """Keep previously shared v7 links reachable."""

    return _render_dynamic_daily_share_card(forecast_date)


# Register each -thumb.jpg first so the generic .jpg route does not swallow it.
@router.get(
    DAILY_SHARE_THUMBNAIL_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_thumbnail_v8",
    response_class=Response,
)
def numa_daily_share_thumbnail_v8(forecast_date: date) -> Response:
    """Return a small dedicated thumbnail for Telegram inline-result previews."""

    return _render_dynamic_daily_share_thumbnail(forecast_date)


@router.get(
    DAILY_SHARE_DYNAMIC_ROUTE,
    include_in_schema=False,
    name="numa_daily_share_card_v8",
    response_class=Response,
)
def numa_daily_share_card_v8(forecast_date: date) -> Response:
    """Keep the deterministic card available for old URLs and dates without a snapshot."""

    return _render_dynamic_daily_share_card(forecast_date)


async def _published_daily_asset(
    request: Request, forecast_date: str, theme_hash: str, *, thumbnail: bool
) -> Response:
    """A URL selects a published revision, never supplies the text to render."""

    try:
        day = date.fromisoformat(forecast_date)
    except ValueError:
        raise HTTPException(status_code=404) from None
    if (
        not supported_daily_share_date(day)
        or day.isoformat() != forecast_date
        or not re.fullmatch("[0-9a-f]{16}", theme_hash)
    ):
        raise HTTPException(status_code=404)

    reader: DailyShareThemeReader = request.app.state.daily_share_themes
    try:
        theme = await reader.get(day)
    except Exception:
        raise HTTPException(status_code=503, headers={"Cache-Control": "no-store"}) from None
    if theme is None or daily_share_theme_hash(theme) != theme_hash:
        raise HTTPException(status_code=404)
    render = render_daily_share_thumbnail if thumbnail else render_daily_share_card
    return _jpeg_response(await run_in_threadpool(render, day, theme))


@router.get(DAILY_SHARE_V9_THUMBNAIL_ROUTE, include_in_schema=False, response_class=Response)
async def numa_daily_share_thumbnail_v9(
    request: Request, forecast_date: str, theme_hash: str
) -> Response:
    return await _published_daily_asset(request, forecast_date, theme_hash, thumbnail=True)


@router.get(DAILY_SHARE_V9_ROUTE, include_in_schema=False, response_class=Response)
async def numa_daily_share_card_v9(
    request: Request, forecast_date: str, theme_hash: str
) -> Response:
    return await _published_daily_asset(request, forecast_date, theme_hash, thumbnail=False)
