from typing import TYPE_CHECKING

from .loader import generate_prompt_from_template

if TYPE_CHECKING:
    from .model import PromptTemplatesData


def __getattr__(name: str) -> type["PromptTemplatesData"]:
    if name != "PromptTemplatesData":
        raise AttributeError(name)
    # 导入渲染器时，试渲染进程无需初始化 Core 配置。
    from .model import PromptTemplatesData

    return PromptTemplatesData


__all__ = [
    "generate_prompt_from_template",
    "PromptTemplatesData",
]
