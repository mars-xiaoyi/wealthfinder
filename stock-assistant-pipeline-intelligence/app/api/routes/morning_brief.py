import json
import logging
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import ValidationError

from app.api.schemas import ErrorResponse, MorningBriefResponse
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError
from app.config import get_config
from app.persistent.score_cache_store import ScoreCachePointer, get_score_cache_store
from app.score_cache.score_cache_service import ScoreCacheRecord

router = APIRouter()

# A build replacing the version twice in a row between two reads is already unlikely.
_MAX_POINTER_READS = 3

# One or more comma-separated bare HK stock codes.
_STOCKS_PATTERN = r"^\d{5}(,\d{5})*$"


@router.get(
    "/morning-brief",
    response_model=MorningBriefResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ErrorResponse},
    },
)
async def get_morning_brief(
    stocks: Annotated[str, Query(pattern=_STOCKS_PATTERN)],
    top_k: Annotated[int | None, Query(alias="k", ge=1, le=50)] = None,
) -> MorningBriefResponse:
    """
    Return the current cache version's top_k Events: those of the comma-separated stocks
    first, then the best of the rest, each group in the version's ranking order.
    Error raised when no cache version has been built yet, or when the version keeps being
    replaced while it is read.
    """
    top_k = top_k if top_k is not None else get_config().score_cache.top_k_default
    score_cache_store = get_score_cache_store()
    for _ in range(_MAX_POINTER_READS):
        pointer = await score_cache_store.get_current_pointer()
        if pointer is None:
            raise ServiceUnavailableError(
                "no cache version has been built",
                category=ErrorCategory.SCORE_CACHE,
                error_code=error_codes.CACHE_UNAVAILABLE,
                log_level=logging.WARNING,
            )
        # A build replacing the version deletes the one the pointer just gave.
        raw = await score_cache_store.read_cache_version(pointer.version)
        if raw is not None:
            break
    else:
        raise ServiceUnavailableError(
            f"cache version replaced on each of {_MAX_POINTER_READS} reads",
            category=ErrorCategory.SCORE_CACHE,
            log_level=logging.WARNING,
        )

    records = _parse_records(pointer.version, raw)
    watchlist = set(stocks.split(","))
    selected = [record for record in records if record.stock_code in watchlist][:top_k]
    if len(selected) < top_k:
        chosen = {record.event_id for record in selected}
        backfill = [record for record in records if record.event_id not in chosen]
        selected += backfill[: top_k - len(selected)]
    return _build_response(pointer, selected)


def _build_response(
    pointer: ScoreCachePointer, records: list[ScoreCacheRecord]
) -> MorningBriefResponse:
    """
    Return the response serving the records from the pointer's version.
    Error raised when a record isn't in the form the build writes.
    """
    try:
        return MorningBriefResponse.model_validate(
            {
                "cache_version": pointer.version,
                "last_updated": pointer.last_updated,
                # The response model ignores each record's internal fields.
                "events": [record.to_dict() for record in records],
            }
        )
    except ValidationError as exc:
        raise ParseError(
            f"cache version {pointer.version} has a record the response rejects: {exc!r}",
            category=ErrorCategory.SCORE_CACHE,
        ) from exc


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
