import os

import pytest

from app import config as config_module
from app.config import (
    AppConfig,
    CleanConfig,
    CrawlConfig,
    CrawlSourceConfig,
    DatabaseConfig,
)

REQUIRED_ENV = {
    "DATABASE_URL": "postgresql://postgres:password@localhost:5432/sadi",
    "REDIS_URL": "redis://localhost:6379",
}


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    """Start from an environment holding only REQUIRED_ENV, so no variable from the shell
    running the tests can leak in."""
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)


def _crawl_sources() -> dict[str, CrawlSourceConfig]:
    """The sources in config/crawl_sources.yaml."""
    return {
        "HKEX": CrawlSourceConfig(5, 500, 1000),
        "MINGPAO": CrawlSourceConfig(3, 500, 1000),
        "AASTOCKS": CrawlSourceConfig(3, 500, 1000),
        "YAHOO_HK": CrawlSourceConfig(3, 500, 1000),
    }


def load_config_defaults():
    config = config_module.load_config()

    assert config == AppConfig(
        db=DatabaseConfig(
            url="postgresql://postgres:password@localhost:5432/sadi",
            pool_size=10,
            max_retry=3,
            retry_base_wait_ms=100,
        ),
        redis_url="redis://localhost:6379",
        stream_max_len=100000,
        crawl=CrawlConfig(
            max_retry=3,
            retry_base_wait_ms=500,
            request_timeout_s=10,
            browser_navigation_timeout_ms=15000,
            crawl_sources=_crawl_sources(),
        ),
        clean=CleanConfig(
            worker_concurrency=5,
            body_min_length=50,
            stream_claim_timeout_ms=30000,
        ),
    )


def load_config_overrides(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "25")
    monkeypatch.setenv("DB_MAX_RETRY", "5")
    monkeypatch.setenv("DB_RETRY_BASE_WAIT_MS", "50")
    monkeypatch.setenv("STREAM_MAXLEN", "2000")
    monkeypatch.setenv("CRAWL_MAX_RETRY", "6")
    monkeypatch.setenv("CRAWL_RETRY_BASE_WAIT_MS", "250")
    monkeypatch.setenv("CRAWL_REQUEST_TIMEOUT_S", "20")
    monkeypatch.setenv("CRAWL_BROWSER_NAV_TIMEOUT_MS", "30000")
    monkeypatch.setenv("CLEAN_WORKER_CONCURRENCY", "8")
    monkeypatch.setenv("CLEAN_BODY_MIN_LENGTH", "80")
    monkeypatch.setenv("STREAM_CLAIM_TIMEOUT_MS", "1500")

    config = config_module.load_config()

    assert config == AppConfig(
        db=DatabaseConfig(
            url="postgresql://postgres:password@localhost:5432/sadi",
            pool_size=25,
            max_retry=5,
            retry_base_wait_ms=50,
        ),
        redis_url="redis://localhost:6379",
        stream_max_len=2000,
        crawl=CrawlConfig(
            max_retry=6,
            retry_base_wait_ms=250,
            request_timeout_s=20,
            browser_navigation_timeout_ms=30000,
            crawl_sources=_crawl_sources(),
        ),
        clean=CleanConfig(
            worker_concurrency=8,
            body_min_length=80,
            stream_claim_timeout_ms=1500,
        ),
    )


@pytest.mark.parametrize("missing", list(REQUIRED_ENV))
def load_config_missing_required_var(monkeypatch, missing):
    monkeypatch.delenv(missing)

    with pytest.raises(ValueError):
        config_module.load_config()
