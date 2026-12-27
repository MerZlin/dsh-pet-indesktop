# -*- coding: utf-8 -*-
"""附件后缀的确定性 MIME 推导（stdlib-only，不读 Qt）。

Windows 的 `mimetypes.guess_type` 默认查系统注册表，干净机器（或 CI runner）上
`.docx` / `.webp` 等后缀查不到对应项，会让同一份代码在不同机器给出不同 MIME。
对项目已声明的常见后缀固定使用标准注册 MIME；未列出的后缀仍回退 `mimetypes`。
"""
from __future__ import annotations

import mimetypes

_CANONICAL_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pptm": "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".gz": "application/gzip",
    ".tgz": "application/gzip",
}


def guess_mime(filename: str) -> str:
    name = str(filename or "")
    suffix = "." + name.rsplit(".", 1)[1].lower() if "." in name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] else ""
    canonical = _CANONICAL_MIMES.get(suffix)
    if canonical:
        return canonical
    try:
        return str(mimetypes.guess_type(name)[0] or "")
    except (TypeError, ValueError):
        return ""
