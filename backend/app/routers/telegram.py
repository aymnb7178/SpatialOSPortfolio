from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..telegram import process_update, valid_webhook_secret

router = APIRouter(prefix="/telegram", tags=["telegram"])
_update_attempts: dict[str, list[float]] = {}
_WINDOW_SECONDS = 60
_MAX_UPDATES = 60


def _rate_limit(request: Request) -> None:
    now = time.monotonic()
    key = request.client.host if request.client else "unknown"
    recent = [stamp for stamp in _update_attempts.get(key, []) if now - stamp < _WINDOW_SECONDS]
    if len(recent) >= _MAX_UPDATES:
        raise HTTPException(status_code=429, detail="Too many Telegram updates")
    recent.append(now)
    _update_attempts[key] = recent


async def _read_update(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Telegram update") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Telegram update")
    return payload


@router.post("/webhook", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    _rate_limit(request)
    if not settings.telegram_enabled or not valid_webhook_secret(x_telegram_bot_api_secret_token):
        raise HTTPException(status_code=404, detail="Not found")
    process_update(await _read_update(request), db)


@router.get("/status", include_in_schema=False)
def telegram_status():
    settings = get_settings()
    return {
        "enabled": settings.telegram_enabled,
        "configured": bool(settings.telegram_bot_token and settings.telegram_admin_chat_id and settings.telegram_webhook_secret),
    }
