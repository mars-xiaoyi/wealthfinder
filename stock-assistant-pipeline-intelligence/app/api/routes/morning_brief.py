import logging
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import StringConstraints, ValidationError

from app.api.schemas import ErrorResponse, MorningBriefResponse
from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError
from app.config import get_config
from app.models.score_cache_record import ScoreCacheRecord
from app.persistent.score_cache_store import ScoreCachePointer, get_score_cache_store
from app.score_cache.score_cache_reader import get_score_cache_reader

router = APIRouter()

# A build replacing the version twice in a row between two reads is already unlikely.
_MAX_POINTER_READS = 3

# A bare HK stock code.
_StockCode = Annotated[str, StringConstraints(pattern=r"^\d{5}$")]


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
    stocks: Annotated[list[_StockCode], Query(min_length=1)],
    top_k: Annotated[int | None, Query(alias="k", ge=1, le=50)] = None,
) -> MorningBriefResponse:
    """
    Return the current cache version's top_k Events: those of the stocks first, then the best
    of the rest, each group in the version's ranking order.
    Error raised when no cache version has been built yet, or when the version keeps being
    replaced while it is read.
    """
    top_k = top_k if top_k is not None else get_config().score_cache.top_k_default
    score_cache_store = get_score_cache_store()
    score_cache_reader = get_score_cache_reader()
    for _ in range(_MAX_POINTER_READS):
        pointer = await score_cache_store.get_current_pointer()
        if pointer is None:
            raise ServiceUnavailableError(
                "no cache version has been built",
                category=ErrorCategory.SCORE_CACHE,
                log_level=logging.WARNING,
            )
        # A build replacing the version deletes the one the pointer just gave.
        records = await score_cache_reader.get_records(pointer.version)
        if records is not None:
            break
    else:
        raise ServiceUnavailableError(
            f"cache version replaced on each of {_MAX_POINTER_READS} reads",
            category=ErrorCategory.SCORE_CACHE,
            log_level=logging.WARNING,
        )

    watchlist = set(stocks)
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
