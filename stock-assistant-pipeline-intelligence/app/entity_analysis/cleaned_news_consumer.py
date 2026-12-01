import asyncio
import time
from collections.abc import Sequence
from uuid import UUID

import redis.exceptions

from app.common.errors import SAPIError
from app.common.hk_stock_list import get_hk_stock_list_cache
from app.config import EntityAnalysisConfig, RedisConfig
from app.entity_analysis.entity_analysis_service import get_entity_analysis_service
from app.entity_analysis.worker_pool import WorkerPool
from app.llm.errors import LLMRateLimitError
from app.logger import get_logger
from app.redis.stream_client import (
    DeadLetterReason,
    ReclaimedMessage,
    StreamMessage,
    get_redis_stream_client,
)
from app.redis.stream_enum import EntityAnalysisDeadLetterStream, RawNewsCleanedStream

logger = get_logger(__name__)

_REDIS_UNREACHABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)


def _get_valid_cleaned_id(message: StreamMessage) -> UUID | None:
    """The message's cleaned_id, or None if the message is not one this layer can process."""
    if message.fields.get("v") != RawNewsCleanedStream.VERSION:
        return None
    try:
        return UUID(message.fields["cleaned_id"])
    except (KeyError, ValueError):
        logger.warning("entity_analysis_cleaned_id_invalid", message_id=message.id, exc_info=True)
        return None


