"""在独立进程验证市场插件及其最终模块路径。"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from muika.plugin.lifecycle import register_load_hook
from muika.plugin.loader import get_plugins
from muika.plugin.models import PluginMetadata
from muika.plugin.probe import probe


def check(module: str, candidate: Path) -> None:
    """将候选限制在暂存路径后执行现有加载及卸载探针。"""
    parts = module.split(".")
    namespace_path = candidate.parent

    for size in range(len(parts) - 1, 0, -1):
        name = ".".join(parts[:size])
        namespace = ModuleType(name)
        namespace.__path__ = [str(namespace_path)]
        namespace.__package__ = name
        namespace.__spec__ = importlib.machinery.ModuleSpec(name, None, is_package=True)
        sys.modules[name] = namespace
        namespace_path = namespace_path.parent

    spec = importlib.util.find_spec(module)
    expected = candidate / "__init__.py" if candidate.is_dir() else candidate
    if spec is None or spec.origin is None or Path(spec.origin).resolve() != expected.resolve():
        raise RuntimeError(f"Candidate module did not resolve to {expected}.")

    def require_metadata() -> None:
        """要求插件通过现有入口提供元数据。"""
        if not isinstance(get_plugins()[module].meta, PluginMetadata):
            raise RuntimeError("Publish the plugin metadata as `metadata = PluginMetadata(...)`.")

    register_load_hook(module, require_metadata)
    ok, message = probe(module)
    if not ok:
        raise RuntimeError(message)

    print("MAS_MARKET_PROBE_OK", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("module")
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    check(args.module, args.candidate)
