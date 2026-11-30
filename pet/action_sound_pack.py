# -*- coding: utf-8 -*-
"""动作音效包的**导入**（issue #344b）。

**导入落在哪一层**：用户自定义覆盖层 ``<配置目录>/sounds/actions/``——三层素材里
优先级最高的那一层（``pet/action_sound.py`` 模块头 §一）。这样"导入一个音效包"
不需要重打角色包、不需要重装分件、也不需要重启：运行时索引自带
``INDEX_TTL_S = 5s`` 的保鲜期，导入后最多 5 秒自己发现。**不往角色包里写**：那是
分包安装（``pack_download``）的地盘，两套写入者同写一棵树迟早对不上账。

**包长什么样**：与运行时已经读的那份 ``manifest.json`` **同一个格式**（``schema``
+ ``mappings``），不新增第二套包格式，导入也只写这两个键。历史文件里可能还带着一个
可选的 ``pack`` 块（``{"id": ..., "version": ...}``）——那是上一版为了"核对来源版本"
加的，本版**既不再写也不再读**：它在旧文件里就是一个**未知顶层键**，
``action_sound._load_manifest`` 只校验 ``schema`` 与 ``mappings``，多一个键既不降级、
也不需要迁移（不认就不认，不拿目录名/mtime 编一个版本来显示）。

**只收 ``.wav``**（结论与理由见契约 §二/§八）：mp3/ogg 这类压缩源要走 QAudioDecoder
转码链 + 一份转码缓存目录，而"音效一响就常驻约 40MB ffmpeg 后端"是本仓既有的实测
教训。所以这里对每一个文件都**明说**它属于哪一类（导入 / 拒绝 / 忽略），拒绝原因
带文件名、实际后缀与判据——**没有静默跳过这一档**。

**导入不删不改**：只复制文件、只合并映射。用户手写的映射逐字保留；同名文件被重导
时内容被覆盖（那是导入的本意），并在结果里点明"替换了哪几段"；**不删除任何文件**
（旧文件留在原地，仍然可播放，仍然出现在运行时索引里）。
"""
from __future__ import annotations

import json
import logging
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from .action_sound import (
    AUDIO_SUFFIX,
    MANIFEST_NAME,
    OVERRIDE_SUBDIR,
    SCHEMA,
    UNSUPPORTED_AUDIO_SUFFIXES,
    _safe_rel,
)

log = logging.getLogger("pet.action_sound_pack")

#: 单文件上限（与分包安装 ``pack_download.MAX_SOUND_BYTES`` 同一档：随包下发的
#: 音效有多大，用户自己导入的就允许有多大——两处口径不同会让"同一个包手动导入
#: 装不上、走下载却能装"）
MAX_SOUND_BYTES = 32 * 1024 * 1024
#: 单包段数上限（同 ``pack_download.MAX_SOUND_COUNT``）：106 段 ≈ 22ms 的整扫是既有
#: 实测，1024 段仍是"设置页开一次扫得起"的量级
MAX_SOUND_COUNT = 1024

#: ``zipfile`` 里只写文件条目；目录条目（结尾是 ``/``）跳过
_ZIP_DIR_MARK = "/"
#: WAV 容器魔数（前 12 字节）：``RIFF....WAVE``
_RIFF_MAGIC = b"RIFF"
_WAVE_MAGIC = b"WAVE"


# --------------------------------------------------------------------- 结果面
@dataclass(frozen=True)
class ImportedSound:
    """一段被装进去的音效。"""

    clip: str
    #: ``sounds/actions/`` 下的相对路径（posix 写法，与 manifest 的写法一致）
    rel: str
    #: ``manifest`` = 包里的显式映射，``same-name`` = 按文件名兜底
    origin: str
    bytes: int = 0


@dataclass(frozen=True)
class RejectedFile:
    """一条**没装**的素材：说清是哪个文件、为什么（用户要能自己修）。"""

    name: str
    reason: str


