# -*- coding: utf-8 -*-
"""技能目录：三个本地来源的扫描、摘要目录、启停持久，以及交给 Harness 的那一份声明。

口径来自 `docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.3（生态只做接口，不做商店）与
§15.6 #11（技能逐次授权 → 启用一次即可用正文）。这里**只有接口**：技能从本地目录扫描，
没有市场、没有下载、没有评分；所有内容都在用户自己的机器上，来源与版本用户自己看得见。

五条决定，每条都是这条能力容易走歪的方向：

* **三个来源分开记。** `bundled`（随包）/ `user`（用户自己装的）/ `workspace`（某个项目的）
  是三种很不一样的东西：随包的对每个人一样、用户装的是自己选的、项目里那份应该跟项目一起
  被审。只显示一个路径会把这三者抹平，所以每一行都带 `source_kind`。
* **目录是元数据，正文按需读。** 列 200 个技能不该把 200 份文档塞进上下文：一行只带
  name / description / 来源 / digest / version / 状态，正文由模型的 `skill.read` 去读。
* **技能不能给自己授权。** front matter 里除了 name/description/version 之外的键
  （`allowed-tools`、`permissions`、`approval` ……）**一律忽略并报出来**——被静默收下的键就是
  一次授权。这里产出的声明只有 `sources` 与 `disabled`，没有任何权限形状。
* **失败是行，不是沉默。** 读不出来的技能留在目录里（`status="unreadable"` + 原因），
  扫不动的目录也留下原因。静默跳过会让用户以为"我装的技能不见了"。
* **默认一个字节都不加。** 没有额外来源、也没有关掉的技能时 `declaration()` 返回 `None`，
  子进程环境与接线之前逐字节一致。
* **「导入」只搬本机字节。** 页面上的「导入本地技能」走 `import_skill`：把用户自己挑中的
  一份 `SKILL.md`（或含它的目录）复制进「你自己装的」那个来源。它不下载、不改 front
  matter、不覆盖已有目录——判据与扫描同一套（`_parse_front_matter` / `FILE_MAX_BYTES`），
  所以"能被导入"与"能被扫出来"是同一个条件。

`digest` 是**文件字节**的 sha256（`sha256:<hex>`），与 Rust 侧 `skills.rs` 同一个口径：
契约由 `tests/test_assistant_skill_catalog.py` 钉住，两侧读同一份 fixture 时给出同一个值。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from ..config_write_lock import ConfigWriteError, atomic_write_json, config_write_lock
from . import human_error

#: 三个来源的名字。与 Rust `pet_tools::skills::SkillSource` 逐字一致。
SOURCE_KINDS = ("bundled", "user", "workspace")

#: front matter 里**读**的三个键；其余一律进 `ignored_keys`（忽略并报告）。
CATALOG_KEYS = ("name", "description", "version")

#: 一行描述进目录的最长字符数（与 Rust 侧同值：目录是给人扫的，不是文档）。
DESCRIPTION_MAX_CHARS = 400

#: 一份技能文件不超过这个字节数（与 Rust 侧 `SKILL_FILE_MAX_BYTES` 同值）。
FILE_MAX_BYTES = 1024 * 1024

#: 一份目录最多显示多少条（与 Rust 侧 `SKILLS_MAX_ENTRIES` 同值）。
MAX_ENTRIES = 200

STORE_VERSION = 1


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _state_names(value) -> set[str]:
    if value is None:
        return set()
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError("expected a list of skill names")
    names = {name.strip() for name in value if name.strip()}
    for name in names:
        name.encode("utf-8")
    return names


@dataclass
class SkillRow:
    """目录里的一行。字段名与 Rust `SkillRow`（camelCase）一一对应。"""

    id: str
    name: str
    description: str = ""
    source_kind: str = ""
    source: str = ""
    digest: str = ""
    version: str = ""
    status: str = "ready"
    enabled: bool = True
    reason: str = ""
    disabled_reason: str = ""
    ignored_keys: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        payload = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "sourceKind": self.source_kind,
            "source": self.source,
            "digest": self.digest,
            "version": self.version,
            "status": self.status,
            "enabled": self.enabled,
            "ignoredKeys": list(self.ignored_keys),
        }
        if self.reason:
            payload["reason"] = self.reason
        if self.disabled_reason:
            payload["disabledReason"] = self.disabled_reason
        return payload


class SkillCatalog:
    """一份技能目录（三个来源 + 启停记录）。"""

    def __init__(self, store_path: Path, roots):
        self.store_path = Path(store_path)
        #: [(kind, path)] —— kind 必须在 SOURCE_KINDS 里；不认识的来源直接丢掉并记账。
        self._roots = []
        self._root_problems: list[str] = []
        for kind, path in roots:
            if kind not in SOURCE_KINDS:
                self._root_problems.append(
                    f"来源 {kind!r} 不认识（bundled / user / workspace）"
                )
                continue
            self._roots.append((kind, Path(path)))

    # -- 状态记录 ---------------------------------------------------------

    def _read_store(self) -> tuple[dict | None, str]:
        try:
            document = json.loads(
                self.store_path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant,
            )
            if not isinstance(document, dict):
                raise ValueError("expected an object")
            disabled = _state_names(document.get("disabled"))
            model_disabled = _state_names(document.get("modelDisabled")) & disabled
            version = document.get("version")
            if type(version) is not int or not 0 <= version < 2**64:
                version = STORE_VERSION
            return {"version": version, "disabled": sorted(disabled),
                    "modelDisabled": sorted(model_disabled)}, ""
        except FileNotFoundError:
            return {"version": STORE_VERSION, "disabled": [], "modelDisabled": []}, ""
        except OSError as error:
            reason = f"无法读取：{human_error.text(error)}"
        except (ValueError, RecursionError):
            reason = "文件损坏或格式不正确。"
        return None, f"技能启停记录（{self.store_path}）{reason} 启停状态未知，未覆盖原文件。"

    def disabled(self) -> list[str] | None:
        document, _ = self._read_store()
        return document["disabled"] if document is not None else None

    def roots(self) -> list[tuple[str, Path]]:
        """三个来源的位置。页面要显示"技能该放哪"，并且「打开技能目录」要开一个真目录。"""
        return list(self._roots)

    # -- 扫描 -------------------------------------------------------------

    def rows(self) -> list[SkillRow]:
        document, state_problem = self._read_store()
        disabled = document["disabled"] if document is not None else None
        rows: list[SkillRow] = []
        self._scan_problems = list(self._root_problems)
        if state_problem:
            self._scan_problems.append(state_problem)
        present = [(kind, path) for kind, path in self._roots if path.is_dir()]
        if self._roots and not present:
            self._scan_problems.append(
                "技能目录一个都不存在：看过的位置是 "
                + "、".join(str(path) for _, path in self._roots)
            )
        dropped = 0
        for kind, root in present:
            try:
                entries = sorted(root.iterdir(), key=lambda item: item.name.lower())
            except OSError as error:
                self._scan_problems.append(f"技能目录 {root}：{human_error.text(error)}")
                continue
            for entry in entries:
                path = None
                if entry.is_dir() and (entry / "SKILL.md").is_file():
                    path = entry / "SKILL.md"
                elif entry.is_file() and entry.suffix.lower() == ".md":
                    path = entry
                if path is None:
                    continue
                if len(rows) >= MAX_ENTRIES:
                    dropped += 1
                    continue
                rows.append(self._read_row(kind, root, entry.stem, path, disabled))
        if dropped:
            self._scan_problems.append(
                f"目录里还有 {dropped} 个技能没有显示（上限 {MAX_ENTRIES}）"
            )
        seen: dict[str, str] = {}
        unique: list[SkillRow] = []
        for row in rows:
            if row.status != "unreadable":
                if row.name in seen:
                    self._scan_problems.append(
                        f"有两个技能都叫 {row.name!r}：{seen[row.name]} 与 {row.source}"
                        " —— 只显示第一个，因为名字只能指向一份文档"
                    )
                    continue
                seen[row.name] = row.source
            unique.append(row)
        unique.sort(key=lambda row: (row.name, row.source))
        self._problems = self._scan_problems
        return unique

    def _read_row(
        self, kind: str, root: Path, stem: str, path: Path, disabled: list[str] | None
    ) -> SkillRow:
        try:
            source = path.relative_to(root.parent.parent).as_posix()
        except ValueError:
            source = path.as_posix()
        row_id = f"{kind}:{source}"
        try:
            size = path.stat().st_size
        except OSError as error:
            return SkillRow(
                id=row_id,
                name=stem,
                source_kind=kind,
                source=source,
                status="unreadable",
                enabled=False,
                reason=human_error.text(error, hint="这一份先跳过"),
            )
        if size > FILE_MAX_BYTES:
            return SkillRow(
                id=row_id,
                name=stem,
                source_kind=kind,
                source=source,
                status="unreadable",
                enabled=False,
                reason=f"文件 {size} 字节，超过单份技能 {FILE_MAX_BYTES} 字节的上限",
            )
        try:
            raw = path.read_bytes()
        except OSError as error:
            return SkillRow(
                id=row_id,
                name=stem,
                source_kind=kind,
                source=source,
                status="unreadable",
                enabled=False,
                reason=human_error.text(error, hint="这一份先跳过"),
            )
        parsed, reason = _parse_front_matter(raw.decode("utf-8", "replace"))
        if parsed is None:
            return SkillRow(
                id=row_id,
                name=stem,
                source_kind=kind,
                source=source,
                status="unreadable",
                enabled=False,
                reason=reason,
            )
        name, description, version, ignored = parsed
        off = disabled is not None and name in disabled
        return SkillRow(
            id=row_id,
            name=name,
            description=description,
            source_kind=kind,
            source=source,
            digest="sha256:" + hashlib.sha256(raw).hexdigest(),
            version=version,
            status="state_unknown" if disabled is None else "disabled" if off else "ready",
            enabled=disabled is not None and not off,
            disabled_reason="已关闭：你的启停记录里关掉了它" if off else "",
            ignored_keys=ignored,
        )

    def problems(self) -> list[str]:
        if not hasattr(self, "_problems"):
            self.rows()
        return list(getattr(self, "_problems", []))

    # -- 启停 -------------------------------------------------------------

    def set_enabled(self, name: str, enabled: bool) -> str | None:
        """改一行启停。返回 `None` 表示写成功，否则是一句人话的原因。"""
        rows = self.rows()
        if not any(row.name == name for row in rows):
            return f"目录里没有叫 {name!r} 的技能"
        try:
            with config_write_lock(self.store_path.parent, timeout=0):
                document, problem = self._read_store()
                if document is None:
                    return problem
                names = set(document["disabled"])
                model_disabled = set(document["modelDisabled"])
                model_disabled.discard(name)
                if enabled:
                    names.discard(name)
                else:
                    names.add(name)
                atomic_write_json(self.store_path, {
                    **document, "disabled": sorted(names), "modelDisabled": sorted(model_disabled),
                })
        except (OSError, ConfigWriteError) as error:
            return (f"无法保存技能启停记录（{self.store_path}）："
                    f"{human_error.text(error, hint='原状态未改，请稍后重试')}")
        return None

    # -- 声明 -------------------------------------------------------------

    def declaration(self, *, include_state_file=False, use_workspace_root=False) -> dict | None:
        """交给 Harness 的 `skills` 段；未知状态交由引擎读取原文件，不传空禁用表。"""
        disabled = self.disabled()
        sources = [
            {"kind": kind, "path": str(path)}
            for kind, path in self._roots
            if path.is_dir()
        ]
        if not (sources or use_workspace_root) and disabled == []:
            return None
        payload = {"sources": sources}
        if disabled is not None:
            payload["disabled"] = disabled
        if include_state_file or disabled is None:
            payload["stateFile"] = str(self.store_path)
        return payload


#: Windows 建不了（或建了也取不到）的目录名字符，导入时从技能名里剔掉。
_FORBIDDEN_FOLDER_CHARS = frozenset('<>:"/\\|?*')

#: Windows 的设备名：同名目录能建出来却读不了，所以导入时直接拒。
_RESERVED_FOLDER_NAMES = frozenset(
    ["con", "prn", "aux", "nul"]
    + [f"com{index}" for index in range(1, 10)]
    + [f"lpt{index}" for index in range(1, 10)]
)


def _safe_folder(name: str) -> str:
    """把技能名变成一个能当目录名的串；一个字都留不下时返回空串。"""
    kept = "".join(
        char
        for char in str(name)
        if char not in _FORBIDDEN_FOLDER_CHARS and ord(char) >= 0x20
    )
    return kept.strip().strip(".").strip()[:64]


def import_skill(source, user_root) -> tuple[Path | None, str]:
    """把一份本地技能复制进「你自己装的」目录。

    返回 `(新技能 SKILL.md 的路径, "")` 或 `(None, 一句原因)`。

    三条都与扫描同一套判据：正文必须是有 `name`/`description` front matter 的 Markdown、
    不超过 `FILE_MAX_BYTES`；名字落成目录后不许覆盖已有的那一份（覆盖等于替用户丢掉他
    改过的正文，而"再导入一次"完全可以是另起的名字）。
    """
    path = Path(source)
    if path.is_dir():
        candidate = path / "SKILL.md"
        if not candidate.is_file():
            return None, (
                f"{path} 里没有 SKILL.md：一份技能要么是含 SKILL.md 的目录，要么是一个 .md 文件"
            )
        path = candidate
    elif not path.is_file():
        return None, f"{path} 不是一个文件，也不是一个目录"
    elif path.suffix.lower() != ".md":
        return None, f"{path.name} 不是 .md 文件：技能正文是 Markdown"
    try:
        raw = path.read_bytes()
    except OSError as error:
        return None, human_error.text(error, hint="换一份再试")
    if len(raw) > FILE_MAX_BYTES:
        return None, (
            f"文件 {len(raw)} 字节，超过单份技能 {FILE_MAX_BYTES} 字节的上限"
        )
    parsed, reason = _parse_front_matter(raw.decode("utf-8", "replace"))
    if parsed is None:
        return None, f"这份技能读不懂：{reason}"
    name = parsed[0]
    folder = _safe_folder(name)
    if not folder:
        return None, f"技能名 {name!r} 里没有能当目录名的字符"
    if folder.lower() in _RESERVED_FOLDER_NAMES:
        return None, f"技能名 {name!r} 是系统保留名字，换一个再导入"
    target = Path(user_root) / folder
    if target.exists():
        return None, (
            f"已经有一个叫 {folder!r} 的技能目录（{target}）：先删掉它，或者改个名字再导入"
        )
    try:
        target.mkdir(parents=True)
        (target / "SKILL.md").write_bytes(raw)
    except OSError as error:
        # 写不进去就把这一层空目录收回：留一个没有 SKILL.md 的目录，扫描侧会静默跳过它，
        # 用户只会觉得"导入失败了，可磁盘上怎么多了个文件夹"。
        try:
            target.rmdir()
        except OSError:
            pass
        return None, human_error.text(error, hint="看看目标目录还在不在")
    return target / "SKILL.md", ""


def _parse_front_matter(text: str):
    """解析 `SKILL.md` 的 front matter；与 Rust `parse_skill` 同一套规则。

    返回 `((name, description, version, ignored_keys), "")` 或 `(None, 原因)`。
    刻意扁平而严格：不猜 YAML、不嵌套；读不懂就说读不懂——元数据靠猜的技能，没人能按名字关掉它。
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "没有 front matter：SKILL.md 要以 `---` 开头，写 name 与 description，再以 `---` 结束"
    fields: dict[str, str] = {}
    ignored: list[str] = []
    closed = False
    for index, line in enumerate(lines[1:], start=2):
        stripped = line.strip()
        if stripped == "---":
            closed = True
            break
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            return None, f"front matter 第 {index} 行不是 `key: value`"
        key, value = stripped.split(":", 1)
        key = key.strip().lower()
        value = _unquote(value.strip())
        if key in CATALOG_KEYS:
            fields[key] = value
        elif key not in ignored:
            ignored.append(key)
    if not closed:
        return None, "front matter 没有结束：需要第二行 `---`"
    name = fields.get("name", "").strip()
    if not name:
        return None, "front matter 里没有 `name`，这份技能没有可用的名字"
    description = fields.get("description", "").strip()
    if not description:
        return None, f"front matter 里没有 `description`：没有它，{name!r} 这一行什么也没告诉人"
    if len(description) > DESCRIPTION_MAX_CHARS:
        description = description[:DESCRIPTION_MAX_CHARS]
    return (name, description, fields.get("version", "").strip(), sorted(ignored)), ""


