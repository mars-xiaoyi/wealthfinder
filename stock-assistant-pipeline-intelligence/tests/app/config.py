import os

import pytest

from app import config as config_module
from app.common.errors import SAPIError, ServiceUnavailableError
from app.config import EventTypeScore
from app.models.entity_event import EventTypeEnum

REQUIRED_ENV = {
    "DATABASE_URL": "postgresql://postgres:password@localhost:5432/sapi",
    "REDIS_STREAM_URL": "redis://localhost:6379/0",
    "REDIS_STATE_URL": "redis://localhost:6379/1",
    "VERTEX_AI_PROJECT": "wealthfinder",
}


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    """Start from an environment holding only REQUIRED_ENV, so no variable from the shell
    running the tests can leak in."""
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(config_module, "_config", None)


def load_config_defaults():
    config = config_module.load_config()

    assert config.db.url == REQUIRED_ENV["DATABASE_URL"]
    assert config.db.pool_size == 10
    assert config.db.close_timeout_s == 10
    assert config.db.max_retry == 3
    assert config.db.retry_base_wait_ms == 100
    assert config.http.timeout_s == 120
    assert config.health.check_timeout_s == 2
    assert config.health.layer_restart_delay_s == 1
    assert config.redis.stream_url == REQUIRED_ENV["REDIS_STREAM_URL"]
    assert config.redis.state_url == REQUIRED_ENV["REDIS_STATE_URL"]
    assert config.redis.reconnect_interval_s == 5
    assert config.redis.stream_claim_timeout_ms == 300000
    assert config.llm.vertex_project == REQUIRED_ENV["VERTEX_AI_PROJECT"]
    assert config.llm.vertex_location == "global"
    assert config.llm.api_timeout_s == 30
    assert config.llm.rate_limit_backoff_s == 60
    assert config.entity_analysis.batch_size == 10
    assert config.entity_analysis.batch_timeout_ms == 5000
    assert config.entity_analysis.max_concurrent == 3
    assert config.entity_analysis.max_retry == 3
    assert config.entity_analysis.max_input_chars == 30000
    assert config.entity_analysis.sadi_api_url == "http://localhost:8000"
    assert config.entity_analysis.consumer_name == "sapi-entity-analysis-1"
    assert config.aggregation.batch_size == 10
    assert config.aggregation.batch_timeout_ms == 5000
    assert config.aggregation.max_concurrent == 100
    assert config.aggregation.group_idle_timeout_s == 10
    assert config.aggregation.db_flush_interval_s == 300
    assert config.aggregation.max_retry == 3
    assert config.aggregation.sliding_window_hours == 4
    assert config.aggregation.event_max_timespan_hours == 24
    assert config.aggregation.consumer_name == "sapi-aggregation-1"
    assert config.scoring.batch_size == 10
    assert config.scoring.batch_timeout_ms == 5000
    assert config.scoring.max_concurrent == 3
    assert config.scoring.max_retry == 3
    assert config.scoring.consumer_name == "sapi-scoring-1"
    assert config.scoring.source_config_ttl_s == 3600
    assert config.scoring.admin_api_url == "http://localhost:8080"
    assert config.scoring.total_active_sources_default == 4
    assert config.scoring.event_type_score == [
        EventTypeScore(EventTypeEnum.EARNINGS, 9.0),
        EventTypeScore(EventTypeEnum.BUYBACK, 7.0),
        EventTypeScore(EventTypeEnum.MA, 8.5),
        EventTypeScore(EventTypeEnum.REGULATORY, 8.0),
        EventTypeScore(EventTypeEnum.MANAGEMENT_CHANGE, 7.0),
        EventTypeScore(EventTypeEnum.ANALYST_RATING, 5.0),
        EventTypeScore(EventTypeEnum.DIVIDEND, 6.0),
        EventTypeScore(EventTypeEnum.GENERAL_ANNOUNCEMENT, 4.0),
    ]
    assert config.score_cache.noise_filter_threshold == 3.0
    assert config.score_cache.recency_decay_lambda == 0.1
    assert config.score_cache.retention_days == 90
    assert config.score_cache.full_fetch_page_size == 1000
    assert config.score_cache.top_k_default == 20
    assert config.score_cache.batch_timeout_ms == 5000
    assert config.score_cache.max_retry == 3
    assert config.score_cache.orphan_cleanup_interval_s == 3600
    assert config.score_cache.consumer_name == "sapi-cache-1"


