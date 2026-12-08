"""附件所在目录、大小和下载响应。"""

import re
from mimetypes import guess_extension
from pathlib import Path

from aiohttp import web

from muika.ipc.attachments import MAX_ATTACHMENT_BYTES

from .contract import ApiError


def resolve_attachment(root: Path, original: Path) -> Path:
    file = original.resolve()
    if not file.is_relative_to(root.resolve()) or not file.is_file():
        raise ApiError(404, "附件不可用")
    if file.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise ApiError(413, "附件超过大小上限")
    return file


def attachment_file_response(
    root: Path, original: Path, record_id: str, attachment_index: str, mime: str | None
) -> web.FileResponse:
    path = resolve_attachment(root, original)
    extension = (guess_extension(mime) or "") if mime else ""
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", extension):
        extension = ""
    return web.FileResponse(
        path,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": f'attachment; filename="context-{record_id}-{attachment_index}{extension}"',
            "Cache-Control": "no-store",
        },
    )
