from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.common.error_categories import ErrorCategory
from app.common.stock import Stock
from app.llm import vertex_adapter as vertex_adapter_module
from app.llm.adapter import GenerationConfig, LLMAdapter, Message, Role, StructuredLLMResponse
from app.llm.errors import (
    LLMAuthenticationError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestError,
    LLMSchemaViolationError,
)
from app.models.entity_event import EventTypeEnum
from app.models.event import BriefSummary, EntitySource, Event
from app.models.event_score import LLMScore
from app.models.versioned_metadata import VersionedMetadata
from app.skills.event_scoring_skill import (
    EventLLMScoringInput,
    EventLLMScoringResult,
    EventLLMScoringSkill,
    EventLLMScoringSkillLog,
)
from app.skills.skill_base import LlmCallMetric, LlmErrorEntry

EVENT_ID = UUID("00000000-0000-0000-0000-0000000000e1")
SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
TENCENT = Stock("00700", "HKEX", "騰訊控股", "TENCENT")
CALL_METRIC = LlmCallMetric(
    call_index=1, purpose="structured_output", input_tokens=1500, output_tokens=60, latency_ms=900
)
SUMMARY = BriefSummary(
    summary_short="騰訊業績超預期",
    summary_full="騰訊季度收入按年增長12%，盈利勝預期。",  # noqa: RUF001
    key_numbers=["收入增長 12%", "純利增長 15%"],
)
LLM_SCORE = LLMScore(stock_impact_score=3.0, adjustment_reason="業績勝預期")


def _event(event_type_secondary: list[EventTypeEnum] | None = None) -> Event:
    return Event(
        event_id=EVENT_ID,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        first_seen_at=SEEN_AT,
        last_seen_at=SEEN_AT,
        event_type_secondary=event_type_secondary,
        source_list=[EntitySource("HKEX", "https://example.com/HKEX", SEEN_AT)],
        aggregation_updated_at=SEEN_AT,
    )


def _skill_log(
    result: EventLLMScoringResult,
    *,
    input_from_fallback: bool = False,
    llm_calls: list[LlmCallMetric] | None = None,
    llm_errors: list[LlmErrorEntry] | None = None,
    fallback: bool = False,
    fallback_reason: str | None = None,
) -> EventLLMScoringSkillLog:
    """The skill log run() should return; the timestamp is the actual one's."""
    calls = [CALL_METRIC] if llm_calls is None else llm_calls
    return EventLLMScoringSkillLog(
        event_id=EVENT_ID,
        skill_version="v1.0.0",
        fallback=fallback,
        fallback_reason=fallback_reason,
        input_from_fallback=input_from_fallback,
        llm_calls=calls,
        total_input_tokens=sum(c.input_tokens for c in calls),
        total_output_tokens=sum(c.output_tokens for c in calls),
        total_latency_ms=sum(c.latency_ms for c in calls),
        llm_errors=llm_errors or [],
        timestamp=result.skill_log.timestamp,
    )


@pytest.fixture
def adapter(monkeypatch):
    llm_adapter = AsyncMock(spec=LLMAdapter)
    monkeypatch.setattr(vertex_adapter_module, "_llm_adapter", llm_adapter)
    return llm_adapter


def _answer(adapter: AsyncMock, llm_score: LLMScore) -> None:
    adapter.generate_structured.return_value = StructuredLLMResponse(
        output=llm_score, input_tokens=1500, output_tokens=60, latency_ms=900
    )


async def _run(
    event: Event | None = None,
    summary: BriefSummary = SUMMARY,
    input_from_fallback: bool = False,
) -> EventLLMScoringResult:
    return await EventLLMScoringSkill(
        EventLLMScoringInput(
            event or _event(), TENCENT, VersionedMetadata("v1.0.0", summary), input_from_fallback
        )
    ).run()


@pytest.mark.parametrize(
    "input_from_fallback",
    [pytest.param(False, id="summary_generated"), pytest.param(True, id="summary_fallback")],
)
async def run_success(adapter, input_from_fallback):
    """Whether the summary is the fallback is recorded, and leaves the prompt unchanged."""
    _answer(adapter, LLM_SCORE.model_copy())

    result = await _run(
        _event([EventTypeEnum.DIVIDEND, EventTypeEnum.BUYBACK]),
        input_from_fallback=input_from_fallback,
    )

    assert result == EventLLMScoringResult(
        output=LLM_SCORE, skill_log=_skill_log(result, input_from_fallback=input_from_fallback)
    )
    assert result.skill_log.timestamp.tzinfo is UTC
    adapter.generate_structured.assert_awaited_once()
    messages, output_schema, generation_config = adapter.generate_structured.await_args.args
    assert [m.role for m in messages] == [Role.SYSTEM, Role.USER]
    assert messages[1] == Message(
        Role.USER,
        "【實體信息】\n"
        "股票代碼：00700\n"  # noqa: RUF001
        "公司名稱：騰訊控股\n"  # noqa: RUF001
        "主要事件類型：EARNINGS\n"  # noqa: RUF001
        "次要事件類型：DIVIDEND、BUYBACK\n"  # noqa: RUF001
        "\n"
        "【事件摘要（來自BriefSummarySkill）】\n"  # noqa: RUF001
        "summary_full：騰訊季度收入按年增長12%，盈利勝預期。\n"  # noqa: RUF001
        "key_numbers：收入增長 12%、純利增長 15%",  # noqa: RUF001
    )
    assert output_schema is LLMScore
    assert generation_config == GenerationConfig(
        model="gemini-3.1-flash-lite", temperature=0, max_output_tokens=512
    )


