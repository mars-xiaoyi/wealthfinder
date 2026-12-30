import asyncio
import time
from uuid import UUID

from app.common.errors import SAPIError
from app.config import RedisConfig, ScoreCacheConfig
from app.logger import get_logger
from app.redis.errors import REDIS_UNREACHABLE
from app.redis.stream_client import (
    DeadLetterReason,
    ReclaimedMessage,
    StreamMessage,
    get_redis_stream_client,
)
from app.redis.stream_enum import CacheDeadLetterStream, EventScoredStream
from app.score_cache.score_cache_service import get_score_cache_service

logger = get_logger(__name__)

# Redis's own XAUTOCLAIM default; anything beyond it is reclaimed on the next sweep.
_RECLAIM_COUNT = 100


def _get_valid_event_id(message: StreamMessage) -> UUID | None:
    """The message's event_id, or None if the message is not one this layer can process."""
    if message.fields.get("v") != EventScoredStream.VERSION:
        return None
    try:
        return UUID(message.fields["event_id"])
    except (KeyError, ValueError):
        logger.warning("Cache: message has no valid event_id", message_id=message.id, exc_info=True)
        return None


class ScoreCacheConsumer:
    """Consumes stream:event_scored and builds a new cache version from each batch of
    scores."""

    def __init__(self, config: ScoreCacheConfig, redis_config: RedisConfig) -> None:
        self._service = get_score_cache_service()
        self._redis_stream = get_redis_stream_client()
        self._config = config
        self._reconnect_interval_s = redis_config.reconnect_interval_s
        self._claim_timeout_ms = redis_config.stream_claim_timeout_ms

    async def start(self) -> None:
        """Consume stream:event_scored and clean up orphaned cache versions until cancelled."""
        await self._redis_stream.create_group_if_not_exists(
            EventScoredStream.NAME, EventScoredStream.CONSUMER_GROUP
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(self._consumer_loop())
            group.create_task(self._service.orphan_cleanup_loop())

    async def _consumer_loop(self) -> None:
        """Build from each batch until cancelled, riding out periods when the stream Redis is
        unreachable."""
        last_reclaim = time.monotonic()
        while True:
            try:
                reclaimed: list[ReclaimedMessage] = []
                if time.monotonic() - last_reclaim >= self._claim_timeout_ms / 1000:
                    # Moved on even when the sweep fails, so it's retried a timeout later.
                    last_reclaim = time.monotonic()
                    reclaimed = await self._reclaim()
                messages = [*reclaimed, *await self._read_batch()]
                if messages:
                    await self._build_batch(messages)
            except REDIS_UNREACHABLE:
                # Messages already read stay pending, un-ACKed.
                logger.warning(
                    "Cache: stream Redis unreachable",
                    retry_in_s=self._reconnect_interval_s,
                    exc_info=True,
                )
                await asyncio.sleep(self._reconnect_interval_s)

    async def _reclaim(self) -> list[ReclaimedMessage]:
        """The messages left pending longer than the claim timeout, or none if the sweep failed.
        Error raised when the stream Redis is unreachable."""
        try:
            return await self._redis_stream.autoclaim(
                EventScoredStream.NAME,
                EventScoredStream.CONSUMER_GROUP,
                self._config.consumer_name,
                min_idle_ms=self._claim_timeout_ms,
                count=_RECLAIM_COUNT,
            )
        except REDIS_UNREACHABLE:
            raise
        except Exception:
            logger.warning("Cache: reclaim sweep failed", exc_info=True)
            return []

    async def _read_batch(self) -> list[StreamMessage]:
        """Every message that arrives up to the batch timeout after the first one, or none if
        nothing arrives within the batch timeout."""
        messages = await self._read(self._config.batch_timeout_ms)
        if not messages:
            return []
        deadline = time.monotonic() + self._config.batch_timeout_ms / 1000
        # A block of 0 would wait forever.
        while (remaining_ms := int((deadline - time.monotonic()) * 1000)) > 0:
            messages.extend(await self._read(remaining_ms))
        return messages

    async def _read(self, block_ms: int) -> list[StreamMessage]:
        return await self._redis_stream.read_from(
            EventScoredStream.NAME,
            EventScoredStream.CONSUMER_GROUP,
            self._config.consumer_name,
            count=None,
            block_ms=block_ms,
        )

    async def _build_batch(self, messages: list[StreamMessage]) -> None:
        """Merge the scores of the batch's Events into a new cache version, dead-lettering the
        messages that can't be built."""
        message_ids = []
        event_ids: dict[UUID, None] = {}  # deduplicated, in arrival order
        for message in messages:
            event_id = await self._route(message)
            if event_id is not None:
                message_ids.append(message.id)
                event_ids[event_id] = None
        if not message_ids:
            return
        try:
            await self._service.build_new_version(list(event_ids))
        except SAPIError as exc:
            logger.log(exc.log_level, exc.dev_message, batch_size=len(message_ids), exc_info=exc)
            return
        except Exception as exc:
            logger.error(f"Unhandled exception: {exc!r}", batch_size=len(message_ids), exc_info=exc)
            return
        await self._redis_stream.ack(
            EventScoredStream.NAME, EventScoredStream.CONSUMER_GROUP, *message_ids
        )

    async def _route(self, message: StreamMessage) -> UUID | None:
        """The message's event_id if its Event is to be built; otherwise None, with a malformed
        or out-of-retries message dead-lettered. Error raised when the stream Redis is
        unreachable."""
        try:
            event_id = _get_valid_event_id(message)
            if event_id is None:
                await self._push_dead_letter(message, DeadLetterReason.MALFORMED)
                return None
            if (
                isinstance(message, ReclaimedMessage)
                and message.delivery_count >= self._config.max_retry
            ):
                await self._push_dead_letter(message, DeadLetterReason.RETRIES_EXHAUSTED)
                return None
            return event_id
        except REDIS_UNREACHABLE:
            raise
        except Exception:
            # Left un-ACKed, so the message is reclaimed later.
            logger.warning("Cache: message handling failed", message_id=message.id, exc_info=True)
            return None

    async def _push_dead_letter(self, message: StreamMessage, reason: DeadLetterReason) -> None:
        """Move the message to the dead-letter stream."""
        await self._redis_stream.dead_letter(
            message,
            EventScoredStream.NAME,
            EventScoredStream.CONSUMER_GROUP,
            CacheDeadLetterStream.NAME,
            reason,
        )