@dataclass(frozen=True)
class ImportResult:
    """一次导入的完整结论（可核对：段名 / 来源 / 拒绝 / 忽略）。"""

    source: Path
    target_dir: Path
    imported: tuple[ImportedSound, ...] = ()
    #: 内容被这次导入覆盖掉的段名（同名重导 = 替换，不是静默改内容）
    replaced: tuple[str, ...] = ()
    rejected: tuple[RejectedFile, ...] = ()
    #: 被看见但不当素材的文件（README/封面图/别的 json）：可以是噪音，但不许是黑箱
    ignored: tuple[str, ...] = ()
    #: 真的写盘了吗（``dry_run`` 恒 False）
    written: bool = False
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        """装进去至少一段、且没有不合格的条目。"""
        return bool(self.imported) and not self.rejected

    def report(self) -> str:
        """人话版结果（设置页直接显示；也可原样贴进报告）。"""
        head = "动作音效包导入（试算，未写盘）" if self.dry_run else "动作音效包导入"
        lines = [
            head,
            f"来源：{self.source}",
            f"目标目录：{self.target_dir}",
            f"结果：{'已写入' if self.written else '未写入'} {len(self.imported)} 段"
            f"（替换 {len(self.replaced)}）"
            f"；拒绝 {len(self.rejected)} 条；忽略 {len(self.ignored)} 个非音频文件",
        ]
        if self.imported:
            lines.append("段名\t来源\t文件")
            for item in self.imported:
                lines.append(
                    f"{item.clip}\t{_custom_layer_label(item.origin)}\t{item.rel}")
        for item in self.rejected:
            lines.append(f"拒绝：{item.name}\t{item.reason}")
        for name in self.ignored:
            lines.append(f"忽略：{name}")
        return "\n".join(lines)


def _custom_layer_label(origin: str) -> str:
    """自定义层的来源名（``manifest`` = 显式映射，其余 = 同名兜底）。"""
    return "自定义覆盖·显式映射" if origin == "manifest" else "自定义覆盖·同名"


# ------------------------------------------------------------------- 导入
@dataclass
class _Candidate:
    """/扫描阶段的中间态：一个通过了文件级校验的 wav。"""

    rel: str
    path: Path
    size: int
    clip: str = ""
    origin: str = "same-name"


def _wav_problem(path: Path, size: int) -> str | None:
    """文件级校验：只回一句"为什么不行"，通过回 None。"""
    if size > MAX_SOUND_BYTES:
        return (f"文件过大：{size} 字节 > 上限 {MAX_SOUND_BYTES} 字节"
                f"（{MAX_SOUND_BYTES // (1024 * 1024)} MiB）")
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
    except OSError as exc:
        return f"读不开：{exc}"
    if len(head) < 12 or head[:4] != _RIFF_MAGIC or head[8:12] != _WAVE_MAGIC:
        # 最常见的一种：把 mp3/ogg 改后缀成 .wav 想蒙过去
        return (f"不是可播放的 wav（文件头不是 RIFF/WAVE）：{path.name}"
                "（改后缀的 mp3/ogg 会落在这里）")
    return None


def _collect_files(root: Path) -> list[tuple[str, Path]]:
    """包内全部文件（``rel`` 用 posix 写法；排序保证结果可复现）。"""
    out: list[tuple[str, Path]] = []
    for child in sorted(root.rglob("*")):
        if not child.is_file():
            continue
        try:
            rel = child.relative_to(root).as_posix()
        except ValueError:
            continue
        out.append((rel, child))
    return out


def _lookup(candidates: dict[str, _Candidate], rel: str) -> _Candidate | None:
    """按 manifest 的 rel 找候选：先逐字，再按大小写（Windows 上 ``.WAV`` 同义）。"""
    hit = candidates.get(rel)
    if hit is not None:
        return hit
    folded = rel.casefold()
    for key, item in candidates.items():
        if key.casefold() == folded:
            return item
    return None


@contextmanager
def _staged_source(source: Path) -> Iterator[Path]:
    """把"目录或 zip"统一成一个只读目录（zip 走临时目录，退出即清理）。

    zip 的条目**自己逐个**校验（不用 ``extractall``）：``../逃出去.wav`` 这类条目
    必须留下一条可读的拒绝原因（见 :func:`_reject_zip_entries`），而不是被标准库
    悄悄改名成包内文件。
    """
    if source.is_dir():
        yield source
        return
    if not (source.is_file() and source.suffix.lower() == ".zip"):
        yield source            # 交给调用方按"来源不合格"拒绝
        return
    with tempfile.TemporaryDirectory(prefix="dsh-sound-pack-") as tmp:
        stage = Path(tmp)
        with zipfile.ZipFile(source) as zf:
            for info in zf.infolist():
                name = info.filename
                if name.endswith(_ZIP_DIR_MARK) or info.is_dir():
                    continue
                safe = _safe_rel(name)
                if safe is None:
                    continue            # 越界条目：原因已由 _reject_zip_entries 记下
                dest = stage / safe
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as handle, dest.open("wb") as out:
                    out.write(handle.read())
        yield stage


