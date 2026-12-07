"""在插件导入之前读取持久化的停用状态。"""

import json

from pydantic import TypeAdapter

from muika.config import mas_config

_names = TypeAdapter(set[str])


def disabled_plugins() -> set[str]:
    """返回下次加载时应跳过的插件模块名。"""
    path = mas_config.data_dir / "disabled_plugins.json"
    if not path.is_file():
        return set()
    data = json.loads(path.read_bytes())
    # 旧面板保存了插件资料。迁移时只保留模块名。
    return _names.validate_python(list(data) if isinstance(data, dict) else data)


def set_disabled(name: str, disabled: bool) -> None:
    """持久化单个插件的停用状态。"""
    path = mas_config.data_dir / "disabled_plugins.json"
    names = disabled_plugins()
    if (name in names) == disabled:
        return
    if disabled:
        names.add(name)
    else:
        names.discard(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(names)), encoding="utf-8")