class CleanedNewsConsumer:
    """Consumes stream:raw_news_cleaned and analyses each article."""

    def __init__(
        self, worker_pool: WorkerPool, config: EntityAnalysisConfig, redis_config: RedisConfig
    ) -> None:
        self._service = get_entity_analysis_service()
        self._redis_stream = get_redis_stream_client()
        self._worker_pool = worker_pool
        self._config = config
        self._reconnect_interval_s = redis_config.reconnect_interval_s
        self._claim_timeout_ms = redis_config.stream_claim_timeout_ms
        self._processing_cleaned_ids: set[UUID] = set()

    async def start(self) -> None:
        """Consume stream:raw_news_cleaned until cancelled."""
        await self._redis_stream.create_group_if_not_exists(
            RawNewsCleanedStream.NAME, RawNewsCleanedStream.CONSUMER_GROUP
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(self._consumer_loop())
            group.create_task(self._reclaim_loop())

    async def _consumer_loop(self) -> None:
        """Read batches and route each message until cancelled, riding out periods when the
        stream Redis is unreachable."""
        while True:
            try:
                messages = await self._redis_stream.read_from(
                    RawNewsCleanedStream.NAME,
                    RawNewsCleanedStream.CONSUMER_GROUP,
                    self._config.consumer_name,
                    count=self._config.batch_size,
                    block_ms=self._config.batch_timeout_ms,
                )
                if messages:
                    await self._route_batch(messages)
            except _REDIS_UNREACHABLE:
                # A message whose ACK failed stays pending, un-ACKed.
                logger.warning(
                    "entity_analysis_redis_stream_unreachable",
                    retry_in_s=self._reconnect_interval_s,
                    exc_info=True,
                )
                await asyncio.sleep(self._reconnect_interval_s)

    async def _reclaim_loop(self) -> None:
        """Reclaim the messages left pending longer than the claim timeout, until cancelled."""
        while True:
            await asyncio.sleep(self._claim_timeout_ms / 1000)
            try:
                messages = await self._redis_stream.autoclaim(
                    RawNewsCleanedStream.NAME,
                    RawNewsCleanedStream.CONSUMER_GROUP,
                    self._config.consumer_name,
                    min_idle_ms=self._claim_timeout_ms,
                    count=self._config.batch_size,
                )
                if messages:
                    await self._route_batch(messages)
            except _REDIS_UNREACHABLE:
                logger.warning(
                    "entity_analysis_redis_stream_unreachable",
                    retry_in_s=self._claim_timeout_ms / 1000,
                    exc_info=True,
                )
            except Exception:
                logger.warning("entity_analysis_reclaim_sweep_failed", exc_info=True)

    async def _route_batch(self, messages: Sequence[StreamMessage]) -> None:
        """Route every message of a batch concurrently, returning once all are done. Error
        raised when the stream Redis stopped a message's handling."""
        start = time.perf_counter()
        results = await asyncio.gather(
            *(self._route(message) for message in messages), return_exceptions=True
        )
        logger.info(
            "entity_analysis_batch_completed",
            batch_size=len(messages),
            latency_ms=int((time.perf_counter() - start) * 1000),
        )
        # Every other failure was already handled per message, so only a stream Redis error
        # comes back here, once the whole batch is done.
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _route(self, message: StreamMessage) -> None:
        """Skip a message whose article is already in flight, dead-letter one that is malformed
        or out of retries, and process any other. Error raised when the stream Redis is
        unreachable."""
        try:
            cleaned_id = _get_valid_cleaned_id(message)
            if cleaned_id is None:
                await self._push_dead_letter(message, DeadLetterReason.MALFORMED)
                return
            # Ahead of the retry check, so a message whose article is still in flight is never
            # dead-lettered. No await between this check and the insert below, so two loops
            # can't both pass it. An article waiting for a worker slot counts as in flight.
            if cleaned_id in self._processing_cleaned_ids:
                return
            if (
                isinstance(message, ReclaimedMessage)
                and message.delivery_count >= self._config.max_retry
            ):
                await self._push_dead_letter(message, DeadLetterReason.RETRIES_EXHAUSTED)
                return
            self._processing_cleaned_ids.add(cleaned_id)
            # Released even on a failed ACK or a cancellation; a leftover entry would make every
            # redelivery of the article skip as in flight.
            try:
                await self._process_one(cleaned_id, message.id)
            finally:
                self._processing_cleaned_ids.discard(cleaned_id)
        except _REDIS_UNREACHABLE:
            raise
        except Exception:
            logger.warning(
                "entity_analysis_message_handling_failed", message_id=message.id, exc_info=True
            )

    async def _push_dead_letter(self, message: StreamMessage, reason: DeadLetterReason) -> None:
        """Move the message to the dead-letter stream."""
        await self._redis_stream.dead_letter(
            message,
            RawNewsCleanedStream.NAME,
            RawNewsCleanedStream.CONSUMER_GROUP,
            EntityAnalysisDeadLetterStream.NAME,
            reason,
        )

    async def _process_one(self, cleaned_id: UUID, message_id: str) -> None:
        """Analyse one message's article and ACK the message once its outcome is final:
        analysed, or not found in SADI. Any other outcome, including an HK Stock List not loaded
        yet, leaves it un-ACKed."""
        if len(get_hk_stock_list_cache()) == 0:
            logger.warning("hk_stock_list_not_ready", message_id=message_id)
            return
        await self._worker_pool.dispatch(lambda: self._analyse(cleaned_id, message_id))

    async def _analyse(self, cleaned_id: UUID, message_id: str) -> None:
        """Analyse the article and ACK its message. A failed analysis leaves the message
        un-ACKed; a rate-limited one also pauses the layer's new work. Error raised when
        the stream Redis is unreachable."""
        try:
            await self._service.find_entity_events(cleaned_id)
            await self._redis_stream.ack(
                RawNewsCleanedStream.NAME, RawNewsCleanedStream.CONSUMER_GROUP, message_id
            )
        except _REDIS_UNREACHABLE:
            raise
        except SAPIError as exc:
            if isinstance(exc, LLMRateLimitError):
                self._worker_pool.trigger_backoff()
            logger.log(
                exc.log_level,
                exc.dev_message,
                cleaned_id=str(cleaned_id),
                message_id=message_id,
                exc_info=exc,
            )
        except Exception as exc:
            logger.error(
                f"Unhandled exception: {exc!r}",
                cleaned_id=str(cleaned_id),
                message_id=message_id,
                exc_info=exc,
            )