def load_config_overrides(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "25")
    monkeypatch.setenv("NOISE_FILTER_THRESHOLD", "4.5")
    monkeypatch.setenv("RECENCY_DECAY_LAMBDA", "0.25")
    monkeypatch.setenv("CACHE_RETENTION_DAYS", "30")
    monkeypatch.setenv("CACHE_FULL_FETCH_PAGE_SIZE", "50")
    monkeypatch.setenv("TOP_K_DEFAULT", "10")
    monkeypatch.setenv("CACHE_BATCH_TIMEOUT_MS", "800")
    monkeypatch.setenv("CACHE_MAX_RETRY", "4")
    monkeypatch.setenv("CACHE_ORPHAN_CLEANUP_INTERVAL_S", "120")
    monkeypatch.setenv("DB_CLOSE_TIMEOUT_S", "3")
    monkeypatch.setenv("DB_WRITE_MAX_RETRY", "5")
    monkeypatch.setenv("DB_RETRY_BASE_WAIT_MS", "50")
    monkeypatch.setenv("HTTP_TIMEOUT_S", "30")
    monkeypatch.setenv("HEALTH_CHECK_TIMEOUT_S", "5")
    monkeypatch.setenv("LAYER_RESTART_DELAY_S", "3")
    monkeypatch.setenv("REDIS_RECONNECT_INTERVAL_S", "1")
    monkeypatch.setenv("STREAM_CLAIM_TIMEOUT_MS", "1500")
    monkeypatch.setenv("VERTEX_AI_LOCATION", "us-central1")
    monkeypatch.setenv("LLM_API_TIMEOUT_S", "10")
    monkeypatch.setenv("RATE_LIMIT_BACKOFF_S", "5")
    monkeypatch.setenv("ENTITY_ANALYSIS_MAX_INPUT_CHARS", "500")
    monkeypatch.setenv("ENTITY_ANALYSIS_BATCH_SIZE", "5")
    monkeypatch.setenv("ENTITY_ANALYSIS_BATCH_TIMEOUT_MS", "200")
    monkeypatch.setenv("ENTITY_ANALYSIS_MAX_CONCURRENT", "8")
    monkeypatch.setenv("ENTITY_ANALYSIS_MAX_RETRY", "10")
    monkeypatch.setenv("SADI_API_URL", "http://sadi:8000")
    monkeypatch.setenv("HOSTNAME", "sapi-pod-7")
    monkeypatch.setenv("SLIDING_WINDOW_HOURS", "6")
    monkeypatch.setenv("EVENT_MAX_TIMESPAN_HOURS", "48")
    monkeypatch.setenv("AGG_BATCH_SIZE", "20")
    monkeypatch.setenv("AGG_BATCH_TIMEOUT_MS", "1000")
    monkeypatch.setenv("AGG_MAX_CONCURRENT", "50")
    monkeypatch.setenv("AGG_GROUP_IDLE_TIMEOUT_S", "30")
    monkeypatch.setenv("AGG_DB_FLUSH_INTERVAL_S", "120")
    monkeypatch.setenv("AGG_MAX_RETRY", "7")
    monkeypatch.setenv("SCORING_BATCH_SIZE", "4")
    monkeypatch.setenv("SCORING_BATCH_TIMEOUT_MS", "300")
    monkeypatch.setenv("SCORING_MAX_CONCURRENT", "5")
    monkeypatch.setenv("SCORING_MAX_RETRY", "6")
    monkeypatch.setenv("SOURCE_CONFIG_TTL_S", "120")
    monkeypatch.setenv("MWP_ADMIN_API_URL", "http://admin:8080")
    monkeypatch.setenv("TOTAL_ACTIVE_SOURCES_DEFAULT", "6")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_EARNINGS", "1.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_BUYBACK", "2.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_MA", "3.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_REGULATORY", "4.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_MANAGEMENT_CHANGE", "5.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_ANALYST_RATING", "6.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_DIVIDEND", "7.5")
    monkeypatch.setenv("EVENT_TYPE_WEIGHT_GENERAL", "8.5")

    config = config_module.load_config()

    assert config.db.pool_size == 25
    assert config.db.close_timeout_s == 3
    assert config.db.max_retry == 5
    assert config.db.retry_base_wait_ms == 50
    assert config.http.timeout_s == 30
    assert config.health.check_timeout_s == 5
    assert config.health.layer_restart_delay_s == 3
    assert config.redis.reconnect_interval_s == 1
    assert config.redis.stream_claim_timeout_ms == 1500
    assert config.llm.vertex_location == "us-central1"
    assert config.llm.api_timeout_s == 10
    assert config.llm.rate_limit_backoff_s == 5
    assert config.entity_analysis.max_input_chars == 500
    assert config.entity_analysis.batch_size == 5
    assert config.entity_analysis.batch_timeout_ms == 200
    assert config.entity_analysis.max_concurrent == 8
    assert config.entity_analysis.max_retry == 10
    assert config.entity_analysis.sadi_api_url == "http://sadi:8000"
    assert config.entity_analysis.consumer_name == "sapi-pod-7"
    assert config.aggregation.sliding_window_hours == 6
    assert config.aggregation.event_max_timespan_hours == 48
    assert config.aggregation.batch_size == 20
    assert config.aggregation.batch_timeout_ms == 1000
    assert config.aggregation.max_concurrent == 50
    assert config.aggregation.group_idle_timeout_s == 30
    assert config.aggregation.db_flush_interval_s == 120
    assert config.aggregation.max_retry == 7
    assert config.aggregation.consumer_name == "sapi-pod-7"
    assert config.scoring.batch_size == 4
    assert config.scoring.batch_timeout_ms == 300
    assert config.scoring.max_concurrent == 5
    assert config.scoring.max_retry == 6
    assert config.scoring.consumer_name == "sapi-pod-7"
    assert config.scoring.source_config_ttl_s == 120
    assert config.scoring.admin_api_url == "http://admin:8080"
    assert config.scoring.total_active_sources_default == 6
    assert config.scoring.event_type_score == [
        EventTypeScore(EventTypeEnum.EARNINGS, 1.5),
        EventTypeScore(EventTypeEnum.BUYBACK, 2.5),
        EventTypeScore(EventTypeEnum.MA, 3.5),
        EventTypeScore(EventTypeEnum.REGULATORY, 4.5),
        EventTypeScore(EventTypeEnum.MANAGEMENT_CHANGE, 5.5),
        EventTypeScore(EventTypeEnum.ANALYST_RATING, 6.5),
        EventTypeScore(EventTypeEnum.DIVIDEND, 7.5),
        EventTypeScore(EventTypeEnum.GENERAL_ANNOUNCEMENT, 8.5),
    ]
    assert config.score_cache.noise_filter_threshold == 4.5
    assert config.score_cache.recency_decay_lambda == 0.25
    assert config.score_cache.retention_days == 30
    assert config.score_cache.full_fetch_page_size == 50
    assert config.score_cache.top_k_default == 10
    assert config.score_cache.batch_timeout_ms == 800
    assert config.score_cache.max_retry == 4
    assert config.score_cache.orphan_cleanup_interval_s == 120
    assert config.score_cache.consumer_name == "sapi-pod-7"


@pytest.mark.parametrize("missing", list(REQUIRED_ENV))
def load_config_missing_required_var(monkeypatch, missing):
    monkeypatch.delenv(missing)

    with pytest.raises(SAPIError, match=missing):
        config_module.load_config()


def get_config_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        config_module.get_config()


def get_config():
    loaded = config_module.load_config()

    assert config_module.get_config() is loaded
