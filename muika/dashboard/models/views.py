"""模型服务的公开视图与请求模型。"""

from __future__ import annotations

from copy import copy
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter
from pydantic import create_model as create_schema_model

from muika.llm._config import ModelConfig

from ..contract import Input

_PRIVATE_FIELDS = {"api_key", "default", "extra_body", "incremental_output", "modalities", "audio"}
_boolean = TypeAdapter(bool)

if TYPE_CHECKING:

    class ModelFields(Input):
        name: str

else:
    ModelFields = create_schema_model(
        "ModelFields",
        __base__=Input,
        name=(str, ""),
        provider=(str, ""),
        **{
            name: (field.annotation, copy(field))
            for name, field in ModelConfig.model_fields.items()
            if name != "provider" and name not in _PRIVATE_FIELDS
        },
    )


class KeepSecret(Input):
    """保留原有密钥。"""

    action: Literal["keep"] = "keep"


class ClearSecret(Input):
    """删除保存的密钥。"""

    action: Literal["clear"]


class ReplaceSecret(Input):
    """接收新密钥，供写入接口使用。"""

    action: Literal["replace"]
    value: str = Field(min_length=1, max_length=8192, repr=False, json_schema_extra={"writeOnly": True})


class ModelPatch(ModelFields):
    """只更新请求明确提供的字段。"""

    secret: Annotated[KeepSecret | ClearSecret | ReplaceSecret, Field(discriminator="action")] = Field(
        default_factory=KeepSecret
    )


class ModelCreate(ModelPatch):
    """建立模型配置，要求提供模型名称和提供方。"""

    name: str = Field(min_length=1, max_length=80)
    provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)


class ModelView(ModelFields):
    """对外的模型配置视图，密钥只返回是否已保存。"""

    id: str
    hasSecret: bool


ReferenceKind = Literal["preferred", "default", "agent", "summary", "review"]


class ModelReference(BaseModel):
    """标识运行或启动配置中引用模型的角色。"""

    kind: ReferenceKind
    id: str


class ModelCatalog(BaseModel):
    """模型列表及删除前需要核对的引用。"""

    models: list[ModelView]
    references: list[ModelReference]


class ModelId(Input):
    id: str = Field(min_length=1, max_length=160)


class ModelSelection(BaseModel):
    """更新用途后返回运行首选和启动默认。"""

    preferred: str
    default: str
