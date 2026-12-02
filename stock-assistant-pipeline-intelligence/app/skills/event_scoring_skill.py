from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ConfigDict

from app.common.stock import Stock
from app.llm.adapter import GenerationConfig, Message, Role
from app.llm.errors import LLMError, LLMSchemaViolationError
from app.llm.vertex_adapter import get_llm_adapter
from app.logger import get_logger
from app.models.event import BriefSummary, Event
from app.models.event_score import LLMScore
from app.models.versioned_metadata import VersionedMetadata
from app.skills.skill_base import LlmCallMetric, LlmErrorEntry, SkillBase, SkillInput, SkillResult

logger = get_logger(__name__)

SCORING_SKILL_VERSION = "v1.0.0"

_GENERATION_CONFIG = GenerationConfig(
    model="gemini-3.1-flash-lite", temperature=0, max_output_tokens=512
)

_STOCK_IMPACT_SCORE_MIN = -5.0
_STOCK_IMPACT_SCORE_MAX = 5.0
_ADJUSTMENT_REASON_MAX_CHARS = 80
_BUSINESS_VALIDATION_ERROR = "BusinessValidationError"
_SCHEMA_VIOLATION = "schema_violation"
_EMPTY_ADJUSTMENT_REASON = "empty_adjustment_reason"

_SYSTEM_PROMPT = """\
你是香港股票市場影響力評估專家。你的任務是評估一則財經新聞事件對特定上市公司股價的潛在影響方向與幅度。
你的評估必須獨立於任何預設情緒判斷，直接基於事件內容對股價的實際影響進行分析。

輸出 stock_impact_score，範圍 [-5, +5]：
+5：重大正面事件（顯著超預期業績、高溢價被收購）
+3：明確正面事件（派息增加、分析師升評、業績符合預期）
+1：輕微正面、影響有限
 0：常規公告、影響不明確、正負信號相互抵消
-1：輕微負面、影響有限
-3：明確負面事件（盈利預警、監管調查）
-5：存亡威脅（清盤風險、重大欺詐指控）

評分優先原則：
1. Forward-looking 信號（管理層指引、展望）優先於 backward-looking 數據
2. 明確財務數據優先於定性描述
3. key_numbers 中多個數據點方向一致時，信號強度相應提升
4. 只評估本事件帶來的新信息：公司既有狀態（如長期停牌、已進入清盤程序）本身不構成評分依據；停牌公司的例行公告仍按公告內容評分

範例 1：
INPUT:
【實體信息】
股票代碼：00941
公司名稱：中國移動
主要事件類型：EARNINGS
次要事件類型：DIVIDEND

【事件摘要（來自BriefSummarySkill）】
summary_full：中國移動中期股東應佔利潤按年增長12%至802億元人民幣，高於市場預期約5%；中期派息率提升至73%，管理層上調全年派息率目標至75%以上。
key_numbers：股東應佔利潤802億元人民幣 +12% YoY、派息率73%、全年派息率目標75%以上

OUTPUT:
stock_impact_score: 4
adjustment_reason: "盈利增長12%並超出市場預期，管理層同時上調全年派息率目標，前瞻信號與財務數據方向一致，屬明確正面，接近重大正面水平。"

範例 2：
INPUT:
【實體信息】
股票代碼：06862
公司名稱：海底撈
主要事件類型：GENERAL_ANNOUNCEMENT
次要事件類型：無

【事件摘要（來自BriefSummarySkill）】
summary_full：海底撈管理層表示下半年將「審慎推進」開店計劃，並會根據各門店經營情況調整網絡布局，未有提供具體開店目標。
key_numbers：無

OUTPUT:
stock_impact_score: -2
adjustment_reason: "未見負面財務數據，但「審慎推進」及調整網絡布局屬放緩擴張的隱性負面指引，且撤回具體開店目標，前瞻信號偏弱，屬輕至中度負面。"

範例 3：
INPUT:
【實體信息】
股票代碼：06690
公司名稱：海爾智家
主要事件類型：EARNINGS
次要事件類型：無

【事件摘要（來自BriefSummarySkill）】
summary_full：海爾智家中期收入按年增長8%至1,356億元人民幣，惟受原材料成本上升影響，毛利率由31.0%收窄至28.5%；管理層表示下半年成本壓力將持續。
key_numbers：收入1,356億元人民幣 +8% YoY、毛利率31.0%→28.5%

OUTPUT:
stock_impact_score: -1
adjustment_reason: "收入增長8%屬正面，但毛利率收窄2.5個百分點，管理層預期成本壓力持續，前瞻信號主導，盈利能力受壓抵銷收入增長，整體輕微負面。"

範例 4：
INPUT:
【實體信息】
股票代碼：00762
公司名稱：中國聯通
主要事件類型：GENERAL_ANNOUNCEMENT
次要事件類型：無

【事件摘要（來自BriefSummarySkill）】
summary_full：中國聯通按上市規則公佈截至8月底的每月證券變動報表，已發行股份數目與上月相同，未涉及新的業務或財務信息。
key_numbers：無

OUTPUT:
stock_impact_score: 0
adjustment_reason: "屬上市規則要求的例行月度披露，股本並無變動，未提供任何新信息，對股價無實質影響。"

範例 5：
INPUT:
【實體信息】
股票代碼：09868
公司名稱：小鵬汽車
主要事件類型：REGULATORY
次要事件類型：無

【事件摘要（來自BriefSummarySkill）】
summary_full：小鵬汽車公告接獲監管機構通知，就其智能駕駛功能的宣傳內容展開調查，公司已暫停相關推廣。調查範圍及時間表未有披露。
key_numbers：無

OUTPUT:
stock_impact_score: -3
adjustment_reason: "正式監管調查屬明確負面事件，且涉及核心智能駕駛賣點，公司已暫停推廣；處罰範圍未明，但未見存亡風險，評為明確負面。"

adjustment_reason 要求：
- 繁體中文，≤80字
- 必須說明評分方向的主要依據
- 若存在衝突信號，必須說明哪個信號主導及理由
- 不得重複輸入內容，需提供判斷性陳述"""  # noqa: E501, RUF001


