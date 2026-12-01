import httpx
from pydantic import BaseModel, ConfigDict

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.common.http_client import translate_client_errors


class SourceConfig(BaseModel):
    """One active source's configuration, as Admin serves it."""

    model_config = ConfigDict(frozen=True)

    source_name: str
    authority_weight: float


class _SourcesResponse(BaseModel):
    sources: list[SourceConfig]


class AdminClient:
    """Client for Admin's REST API."""

    def __init__(self, http_client: httpx.AsyncClient, base_url: str) -> None:
        self._http_client = http_client
        self._base_url = base_url

    @translate_client_errors(upstream="Admin", category=ErrorCategory.ADMIN_CLIENT)
    async def fetch_sources(self) -> list[SourceConfig]:
        """Fetch the configuration of every active source from Admin."""
        response = await self._http_client.get(f"{self._base_url}/v1/sources")
        response.raise_for_status()
        return _SourcesResponse.model_validate_json(response.content).sources


_admin_client: AdminClient | None = None


def get_admin_client() -> AdminClient:
    """
    Return the process's one AdminClient instance.
    Error raised when called before create_admin_client() has run.
    """
    if _admin_client is None:
        raise ServiceUnavailableError(
            "admin client is not initialized", category=ErrorCategory.ADMIN_CLIENT
        )
    return _admin_client


def create_admin_client(http_client: httpx.AsyncClient, base_url: str) -> AdminClient:
    """Create the AdminClient on the shared http_client and register it as this module's
    singleton. base_url excludes "/v1"."""
    global _admin_client
    _admin_client = AdminClient(http_client, base_url)
    return _admin_client
