from datetime import datetime

import redis.asyncio.client

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.redis.state_client import get_redis_state_client

_VERSION_COUNTER_KEY = "morning_brief:version_counter"
_CURRENT_VERSION_KEY = "morning_brief:current_version"
_LAST_UPDATED_KEY = "morning_brief:last_updated"


def _get_version_key(version: int) -> str:
    return f"morning_brief:v{version}"


class ScoreCacheStore:
    """Holds the versions of the Morning Brief cache in Redis, and which one is current."""

    def __init__(self) -> None:
        self._state_client = get_redis_state_client()

    async def get_current_version(self) -> int | None:
        """Return the current cache version, or None if no version has been built."""
        raw = await self._state_client.get(_CURRENT_VERSION_KEY)
        return int(raw) if raw is not None else None

    async def incr_version_counter(self) -> int:
        """Return a version number never handed out before."""
        return await self._state_client.incr(_VERSION_COUNTER_KEY)

    async def write_cache_version(
        self, version: int, events_json: str, updated_at: datetime, old_version: int | None
    ) -> None:
        """
        Store events_json as the version and make it current as of updated_at, dropping
        old_version, all at once: a reader sees either the old version or the new one.
        """

        def queue_write(pipe: redis.asyncio.client.Pipeline) -> None:
            pipe.set(_get_version_key(version), events_json)
            pipe.set(_CURRENT_VERSION_KEY, str(version))
            if old_version is not None:
                pipe.delete(_get_version_key(old_version))
            pipe.set(_LAST_UPDATED_KEY, updated_at.isoformat())

        await self._state_client.multi_exec(queue_write)


_score_cache_store: ScoreCacheStore | None = None


def get_score_cache_store() -> ScoreCacheStore:
    """
    Return the process's one ScoreCacheStore instance.
    Error raised when called before create_score_cache_store() has run.
    """
    if _score_cache_store is None:
        raise ServiceUnavailableError(
            "cache store is not initialized", category=ErrorCategory.SCORE_CACHE
        )
    return _score_cache_store


def create_score_cache_store() -> ScoreCacheStore:
    """Create the ScoreCacheStore and register it as this module's singleton."""
    global _score_cache_store
    _score_cache_store = ScoreCacheStore()
    return _score_cache_store
