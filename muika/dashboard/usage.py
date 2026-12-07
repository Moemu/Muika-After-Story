"""按时间范围读取模型用量。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from muika.database.crud import UsageORM

from .contract import Context, Empty, Input, Operations, Result, declare_operation

if TYPE_CHECKING:
    from .core import CoreDashboard

routes = Operations()


class UsageQuery(Input):
    period: Literal["today", "week", "month", "all"] = "today"


class UsageRow(BaseModel):
    day: str
    model: str
    input: int
    output: int
    cached: int


class UsageReport(BaseModel):
    """统计区间与按日、模型汇总的 Token 数。"""

    since: str
    until: str
    rows: list[UsageRow]


USAGE_DAYS = {"today": 1, "week": 7, "month": 30, "all": None}


async def read_usage_report(core: CoreDashboard, period: str) -> UsageReport:
    days = USAGE_DAYS[period]
    async with core.database_session() as db:
        records = await UsageORM.get_usage_records(db, days)
    totals: dict[tuple[str, str], tuple[int, int, int]] = {}
    for row in records:
        key = row.date, row.model
        inputs, outputs, cached = totals.get(key, (0, 0, 0))
        totals[key] = (
            inputs + (row.input_tokens or 0),
            outputs + (row.output_tokens or 0),
            cached + (row.cached_tokens or 0),
        )
    today = date.today()
    since = (
        (today - timedelta(days=days - 1)).strftime("%Y.%m.%d")
        if days
        else min((row.date for row in records), default=today.strftime("%Y.%m.%d"))
    )
    return UsageReport.model_validate(
        {
            "since": since,
            "until": today.strftime("%Y.%m.%d"),
            "rows": [
                {"day": day, "model": model, "input": i, "output": o, "cached": c}
                for (day, model), (i, o, c) in totals.items()
            ],
        }
    )


@declare_operation(routes, "usage.report", "GET", "/usage", UsageQuery, Empty, UsageReport)
async def usage_report(ctx: Context, params: UsageQuery, _body: Empty) -> Result[UsageReport]:
    return Result(await read_usage_report(ctx.require_core(), params.period))
