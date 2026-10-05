"""
Background re-check / finalize jobs for a referral campaign.

Both the web process (admin page) and the bot process (/recheck) can start a job, so
the lock and the progress state live in Redis. If Redis is down, an in-process lock
and state are used instead, which is enough with a single web worker.
"""

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.database import async_session_maker
from app.core.redis_client import get_redis
from app.services import referral_service as svc

logger = logging.getLogger(__name__)

# A running job keeps extending its lock, so this only bounds how long a crashed job's
# lock blocks new ones
LOCK_TTL = 10 * 60
HEARTBEAT = 60  # seconds between lock extensions, independent of progress (flood waits)
STATE_TTL = 24 * 60 * 60
INTERRUPTED = "The job was interrupted (the server restarted). Start it again."

_local_state: dict[int, dict[str, Any]] = {}
_local_locks: set[int] = set()
_running: set[int] = set()  # campaigns with a job running in this process
_tasks: set[asyncio.Task] = set()


def _lock_key(campaign_id: int) -> str:
    return f"referral:job:{campaign_id}:lock"


def _state_key(campaign_id: int) -> str:
    return f"referral:job:{campaign_id}:state"


def _redis():
    return get_redis()


def _interrupted(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "running": False, "error": state.get("error") or INTERRUPTED}


async def get_state(campaign_id: int) -> dict[str, Any]:
    try:
        redis = _redis()
        raw = await redis.get(_state_key(campaign_id))
        if raw:
            state = json.loads(raw)
            # "running" with no lock left means the process running it died (a job that
            # took the in-process lock while Redis was down has no Redis lock either)
            if (
                state.get("running")
                and campaign_id not in _running
                and not await redis.exists(_lock_key(campaign_id))
            ):
                return _interrupted(state)
            return state
    except Exception:
        pass
    state = _local_state.get(campaign_id, {"running": False})
    if state.get("running") and campaign_id not in _running:
        return _interrupted(state)
    return state


async def _set_state(campaign_id: int, state: dict[str, Any]) -> None:
    _local_state[campaign_id] = state
    try:
        await _redis().set(_state_key(campaign_id), json.dumps(state), ex=STATE_TTL)
    except Exception:
        pass


async def _acquire(campaign_id: int) -> str | None:
    token = secrets.token_hex(8)
    try:
        ok = await _redis().set(_lock_key(campaign_id), token, nx=True, ex=LOCK_TTL)
        return token if ok else None
    except Exception:
        if campaign_id in _local_locks:
            return None
        _local_locks.add(campaign_id)
        return "local"


async def _extend(campaign_id: int, token: str) -> None:
    if token == "local":
        return
    try:
        redis = _redis()
        if await redis.get(_lock_key(campaign_id)) == token:
            await redis.expire(_lock_key(campaign_id), LOCK_TTL)
    except Exception:
        pass


async def _release(campaign_id: int, token: str) -> None:
    if token == "local":
        _local_locks.discard(campaign_id)
        return
    try:
        redis = _redis()
        if await redis.get(_lock_key(campaign_id)) == token:
            await redis.delete(_lock_key(campaign_id))
    except Exception:
        pass


async def start_job(
    campaign_id: int,
    kind: str,
    bot: Any,
    on_done: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> bool:
    """Start a "recheck" or "finalize" job. Returns False if one is already running."""
    token = await _acquire(campaign_id)
    if token is None:
        return False
    _running.add(campaign_id)
    await _set_state(campaign_id, {"running": True, "kind": kind, "checked": 0, "total": 0})
    task = asyncio.create_task(_run(campaign_id, kind, bot, token, on_done))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


async def _run(
    campaign_id: int,
    kind: str,
    bot: Any,
    token: str,
    on_done: Callable[[dict[str, Any]], Awaitable[None]] | None,
) -> None:
    state: dict[str, Any] = {"running": True, "kind": kind, "checked": 0, "total": 0}

    async def progress(checked: int, total: int) -> None:
        state.update(checked=checked, total=total)
        if checked == total or checked % 25 == 0:
            await _set_state(campaign_id, dict(state))

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            await _extend(campaign_id, token)

    stats: dict[str, Any] = {}
    keep_lock = asyncio.create_task(heartbeat())
    try:
        async with async_session_maker() as session:
            campaign = await svc.get_campaign(session, campaign_id)
            if campaign is None:
                raise RuntimeError("Campaign not found")
            if kind == "finalize":
                stats = await svc.finalize_campaign(session, bot, campaign, progress=progress)
            else:
                stats = await svc.recheck_campaign(session, bot, campaign, progress=progress)
            await session.commit()
        state["error"] = stats.get("reason") if stats.get("aborted") else None
    except asyncio.CancelledError:
        # Shutdown: record it so the admin page doesn't show "running" forever
        state["error"] = INTERRUPTED
        raise
    except Exception as e:
        logger.exception("Referral %s job for campaign %s failed", kind, campaign_id)
        state["error"] = str(e) or e.__class__.__name__
        stats = {"aborted": True, "reason": state["error"]}
    finally:
        keep_lock.cancel()
        state["running"] = False
        _running.discard(campaign_id)
        await _set_state(campaign_id, dict(state))
        await _release(campaign_id, token)

    if on_done:
        try:
            await on_done(stats)
        except Exception:
            logger.exception("Referral job on_done callback failed")
