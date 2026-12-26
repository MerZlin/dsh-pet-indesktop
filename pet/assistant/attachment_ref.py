# -*- coding: utf-8 -*-
"""B1a 附件**有界引用合同**：一条消息发过哪些文件、那些文件现在还是不是原来那份。

**要解决的问题**：发送之后，附件只剩一个文件名（拼在 `display_text` 里）。用户点
「重试」是想重做同一件事，可今天重试只重发文字——附件静默消失；反过来，如果哪天
"顺手"改成按路径重读，用户重试就会**静默拿到一份已经变了的输入**。两种都不是他要的。

本模块给出唯一的口径：**引用 + 内容指纹**。

- `AttachmentRef`：显示名 / 类型 / 内容 sha256 / 源文件路径 / 快照路径 / 是否临时物化 / 大小；
- `digest_of`：分块流式算指纹，内存占用恒定；超过 `limit` 只算前 `limit` 字节，并把
  **总大小**混进指纹（增长/缩短一定看得出来；同尺寸的尾部改动看不出来——见下）；
- `resolve`：`OK_ORIGINAL` / `CHANGED` / `MISSING` / `UNVERIFIABLE` 四选一 + 一句人话原因；
  `verify_all` 是它的一次批读（哪些能挂回去 + 哪几个为什么不行）；

为什么有第四个结论：本功能之前落下的旧记录形状是 `{name, path}`，**没有指纹**。
文件在也不能说"还是原来那份"——那正是静默换输入的入口。所以旧记录一律
`UNVERIFIABLE`（重试侧按不可验证处理），绝不补算一个"当前指纹"把它洗白。

**D4.5-A11 起再记四件事**（源文件与 staged 副本是**两份**事实，不许互相冒充）：

- `staged_path` / `staged_digest` / `staged_size` / `staged_root`：这一轮真的复制进
  工作区的那一份（相对路径、它自己的指纹与大小、复制时的工作区根）。副本这份以前只活在
  内存里，回合结束就丢，于是"模型到底收到了哪一份"事后不可查；
- `mime` + `mime_source`：**有来源标签**。图片按**魔数**判（`magic`），其余按后缀推
  （`suffix`），推不出来就是空 = 未知；旧记录没有这两个键 → 空，不补算；
- `file_id`：由「名字 + 源 digest」算出的稳定引用（`attachment:<24 hex>`），读数的人
  不必依赖会漂移的绝对路径。同一个名字 + 同一份字节，换机器/换目录都是同一 id。
- 旧记录（没有这些键）读出**一律未知**：这些字段一律空/0，绝不拿当前磁盘状态补一个值
  把旧记录洗白——与 `legacy`/`UNVERIFIABLE` 是同一条纪律。

**纯逻辑**：不碰 Qt、不弹窗、不写盘、不联网、不开线程。`resolve` 只读文件内容。

**上限口径**（`ATTACHMENT_DIGEST_LIMIT_BYTES = 20 MiB`）：与附件链既有的单文件上限
同一量级（图片 10MB / Word 20MB / 文本 20 万字符），所以正常附件永远走全量指纹；
只有人为塞进来的超大文件才会变成 `partial-<总大小>-<hex>`。这条策略的代价写在
`digest_of` 的 docstring 里，不藏着。
"""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path

from ..attachment_mime import guess_mime

# ---------------------------------------------------------------- 附件类型
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_DOCX = "docx"
KIND_OTHER = "other"
KINDS = (KIND_TEXT, KIND_IMAGE, KIND_DOCX, KIND_OTHER)

# ---------------------------------------------------------------- 判定结论
#: 源文件（或快照）在，且内容指纹一致：可以放心用原文件重试。
OK_ORIGINAL = "ok_original"
#: 文件在，但内容已经不是发出去的那份了（绝不静默使用）。
CHANGED = "changed"
#: 文件不在 / 读不了 / 快照已被清扫。
MISSING = "missing"
#: 旧记录没有指纹，无法判断（只可能来自兼容读取的 `{name, path}` 形状）。
UNVERIFIABLE = "unverifiable"
STATUSES = (OK_ORIGINAL, CHANGED, MISSING, UNVERIFIABLE)

