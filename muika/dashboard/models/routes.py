"""模型资源的 HTTP 声明。"""

from __future__ import annotations

from pydantic import ValidationError

from muika.llm._config import ModelConfig

from ..contract import ApiError, Context, Empty, Operations, Result, declare_operation
from .query import (
    check_name,
    merge_model_patch,
    model_references,
    model_selection,
    model_view,
    new_model_id,
    read_models_document,
    write_models_document,
)
from .views import (
    ModelCatalog,
    ModelCreate,
    ModelId,
    ModelPatch,
    ModelSelection,
    ModelView,
)

routes = Operations()


@declare_operation(routes, "models.list", "GET", "/models", Empty, Empty, ModelCatalog)
async def models_list(ctx: Context, _params: Empty, _body: Empty) -> Result[ModelCatalog]:
    """读取模型和当前引用。"""
    _, values = read_models_document(ctx)
    try:
        selection = model_selection(ctx, values)
        models = [
            model_view(id, ModelConfig.model_validate(value).model_dump(), value.get("name"))
            for id, value in values.items()
        ]
    except ValidationError as exc:
        raise ApiError(422, "本地模型配置无效") from exc
    return Result(ModelCatalog(models=models, references=model_references(ctx, selection.preferred, selection.default)))


@declare_operation(routes, "models.create", "POST", "/models", Empty, ModelCreate, ModelView, status=201)
async def models_create(ctx: Context, _params: Empty, patch: ModelCreate) -> Result[ModelView]:
    """保存新模型。"""
    parser, values = read_models_document(ctx)
    id = new_model_id(patch.name, values)
    if id in values:
        raise ApiError(409, "模型已存在")
    check_name(values, id, patch.name)
    values[id] = merge_model_patch({}, patch)
    saved = write_models_document(ctx, parser, values)
    return Result(model_view(id, saved[id].model_dump(), patch.name))


@declare_operation(routes, "models.patch", "PATCH", "/models/{id}", ModelId, ModelPatch, ModelView)
async def models_patch(ctx: Context, params: ModelId, patch: ModelPatch) -> Result[ModelView]:
    """在最新文件上应用提交的字段，保留原有注释。"""
    parser, values = read_models_document(ctx)
    if params.id not in values:
        raise ApiError(404, "模型不存在")
    entry = values[params.id].copy()
    updated = merge_model_patch(entry, patch)
    check_name(values, params.id, updated.get("name", params.id))
    for key, value in updated.items():
        if key not in entry or entry[key] != value:
            entry[key] = value
    values[params.id] = entry
    saved = write_models_document(ctx, parser, values)
    return Result(model_view(params.id, saved[params.id].model_dump(), updated.get("name")))


@declare_operation(routes, "models.delete", "DELETE", "/models/{id}", ModelId, Empty, type(None), status=204)
async def models_delete(ctx: Context, params: ModelId, _body: Empty) -> Result[None]:
    """删除无引用的模型配置。"""
    parser, values = read_models_document(ctx)
    if params.id not in values:
        raise ApiError(404, "模型不存在")
    selection = model_selection(ctx, values)
    if any(ref.id == params.id for ref in model_references(ctx, selection.preferred, selection.default)):
        raise ApiError(409, "模型仍被引用，请先更换引用")
    del values[params.id]
    write_models_document(ctx, parser, values)
    return Result(None)


@declare_operation(routes, "models.set_preferred", "PUT", "/models/preferred", Empty, ModelId, ModelSelection)
async def models_set_preferred(ctx: Context, _params: Empty, selection: ModelId) -> Result[ModelSelection]:
    """切换当前运行的对话模型。"""
    manager = ctx.require_core().model_manager
    _, values = read_models_document(ctx)
    if selection.id not in values:
        raise ApiError(404, "模型不存在")
    if selection.id not in manager.configs:
        try:
            manager.reload_configs()
        except FileNotFoundError as exc:
            raise ApiError(409, "模型配置已变化，请刷新后重试") from exc
    config = manager.configs.get(selection.id)
    if config is None:
        raise ApiError(409, "模型配置已变化，请刷新后重试")
    manager.change_current_config(config)
    return Result(model_selection(ctx, values))


@declare_operation(routes, "models.set_default", "PUT", "/models/default", Empty, ModelId, ModelSelection)
async def models_set_default(ctx: Context, _params: Empty, selection: ModelId) -> Result[ModelSelection]:
    """设置下次启动使用的模型。"""
    parser, values = read_models_document(ctx)
    if selection.id not in values:
        raise ApiError(404, "模型不存在")
    for id, value in values.items():
        if "default" in value or id == selection.id:
            entry = value.copy()
            entry["default"] = id == selection.id
            values[id] = entry
    write_models_document(ctx, parser, values)
    return Result(model_selection(ctx, values))
