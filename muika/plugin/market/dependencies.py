"""读取运行时依赖，并用当前 Python 预检和补齐缺少的包。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
from importlib.metadata import Distribution, distributions
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .catalog import MarketError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

MAS_PACKAGE = "muika-after-story"
_PROCESS_TIMEOUT = 240


def read_dependencies(source: Path) -> list[Requirement]:
    """优先读取静态项目依赖，缺失时读取根目录 requirements.txt。"""
    manifest = source / "pyproject.toml"
    requirements = source / "requirements.txt"
    try:
        project = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {}) if manifest.is_file() else {}
        if not isinstance(project, dict):
            raise MarketError("project must be a table.")

        if requires_python := project.get("requires-python"):
            if not SpecifierSet(requires_python).contains(".".join(map(str, sys.version_info[:3])), prereleases=True):
                raise MarketError(f"Plugin requires Python {requires_python}.")

        if "dependencies" in project:
            values = project["dependencies"]
            if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                raise MarketError("project.dependencies must be a list of requirement strings.")
        elif requirements.is_file():
            values = []
            for line in requirements.read_text(encoding="utf-8-sig").splitlines():
                value = line.split(" #", 1)[0].strip()
                if value and not value.startswith("#"):
                    values.append(value)
        elif "dependencies" in project.get("dynamic", []):
            raise MarketError("Declare runtime dependencies in project.dependencies or requirements.txt.")
        else:
            values = []

        requirements_to_install = [Requirement(value) for value in values]
        return [
            requirement
            for requirement in requirements_to_install
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""})
        ]
    except (tomllib.TOMLDecodeError, InvalidSpecifier, InvalidRequirement, OSError, UnicodeError) as exc:
        raise MarketError(f"Invalid dependency declaration: {exc}") from exc


def installed_packages() -> dict[str, Distribution]:
    """读取当前解释器中可见的发行包，保持导入路径的优先级。"""
    packages: dict[str, Distribution] = {}
    for distribution in distributions():
        if name := distribution.metadata.get("Name"):
            packages.setdefault(canonicalize_name(name), distribution)

    return packages


def check_mas_version(requirements: list[Requirement], installed: dict[str, Distribution]) -> list[Requirement]:
    """检查当前 MAS 版本，并从安装输入中移除 MAS 本体。"""
    other = []
    for requirement in requirements:
        if canonicalize_name(requirement.name) != MAS_PACKAGE:
            other.append(requirement)
            continue

        mas = installed.get(MAS_PACKAGE)
        if requirement.url or requirement.extras:
            raise MarketError("Declare MAS compatibility with a version range.")
        if not requirement.specifier:
            continue
        if mas is None:
            raise MarketError(f"Cannot check {requirement}: the running MAS version is unknown.")

        try:
            compatible = requirement.specifier.contains(mas.version, prereleases=True)
        except InvalidVersion as exc:
            raise MarketError(f"Cannot check {requirement}: invalid MAS version {mas.version!r}.") from exc
        if not compatible:
            raise MarketError(f"Plugin requires {requirement}; this instance runs MAS {mas.version}.")

    return other


def needs_install(requirements: list[Requirement], installed: dict[str, Distribution]) -> bool:
    """检查直接依赖和当前已装依赖的声明是否都满足。"""
    pending = deque(requirements)
    seen: set[str] = set()

    while pending:
        requirement = pending.popleft()
        key = str(requirement)
        if key in seen:
            continue
        seen.add(key)

        name = canonicalize_name(requirement.name)
        distribution = installed.get(name)
        if distribution is None:
            if name == MAS_PACKAGE:
                raise MarketError("A dependency requires MAS, but its installed version is unknown.")
            return True
        if not requirement.specifier.contains(distribution.version, prereleases=True):
            raise MarketError(f"Dependency conflict: {requirement}; installed {name}=={distribution.version}.")

        extras = {"", *requirement.extras}
        for value in distribution.requires or ():
            child = Requirement(value)
            if child.marker is None or any(child.marker.evaluate({"extra": extra}) for extra in extras):
                pending.append(child)

    return False


async def run_python(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = _PROCESS_TIMEOUT,
) -> tuple[int, str]:
    """运行当前 Python 并返回退出码、标准输出和标准错误。"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *args,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise MarketError(f"Python command timed out after {timeout} seconds.") from exc

    return process.returncode or 0, output.decode("utf-8", errors="replace")


async def install_dependencies(source: Path, work: Path) -> None:
    """检查现有包，并仅安装通过 pip 预检的新增发行包。"""
    installed = installed_packages()
    requirements = check_mas_version(read_dependencies(source), installed)
    if any(requirement.url for requirement in requirements):
        raise MarketError("Declare runtime dependencies as package index requirements.")
    if not needs_install(requirements, installed):
        return

    status, output = await run_python("-m", "pip", "--version", cwd=work)
    if status and sys.prefix != sys.base_prefix and (Path(sys.prefix) / "pyvenv.cfg").is_file():
        status, output = await run_python("-m", "ensurepip", cwd=work)
    if status:
        raise MarketError(f"pip is unavailable in the Core Python environment.\n{output[-3000:]}")

    constraints = work / "constraints.txt"
    # ensurepip can add distributions while bootstrapping a venv.
    installed = installed_packages()
    constraints.write_text(
        "".join(f"{name}=={Version(package.version)}\n" for name, package in sorted(installed.items())),
        encoding="utf-8",
    )
    report = work / "pip-report.json"
    pip_args = ("-m", "pip", "--disable-pip-version-check", "--no-input", "install")
    environment = os.environ.copy()
    for variable in ("PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_PYTHON", "PIP_USER", "PIP_IGNORE_INSTALLED"):
        environment.pop(variable, None)

    status, output = await run_python(
        *pip_args,
        "--dry-run",
        "--report",
        str(report),
        "--constraint",
        str(constraints),
        *(str(requirement) for requirement in requirements),
        cwd=work,
        env=environment,
    )
    if status:
        raise MarketError(f"Dependency preflight failed.\n{output[-3000:]}")

    additions = []
    for item in json.loads(report.read_text(encoding="utf-8"))["install"]:
        package = item["metadata"]
        name = canonicalize_name(package["name"])
        if name == MAS_PACKAGE or name in installed:
            raise MarketError(f"Dependency preflight would replace an existing package: {name}.")
        version = Version(package["version"])
        if item.get("is_direct"):
            raise MarketError(f"Declare {name} as a package index requirement.")
        additions.append(f"{name}=={version}")

    if additions:
        status, output = await run_python(
            *pip_args,
            "--no-deps",
            *additions,
            cwd=work,
            env=environment,
        )
        if status:
            raise MarketError(f"Dependency installation failed. Some new packages may remain.\n{output[-3000:]}")

    if needs_install(requirements, installed_packages()):
        raise MarketError("The installed dependencies still do not satisfy the plugin requirements.")