@pytest.mark.parametrize(
    "event_type_secondary",
    [pytest.param(None, id="none"), pytest.param([], id="empty")],
)
async def run_no_secondary_type_or_numbers(adapter, event_type_secondary):
    _answer(adapter, LLM_SCORE.model_copy())

    result = await _run(
        _event(event_type_secondary),
        BriefSummary(summary_short="騰訊公布業績", summary_full="騰訊公布業績。", key_numbers=[]),
    )

    assert result == EventLLMScoringResult(output=LLM_SCORE, skill_log=_skill_log(result))
    messages = adapter.generate_structured.await_args.args[0]
    assert messages[1] == Message(
        Role.USER,
        "【實體信息】\n"
        "股票代碼：00700\n"  # noqa: RUF001
        "公司名稱：騰訊控股\n"  # noqa: RUF001
        "主要事件類型：EARNINGS\n"  # noqa: RUF001
        "次要事件類型：無\n"  # noqa: RUF001
        "\n"
        "【事件摘要（來自BriefSummarySkill）】\n"  # noqa: RUF001
        "summary_full：騰訊公布業績。\n"  # noqa: RUF001
        "key_numbers：無",  # noqa: RUF001
    )


@pytest.mark.parametrize(
    ("answer", "output", "details"),
    [
        pytest.param(
            LLMScore(stock_impact_score=7.5, adjustment_reason="業績勝預期"),
            LLMScore(stock_impact_score=5.0, adjustment_reason="業績勝預期"),
            ["stock_impact_score clipped"],
            id="score_too_high",
        ),
        pytest.param(
            LLMScore(stock_impact_score=-9.0, adjustment_reason="清盤風險"),
            LLMScore(stock_impact_score=-5.0, adjustment_reason="清盤風險"),
            ["stock_impact_score clipped"],
            id="score_too_low",
        ),
        pytest.param(
            LLMScore(stock_impact_score=2.0, adjustment_reason="理" * 81),
            LLMScore(stock_impact_score=2.0, adjustment_reason="理" * 80),
            ["adjustment_reason truncated"],
            id="reason_too_long",
        ),
        pytest.param(
            LLMScore(stock_impact_score=6.0, adjustment_reason="理" * 90),
            LLMScore(stock_impact_score=5.0, adjustment_reason="理" * 80),
            ["stock_impact_score clipped", "adjustment_reason truncated"],
            id="both",
        ),
    ],
)
async def run_enforces_constraints(adapter, answer, output, details):
    """A score out of range is clipped and an over-long reason truncated, each recorded,
    never failed."""
    _answer(adapter, answer)

    result = await _run()

    assert result == EventLLMScoringResult(
        output=output,
        skill_log=_skill_log(
            result,
            llm_errors=[
                LlmErrorEntry(1, "BusinessValidationError", detail, False) for detail in details
            ],
        ),
    )


async def run_empty_reason_fallback(adapter):
    """A score given without a reason falls back to a neutral one."""
    _answer(adapter, LLMScore(stock_impact_score=4.0, adjustment_reason=""))

    result = await _run()

    assert result == EventLLMScoringResult(
        output=LLMScore(stock_impact_score=0.0, adjustment_reason=""),
        skill_log=_skill_log(result, fallback=True, fallback_reason="empty_adjustment_reason"),
    )
    assert result.failure_reason is None


async def run_schema_violation_fallback(adapter):
    error = LLMSchemaViolationError("bad json", category=ErrorCategory.LLM)
    adapter.generate_structured.side_effect = error

    result = await _run(input_from_fallback=True)

    assert result == EventLLMScoringResult(
        output=LLMScore(stock_impact_score=0.0, adjustment_reason=""),
        skill_log=_skill_log(
            result,
            input_from_fallback=True,
            llm_calls=[],
            llm_errors=[LlmErrorEntry(1, "LLMSchemaViolationError", error.dev_message, False)],
            fallback=True,
            fallback_reason="schema_violation",
        ),
    )
    assert result.failure_reason is None


@pytest.mark.parametrize(
    "error_cls",
    [
        pytest.param(LLMRateLimitError, id="rate_limited"),
        pytest.param(LLMProviderError, id="provider_error"),
        pytest.param(LLMRequestError, id="request_rejected"),
        pytest.param(LLMAuthenticationError, id="authentication_failure"),
    ],
)
async def run_llm_failure(adapter, error_cls):
    """A failed call is returned as a failed result carrying that error, not raised."""
    error = error_cls("call failed", category=ErrorCategory.LLM)
    adapter.generate_structured.side_effect = error

    result = await _run()

    assert result == EventLLMScoringResult(
        output=None,
        skill_log=_skill_log(
            result,
            llm_calls=[],
            llm_errors=[LlmErrorEntry(1, error_cls.__name__, error.dev_message, False)],
        ),
        failure_reason=error,
    )
    assert result.failure_reason is error