@dataclass
class EventLLMScoringInput(SkillInput):
    event: Event
    stock: Stock
    brief_output: VersionedMetadata[BriefSummary]
    input_from_fallback: bool  # whether the brief summary is the extractive fallback


@dataclass
class EventLLMScoringSkillLog:
    event_id: UUID
    skill_version: str
    fallback: bool
    fallback_reason: str | None
    input_from_fallback: bool
    llm_calls: list[LlmCallMetric]
    total_input_tokens: int
    total_output_tokens: int
    total_latency_ms: int
    llm_errors: list[LlmErrorEntry]
    timestamp: datetime


class EventLLMScoringResult(SkillResult):
    model_config = ConfigDict(arbitrary_types_allowed=True)  # LLMError is not a pydantic type

    output: LLMScore | None  # None only when failure_reason is set
    skill_log: EventLLMScoringSkillLog
    failure_reason: LLMError | None = None


class EventLLMScoringSkill(SkillBase[EventLLMScoringInput, EventLLMScoringResult]):
    """Scores an Event's impact on its stock's price from the Event's brief summary."""

    def __init__(self, input: EventLLMScoringInput) -> None:
        super().__init__(input)
        self._adapter = get_llm_adapter()
        self._messages = self._build_messages()

    async def llm_process(self) -> EventLLMScoringResult:
        """Return the Event's stock impact score, or a neutral one when the model's answer
        doesn't fit the schema or gives no reason."""
        try:
            response = await self._adapter.generate_structured(
                self._messages, LLMScore, _GENERATION_CONFIG
            )
        except LLMSchemaViolationError as err:
            self._llm_errors.append(
                LlmErrorEntry(
                    call_index=len(self._llm_calls) + 1,
                    error_type=type(err).__name__,
                    error_detail=err.dev_message,
                    retried=False,
                )
            )
            return self._build_fallback_result(_SCHEMA_VIOLATION)
        self._llm_calls.append(
            LlmCallMetric(
                call_index=1,
                purpose="structured_output",
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                latency_ms=response.latency_ms,
            )
        )
        output = response.output
        self._clip_score_and_truncate_reason(output)
        if not output.adjustment_reason:
            return self._build_fallback_result(_EMPTY_ADJUSTMENT_REASON)
        return EventLLMScoringResult(output=output, skill_log=self._create_skill_log(False, None))

    def build_fail_result(self, err: LLMError) -> EventLLMScoringResult:
        return EventLLMScoringResult(
            output=None, skill_log=self._create_skill_log(False, None), failure_reason=err
        )

    def _build_messages(self) -> list[Message]:
        event = self._input.event
        brief = self._input.brief_output.output
        secondary = "、".join(event.event_type_secondary or []) or "無"
        key_numbers = "、".join(brief.key_numbers) or "無"
        user_message = (
            "【實體信息】\n"
            f"股票代碼：{event.stock_code}\n"  # noqa: RUF001
            f"公司名稱：{self._input.stock.company_name}\n"  # noqa: RUF001
            f"主要事件類型：{event.event_type_primary}\n"  # noqa: RUF001
            f"次要事件類型：{secondary}\n"  # noqa: RUF001
            "\n"
            "【事件摘要（來自BriefSummarySkill）】\n"  # noqa: RUF001
            f"summary_full：{brief.summary_full}\n"  # noqa: RUF001
            f"key_numbers：{key_numbers}"  # noqa: RUF001
        )
        return [Message(Role.SYSTEM, _SYSTEM_PROMPT), Message(Role.USER, user_message)]

    def _clip_score_and_truncate_reason(self, output: LLMScore) -> None:
        """Clip the score and truncate the reason to their business limits, recording each
        fix."""
        clipped = min(
            max(output.stock_impact_score, _STOCK_IMPACT_SCORE_MIN), _STOCK_IMPACT_SCORE_MAX
        )
        if clipped != output.stock_impact_score:
            output.stock_impact_score = clipped
            self._append_validation_error("stock_impact_score clipped")
        if len(output.adjustment_reason) > _ADJUSTMENT_REASON_MAX_CHARS:
            output.adjustment_reason = output.adjustment_reason[:_ADJUSTMENT_REASON_MAX_CHARS]
            self._append_validation_error("adjustment_reason truncated")

    def _build_fallback_result(self, fallback_reason: str) -> EventLLMScoringResult:
        """Return a neutral score with no reason."""
        logger.warning(
            "Event Scoring: fell back to a neutral score",
            event_id=str(self._input.event.event_id),
            fallback_reason=fallback_reason,
        )
        return EventLLMScoringResult(
            output=LLMScore(stock_impact_score=0.0, adjustment_reason=""),
            skill_log=self._create_skill_log(True, fallback_reason),
        )

    def _append_validation_error(self, detail: str) -> None:
        self._llm_errors.append(
            LlmErrorEntry(
                call_index=1,
                error_type=_BUSINESS_VALIDATION_ERROR,
                error_detail=detail,
                retried=False,
            )
        )

    def _create_skill_log(
        self, fallback: bool, fallback_reason: str | None
    ) -> EventLLMScoringSkillLog:
        return EventLLMScoringSkillLog(
            event_id=self._input.event.event_id,
            skill_version=SCORING_SKILL_VERSION,
            fallback=fallback,
            fallback_reason=fallback_reason,
            input_from_fallback=self._input.input_from_fallback,
            llm_calls=self._llm_calls,
            total_input_tokens=sum(c.input_tokens for c in self._llm_calls),
            total_output_tokens=sum(c.output_tokens for c in self._llm_calls),
            total_latency_ms=sum(c.latency_ms for c in self._llm_calls),
            llm_errors=self._llm_errors,
            timestamp=datetime.now(UTC),
        )
