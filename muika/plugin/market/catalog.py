"""索引条目、GitHub 发行来源和归档。"""

from __future__ import annotations

import asyncio
import io
import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

import aiohttp

INDEX_URL = "https://raw.githubusercontent.com/MuikaAI/MAS-Plugins-Index/main/plugins.json"
GITHUB_API = "https://api.github.com"
INDEX_SIZE = 2 * 1024 * 1024
ARCHIVE_SIZE = 32 * 1024 * 1024
EXTRACTED_SIZE = 128 * 1024 * 1024
MAX_MEMBERS = 4096
_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}", re.IGNORECASE | re.ASCII)
_SHA = re.compile(r"[0-9a-f]{40}")
_WINDOWS_RESERVED = re.compile(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])")


class MarketError(RuntimeError):
    """索引操作失败。"""


def project_id(value: str) -> str:
    """校验并规范化索引 ID。"""
    normalized = value.lower()
    if not _PROJECT_ID.fullmatch(normalized) or normalized.split("/")[1] in {".", ".."}:
        raise MarketError(f"Invalid project ID: {value!r}")

    return normalized


def module_stem(item_id: str) -> str:
    """生成保留仓库连字符、兼容现有加载器的本地名称。"""
    owner, repo = project_id(item_id).split("/")
    # Dots split module paths. Reserve the escape sequences used by older installs.
    repo = re.sub(r"_(?=[dhu])", "%5f", repo).replace(".", "%2e")
    return f"{owner}__{repo}"


def legacy_module_stem(item_id: str) -> str:
    """验证旧版安装记录中的目录或文件名。"""
    owner, repo = project_id(item_id).split("/")
    escaped = str.maketrans({"_": "_u", "-": "_h", ".": "_d"})
    prefix = owner.translate(escaped)
    if prefix[0].isdigit():
        prefix = f"_n{prefix}"

    return f"{prefix}__{repo.translate(escaped)}"


def relative_entry(value: str) -> PurePosixPath:
    """校验插件入口路径。"""
    path = PurePosixPath(value)
    if path.is_absolute() or any(not safe_component(part) for part in value.split("/")):
        raise MarketError(f"Invalid entry path: {value!r}")

    return path


def safe_component(value: str) -> bool:
    """判断路径分量能否在 Windows 和 Linux 上安全使用。"""
    return bool(
        value
        and value not in {".", ".."}
        and not value.endswith((" ", "."))
        and not any(char in '<>:"/\\|?*' or ord(char) < 32 for char in value)
        and not _WINDOWS_RESERVED.fullmatch(value.split(".", 1)[0])
        and not PureWindowsPath(value).drive
    )


