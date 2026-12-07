"""任务列表只投影玩家需要的任务和审查标识。"""

from pydantic import BaseModel

from muika.llm.utils.thought_processor import public_text
from muika.models import TaskStatus

from .contract import Context, Empty, Operations, Result, declare_operation

routes = Operations()


class TaskView(BaseModel):
    """任务列表项，只保留面板使用的状态和审查标识。"""

    id: str
    title: str
    status: TaskStatus
    createdAt: str
    updatedAt: str
    reviewId: str | None


class TaskList(BaseModel):
    items: list[TaskView]


@declare_operation(routes, "tasks.list", "GET", "/tasks", Empty, Empty, TaskList)
async def tasks_list(ctx: Context, _params: Empty, _body: Empty) -> Result[TaskList]:
    """从现有检查点读取玩家可见的任务摘要。"""
    from muika.core.agent.task_store import TaskStore

    ctx.require_core()
    data = await TaskStore().load()
    return Result(
        TaskList(
            items=[
                TaskView(
                    id=task.id,
                    title=public_text(task.original_request)[:160],
                    status=task.status,
                    createdAt=task.created_at,
                    updatedAt=task.updated_at,
                    reviewId=task.pending_review_id,
                )
                for task in reversed(data)
            ]
        )
    )
