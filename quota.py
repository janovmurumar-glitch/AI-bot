"""Opt-in, server-side daily quota RPCs; no provider calls in this module."""
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

def daily_quota_enabled() -> bool:
    return os.getenv("AI_DAILY_QUOTA_V2", "").strip().lower() in {"1", "true", "yes", "on"}

def request_units(*, photo=False, document=False, audio=False, generated_file=False) -> int:
    # Ordinary AI text and a quick AI action cost one unit. Media and generated documents two.
    return 2 if photo or document or audio or generated_file else 1

async def rpc(name: str, params: dict[str, Any]) -> Any:
    from db import _run, supabase
    return await _run(lambda: supabase.rpc(name, params).execute().data)

async def quota_status(telegram_id: int) -> dict[str, Any]:
    from config import OWNER_ID
    return await rpc("ai_quota_status_v2", {"p_telegram_id": telegram_id, "p_owner_id": OWNER_ID})

async def reserve_quota(telegram_id: int, key: str, units: int) -> dict[str, Any]:
    from config import OWNER_ID
    return await rpc("ai_quota_reserve_v2", {
        "p_telegram_id": telegram_id, "p_request_key": key, "p_units": units, "p_owner_id": OWNER_ID
    })

async def finish_quota(telegram_id: int, key: str, delivered: bool) -> None:
    # Settlement is idempotent. On an ambiguous DB/network failure do not charge/refund twice.
    for _ in range(2):
        try:
            await rpc("ai_quota_finish_v2", {
                "p_telegram_id": telegram_id, "p_request_key": key, "p_delivered": delivered,
            })
            return
        except Exception:
            pass
    logger.error("Quota settlement unresolved for user=%s key=%s; reconcile reservation", telegram_id, key)

def valid_stars_payment(products, payload: str, currency: str, amount: int, telegram_id: int) -> str | None:
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "stars" or parts[2] != str(telegram_id) or currency != "XTR":
        return None
    product = products.get(parts[1])
    if not product or int(product["stars"]) != amount:
        return None
    return parts[1]