@dataclass(frozen=True)
class Entry:
    """已审核的项目条目。"""

    id: str
    kind: str
    description: str
    repository: str
    source: str
    branch: str | None
    entry: str | None
    withdrawn: str | None

    @classmethod
    def from_dict(cls, raw: object) -> Entry:
        """将索引 JSON 转为已校验条目。"""
        if not isinstance(raw, dict):
            raise MarketError("Expected an index entry object.")

        for key in ("id", "kind", "description", "repository", "source"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise MarketError(f"Missing or invalid index field: {key}")
        for key in ("branch", "entry", "withdrawn"):
            if key in raw and (not isinstance(raw[key], str) or not raw[key].strip()):
                raise MarketError(f"Invalid index field: {key}")

        kind, source = raw["kind"], raw["source"]
        if kind not in {"plugin", "template"} or source not in {"release", "branch"}:
            raise MarketError("Invalid entry kind or source.")
        if (source == "branch") != ("branch" in raw):
            raise MarketError("Only branch sources require a branch.")
        if "entry" in raw:
            relative_entry(raw["entry"])
        if kind == "template" and "entry" not in raw:
            raise MarketError("Template entries require a template path.")

        return cls(
            id=project_id(raw["id"]),
            kind=kind,
            description=raw["description"],
            repository=project_id(raw["repository"]),
            source=source,
            branch=raw.get("branch"),
            entry=raw.get("entry"),
            withdrawn=raw.get("withdrawn"),
        )


def parse_index(payload: bytes) -> dict[str, Entry]:
    """读取原有 plugins.json，保留已声明 MAS 发行方式的条目。"""
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise MarketError("Invalid index JSON.") from exc
    if not isinstance(data, dict):
        raise MarketError("Unsupported index format.")

    entries: dict[str, Entry] = {}
    for key, item in data.items():
        if not isinstance(item, dict) or not isinstance(item.get("repo"), str):
            raise MarketError(f"Invalid index entry: {key}")
        if "source" not in item:
            continue

        repo = item["repo"]
        if not repo.startswith("https://github.com/"):
            raise MarketError(f"Invalid GitHub repository: {repo}")

        fields = {
            **item,
            "id": key,
            "repository": repo.removeprefix("https://github.com/"),
        }
        if item.get("module"):
            fields["entry"] = item["module"]

        entry = Entry.from_dict(fields)
        if entry.id in entries:
            raise MarketError(f"Duplicate index ID: {entry.id}")
        entries[entry.id] = entry

    return entries


async def download(session: aiohttp.ClientSession, url: str, size_limit: int, *, proxy: str | None = None) -> bytes:
    """读取带大小限制的 HTTPS 响应。"""
    try:
        async with session.get(url, proxy=proxy) as response:
            if response.status == 404:
                raise MarketError(f"Source not found: {url}")
            if response.status >= 400:
                raise MarketError(f"HTTP {response.status}: {url}")
            if response.url.scheme != "https":
                raise MarketError("The download destination must use HTTPS.")

            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > size_limit:
                    raise MarketError(f"Download exceeds {size_limit} bytes.")
            return bytes(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        raise MarketError(f"Download failed: {url} ({exc})") from exc


async def resolve_source(session: aiohttp.ClientSession, entry: Entry, *, proxy: str | None = None) -> tuple[str, str]:
    """将发行标签或分支解析为固定提交。"""
    api = f"{GITHUB_API}/repos/{entry.repository}"
    try:
        # The API follows renamed repositories. Require a reviewed repository change.
        repo = json.loads(await download(session, api, INDEX_SIZE, proxy=proxy))
        if repo["full_name"].lower() != entry.repository or repo["private"]:
            raise MarketError(f"Repository has moved or is private: {entry.repository}")

        ref = entry.branch
        if entry.source == "release":
            release = json.loads(await download(session, f"{api}/releases/latest", INDEX_SIZE, proxy=proxy))
            ref = release["tag_name"]
        if not isinstance(ref, str) or not ref:
            raise MarketError("Missing release tag or branch.")

        kind = "tags" if entry.source == "release" else "heads"
        git_ref = quote(f"refs/{kind}/{ref}", safe="")
        commit = json.loads(await download(session, f"{api}/commits/{git_ref}", INDEX_SIZE, proxy=proxy))
        sha = commit["sha"]
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise MarketError("GitHub returned an invalid commit SHA.")
        return ref, sha
    except (KeyError, TypeError, ValueError) as exc:
        raise MarketError("Unexpected GitHub response.") from exc


async def download_archive(
    session: aiohttp.ClientSession,
    repository: str,
    sha: str,
    *,
    proxy: str | None = None,
) -> bytes:
    """按固定 SHA 下载源码归档。"""
    if not _SHA.fullmatch(sha):
        raise MarketError("Invalid archive commit SHA.")
    return await download(
        session, f"{GITHUB_API}/repos/{project_id(repository)}/zipball/{sha}", ARCHIVE_SIZE, proxy=proxy
    )


def unpack_archive(payload: bytes, destination: Path) -> Path:
    """将经过路径与大小检查的源码归档解包到临时目录。"""
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if not members or len(members) > MAX_MEMBERS or sum(m.file_size for m in members) > EXTRACTED_SIZE:
                raise MarketError("Archive exceeds the permitted number or size of files.")

            seen: set[str] = set()
            directories: dict[str, str] = {}
            root: str | None = None
            for member in members:
                name = member.orig_filename
                parts = tuple(name.removesuffix("/").split("/"))
                if any(not safe_component(part) for part in parts):
                    raise MarketError(f"Invalid archive path: {name!r}")
                if stat.S_ISLNK(member.external_attr >> 16):
                    raise MarketError(f"Archive contains a symbolic link: {name!r}")
                if root is None:
                    root = parts[0]
                if parts[0] != root or (len(parts) == 1 and not member.is_dir()):
                    raise MarketError("Archive must have one root directory.")

                key = "/".join(parts).casefold()
                if key in seen:
                    raise MarketError(f"Duplicate archive path: {name!r}")
                seen.add(key)
                for length in range(1, len(parts) + int(member.is_dir())):
                    directory = "/".join(parts[:length])
                    if directories.setdefault(directory.casefold(), directory) != directory:
                        raise MarketError(f"Conflicting archive directory spelling: {directory!r}")

                target = destination.joinpath(*parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as output, archive.open(member) as source:
                        while chunk := source.read(65536):
                            output.write(chunk)

            if root is not None:
                return destination / root
    except (BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
        if isinstance(exc, MarketError):
            raise
        raise MarketError(f"Cannot extract archive: {exc}") from exc
    raise MarketError("Empty source archive.")


def find_plugin_entry(source: Path, entry: Entry) -> Path:
    """确定单文件或包的源码入口。"""
    if entry.entry:
        path = source.joinpath(*relative_entry(entry.entry).parts)
        if path.name == "__init__.py":
            path = path.parent
        elif not path.exists() and path.suffix == "":
            path = path.with_suffix(".py")
    elif (source / "__init__.py").is_file():
        path = source
    else:
        name = entry.repository.split("/")[1].replace("-", "_")
        path = source / name
        if not path.is_dir():
            path = path.with_suffix(".py")

    if path.is_dir() and (path / "__init__.py").is_file():
        return path
    if path.is_file() and path.suffix == ".py":
        return path
    raise MarketError("Plugin entry not found. Specify a Python file or a directory with __init__.py.")
