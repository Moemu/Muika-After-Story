"""人工审查证据及决定结果。"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from muika.llm.utils.thought_processor import public_text
from muika.utils.logger import logger

from .capabilities import Capability, DisabledReason
from .contract import (
    ApiError,
    Context,
    Empty,
    Input,
    Operations,
    Result,
    require_if_match_version,
    declare_operation,
)

if TYPE_CHECKING:
    from muika.core.code_review import ReviewRecord

routes = Operations()


class ReviewId(Input):
    id: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewView(BaseModel):
    id: str
    kind: str
    status: Literal["pending", "approved", "denied", "revise", "ask_user", "unavailable", "used"]
    reason: str
    impact: str
    files: dict[str, str]
    canDecide: Capability


class ReviewDecisionRequest(Input):
    decision: Literal["approved", "denied"]


class ReviewDecisionResult(BaseModel):
    review: ReviewView
    taskWake: Literal["completed", "not_required", "needs_reconciliation"]


def _review_view(record: ReviewRecord) -> ReviewView:
    reason: DisabledReason | None = None
    if record.status != "pending":
        reason = "already_decided"
    elif record.expired:
        reason = "review_expired"
    return ReviewView(
        id=record.id,
        kind=record.kind,
        status=record.status,
        files=record.files,
        reason=public_text(record.decision.reason) if record.decision else "",
        impact=public_text(record.decision.impact) if record.decision else "",
        canDecide=Capability(available=reason is None, reason=reason),
    )


def _load_review(id: str) -> ReviewRecord:
    from muika.core.code_review import get_code_reviewer

    try:
        return get_code_reviewer().load(id)
    except (OSError, ValueError) as error:
        raise ApiError(404, "审查请求不存在") from error


def _review_etag(record: ReviewRecord) -> str:
    return f'"{hashlib.sha256(record.model_dump_json().encode()).hexdigest()}"'


@declare_operation(routes, "reviews.get", "GET", "/reviews/{id}", ReviewId, Empty, ReviewView)
async def reviews_load_review(ctx: Context, params: ReviewId, _body: Empty) -> Result[ReviewView]:
    record = _load_review(params.id)
    return Result(_review_view(record), {"ETag": _review_etag(record)})


@declare_operation(
    routes,
    "reviews.decide",
    "PUT",
    "/reviews/{id}/decision",
    ReviewId,
    ReviewDecisionRequest,
    ReviewDecisionResult,
    versioned=True,
)
async def reviews_decide(ctx: Context, params: ReviewId, body: ReviewDecisionRequest) -> Result[ReviewDecisionResult]:
    from muika.core.code_review import ReviewError, get_code_reviewer

    core = ctx.require_core().core
    record = _load_review(params.id)
    same = record.human and body.decision == record.status
    if not same and record.status != "pending":
        raise ApiError(409, "审查状态已变化，请重新查看")
    if not same:
        require_if_match_version(ctx.headers.get("If-Match"), _review_etag(record))
        if record.expired:
            raise ApiError(403, "此审查已失效")
    try:
        if not same:
            record = get_code_reviewer().decide(params.id, body.decision == "approved")
    except ReviewError as exc:
        raise ApiError(409, "审查已变化或证据已失效，请重新查看") from exc
    except OSError as exc:
        raise ApiError(500, "审查决定未保存") from exc

    wake_status: Literal["completed", "not_required", "needs_reconciliation"] = "not_required"
    if record.owner:
        wake_status = "needs_reconciliation"
        try:
            if await core.agent_tasks.record_review_decision(record.owner, record.id):
                wake_status = "completed"
        except OSError as exc:
            logger.warning("[WebUI] Cannot apply review {} to task {}: {}", record.id, record.owner, type(exc).__name__)
    return Result(
        ReviewDecisionResult(review=_review_view(record), taskWake=wake_status),
        {"ETag": _review_etag(record)},
    )