def _reject_zip_entries(source: Path) -> list[RejectedFile]:
    """zip 里的越界条目（绝对路径 / ``..``）：逐个点名，绝不写到包外。"""
    out: list[RejectedFile] = []
    try:
        with zipfile.ZipFile(source) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.filename.endswith(_ZIP_DIR_MARK):
                    continue
                if _safe_rel(info.filename) is None:
                    out.append(RejectedFile(
                        info.filename,
                        "路径越界：zip 条目是绝对路径或含 .. （不许写到包外）"))
    except (OSError, zipfile.BadZipFile) as exc:
        out.append(RejectedFile(str(source), f"zip 读不开: {exc}"))
    return out


def _scan_manifest(root: Path, candidates: dict[str, _Candidate],
                   rejected: list[RejectedFile]) -> dict[str, str]:
    """读包里的 ``manifest.json``，回 ``{段名: rel}``（坏条目进 ``rejected``）。"""
    path = root / MANIFEST_NAME
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        rejected.append(RejectedFile(MANIFEST_NAME, f"读不开（按文件名兜底）: {exc}"))
        return {}
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        rejected.append(RejectedFile(
            MANIFEST_NAME, f"结构不符：要求 schema={SCHEMA}（按文件名兜底）"))
        return {}
    raw = doc.get("mappings")
    if not isinstance(raw, dict):
        rejected.append(RejectedFile(MANIFEST_NAME, "缺 mappings 对象（按文件名兜底）"))
        return {}
    out: dict[str, str] = {}
    for clip, rel in raw.items():
        name = str(clip or "").strip()
        safe = _safe_rel(rel)
        if not name or safe is None:
            rejected.append(RejectedFile(
                f"{MANIFEST_NAME}: {clip!r}",
                f"路径越界或段名为空：{rel!r}（不许绝对路径/上跳）"))
            continue
        if not safe.lower().endswith(AUDIO_SUFFIX):
            rejected.append(RejectedFile(
                f"{MANIFEST_NAME}: {clip!r}",
                f"只收 {AUDIO_SUFFIX}：这一条指向 {safe}"))
            continue
        target = _lookup(candidates, safe)
        if target is None:
            rejected.append(RejectedFile(
                f"{MANIFEST_NAME}: {clip!r}",
                f"包里没有可用的 {safe}（要么不存在，要么它自己没通过校验）"))
            continue
        if name in out:
            rejected.append(RejectedFile(
                f"{MANIFEST_NAME}: {clip!r}", f"段名重复：{name} 已在清单里出现过"))
            continue
        out[name] = target.rel
    return out


def _read_existing_manifest(target: Path) -> tuple[dict | None, str | None]:
    """读目标 manifest：``(文档, 拒绝原因)``。读不开就**不许覆盖**（用户映射会丢）。"""
    path = target / MANIFEST_NAME
    if not path.is_file():
        return {"schema": SCHEMA, "mappings": {}}, None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"已有 {MANIFEST_NAME} 读不开，拒绝覆盖（会丢掉你手写的段名映射）: {exc}"
    if not isinstance(doc, dict):
        return None, f"已有 {MANIFEST_NAME} 不是对象，拒绝覆盖"
    mappings = doc.get("mappings")
    if not isinstance(mappings, dict):
        return None, f"已有 {MANIFEST_NAME} 缺 mappings 对象，拒绝覆盖"
    return doc, None


def _write_manifest(target: Path, mappings: dict[str, str]) -> None:
    """写用户那份清单：只有 ``schema`` + ``mappings``（运行时读的就是这两个键）。"""
    doc: dict = {"schema": SCHEMA, "mappings": dict(sorted(mappings.items()))}
    target.mkdir(parents=True, exist_ok=True)
    path = target / MANIFEST_NAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _plan_import(
    root: Path,
    rejected: list[RejectedFile],
    ignored: list[str],
) -> list[_Candidate]:
    """扫描 + 定段名归属（不写盘）：返回要装的段（按段名排序）。"""
    candidates: list[_Candidate] = []
    for rel, path in _collect_files(root):
        if rel == MANIFEST_NAME:
            continue                     # 包自己的清单，单独解析
        suffix = path.suffix.lower()
        if suffix in UNSUPPORTED_AUDIO_SUFFIXES:
            rejected.append(RejectedFile(
                rel,
                f"只收 {AUDIO_SUFFIX}：{rel} 是 {suffix}"
                "（压缩音频要转码链与缓存目录，本版不做；请先转成 wav）"))
            continue
        if suffix != AUDIO_SUFFIX:
            ignored.append(rel)
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            rejected.append(RejectedFile(rel, f"读不开：{exc}"))
            continue
        problem = _wav_problem(path, size)
        if problem is not None:
            rejected.append(RejectedFile(rel, problem))
            continue
        candidates.append(_Candidate(rel=rel, path=path, size=size))

    by_rel = {item.rel: item for item in candidates}
    mappings = _scan_manifest(root, by_rel, rejected)

    # 段名归属：manifest 显式映射优先，其余按文件名兜底（与运行时同一规则）
    imported: list[_Candidate] = []
    owner: dict[str, str] = {}
    for clip in sorted(mappings):
        item = by_rel[mappings[clip]]
        item.clip = clip
        item.origin = "manifest"
        owner[clip] = item.rel
        imported.append(item)
    for item in candidates:
        if item.origin == "manifest":
            continue
        clip = Path(item.rel).stem.strip()
        if not clip:
            rejected.append(RejectedFile(item.rel, "段名为空：文件名去后缀之后什么都没有"))
            continue
        if clip in owner:
            rejected.append(RejectedFile(
                item.rel, f"段名重复：{clip} 已被 {owner[clip]} 占用（先到先得）"))
            continue
        item.clip = clip
        item.origin = "same-name"
        owner[clip] = item.rel
        imported.append(item)

    if len(imported) > MAX_SOUND_COUNT:
        overflow = imported[MAX_SOUND_COUNT:]
        del imported[MAX_SOUND_COUNT:]
        for item in overflow:
            rejected.append(RejectedFile(
                item.rel, f"超过段数上限 {MAX_SOUND_COUNT}：这一段没有导入"))

    imported.sort(key=lambda item: item.clip)
    return imported


