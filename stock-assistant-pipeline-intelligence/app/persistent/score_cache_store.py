from dataclasses import dataclass
from datetime import datetime

import redis.asyncio.client

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.redis.errors import REDIS_UNREACHABLE
from app.redis.state_client import get_redis_state_client

_VERSION_COUNTER_KEY = "morning_brief:version_counter"
_CURRENT_VERSION_KEY = "morning_brief:current_version"
_LAST_UPDATED_KEY = "morning_brief:last_updated"
_VERSION_KEY_PREFIX = "morning_brief:v"
# A digit right after "v", so the version counter never matches.
_VERSION_KEY_PATTERN = f"{_VERSION_KEY_PREFIX}[0-9]*"


def _get_version_key(version: int) -> str:
    return f"{_VERSION_KEY_PREFIX}{version}"


def _build_unavailable_error(exc: Exception) -> ServiceUnavailableError:
    return ServiceUnavailableError(
        f"Redis state connection error: {exc!r}", category=ErrorCategory.REDIS
    )


@dataclass(frozen=True)
class ScoreCachePointer:
    """The current cache version and the time it was built, read together."""

    version: int
    last_updated: datetime


class ScoreCacheStore:
    """Holds the versions of the Morning Brief cache in Redis, and which one is current."""

    def __init__(self) -> None:
        self._state_client = get_redis_state_client()

    async def get_current_version(self) -> int | None:
        """Return the current cache version, or None if no version has been built."""
        raw = await self._read(_CURRENT_VERSION_KEY)
        return int(raw) if raw is not None else None

    async def get_current_pointer(self) -> ScoreCachePointer | None:
        """
        Return the current cache version with the time it was built, or None if no version
        has been built.
        Error raised when Redis is unreachable.
        """
        try:
            version_raw, updated_raw = await self._state_client.mget(
                [_CURRENT_VERSION_KEY, _LAST_UPDATED_KEY]
            )
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc
        if version_raw is None:
            return None
        # Written in the same transaction as the version.
        assert updated_raw is not None
        return ScoreCachePointer(int(version_raw), datetime.fromisoformat(updated_raw))

    async def read_cache_version(self, version: int) -> str | None:
        """Return the version's records as stored JSON, or None if the version doesn't exist."""
        return await self._read(_get_version_key(version))

    async def incr_version_counter(self) -> int:
        """
        Return a version number never handed out before.
        Error raised when Redis is unreachable.
        """
        try:
            return await self._state_client.incr(_VERSION_COUNTER_KEY)
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc

    async def write_cache_version(
        self, version: int, events_json: str, updated_at: datetime, old_version: int | None
    ) -> None:
        """
        Store events_json as the version and make it current as of updated_at, dropping
        old_version, all at once: a reader sees either the old version or the new one.
        Error raised when Redis is unreachable.
        """

        def queue_write(pipe: redis.asyncio.client.Pipeline) -> None:
            pipe.set(_get_version_key(version), events_json)
            pipe.set(_CURRENT_VERSION_KEY, str(version))
            if old_version is not None:
                pipe.delete(_get_version_key(old_version))
            pipe.set(_LAST_UPDATED_KEY, updated_at.isoformat())

        try:
            await self._state_client.multi_exec(queue_write)
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc

    async def scan_orphaned_versions(self, current_version: int) -> list[int]:
        """
        Return every stored version older than current_version.
        Error raised when Redis is unreachable.
        """
        try:
            keys = await self._state_client.scan(_VERSION_KEY_PATTERN)
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc
        versions = [int(key.removeprefix(_VERSION_KEY_PREFIX)) for key in keys]
        # A version at or above the one read may have become current since.
        return [version for version in versions if version < current_version]

    async def delete_cache_versions(self, versions: list[int]) -> None:
        """
        Remove the given versions.
        Error raised when Redis is unreachable.
        """
        try:
            await self._state_client.delete(*[_get_version_key(version) for version in versions])
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc

    async def _read(self, key: str) -> str | None:
        """
        Return the value at key, or None if the key does not exist.
        Error raised when Redis is unreachable.
        """
        try:
            return await self._state_client.get(key)
        except REDIS_UNREACHABLE as exc:
            raise _build_unavailable_error(exc) from exc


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