def _unquote(value: str) -> str:
    for quote in ('"', "'"):
        if len(value) >= 2 and value.startswith(quote) and value.endswith(quote):
            return value[1:-1]
    return value


def root_paths(package_root: Path, user_root: Path, workspace: Path | None) -> list:
    """三个来源的候选位置（不判断存在与否，`SkillCatalog` 自己会看）。"""
    roots = [("bundled", Path(package_root)), ("user", Path(user_root))]
    if workspace is not None:
        roots.append(("workspace", Path(workspace) / ".agents" / "skills"))
    return roots


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


class SkillsPage:
    """技能页：一行一个技能，来源 / 版本 / 状态 / 失败原因都写在同一行。

    刻意是一个**纯呈现对象**（`visible_rows()` / `describe()`）+ 一层薄 Qt 控件：判据住在
    `SkillCatalog` 里，页面只搬字段。`tests/test_assistant_skill_catalog.py` 直接测这两条缝，
    不需要窗口系统。
    """

    def __init__(self, catalog: SkillCatalog, parent=None):
        self.catalog = catalog
        self.parent = parent
        self.widget = None

    def visible_rows(self) -> list[SkillRow]:
        return self.catalog.rows()

    def describe(self, row: SkillRow) -> str:
        """一行的完整说明：来源 · 版本 · 状态 · digest，加上为什么不能用。"""
        parts = [f"{row.name}（{row.source_kind}）", row.description or "没有描述"]
        parts.append(f"状态：{_status_text(row.status)}")
        if row.version:
            parts.append(f"版本：{row.version}")
        if row.digest:
            parts.append(f"摘要：{row.digest}")
        if row.reason:
            parts.append(f"原因：{row.reason}")
        if row.disabled_reason:
            parts.append(row.disabled_reason)
        if row.ignored_keys:
            parts.append(
                "这些 front matter 键被忽略了（技能不能给自己授权）："
                + "、".join(row.ignored_keys)
            )
        return " · ".join(parts)

    def set_enabled(self, name: str, enabled: bool) -> str | None:
        return self.catalog.set_enabled(name, enabled)


def _status_text(status: str) -> str:
    return {
        "ready": "可用",
        "disabled": "已关闭",
        "unreadable": "不可读",
        "state_unknown": "启停状态未知",
    }.get(status, status)



def user_skill_trash_target(root: Path, row: SkillRow) -> Path:
    if row.source_kind != "user":
        raise ValueError("只能删除自己安装的技能")
    root = root.resolve(strict=True)
    source = Path(row.source)
    candidate = source if source.is_absolute() else root.parent.parent / source
    resolved = candidate.resolve(strict=True)
    if candidate != resolved or not resolved.is_relative_to(root):
        raise ValueError("技能路径已变化，请重新扫描")
    relative = resolved.relative_to(root)
    if len(relative.parts) == 1 and resolved.suffix.lower() == ".md":
        return resolved
    if len(relative.parts) == 2 and resolved.name == "SKILL.md":
        return resolved.parent
    raise ValueError("找不到这个技能的安装位置")
