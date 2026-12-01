""".plugin —— 查找、安装、更新和移除索引插件。"""

from __future__ import annotations

from arclet.alconna import Alconna, Args, CommandMeta, Subcommand

from muika.plugin.command import on_alconna
from muika.plugin.manager import PluginManager
from muika.plugin.market import install
from muika.plugin.market.catalog import MarketError, project_id

plugin_cmd = on_alconna(
    Alconna(
        "plugin",
        Subcommand("search", Args["keyword", str, ""], help_text="搜索官方索引"),
        Subcommand("info", Args["item_id", str], help_text="查看来源和安装说明"),
        Subcommand("install", Args["item_id", str], help_text="安装插件或补齐现有版本的依赖"),
        Subcommand("update", Args["item_id", str], help_text="更新已安装的插件"),
        Subcommand("list", help_text="查看本机管理的插件"),
        Subcommand("remove", Args["item_id", str], help_text="卸载插件并保留其数据"),
        meta=CommandMeta("管理官方索引中的 MAS 插件"),
    ),
)


@plugin_cmd.assign("search")
async def _search(keyword: str) -> str:
    """搜索索引，显示最多 20 条匹配结果。"""
    try:
        index, cached = await install.read_index()
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取索引。{exc}"

    search = keyword.casefold()
    matches = [
        entry
        for entry in index.values()
        if not entry.withdrawn and search in f"{entry.id} {entry.description}".casefold()
    ]
    if not matches:
        return "[System] 没有匹配的项目。"

    header = "缓存中的索引项目" if cached else "官方索引项目"
    rows = "\n".join(
        f"- {entry.id} · {'插件' if entry.kind == 'plugin' else '人格模板'} · {entry.description}"
        for entry in sorted(matches, key=lambda item: item.id)[:20]
    )
    footer = "\n只显示前 20 条。可添加关键词缩小范围。" if len(matches) > 20 else ""
    return f"{header}\n{rows}{footer}"


@plugin_cmd.assign("info")
async def _info(item_id: str) -> str:
    """显示条目的来源和使用方式。"""
    try:
        index, cached = await install.read_index()
        entry = index.get(project_id(item_id))
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取条目。{exc}"

    if entry is None:
        return f"[System] 未找到项目 {item_id}。"

    source = "稳定 Release" if entry.source == "release" else f"分支 {entry.branch}"
    if entry.withdrawn:
        usage = f"已下架。{entry.withdrawn}"
    elif entry.kind == "template":
        usage = f"按仓库说明配置人格模板（入口 {entry.entry}）。"
    else:
        usage = f".plugin install {entry.id}"

    cache_notice = "\n当前显示本机缓存。" if cached else ""
    return (
        f"{entry.id}\n"
        f"{entry.description}\n"
        f"发行方式：{source}\n"
        f"https://github.com/{entry.repository}\n"
        f"{usage}{cache_notice}"
    )


@plugin_cmd.assign("install")
async def _install(item_id: str, manager: PluginManager) -> str:
    """安装插件或补齐已安装版本的依赖。"""
    try:
        return await install.install(item_id, manager)
    except (MarketError, OSError) as exc:
        return f"[System] 安装失败。{exc}"


@plugin_cmd.assign("update")
async def _update(item_id: str, manager: PluginManager) -> str:
    """检查并安装目标插件的上游更新。"""
    try:
        return await install.install(item_id, manager, update=True)
    except (MarketError, OSError) as exc:
        return f"[System] 更新失败。{exc}"


@plugin_cmd.assign("remove")
async def _remove(item_id: str, manager: PluginManager) -> str:
    """卸载并移除索引管理的文件。"""
    try:
        return await install.remove(item_id, manager)
    except (MarketError, OSError) as exc:
        return f"[System] 移除失败。{exc}"


@plugin_cmd.assign("list")
@plugin_cmd.handle()
async def _list(manager: PluginManager) -> str:
    """显示本机安装记录和实际加载状态。"""
    try:
        lines = install.list_installed(manager)
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取安装记录。{exc}"

    if not lines:
        return "[System] 当前没有通过索引安装的插件。"

    entries = "\n".join(lines)
    return f"本机索引插件\n{entries}"