def import_sound_pack(
    source: Path | str,
    data_dir: Path | str,
    *,
    dry_run: bool = False,
) -> ImportResult:
    """把一个音效包（目录或 zip）装进用户自定义层。

    判据全在返回值里：``imported``（装了什么）/ ``replaced``（覆盖了哪几段）/
    ``rejected``（哪一条不合格、为什么）/ ``ignored``（看见了但不当素材）。
    **没有静默跳过**；一段都装不上时一个字节都不写。

    整段"扫描 → 决策 → 写盘"都在 staging 作用域内完成：zip 的来源是临时目录，
    出了作用域就没了——复制必须在此之前做完（否则报 FileNotFoundError，实机
    第一次跑就是这个坑）。
    """
    src = Path(source)
    data = Path(data_dir)
    target = data.joinpath(*OVERRIDE_SUBDIR)
    rejected: list[RejectedFile] = []
    ignored: list[str] = []

    if not (src.is_dir() or (src.is_file() and src.suffix.lower() == ".zip")):
        return ImportResult(
            source=src, target_dir=target, dry_run=dry_run,
            rejected=(RejectedFile(str(src), "来源不合格：请选一个目录或一个 .zip 音效包"),))

    if src.is_file():
        rejected.extend(_reject_zip_entries(src))

    with _staged_source(src) as root:
        imported = _plan_import(root, rejected, ignored)
        would_replace = tuple(
            item.clip for item in imported if (target / item.rel).is_file())
        result_imported = tuple(
            ImportedSound(clip=item.clip, rel=item.rel, origin=item.origin,
                          bytes=item.size)
            for item in imported)

        if not imported:
            return ImportResult(
                source=src, target_dir=target, imported=(),
                rejected=tuple(rejected), ignored=tuple(ignored), dry_run=dry_run)

        existing, manifest_problem = _read_existing_manifest(target)
        if manifest_problem is not None:
            rejected.append(RejectedFile(MANIFEST_NAME, manifest_problem))
            return ImportResult(
                source=src, target_dir=target, imported=(),
                rejected=tuple(rejected), ignored=tuple(ignored), dry_run=dry_run)

        if dry_run:
            return ImportResult(
                source=src, target_dir=target,
                imported=result_imported, replaced=would_replace,
                rejected=tuple(rejected), ignored=tuple(ignored),
                written=False, dry_run=True)

        target.mkdir(parents=True, exist_ok=True)
        for item in imported:
            dest = target / item.rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(item.path.read_bytes())

    merged = dict(existing.get("mappings") or {})
    for item in imported:
        merged[item.clip] = item.rel
    _write_manifest(target, merged)

    return ImportResult(
        source=src, target_dir=target, imported=result_imported,
        replaced=would_replace, rejected=tuple(rejected), ignored=tuple(ignored),
        written=True, dry_run=False)


def iter_audio_files(directory: Path | str) -> Iterable[Path]:
    """目录里可试听的 wav（设置页试听列表用；与导入同一把后缀尺）。"""
    base = Path(directory)
    if not base.is_dir():
        return ()
    return tuple(sorted(p for p in base.iterdir()
                        if p.is_file() and p.suffix.lower() == AUDIO_SUFFIX))


__all__ = [
    "ImportResult", "ImportedSound", "RejectedFile",
    "MAX_SOUND_BYTES", "MAX_SOUND_COUNT",
    "import_sound_pack", "iter_audio_files",
]
