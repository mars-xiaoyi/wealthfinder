import json

from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError
from app.models.score_cache_record import ScoreCacheRecord
from app.persistent.score_cache_store import get_score_cache_store


class ScoreCacheReader:
    """The parsed records of the latest cache version, shared by every Morning Brief request."""

    def __init__(self) -> None:
        self._score_cache_store = get_score_cache_store()
        self._version: int | None = None
        self._records: list[ScoreCacheRecord] = []

    def hold_written_version(self, version: int, records: list[ScoreCacheRecord]) -> None:
        """Hold the records of a version just written."""
        self._version, self._records = version, records

    async def get_records(self, version: int) -> list[ScoreCacheRecord] | None:
        """
        Return the version's records, in their stored order, or None if the version no longer
        exists. The records are shared with every caller and must not be changed.
        """
        if version == self._version:
            return self._records
        raw = await self._score_cache_store.read_cache_version(version)
        if raw is None:
            return None
        records = _parse_records(version, raw)
        # Checked after the read: a build may hold a newer version while it waits, and an older
        # version must not replace it.
        if self._version is None or version > self._version:
            self._version, self._records = version, records
        return records


def _parse_records(version: int, raw: str) -> list[ScoreCacheRecord]:
    """
    Return the records stored as raw JSON.
    Error raised when the stored version isn't in the form the build writes.
    """
    try:
        return [ScoreCacheRecord.from_dict(values) for values in json.loads(raw)]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ParseError(
            f"cache version {version} could not be parsed: {exc!r}",
            category=ErrorCategory.SCORE_CACHE,
        ) from exc


_score_cache_reader: ScoreCacheReader | None = None


def get_score_cache_reader() -> ScoreCacheReader:
    """
    Return the process's one ScoreCacheReader instance.
    Error raised when called before create_score_cache_reader() has run.
    """
    if _score_cache_reader is None:
        raise ServiceUnavailableError(
            "cache reader is not initialized", category=ErrorCategory.SCORE_CACHE
        )
    return _score_cache_reader


def create_score_cache_reader() -> ScoreCacheReader:
    """Create the ScoreCacheReader and register it as this module's singleton."""
    global _score_cache_reader
    _score_cache_reader = ScoreCacheReader()
    return _score_cache_reader
