"""模板资源的 HTTP 声明。"""

from __future__ import annotations

import asyncio

from muika.config import atomic_write_text

from ..contract import ApiError, Context, Empty, Operations, Result, declare_operation
from ..settings import edit_env, env_path, env_text
from .query import (
    delete_user_template,
    list_persona_templates,
    read_template_source,
    template_data_schema,
    write_user_template,
)
from .views import (
    TemplateCatalog,
    TemplateDataSchema,
    TemplateSlot,
    TemplateSource,
    TemplateSourceQuery,
    TemplateWrite,
)

routes = Operations()


@declare_operation(routes, "templates.list", "GET", "/templates", Empty, Empty, TemplateCatalog)
async def templates_list(ctx: Context, _params: Empty, _body: Empty) -> Result[TemplateCatalog]:
    """读取模板来源和生效插槽。"""
    data = await asyncio.to_thread(list_persona_templates, ctx.require_core())
    return Result(data)


@declare_operation(routes, "templates.source", "GET", "/templates/source", TemplateSourceQuery, Empty, TemplateSource)
async def templates_source(ctx: Context, query: TemplateSourceQuery, _body: Empty) -> Result[TemplateSource]:
    """读取受限目录内的模板源码。"""
    return Result(await asyncio.to_thread(read_template_source, query.name))


@declare_operation(routes, "templates.data_schema", "GET", "/templates/data-schema", Empty, Empty, TemplateDataSchema)
async def templates_data_schema(ctx: Context, _params: Empty, _body: Empty) -> Result[TemplateDataSchema]:
    """返回模板可用的数据字段与示例。"""
    ctx.require_core()
    return Result(await asyncio.to_thread(template_data_schema))


@declare_operation(routes, "templates.create", "POST", "/templates", Empty, TemplateWrite, TemplateSource, status=201)
async def templates_create(ctx: Context, _params: Empty, body: TemplateWrite) -> Result[TemplateSource]:
    """新建用户模板；只做 Jinja2 语法校验。"""
    ctx.require_core()
    return Result(await asyncio.to_thread(write_user_template, body.name, body.source, create=True))


@declare_operation(routes, "templates.update", "PUT", "/templates/source", Empty, TemplateWrite, TemplateSource)
async def templates_update(ctx: Context, _params: Empty, body: TemplateWrite) -> Result[TemplateSource]:
    """保存已有用户模板。"""
    ctx.require_core()
    return Result(await asyncio.to_thread(write_user_template, body.name, body.source, create=False))


@declare_operation(
    routes, "templates.delete", "DELETE", "/templates/{name}", TemplateSourceQuery, Empty, type(None), status=204
)
async def templates_delete(ctx: Context, params: TemplateSourceQuery, _body: Empty) -> Result[None]:
    """删除未被使用的用户模板。"""
    await asyncio.to_thread(delete_user_template, ctx.require_core(), params.name)
    return Result(None)


@declare_operation(
    routes,
    "templates.assign",
    "PUT",
    "/templates/assignments/{slot}",
    TemplateSlot,
    TemplateSourceQuery,
    TemplateCatalog,
)
async def templates_assign(ctx: Context, params: TemplateSlot, body: TemplateSourceQuery) -> Result[TemplateCatalog]:
    """保存指定插槽，校验通过后立即更新运行配置。"""
    from muika.template.loader import validate_template_configuration

    core = ctx.require_core()
    read_template_source(body.name)
    try:
        validate_template_configuration((body.name,))
        updated = edit_env(env_text(), {params.slot + "_template": body.name})
    except (RuntimeError, ValueError) as exc:
        raise ApiError(422, "模板无法启用") from exc
    atomic_write_text(env_path(), updated)
    if params.slot == "persona":
        core.config.persona_template = body.name
    else:
        core.config.agent_template = body.name
    return Result(await asyncio.to_thread(list_persona_templates, core))
