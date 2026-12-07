"""用户模板的请求与响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from ..contract import Input

Slot = Literal["persona", "agent"]


class PersonaTemplate(BaseModel):
    """模板来源与是否可写。"""

    name: str
    source: Literal["local", "builtin"]
    editable: bool


class TemplateCatalog(BaseModel):
    """模板列表与当前生效插槽。"""

    target: str
    persona: str
    agent: str
    templates: list[PersonaTemplate]


class TemplateSourceQuery(Input):
    name: str = Field(min_length=1, max_length=512)


class TemplateSource(BaseModel):
    """模板源码。"""

    text: str


class TemplateWrite(Input):
    """新建或保存用户模板。"""

    name: str = Field(min_length=1, max_length=120)
    source: str = Field(max_length=1024 * 1024)


class TemplateSlot(Input):
    slot: Slot


class TemplateDataField(BaseModel):
    """试渲染数据的一行字段说明。"""

    path: str
    type: str
    default: JsonValue = None
    description: str
    readonly: bool = False


class TemplateDataSchema(BaseModel):
    """人格模板可用的数据字段与示例。"""

    fields: list[TemplateDataField]
    example: dict[str, JsonValue]
