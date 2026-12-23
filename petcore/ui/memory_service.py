"""Core 记忆服务：把分层记忆接到 HostPorts 与聊天/DSH/QQ。

- 所有通道只 append inbox；本服务是唯一的卡维护者（启动 + 每 10 分钟）；
- 用户显式编辑/删除/整理也经本服务（单写者）；
- 外部记忆（dsh.memory facts / meow-memory DB）只读镜像到本机卡，绝不写回；
- 旧 ``feature-data/ai.chat/memory/*.jsonl`` 一次性导入，旧文件原样保留；
- 只做文件与纯逻辑，不 import Qt 之外的网络/平台实现。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from ..interop.external_memory import assistant_texts, read_external_sources
from ..interop.memory import MemoryStore, _safe_name, redact

logger = logging.getLogger("petcore.interop.memory")

MAINTAIN_INTERVAL_MS = 10 * 60 * 1000
STARTUP_DELAY_MS = 2_000
SYNC_DELAY_MS = 3_000

_BUDGETS = {"pet": 2200, "dsh": 2600, "qq": 2000}


@dataclass(frozen=True)
class _Sources:
    enabled: bool
    identity_dir: str
    feiyu_root: str
    session: str


class MemoryService(QObject):
    #: 外部同步完成（角色, 结果）；从工作线程发出，GUI 线程消费。
    external_sync_finished = Signal(str, object)

    def __init__(self, host, root: Path) -> None:
        super().__init__(host if isinstance(host, QObject) else None)
        self.host = host
        self.root = Path(root) / "interop" / "memory"
        self._stores: dict[str, MemoryStore] = {}
        self._store_lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._closed = threading.Event()
        self._timer = QTimer(self)
        self._timer.setInterval(MAINTAIN_INTERVAL_MS)
        self._timer.timeout.connect(self.maintain)
        self._startup = QTimer(self)
        self._startup.setSingleShot(True)
        self._startup.timeout.connect(self.maintain)
        self._started = False
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="memory-sync"
        )
        self._sync_inflight: set[str] = set()
        self.external_sync_finished.connect(self._apply_external_result)

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        if self._started or self._closed.is_set():
            return
        self._started = True
        self.store()
        self._startup.start(STARTUP_DELAY_MS)
        self._timer.start()
        QTimer.singleShot(SYNC_DELAY_MS, self, self.sync_external)

    def stop(self) -> None:
        self._timer.stop()
        self._startup.stop()
        self._started = False
        with self._sync_lock:
            self._closed.set()
            self._sync_inflight.clear()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001 - 收口失败不影响退出
            logger.debug("memory sync shutdown failed", exc_info=True)

    def maintain(self) -> None:
        if self._closed.is_set():
            return
        with self._store_lock:
            stores = list(self._stores.values())
            current = self._character()
            if current not in self._stores:
                stores.append(self.store())
        for store in stores:
            if self._closed.is_set():
                return
            try:
                store.maintain()
            except Exception:
                logger.warning("memory maintain failed: %s", store.character, exc_info=True)
            self._sync_store(store)

    # ---------------------------------------------------------------- 角色/存储

    def _config(self):
        return getattr(self.host, "config", None)

    def _config_get(self, key: str, default=None):
        config = self._config()
        getter = getattr(config, "get", None)
        if not callable(getter):
            return default
        try:
            value = getter(key, default)
        except Exception:
            return default
        return default if value is None else value

    @staticmethod
    def _identity_dir(configured: str) -> Path:
        """身份接力目录：配置优先，空则默认 ``~/.dsh/identity-memory``。"""
        if configured:
            try:
                return Path(configured).expanduser()
            except (OSError, RuntimeError):
                pass
        try:
            return Path.home() / ".dsh" / "identity-memory"
        except RuntimeError:
            return Path(".dsh") / "identity-memory"

    @staticmethod
    def _feiyu_source(configured: str, session: str) -> tuple[Path | None, str]:
        """feiyu 记忆根与会话；未安装且未配置时返回 ``None``（不建空源）。"""
        if configured:
            try:
                return Path(configured).expanduser(), session
            except (OSError, RuntimeError):
                pass
        try:
            home = Path.home()
            pointer = home / ".dsh" / "feiyu-memory-root.json"
            try:
                raw = json.loads(pointer.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                raw = None
            if isinstance(raw, dict):
                root = str(raw.get("root") or "").strip()
                if root:
                    try:
                        return Path(root).expanduser(), session
                    except (OSError, RuntimeError):
                        pass
            default = home / ".dsh" / "feiyu-memory"
            return (default if default.is_dir() else None), session
        except RuntimeError:
            return None, session

    def character_for(self, pet_slot: int | None = None) -> str:
        pets = getattr(self.host, "pets", None)
        window = None
        if pets is not None and pet_slot is not None:
            try:
                window = pets.window_for_slot(int(pet_slot))
            except Exception:
                window = None
        if window is None and pet_slot in (None, 0):
            window = getattr(self.host, "window", None)
        config = getattr(window, "config", None)
        if config is not None:
            try:
                return str(config.get("character") or "default")
            except Exception:
                pass
        return str(self._config_get("character", "default") or "default")

    def _character(self, pet_slot: int | None = None) -> str:
        return _safe_name(self.character_for(pet_slot))

    def store(self, pet_slot: int | None = None) -> MemoryStore:
        character = self._character(pet_slot)
        with self._store_lock:
            store = self._stores.get(character)
            if store is None:
                store = MemoryStore(
                    self.root,
                    character,
                    max_entries=int(self._config_get("ai_memory_max_entries", 500) or 500),
                )
                if not self._closed.is_set():
                    self._migrate(store)
                self._stores[character] = store
            return store

    def _migrate(self, store: MemoryStore) -> None:
        legacy = Path(getattr(self.host, "root", self.root)) / "feature-data" / "ai.chat" / "memory"
        paths = [legacy / "global.jsonl", legacy / f"{store.character}.jsonl"]
        marker = self.root / f"migration-ai-chat-{store.directory.name}.json"
        try:
            added = store.migrate_legacy(paths, marker=marker)
            if added:
                logger.info("memory migrated legacy entries: %d", added)
        except Exception:
            logger.warning("memory legacy migration failed", exc_info=True)

    # ---------------------------------------------------------------- 写入

    def append_message(
        self,
        text: str,
        *,
        role: str = "user",
        channel: str = "pet",
        conversation_id: str = "",
        sender: str = "",
        sender_id: str = "",
        is_owner: bool | None = None,
        external_id: str = "",
        ts: float | None = None,
        pet_slot: int | None = None,
    ) -> bool:
        if self._closed.is_set():
            return False
        body = redact(text)
        if not body:
            return False
        platform = channel if channel in {"pet", "dsh", "qq"} else "pet"
        owner = bool(role == "user") if is_owner is None else bool(is_owner)
        store = self.store(pet_slot)
        if self._closed.is_set():
            return False
        store.append_inbox(
            {
                "at": float(ts or time.time()),
                "platform": platform,
                "kind": "reply" if role == "assistant" else "message",
                "sender": sender or ("主人" if owner else "桌宠"),
                "sender_id": sender_id,
                "conversation_key": conversation_id,
                "text": body,
                "is_owner": owner,
                "is_self": role == "assistant",
                "direct": True,
                "external_id": external_id,
                "scope": platform,
            }
        )
        try:
            store.ingest()
        except OSError:
            logger.warning("memory message ingest failed")
            return False
        return True

    def remember(
        self,
        text: str,
        *,
        scope: str = "pet",
        source: str = "",
        kind: str = "",
        importance: int | None = None,
        pet_slot: int | None = None,
        pinned: bool = False,
    ) -> bool:
        if self._closed.is_set():
            return False
        body = redact(text)
        if not body:
            return False
        store = self.store(pet_slot)
        if self._closed.is_set():
            return False
        store.append_inbox(
            {
                "at": time.time(),
                "platform": scope if scope in {"pet", "dsh", "qq"} else "pet",
                "kind": kind or "explicit",
                "sender": "主人",
                "sender_id": "owner",
                "text": body,
                "is_owner": True,
                "is_self": False,
                "direct": True,
                "source": source or scope,
                "importance": 80 if importance is None else int(importance),
                "pinned": bool(pinned),
                "scope": scope if scope in {"pet", "dsh", "qq", "shared"} else "pet",
            }
        )
        try:
            store.ingest()
        except OSError:
            logger.warning("memory remember write failed")
            return False
        return True

    # ---------------------------------------------------------------- 读取

    def recall(
        self,
        query: str = "",
        *,
        scope: str = "pet",
        limit: int = 3,
        pet_slot: int | None = None,
    ) -> list[dict]:
        if self._closed.is_set():
            return []
        try:
            entries = self.store(pet_slot).recall(
                query,
                scope=scope,
                limit=max(1, min(8, int(limit))),
                share_channels=bool(self._config_get("ai_memory_share_channels", True)),
            )
        except Exception:
            logger.warning("memory recall failed", exc_info=True)
            return []
        return [item.as_dict() for item in entries]

    def render_prompt(
        self,
        scope: str = "pet",
        query: str = "",
        *,
        max_chars: int = 0,
        limit: int = 0,
        pet_slot: int | None = None,
    ) -> str:
        if self._closed.is_set():
            return ""
        budget = int(max_chars or _BUDGETS.get(scope, 2200))
        try:
            return self.store(pet_slot).render(
                scope,
                query=query,
                max_chars=budget,
                max_entries=limit,
                share_channels=bool(self._config_get("ai_memory_share_channels", True)),
            )
        except Exception:
            logger.warning("memory render failed", exc_info=True)
            return ""

    def stats(self, *, pet_slot: int | None = None) -> dict:
        try:
            return self.store(pet_slot).stats()
        except Exception:
            return {
                "entries": 0,
                "pinned": 0,
                "first_met": False,
                "clarity": {},
            }

    def entries(
        self,
        *,
        scope: str = "",
        limit: int = 0,
        include_superseded: bool = False,
        include_replies: bool = False,
        pet_slot: int | None = None,
    ) -> list[dict]:
        try:
            items = self.store(pet_slot).entries(
                scope=scope,
                limit=limit,
                include_superseded=include_superseded,
                include_replies=include_replies,
            )
        except Exception:
            logger.warning("memory entries failed", exc_info=True)
            return []
        return [item.as_dict() for item in items]

    def update_entry(
        self,
        entry_id: str,
        *,
        text: str | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
        scope: str | None = None,
        pet_slot: int | None = None,
    ) -> bool:
        if self._closed.is_set():
            return False
        try:
            return self.store(pet_slot).update_entry(
                entry_id,
                text=text,
                importance=importance,
                pinned=pinned,
                scope=scope,
            )
        except Exception:
            logger.warning("memory update failed", exc_info=True)
            return False

    def delete_entry(self, entry_id: str, *, pet_slot: int | None = None) -> bool:
        if self._closed.is_set():
            return False
        try:
            store = self.store(pet_slot)
            entry = store.find_entry(entry_id)
            if entry is None:
                return False
            if entry.origin:
                return store.mute_external(entry_id)
            return store.delete_entry(entry_id)
        except Exception:
            logger.warning("memory delete failed", exc_info=True)
            return False

    def restore_entry(self, entry_id: str, *, pet_slot: int | None = None) -> bool:
        if self._closed.is_set():
            return False
        try:
            return self.store(pet_slot).restore_entry(entry_id)
        except Exception:
            logger.warning("memory restore failed", exc_info=True)
            return False

    def tidy(self, *, pet_slot: int | None = None) -> dict:
        if self._closed.is_set():
            return {"merged": 0, "superseded": 0, "entries": 0}
        try:
            return self.store(pet_slot).tidy()
        except Exception:
            logger.warning("memory tidy failed", exc_info=True)
            return {"merged": 0, "superseded": 0, "entries": 0}

    def clear(self, scope: str = "", *, pet_slot: int | None = None) -> int:
        if self._closed.is_set():
            return 0
        try:
            return self.store(pet_slot).clear(scope)
        except OSError:
            return 0

    def export(self, *, pet_slot: int | None = None) -> str:
        try:
            return self.store(pet_slot).export()
        except OSError:
            return ""

    # ---------------------------------------------------------------- 外部记忆

    def external_status(self, *, pet_slot: int | None = None) -> dict:
        try:
            status = self.store(pet_slot).external_status()
        except Exception:
            status = {"sources": [], "muted": 0}
        status["enabled"] = bool(self._config_get("ai_memory_import_dsh", True))
        return status

    def sync_external(
        self, *, pet_slot: int | None = None, force: bool = False
    ) -> bool:
        """后台同步外部记忆；同一角色在上一轮结束前直接返回 False。"""
        if self._closed.is_set():
            return False
        store = self.store(pet_slot)
        return self._sync_store(store, force=force)

    def _sync_store(self, store: MemoryStore, *, force: bool = False) -> bool:
        character = store.character
        signature = self._source_signature()
        include_sources = signature.enabled or force
        reply_marker = store.directory / "migration-replies.json"
        tidy_marker = store.directory / "tidy-v2.json"
        need_replies = not reply_marker.is_file()
        need_tidy = not tidy_marker.is_file()
        if not include_sources and not need_replies and not need_tidy:
            return False
        with self._sync_lock:
            if self._closed.is_set() or character in self._sync_inflight:
                return False
            self._sync_inflight.add(character)
            try:
                self._executor.submit(
                    self._sync_worker, store, signature if include_sources else None,
                    need_replies, need_tidy,
                )
            except RuntimeError:
                self._sync_inflight.discard(character)
                return False
        return True

    def _source_signature(self) -> _Sources:
        return _Sources(
            enabled=bool(self._config_get("ai_memory_import_dsh", True)),
            identity_dir=str(self._config_get("ai_memory_identity_dir") or "").strip(),
            feiyu_root=str(self._config_get("ai_memory_feiyu_root") or "").strip(),
            session=str(self._config_get("ai_memory_feiyu_session") or "").strip()[:80] or "__default__",
        )

    def _sync_worker(
        self,
        store: MemoryStore,
        signature: _Sources | None,
        need_replies: bool,
        need_tidy: bool,
    ) -> None:
        result: dict = {
            "sources": [],
            "reply_marked": None,
            "tidy": None,
            "error": "",
        }
        root = Path(getattr(self.host, "root", self.root))
        try:
            if self._closed.is_set():
                return
            if signature is not None and signature == self._source_signature():
                identity_dir = self._identity_dir(signature.identity_dir)
                feiyu_root, feiyu_session = self._feiyu_source(signature.feiyu_root, signature.session)
                sources = read_external_sources(
                    root,
                    Path.home(),
                    identity_dir=identity_dir,
                    feiyu_root=feiyu_root,
                    feiyu_session=feiyu_session,
                )
                current_keys = {source.key for source in sources}
                for source in sources:
                    if self._closed.is_set():
                        return
                    if signature != self._source_signature():
                        break
                    try:
                        applied = store.apply_external(
                            source.key,
                            list(source.records),
                            status=source.status,
                            label=source.label,
                            path=source.path,
                            reason=source.reason,
                        )
                        result["sources"].append(
                            {
                                "key": source.key,
                                "status": source.status,
                                **applied,
                            }
                        )
                    except Exception:
                        logger.warning(
                            "memory external apply failed: %s",
                            source.key,
                            exc_info=True,
                        )
                # 切换 feiyu 会话后旧 key 的镜像不会再被任何同步命中；这里主动
                # 按「源已切换」清掉，否则旧会话的事实会永久留在提示词里。
                # feiyu_root 为 None（未安装/未配置）时不动，避免把"临时拔掉"
                # 误当成"删除"。
                if feiyu_root is not None and signature == self._source_signature():
                    for info in store.external_status().get("sources", []):
                        if self._closed.is_set():
                            return
                        if signature != self._source_signature():
                            break
                        key = str(info.get("key") or "")
                        if not key.startswith("feiyu:") or key in current_keys:
                            continue
                        try:
                            applied = store.apply_external(
                                key,
                                [],
                                status="ok",
                                label=str(info.get("label") or key),
                                path=str(info.get("path") or ""),
                                reason="源已切换",
                            )
                            result["sources"].append(
                                {"key": key, "status": "ok", **applied}
                            )
                        except Exception:
                            logger.warning(
                                "memory external prune failed: %s",
                                key,
                                exc_info=True,
                            )
            if need_replies and not self._closed.is_set():
                texts = assistant_texts(root, store.character)
                if not self._closed.is_set():
                    result["reply_marked"] = store.mark_replies(texts)
            if need_tidy and not self._closed.is_set():
                result["tidy"] = store.tidy()
        except Exception as exc:  # noqa: BLE001 - 同步失败不能影响聊天
            logger.warning("memory external sync failed: %s", type(exc).__name__)
            result["error"] = type(exc).__name__
        if not self._closed.is_set():
            self.external_sync_finished.emit(store.character, result)

    def _apply_external_result(self, character: str, result: object) -> None:
        """GUI 线程只写幂等标记与日志；卡写入已在工作线程完成。"""
        try:
            with self._store_lock:
                store = self._stores.get(str(character))
            if self._closed.is_set() or store is None or not isinstance(result, dict):
                return
            if result.get("reply_marked") is not None:
                self._write_marker(store.directory / "migration-replies.json")
            if isinstance(result.get("tidy"), dict):
                self._write_marker(store.directory / "tidy-v2.json")
            for source in result.get("sources") or []:
                if not isinstance(source, dict):
                    continue
                logger.info(
                    "memory external sync %s: status=%s added=%s updated=%s removed=%s",
                    source.get("key"),
                    source.get("status"),
                    source.get("added"),
                    source.get("updated"),
                    source.get("removed"),
                )
        finally:
            with self._sync_lock:
                self._sync_inflight.discard(str(character))

    @staticmethod
    def _write_marker(path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"at": time.time()}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