#: 单份附件算指纹的上限。与附件链既有的单文件上限同量级（见模块 docstring）。
ATTACHMENT_DIGEST_LIMIT_BYTES = 20 * 1024 * 1024
#: 分块大小：20MiB 的文件也只占这一块内存。
DIGEST_CHUNK_BYTES = 1024 * 1024

#: 超上限指纹的前缀：`partial-<总大小>-<sha256 前 N 字节>`。
_PARTIAL_PREFIX = "partial-"

#: 图片魔数 → mime。**与 `pet-harness` 的 `sniff_image_mime` 同一组签名**：真正发上
#: 线路的 mime 由 Rust 按同一组字节决定，这里只是把同一件事记进账本，不参与线路决策。
_IMAGE_MAGIC = (
    (bytes([0x89]) + b"PNG" + bytes([0x0D, 0x0A, 0x1A, 0x0A]), "image/png"),
    (bytes([0xFF, 0xD8, 0xFF]), "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

#: 兼容旧形状时的后缀表兜底（`pet.chat.attachments` 不可导入时才会用到，
#: 例如不打包 chat 的精简构建；正常路径永远走托盘的同一张表）。
_FALLBACK_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".json", ".csv", ".py", ".log", ".yaml", ".yml", ".xml",
})
_FALLBACK_DOCX_EXTENSIONS = frozenset({".docx"})


def _extension_tables() -> tuple[frozenset, frozenset]:
    """托盘的同一张扩展名表（单一口径）；拿不到才用本模块的兜底副本。"""
    try:
        from ..chat import attachments as chat_attachments
    except Exception:  # noqa: BLE001 - 精简构建里可能没有 chat 包
        return _FALLBACK_TEXT_EXTENSIONS, _FALLBACK_DOCX_EXTENSIONS
    return (
        frozenset(chat_attachments.TEXT_EXTENSIONS),
        frozenset(chat_attachments.DOCX_EXTENSIONS),
    )


def _as_path(source) -> Path | None:
    """`classify` 的入参归一：AttachmentRef / 路径 / 纯文件名都收，空值给 None。"""
    if isinstance(source, AttachmentRef):
        text = source.name or source.path or source.stored_path
    elif isinstance(source, (str, Path)):
        text = source
    else:
        text = getattr(source, "name", "") or ""
    text = str(text or "").strip()
    return Path(text) if text else None


def classify(source) -> str:
    """→ `text` / `image` / `docx` / `other`（判定口径与附件托盘完全一致）。"""
    path = _as_path(source)
    if path is None:
        return KIND_OTHER
    if (mimetypes.guess_type(path.name)[0] or "").startswith("image/"):
        return KIND_IMAGE
    text_ext, docx_ext = _extension_tables()
    suffix = path.suffix.lower()
    if suffix in docx_ext:
        return KIND_DOCX
    if suffix in text_ext:
        return KIND_TEXT
    return KIND_OTHER


