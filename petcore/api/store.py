"""``<root>/api.json`` 的读写。

文件里只有「服务规格」——**任何密钥都不可能出现在这里**：``ApiService`` 没有
凭据字段，本模块的方法签名里也没有 key。写入用临时文件 + ``os.replace``，
坏文件一次性留一份 ``.bak`` 后当空处理（不覆盖已有备份）。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from ..storage.config_lock import config_write_lock
from .spec import ApiService

SCHEMA_VERSION = 1
FILENAME = "api.json"

logger = logging.getLogger("petcore.api.store")


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return int(stat.st_mtime_ns), int(stat.st_size)


def _replace_with_retry(source: str, target: Path, *, attempts: int = 5) -> None:
    if os.name != "nt":
        os.replace(source, target)
        return
    for attempt in range(max(1, attempts)):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.01 * (attempt + 1))


class ApiStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / FILENAME
        self.backup_path = self.root / f"{FILENAME}.bak"
        self._version = 0
        self._services: dict[str, ApiService] = {}
        self._subscribers: list[Callable[[], None]] = []
        self._loaded = False
        self._signature: tuple[int, int] | None = None

    def services(self) -> tuple[ApiService, ...]:
        self._load()
        return tuple(self._services[key] for key in sorted(self._services))

    def get(self, service_id: str) -> ApiService | None:
        self._load()
        return self._services.get(str(service_id))

    def upsert(self, service: ApiService) -> ApiService:
        normalized = service.validate()
        with config_write_lock(self.root):
            self._load()
            self._refresh_locked()
            services = dict(self._services)
            services[normalized.service_id] = normalized
            self._commit(services, self._version + 1)
        return normalized

    def remove(self, service_id: str) -> bool:
        key = str(service_id)
        with config_write_lock(self.root):
            self._load()
            self._refresh_locked()
            if key not in self._services:
                return False
            services = dict(self._services)
            del services[key]
            self._commit(services, self._version + 1)
        return True

    def version(self) -> int:
        self._load()
        return self._version

    def reload_if_changed(self) -> bool:
        """检测外部进程对 ``api.json`` 的修改并热刷新；坏文件保留内存原值。"""
        if not self._loaded:
            self._load()
            return False
        sig = _file_signature(self.path)
        if sig == self._signature:
            return False
        if sig is None:
            self._services = {}
            self._version = 0
            self._signature = None
            self._notify()
            return True
        parsed = self._read_disk(quarantine=False)
        if parsed is None:
            return False
        services, version = parsed
        self._services = services
        self._version = version
        self._signature = sig
        self._notify()
        return True

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            for index, item in enumerate(self._subscribers):
                if item is callback:
                    del self._subscribers[index]
                    return

        return unsubscribe

    def _notify(self) -> None:
        for callback in tuple(self._subscribers):
            callback()

    def _commit(self, services: dict[str, ApiService], version: int) -> None:
        self._write(services, version)
        self._services = services
        self._version = version
        self._signature = _file_signature(self.path)
        self._notify()

    def _write(self, services: dict[str, ApiService], version: int) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "version": int(version),
            "services": {
                service_id: services[service_id].as_dict()
                for service_id in sorted(services)
            },
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        self.root.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(
            prefix=f"{FILENAME}.", suffix=".tmp", dir=str(self.root)
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
            _replace_with_retry(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _read_disk(
        self, *, quarantine: bool
    ) -> tuple[dict[str, ApiService], int] | None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            raw: Any = json.loads(text)
        except ValueError:
            raw = None
        if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
            if quarantine:
                self._quarantine()
            return None
        version = raw.get("version")
        parsed_version = (
            version
            if isinstance(version, int) and not isinstance(version, bool) and version >= 0
            else 0
        )
        services: dict[str, ApiService] = {}
        for service_id, record in raw["services"].items():
            try:
                service = ApiService.from_dict(str(service_id), record).validate()
            except ValueError:
                logger.warning("api.json 里的服务条目无效，已跳过：%s", service_id)
                continue
            services[service.service_id] = service
        return services, parsed_version

    def _refresh_locked(self) -> None:
        sig = _file_signature(self.path)
        if sig == self._signature:
            return
        if sig is None:
            self._services = {}
            self._version = 0
            self._signature = None
            return
        parsed = self._read_disk(quarantine=False)
        if parsed is None:
            return
        self._services, self._version = parsed
        self._signature = sig

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        sig = _file_signature(self.path)
        if sig is None:
            self._signature = None
            return
        parsed = self._read_disk(quarantine=True)
        self._signature = sig
        if parsed is None:
            return
        self._services, self._version = parsed

    def _quarantine(self) -> None:
        logger.warning("api.json 无法解析，按空配置处理：%s", self.path)
        if self.backup_path.exists():
            return
        try:
            self.backup_path.write_bytes(self.path.read_bytes())
        except OSError:
            logger.warning("api.json 备份失败：%s", self.backup_path)
