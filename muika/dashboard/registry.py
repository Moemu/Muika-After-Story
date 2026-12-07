"""装配声明了面板资源的领域模块。"""

from . import (
    capabilities,
    connections,
    core_status,
    diaries,
    extensions,
    session,
    inner_state,
    market,
    models,
    reviews,
    runtime,
    settings,
    tasks,
    templates,
    usage,
)
from .contract import Operations


def dashboard_operations() -> Operations:
    """装配公开面板契约。"""
    operations = Operations()
    for domain in (
        runtime,
        connections,
        core_status,
        inner_state,
        session,
        diaries,
        usage,
        models,
        settings,
        templates,
        extensions,
        market,
        tasks,
        reviews,
        capabilities,
    ):
        for op in domain.routes.entries.values():
            operations.add(op)
    return operations