# ---------------------------------------------------------------- 内容指纹
def digest_of(path, *, limit: int = ATTACHMENT_DIGEST_LIMIT_BYTES) -> str:
    """→ 内容指纹（小写十六进制 sha256）。算不出来（不存在/是目录/读不了）返回空串。

    **分块流式计算**：一次性读整份文件会把 20MB 摆进内存，也会让 GUI 线程在最坏
    情况下多停几十毫秒；这里每块 `DIGEST_CHUNK_BYTES`，内存占用与文件大小无关。

    **超过 `limit` 的策略**：只把前 `limit` 字节喂给 sha256，返回值变成
    ``partial-<总字节数>-<hex>``。总大小混进指纹，所以"文件变长/变短"一定看得出来；
    代价是 **同尺寸、只有 `limit` 之后的内容不同** 时看不出变化。附件托盘自己的
    上限（图片 10MB / Word 20MB / 文本 20 万字符）都在 `limit` 之内，正常使用
    永远拿到全量指纹。
    """
    if path is None:
        return ""
    text = str(path or "")
    if not text:
        return ""
    try:
        target = Path(text)
    except (OSError, ValueError):
        return ""
    try:
        if not target.is_file():
            return ""
    except OSError:
        return ""
    try:
        budget = max(1, int(limit))
    except (TypeError, ValueError):
        budget = ATTACHMENT_DIGEST_LIMIT_BYTES
    hasher = hashlib.sha256()
    hashed = 0
    total = 0
    try:
        with open(target, "rb") as handle:
            while True:
                chunk = handle.read(DIGEST_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if hashed < budget:
                    take = chunk[:budget - hashed]
                    hasher.update(take)
                    hashed += len(take)
    except OSError:
        return ""
    hexdigest = hasher.hexdigest()
    if total > budget:
        return f"{_PARTIAL_PREFIX}{total}-{hexdigest}"
    return hexdigest


# ---------------------------------------------------------------- 上屏那句
#: 带附件那一轮在上屏正文里的附件块前缀（构造与解析共用这一处）。
DISPLAY_ATTACHMENT_PREFIX = "\n\n附件："


def display_block(names) -> str:
    """→ 上屏正文里的附件块（`\\n\\n附件：甲、乙`）；没有名字时不拼。"""
    labels = [str(name) for name in (names or ()) if str(name or "")]
    return DISPLAY_ATTACHMENT_PREFIX + "、".join(labels) if labels else ""


def display_names(display_text) -> tuple:
    """→ 上屏正文点名的附件（没有附件块 → 空）。只读文本，不看账本。"""
    text = str(display_text or "")
    index = text.rfind(DISPLAY_ATTACHMENT_PREFIX)
    if index < 0:
        return ()
    tail = text[index + len(DISPLAY_ATTACHMENT_PREFIX):].strip()
    return tuple(name.strip() for name in tail.split("、") if name.strip())


# ---------------------------------------------------------------- 引用
@dataclass(frozen=True)
class AttachmentRef:
    """一条消息里某个附件的**有界引用**（只记能验证的事实，不复制内容）。

    - `path`：源文件绝对路径；剪贴板图没有源文件（临时文件发完就收回），所以为空。
    - `stored_path`：只对 `transient=True` 有意义——我们自己留下的那份快照。
    - `digest`：发送那一刻的内容指纹；空串 = 没有指纹（旧记录 / 当时算不出来）。
    - `legacy`：来自旧形状 `{name, path}` 的兼容读取。**永远不可验证**。
    """

    name: str = ""
    kind: str = KIND_OTHER
    digest: str = ""
    path: str = ""
    stored_path: str = ""
    transient: bool = False
    size: int = 0
    legacy: bool = False
    #: staged 副本：工作区相对路径 / 它自己的指纹与大小 / 复制时的工作区根。
    #: 空串与 0 = 未知（旧记录，或那一轮没有副本）。
    staged_path: str = ""
    staged_digest: str = ""
    staged_size: int = 0
    staged_root: str = ""
    #: MIME 与它的来源（`magic` / `suffix` / 空 = 未知）。
    mime: str = ""
    mime_source: str = ""
    #: 稳定引用（名字 + 源 digest 派生），与路径无关。
    file_id: str = ""

    @property
    def verifiable(self) -> bool:
        """有没有指纹可以用来判断"还是不是原来那份"。"""
        return bool(self.digest) and not self.legacy

    def retry_path(self) -> str:
        """重试时该用的那条路径：临时物化过的引用只有快照还能用。"""
        if self.transient:
            return str(self.stored_path or "")
        return str(self.path or "")

    def to_dict(self) -> dict:
        return {
            "name": str(self.name or ""),
            "kind": str(self.kind or KIND_OTHER),
            "digest": str(self.digest or ""),
            "path": str(self.path or ""),
            "stored_path": str(self.stored_path or ""),
            "transient": bool(self.transient),
            "size": _as_int(self.size),
            "legacy": bool(self.legacy),
            # D4.5-A11：副本那份事实 + MIME 与来源 + 稳定引用。空值不落盘，旧读取方
            # 看到的形状与它自己写的一模一样。
            "staged_path": str(self.staged_path or ""),
            "staged_digest": str(self.staged_digest or ""),
            "staged_size": _as_int(self.staged_size),
            "staged_root": str(self.staged_root or ""),
            "mime": str(self.mime or ""),
            "mime_source": str(self.mime_source or ""),
            "file_id": str(self.file_id or ""),
        }

    @classmethod
    def from_dict(cls, raw) -> "AttachmentRef":
        """从落盘形状还原。**兼容旧形状** `{name, path}`：digest 空、kind 按后缀推断、
        明确标 `legacy=True`（读旧记录不许猜出一个"验过了"的结论）。"""
        if not isinstance(raw, dict):
            return cls(legacy=True)
        name = str(raw.get("name") or "").strip()
        path = str(raw.get("path") or "").strip()
        stored_path = str(raw.get("stored_path") or "").strip()
        digest = str(raw.get("digest") or "").strip()
        transient = bool(raw.get("transient"))
        raw_kind = str(raw.get("kind") or "").strip()
        kind = raw_kind if raw_kind in KINDS else classify(path or stored_path or name)
        # 旧形状（连 `digest` 键都没有）一律记 legacy：读旧记录不许猜出一个"验过了"
        # 的结论。`legacy` 一旦为真不再回落；`digest` 键存在但为空 = 当时算不出来，
        # 那是另一回事（`verifiable` 同样为假，同样不可能被当成 OK）。
        legacy = bool(raw.get("legacy")) or "digest" not in raw
        return cls(
            name=name or _basename(path or stored_path),
            kind=kind,
            digest=digest,
            path=path,
            stored_path=stored_path,
            transient=transient,
            size=_as_int(raw.get("size")),
            legacy=legacy,
            # 没有这些键 = 旧记录 = 未知。**不补算**（补算就是拿现在的磁盘状态冒充当时）。
            staged_path=str(raw.get("staged_path") or ""),
            staged_digest=str(raw.get("staged_digest") or ""),
            staged_size=_as_int(raw.get("staged_size")),
            staged_root=str(raw.get("staged_root") or ""),
            mime=str(raw.get("mime") or ""),
            mime_source=str(raw.get("mime_source") or ""),
            file_id=str(raw.get("file_id") or ""),
        )


def _as_int(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _basename(text: str) -> str:
    try:
        return Path(str(text or "")).name
    except (OSError, ValueError):
        return ""


def image_mime_from_magic(head: bytes) -> str:
    """按**魔数**认四类图片 → mime；认不出 → 空串（未知）。"""
    for signature, mime in _IMAGE_MAGIC:
        if head.startswith(signature):
            return mime
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def mime_for(path) -> tuple[str, str]:
    """→ ``(mime, 来源)``。来源是 ``magic`` / ``suffix`` / 空（未知）。

    顺序就是证据强弱：先看前 16 个字节的魔数（图片四种格式，与 Rust 侧上线那套一致），
    认不出才按后缀推，并**明确标成** ``suffix``；推不出来就是空，绝不编一个。
    """
    text = str(path or "")
    if not text:
        return "", ""
    head = b""
    try:
        with open(text, "rb") as handle:
            head = handle.read(16)
    except OSError:
        head = b""
    magic = image_mime_from_magic(head)
    if magic:
        return magic, "magic"
    guessed = ""
    try:
        guessed = guess_mime(_basename(text))
    except (TypeError, ValueError):
        guessed = ""
    return (guessed, "suffix") if guessed else ("", "")


def stable_file_id(name: str, digest: str) -> str:
    """→ 与路径无关的稳定引用：``attachment:<24 hex>``。

    由「名字 + 源 digest」派生：同一份字节 + 同一个名字，在两轮、两个不同目录、两台机器
    上都是同一个 id；内容或名字变了 id 就变。读数的人不必依赖会漂移的绝对路径。
    """
    seed = f"{str(name or '')}|{str(digest or '')}".encode("utf-8")
    return "attachment:" + hashlib.sha256(seed).hexdigest()[:24]


def make_ref(path, *, limit: int = ATTACHMENT_DIGEST_LIMIT_BYTES) -> AttachmentRef:
    """→ 由**源文件**构造一条引用（`transient=False`）。

    算不出指纹（文件已经不在了）也照样返回一条引用：`digest=""` 会在 `resolve`
    里变成 `MISSING`，绝不是"没这条附件"。宁可留一条会被拒的引用，也不静默丢附件。
    """
    text = str(path or "")
    name = _basename(text)
    size = 0
    try:
        size = max(0, int(Path(text).stat().st_size)) if text else 0
    except OSError:
        size = 0
    digest = digest_of(text, limit=limit) if text else ""
    mime, mime_source = mime_for(text) if text else ("", "")
    return AttachmentRef(
        name=name,
        kind=classify(text),
        digest=digest,
        path=text,
        size=size,
        mime=mime,
        mime_source=mime_source,
        file_id=stable_file_id(name, digest) if text else "",
    )


# ---------------------------------------------------------------- 判定
@dataclass(frozen=True)
class ResolveResult:
    """一次 `resolve` 的结论：状态 + 一句人话原因 + 可以拿去重试的路径。"""

    status: str
    reason: str = ""
    ref: AttachmentRef | None = None
    path: str = ""

    @property
    def ok(self) -> bool:
        return self.status == OK_ORIGINAL


def _label(ref: AttachmentRef) -> str:
    return str(ref.name or _basename(ref.retry_path()) or "附件")


def resolve(ref) -> ResolveResult:
    """→ 这条引用现在还能不能当作"原来那份"用。**纯函数**：只读不写、不弹窗。

    判定顺序是硬的：**先看在不在，再看是不是同一份**。旧记录（没有指纹）即使
    文件在也只给 `UNVERIFIABLE`——那正是"静默换了输入"的入口，不能放行。
    """
    if not isinstance(ref, AttachmentRef):
        ref = AttachmentRef.from_dict(ref)
    label = _label(ref)
    if ref.transient:
        target = str(ref.stored_path or "")
        if not target:
            return ResolveResult(
                MISSING, f"{label}：临时副本没有留下，没法再用这一份", ref)
        return _compare(ref, target, label, missing_reason=f"{label}：临时快照已经被清理了")
    target = str(ref.path or "")
    if not target:
        return ResolveResult(MISSING, f"{label}：没有源文件路径，没法再用这一份", ref)
    return _compare(ref, target, label, missing_reason=f"{label}：源文件已经不在了")


def verify_all(refs) -> tuple[list[str], list[str]]:
    """→ (核对得上的原路径, 逐项不可用的原因)。**一次读数、两条结论**。

    与 `resolve` 同一条判据（`OK_ORIGINAL` 才放行），差的只是形状：调用方（草稿恢复、
    排队撤回）要的是"哪几个能挂回去" + "哪几个为什么不行"，不是最后一个结论——
    整轮静默丢附件正是从这里开始的。

    一条判不出来（异常）只算那一条不可用，不拖垮整批；顺序与传入一致。
    """
    kept: list[str] = []
    reasons: list[str] = []
    for raw in list(refs or ()):
        try:
            result = resolve(raw)
        except Exception:  # noqa: BLE001 - 一条坏了不许把整批附件判死
            label = _basename(getattr(raw, "path", "") or getattr(raw, "name", ""))
            reasons.append(f"{label or '附件'}：没法确认还是原来那份")
            continue
        if result.ok and result.path:
            kept.append(result.path)
        else:
            reasons.append(result.reason or f"{_label(result.ref or AttachmentRef())}：没法再用这一份")
    return kept, reasons


def _compare(ref: AttachmentRef, target: str, label: str, *, missing_reason: str) -> ResolveResult:
    try:
        exists = Path(target).is_file()
    except OSError:
        exists = False
    if not exists:
        return ResolveResult(MISSING, missing_reason, ref)
    current = digest_of(target)
    if not current:
        return ResolveResult(MISSING, f"{label}：读不了这个文件", ref)
    if not ref.verifiable:
        return ResolveResult(
            UNVERIFIABLE,
            f"{label}：这条记录没有内容指纹，没法确认还是原来那份",
            ref)
    if current != ref.digest:
        return ResolveResult(
            CHANGED, f"{label}：文件内容在发送之后变了", ref)
    return ResolveResult(OK_ORIGINAL, f"{label}：还是原来那份", ref, path=target)


__all__ = [
    "ATTACHMENT_DIGEST_LIMIT_BYTES",
    "AttachmentRef",
    "CHANGED",
    "DIGEST_CHUNK_BYTES",
    "KINDS",
    "KIND_DOCX",
    "KIND_IMAGE",
    "KIND_OTHER",
    "KIND_TEXT",
    "MISSING",
    "OK_ORIGINAL",
    "ResolveResult",
    "STATUSES",
    "UNVERIFIABLE",
    "classify",
    "digest_of",
    "make_ref",
    "resolve",
    "verify_all",
]
