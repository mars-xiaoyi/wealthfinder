from fastapi import APIRouter, status

from app.api.schemas import ErrorResponse, MorningBriefRefreshResponse
from app.score_cache.score_cache_service import get_score_cache_service

router = APIRouter()


@router.post(
    "/admin/morning-brief-refresh",
    response_model=MorningBriefRefreshResponse,
    responses={
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ErrorResponse},
    },
)
async def post_morning_brief_refresh() -> MorningBriefRefreshResponse:
    """Write a new Morning Brief cache version with recency as of now, and return it."""
    cache_version = await get_score_cache_service().build_new_version([])
    return MorningBriefRefreshResponse(cache_version=cache_version)
