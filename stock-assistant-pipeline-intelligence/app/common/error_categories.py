from enum import StrEnum


class ErrorCategory(StrEnum):
    """The part of SAPI an error was raised from. Every raise site sets one."""

    ADMIN_CLIENT = "ADMIN_CLIENT"
    AGGREGATION = "AGGREGATION"
    API = "API"
    SCORE_CACHE = "SCORE_CACHE"
    COMMON = "COMMON"
    CONFIG = "CONFIG"
    DB = "DB"
    ENTITY_ANALYSIS = "ENTITY_ANALYSIS"
    LLM = "LLM"
    NEWS_CLIENT = "NEWS_CLIENT"
    REDIS = "REDIS"
    SCORING = "SCORING"
    STOCK_LIST = "STOCK_LIST"
