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
    try:
        index, cached = await install.read_index()
        search = keyword.casefold()
        matches = [
            entry
            for entry in index.values()
            if not entry.withdrawn and search in f"{entry.id} {entry.name} {entry.description}".casefold()
        ]
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取索引。{exc}"
    if not matches:
        return "[System] 没有匹配的项目。"
    rows = []
    for entry in sorted(matches, key=lambda item: item.id)[:20]:
        kind = "插件" if entry.kind == "plugin" else "人格模板"
        rows.append(f"- {entry.id} · {kind} · {entry.name}")
    header = "缓存中的索引项目" if cached else "官方索引项目"
    if len(matches) > 20:
        rows.append("只显示前 20 条。可添加关键词缩小范围。")
    return "\n".join([header, *rows])


@plugin_cmd.assign("info")
async def _info(item_id: str) -> str:
    try:
        index, cached = await install.read_index()
        entry = index.get(project_id(item_id))
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取条目。{exc}"
    if entry is None:
        return f"[System] 未找到项目 {item_id}。"
    source = "稳定 Release" if entry.source == "release" else f"分支 {entry.branch}"
    lines = [f"{entry.name}（{entry.id}）", entry.description, f"发行方式：{source}", entry.repository_url]
    if entry.withdrawn:
        lines.append(f"已下架。{entry.withdrawn}")
    elif entry.kind == "template":
        lines.append("按仓库说明配置人格模板。")
    else:
        lines.append(f".plugin install {entry.id}")
    if cached:
        lines.append("当前显示本机缓存。")
    return "\n".join(lines)


@plugin_cmd.assign("install")
async def _install(item_id: str, manager: PluginManager) -> str:
    try:
        return await install.install(item_id, manager)
    except (MarketError, OSError) as exc:
        return f"[System] 安装失败。{exc}"


@plugin_cmd.assign("update")
async def _update(item_id: str, manager: PluginManager) -> str:
    try:
        return await install.install(item_id, manager, update=True)
    except (MarketError, OSError) as exc:
        return f"[System] 更新失败。{exc}"


@plugin_cmd.assign("remove")
async def _remove(item_id: str, manager: PluginManager) -> str:
    try:
        return await install.remove(item_id, manager)
    except (MarketError, OSError) as exc:
        return f"[System] 移除失败。{exc}"


@plugin_cmd.assign("list")
@plugin_cmd.handle()
async def _list(manager: PluginManager) -> str:
    try:
        lines = install.list_installed(manager)
    except (MarketError, OSError) as exc:
        return f"[System] 无法读取安装记录。{exc}"
    return "\n".join(["本机索引插件", *lines]) if lines else "[System] 当前没有通过索引安装的插件。"
