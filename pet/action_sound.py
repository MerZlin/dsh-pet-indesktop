# -*- coding: utf-8 -*-
"""动作专属音效（issue #344）：素材扫描 / 映射 / 自定义覆盖 / 开关与优先级。

**定位**：本模块只做**纯数据**（扫描、映射、优先级判定）与一个薄播放器；不碰
Qt（no-chat 变体与无 Qt 环境都能导入），也不解码任何音频——只收 PCM16 的
``.wav``，直接交给既有唯一音效通道 ``click_sound.play_sound``（Windows 下是
winmm 直放）。**不新造播放器、不新造缓存目录**：wav 不需要转码缓存，压缩源
（mp3 等）在本契约里不收，避免"音效一响就拉起 ffmpeg 后端 40MB 常驻"。

一、素材从哪儿来（三层，后者被前者覆盖）

1. **安装侧清单（权威）**：``<角色素材目录>/character.json`` 的 ``sounds`` 列表
   （``[{"name": <动画名>, "file": "sounds/<名>.wav", "sha256": ..., "bytes": ...}]``）。
   由分包安装（``pack_download.install_part``）在**同一笔安装事务**里校验并合并——
   与 ``clips`` 共用一套 manifest / 安装 / 更新状态，没有第二套包格式。清单里
   声明了但盘上缺文件、或摘要不符的条目**失败关闭**（不播、记进 ``problems``），
   绝不"看成没有然后去猜一个同名文件"。
2. **包内约定目录**：``<角色素材目录>/sounds/<动画名>.wav`` 同名映射，外加可选的
   ``<角色素材目录>/sounds/manifest.json``（``{"schema": 1, "mappings": {"<动画名>":
   "<sounds 下的相对路径或文件名>"}}``）。显式映射优先于同名兜底；manifest 里的
   路径不许绝对路径/上跳（与包内索引 ``safe_rel_dir`` 同一把尺）。
3. **用户自定义覆盖（最高优先）**：``<配置目录>/sounds/actions/<动画名>.wav``，
   以及同目录可选的 ``manifest.json``（同格式）。沿用既有 ``sounds/click.wav``
   那种"放进去即生效"的替换机制，不新增配置键。

二、开关、音量与默认值（默认安全）

- ``action_sound_enabled`` 默认 **False**：没有素材时它就是空态；有素材时也要
  用户显式打开才出声（体积/隐私语义见 ``docs/ACTION-SOUND-PACK-CONTRACT.md``）。
- ``action_sound_volume`` 默认 0.70，与点击/碰撞音量同一档；0 = 静音但不算关闭。
- 免打扰（``quiet_mode``）期间不出声：与点击音共用同一份判据，不新造状态。

三、优先级与相互打断（``decide`` 一处回答，可单测）

    语音通道（报时/台词/回复朗读） > 点击音效 > 动作音效

- 语音通道忙 → 动作音效**直接让路**（不排队、不补播），绝不去打断正在念的那句；
- 点击音效刚响（保护窗内）→ 让路：交互反馈不能被环境音效叠掉；
- 歌词/唱歌联动活跃 → 让路（歌曲本身在放，桌宠不叠音）；
- 同一段动作有冷却（``CLIP_COOLDOWN_S``）：idle 反复循环不会演成音效轰炸；
- 任意两段动作音效之间有最小间隔（``MIN_GAP_S``）。
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

log = logging.getLogger("pet.action_sound")

#: 包内/自定义目录里的音效子目录名
SOUNDS_DIRNAME = "sounds"
#: 自定义覆盖子目录（相对配置目录）：``<配置目录>/sounds/actions/``
OVERRIDE_SUBDIR = ("sounds", "actions")
#: 显式映射文件名（包内与自定义目录同格式）
MANIFEST_NAME = "manifest.json"
#: 清单 schema
SCHEMA = 1
#: 只收无损 PCM 容器：不转码、不落缓存、不拉起 QtMultimedia/ffmpeg
AUDIO_SUFFIX = ".wav"
#: 任意两段动作音效的最小间隔（秒）：碰撞/连续动作不至于连珠炮
MIN_GAP_S = 0.35
#: 同一段动作的冷却（秒）：idle/移动这类会循环重播的动画不重复响
CLIP_COOLDOWN_S = 8.0

_SHA_RE_LEN = 64


#: 内容摘要 memo：``(绝对路径, mtime_ns, size) → sha256 ``。
#: 与 ``click_sound._DIGEST_MEMO`` 同一纪律——扫描是"每次开页/每次换角色"都可能
#: 发生的事，几 MB 的 wav 不该被反复整读；键含 mtime/size，内容变了必然重算。
_DIGEST_MEMO: dict[tuple[str, int, int], str] = {}
_DIGEST_MEMO_LIMIT = 512


def file_sha256(path: Path) -> str:
    """文件内容摘要（安装清单用同一把尺：``pack_download._hash_file``），带 memo。"""
    target = Path(path)
    stat = target.stat()
    key = (str(target.absolute()), stat.st_mtime_ns, stat.st_size)
    cached = _DIGEST_MEMO.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with target.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    if len(_DIGEST_MEMO) >= _DIGEST_MEMO_LIMIT:
        _DIGEST_MEMO.clear()
    _DIGEST_MEMO[key] = value
    return value


def normalize_clip_name(value: Any) -> str:
    """动画名归一：只去首尾空白（片名里的空格/括号是**内容**，不许改写）。"""
    return str(value or "").strip()


def _safe_rel(value: str) -> str | None:
    """``sounds`` 下的相对路径校验（不许绝对路径/盘符/上跳）。"""
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return None
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        return None
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if parts[0] == SOUNDS_DIRNAME:
        return "/".join(parts[1:])
    return "/".join(parts)


@dataclass(frozen=True)
class SoundEntry:
    """一段动作音效的解析结果。"""

    clip: str
    path: Path
    #: ``pack`` = 角色包 / 安装清单，``custom`` = 用户自定义覆盖
    source: str
    bytes: int = 0


@dataclass(frozen=True)
class SoundIndex:
    """某只宠物当前可用的动作音效集合（空索引 = 空态，不报错）。"""

    entries: Mapping[str, SoundEntry] = field(default_factory=dict)
    #: 空态/坏条目的可读原因（设置页与日志显示，不甩堆栈给用户）
    problems: tuple[str, ...] = ()

    def path_for(self, clip: Any) -> Path | None:
        entry = self.entries.get(normalize_clip_name(clip))
        return entry.path if entry is not None else None

    def clips(self) -> tuple[str, ...]:
        return tuple(sorted(self.entries))

    def __len__(self) -> int:
        return len(self.entries)

    def __bool__(self) -> bool:
        return bool(self.entries)


def _load_manifest(mappings_dir: Path) -> tuple[dict[str, Path], list[str]]:
    """读显式映射文件（坏文件 → 空表 + 原因，不抛）。"""
    path = mappings_dir / MANIFEST_NAME
    if not path.is_file():
        return {}, []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"{MANIFEST_NAME} 读不开（按同名映射兜底）: {exc}"]
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return {}, [f"{MANIFEST_NAME} 结构不符（要求 schema={SCHEMA}）"]
    raw = doc.get("mappings")
    if not isinstance(raw, dict):
        return {}, [f"{MANIFEST_NAME} 缺 mappings 对象"]
    out: dict[str, Path] = {}
    problems: list[str] = []
    for clip, rel in raw.items():
        name = normalize_clip_name(clip)
        safe = _safe_rel(rel)
        if not name or safe is None:
            problems.append(f"{MANIFEST_NAME} 条目路径非法: {clip!r} → {rel!r}")
            continue
        target = mappings_dir / safe
        if target.suffix.lower() != AUDIO_SUFFIX:
            problems.append(f"{MANIFEST_NAME} 条目不是 {AUDIO_SUFFIX}: {clip!r} → {rel!r}")
            continue
        if not target.is_file():
            problems.append(f"{MANIFEST_NAME} 条目指向的文件不存在: {clip!r} → {safe}")
            continue
        out[name] = target
    return out, problems


def _same_name_scan(directory: Path, skip: set[str]) -> dict[str, Path]:
    """同名映射兜底：``<dir>/<动画名>.wav``（``skip`` 里的文件名不再当映射用）。"""
    out: dict[str, Path] = {}
    if not directory.is_dir():
        return out
    try:
        for child in sorted(directory.iterdir()):
            if not child.is_file() or child.suffix.lower() != AUDIO_SUFFIX:
                continue
            if child.name in skip:
                continue
            out[child.stem.strip()] = child
    except OSError:
        return {}
    return out


def _installed_sounds(asset_dir: Path) -> tuple[dict[str, SoundEntry], list[str], bool]:
    """安装侧 ``character.json`` 的 ``sounds`` 清单（有它就以它为准，失败关闭）。

    第三个返回值 = 索引里**声明过**音效：声明了就绝不回退到同名扫描——清单说
    "这一版有这几段音效"，而盘上的同名文件可能正是被改坏的那批（摘要不符），
    回退过去等于用未校验内容顶替校验结论。
    """
    index_path = asset_dir / "character.json"
    if not index_path.is_file():
        return {}, [], False
    try:
        doc = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, [], False      # 索引坏不是音效的事：交给素材索引自己的诊断
    if not isinstance(doc, dict):
        return {}, [], False
    declared = doc.get("sounds")
    if not isinstance(declared, list) or not declared:
        return {}, [], False
    out: dict[str, SoundEntry] = {}
    problems: list[str] = []
    for i, raw in enumerate(declared):
        if not isinstance(raw, dict):
            problems.append(f"音效清单第 {i + 1} 条不是对象")
            continue
        name = normalize_clip_name(raw.get("name"))
        safe = _safe_rel(raw.get("file"))
        if not name or safe is None:
            problems.append(f"音效清单第 {i + 1} 条路径非法: {raw.get('file')!r}")
            continue
        target = asset_dir / SOUNDS_DIRNAME / safe
        if not target.is_file():
            problems.append(f"音效清单声明的文件不在盘上: {name} → {safe}")
            continue
        declared_sha = str(raw.get("sha256") or "").strip().lower()
        if len(declared_sha) == _SHA_RE_LEN:
            try:
                actual = file_sha256(target)
            except OSError as exc:
                problems.append(f"音效读不出来: {name}（{exc}）")
                continue
            if actual != declared_sha:
                problems.append(f"音效摘要与安装清单不符: {name}（重装该分件）")
                continue
        out[name] = SoundEntry(clip=name, path=target, source="pack",
                               bytes=int(raw.get("bytes") or 0))
    return out, problems, True


def scan_pack_sounds(asset_dir: Path | str) -> tuple[dict[str, SoundEntry], list[str]]:
    """角色包内可用的动作音效（安装清单 > manifest 显式映射 > 同名）。"""
    base = Path(asset_dir)
    sounds_dir = base / SOUNDS_DIRNAME
    installed, problems, declared = _installed_sounds(base)
    if declared:
        return installed, problems
    manifest, manifest_problems = _load_manifest(sounds_dir)
    problems.extend(manifest_problems)
    out = {name: SoundEntry(clip=name, path=path, source="pack")
           for name, path in manifest.items()}
    for name, path in _same_name_scan(sounds_dir, {MANIFEST_NAME}).items():
        out.setdefault(name, SoundEntry(clip=name, path=path, source="pack"))
    return out, problems


def scan_custom_sounds(data_dir: Path | str | None) -> tuple[dict[str, SoundEntry], list[str]]:
    """用户自定义覆盖（最高优先）。"""
    if data_dir is None:
        return {}, []
    base = Path(data_dir)
    for part in OVERRIDE_SUBDIR:
        base = base / part
    manifest, problems = _load_manifest(base)
    out = {name: SoundEntry(clip=name, path=path, source="custom")
           for name, path in manifest.items()}
    for name, path in _same_name_scan(base, {MANIFEST_NAME}).items():
        out.setdefault(name, SoundEntry(clip=name, path=path, source="custom"))
    return out, problems


def load_sound_index(asset_dir: Path | str, data_dir: Path | str | None = None) -> SoundIndex:
    """合并三层来源（自定义 > 包）。空态返回空索引 + 可读原因，绝不抛。"""
    try:
        pack, pack_problems = scan_pack_sounds(asset_dir)
    except OSError as exc:                  # noqa: BLE001 - 扫描失败 = 空态
        pack, pack_problems = {}, [f"音效目录读不开: {exc}"]
    try:
        custom, custom_problems = scan_custom_sounds(data_dir)
    except OSError as exc:                  # noqa: BLE001 - 自定义目录坏不该炸播放链
        custom, custom_problems = {}, [f"自定义音效目录读不开: {exc}"]
    entries = dict(pack)
    entries.update(custom)                  # 自定义覆盖优先
    problems = tuple(pack_problems + custom_problems)
    if not entries and not problems:
        problems = ("当前角色没有动作音效（角色包未提供，且自定义目录为空）",)
    return SoundIndex(entries=entries, problems=problems)


# ------------------------------------------------------------------ 优先级判定
@dataclass(frozen=True)
class Decision:
    """一次"该不该出声"的结论（``reason`` 是唯一判据，可显示可日志）。"""

    play: bool
    reason: str
    volume: float = 0.0


def _clamp_volume(value: Any) -> float:
    try:
        volume = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if volume != volume:                    # NaN
        return 0.0
    return max(0.0, min(1.0, volume))


def decide(
    *,
    now: float,
    clip: str,
    enabled: bool,
    volume: float,
    speech_busy: bool = False,
    music_busy: bool = False,
    click_busy: bool = False,
    quiet: bool = False,
    last_play_at: float | None = None,
    clip_played_at: float | None = None,
    min_gap: float = MIN_GAP_S,
    clip_cooldown: float = CLIP_COOLDOWN_S,
) -> Decision:
    """动作音效的唯一优先级判据（顺序即优先级，见模块头）。"""
    vol = _clamp_volume(volume)
    if not enabled:
        return Decision(False, "disabled", vol)
    if quiet:
        return Decision(False, "quiet", vol)
    if speech_busy:
        return Decision(False, "speech", vol)
    if music_busy:
        return Decision(False, "lyrics", vol)
    if click_busy:
        return Decision(False, "click", vol)
    if last_play_at is not None and now - float(last_play_at) < float(min_gap):
        return Decision(False, "min-gap", vol)
    if clip_played_at is not None and now - float(clip_played_at) < float(clip_cooldown):
        return Decision(False, "clip-cooldown", vol)
    return Decision(True, "play", vol)


def _safe_bool(provider) -> bool:
    """占用判据取值：抛错按"没占用"处理（音效绝不许掀掉动画链路）。"""
    if provider is None:
        return False
    try:
        return bool(provider())
    except Exception:                       # noqa: BLE001 - 见 docstring
        log.debug("动作音效占用判据异常（按未占用处理）", exc_info=True)
        return False


def _default_play(path: Path, volume: float) -> bool:
    """默认播放出口：既有唯一音效通道（不新造播放器）。"""
    from . import click_sound

    return click_sound.play_sound(path, volume)


class ActionSoundPlayer:
    """动作音效播放器：动画开始 → 判优先级 → 交给既有音效通道。

    线程归属：``on_clip_started`` 由 GUI 线程的动画绑定点调用（``PetSprite.
    bind_clip``）。播放提交用 ``QTimer.singleShot(0, ...)`` 推迟到下一轮事件
    循环（与 ``SpriteSoundPlayer._submit`` 同一纪律：``play_sound`` 是同步阻塞，
    在 tick/绑定点直调会把这一拍拖慢）；无 QApplication 时退化为同步直放。
    **推迟的那一轮里判据还会变**（用户开免打扰、语音开始念、点击音刚响），所以
    真正发声前按同一份优先级再复核一遍（见 ``_safe_play``）。

    索引缓存：按 ``key_for(sprite)``（缺省 = sprite 身份）缓存，
    ``refresh()`` 清空（切角色/装完新素材后调用）。
    """

    def __init__(
        self,
        *,
        config=None,
        index_for: Callable[..., SoundIndex] | None = None,
        key_for: Callable[..., Any] | None = None,
        play: Callable[[Path, float], bool] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        import time as _time

        self._config = config
        self._index_for = index_for
        self._key_for = key_for
        self._play = play or _default_play
        self._clock = clock or _time.monotonic
        # 占用判据（壳接线；未接线 = 不占用）
        self.speech_busy: Callable[[], bool] | None = None
        self.music_busy: Callable[[], bool] | None = None
        self.click_busy: Callable[[], bool] | None = None
        self.quiet: Callable[[], bool] | None = None
        self._index_cache: dict[Any, SoundIndex] = {}
        self._last_play_at: float | None = None
        self._clip_played: dict[str, float] = {}
        self.last_reason: str = ""
        #: 已经提交、却在真正发声前被复核挡下的声数（诊断用：能分辨"提交时就挡了"
        #: 与"排队后判据翻了"）
        self.queued_blocked: int = 0

    # ---------------------------------------------------------------- 配置面
    def _cfg_get(self, key: str, default):
        source = self._config
        if source is None:
            return default
        try:
            return source.get(key, default)
        except Exception:                   # noqa: BLE001 - 配置面异常按默认
            return default

    def _enabled(self) -> bool:
        return bool(self._cfg_get("action_sound_enabled", False))

    def _volume(self) -> float:
        return _clamp_volume(self._cfg_get("action_sound_volume", 0.70))

    # ---------------------------------------------------------------- 索引
    def _key(self, sprite):
        if self._key_for is None:
            return id(sprite)
        try:
            return self._key_for(sprite)
        except Exception:                   # noqa: BLE001 - 见 _safe_bool
            return id(sprite)

    def index(self, sprite=None) -> SoundIndex:
        key = self._key(sprite)
        cached = self._index_cache.get(key)
        if cached is not None:
            return cached
        index: SoundIndex
        if self._index_for is None:
            index = SoundIndex(entries={}, problems=("未接线：没有音效素材来源",))
        else:
            try:
                index = self._index_for(sprite) or SoundIndex()
            except Exception:               # noqa: BLE001 - 扫描失败 = 空态
                log.warning("动作音效索引解析失败（按空态处理）", exc_info=True)
                index = SoundIndex(entries={}, problems=("音效目录解析失败（见日志）",))
        self._index_cache[key] = index
        return index

    def warm(self, sprite=None) -> None:
        """预热索引（启动期调用）：把首次扫描/摘要校验的成本挪出动画起播路径。

        开关关着就什么都不做——默认关的机器不该为"没有素材的功能"付一次目录扫描。
        """
        if not self._enabled():
            return
        self.index(sprite)

    def refresh(self) -> None:
        """清空索引缓存（切角色 / 装完新素材 / 自定义目录变化后调用）。"""
        self._index_cache.clear()

    # ---------------------------------------------------------------- 播放
    def _decide(self, *, clip: str = "", last_play_at: float | None = None,
                clip_played_at: float | None = None) -> Decision:
        """把当前配置面与占用判据交给 ``decide``（优先级只有那一份实现）。"""
        return decide(
            now=self._clock(),
            clip=clip,
            enabled=self._enabled(),
            volume=self._volume(),
            speech_busy=_safe_bool(self.speech_busy),
            music_busy=_safe_bool(self.music_busy),
            click_busy=_safe_bool(self.click_busy),
            quiet=_safe_bool(self.quiet),
            last_play_at=last_play_at,
            clip_played_at=clip_played_at,
        )

    def decide_for(self, sprite, clip: Any) -> tuple[Decision, Path | None]:
        """当前时刻该不该为 ``clip`` 出声（纯判定 + 解析结果）。

        **顺序是性能纪律**：先过便宜的门（开关/免打扰/占用/节流），全都允许了才去
        解析素材索引——默认关闭时一次磁盘 stat 都不做（``disabled`` 在毫秒级 tick
        链上出现得比"真的有素材"多得多）。
        """
        name = normalize_clip_name(clip)
        decision = self._decide(clip=name, last_play_at=self._last_play_at,
                                clip_played_at=self._clip_played.get(name))
        if not decision.play:
            return decision, None
        path = self.index(sprite).path_for(name)
        if path is None:
            return Decision(False, "no-material", decision.volume), None
        return decision, path

    def on_clip_started(self, sprite, clip: Any) -> bool:
        """一个动画开始播放（``PetSprite.bind_clip`` 成功之后）→ 是否已提交播放。"""
        decision, path = self.decide_for(sprite, clip)
        self.last_reason = decision.reason
        if not decision.play or path is None:
            return False
        now = self._clock()
        name = normalize_clip_name(clip)
        # 提交即占额度（``_last_play_at`` / 逐动作冷却）：同一拍里多只宠或多段动画
        # 一起起播时，排在后面的几声彼此也要算间隔——复核不判节流，靠的就是这里
        # 的预留（见 ``_safe_play``）。
        self._last_play_at = now
        self._clip_played[name] = now
        self._submit(path, name, now)
        return True

    def _submit(self, path: Path, clip: str = "",
                reserved_at: float | None = None) -> None:
        try:
            from PySide6.QtCore import QTimer
            from PySide6.QtWidgets import QApplication

            if QApplication.instance() is not None:
                QTimer.singleShot(0, lambda: self._safe_play(path, clip, reserved_at))
                return
        except Exception:                   # noqa: BLE001 - 无 Qt 环境同步直放
            pass
        self._safe_play(path, clip, reserved_at)

    def _safe_play(self, path: Path, clip: str = "",
                   reserved_at: float | None = None) -> None:
        """真正发声前复核一遍优先级门（推迟的那一轮里判据可能已经翻了）。

        复核只判开关/免打扰/占用（即 ``decide`` 的前五条），**不**判节流：那两项
        是提交时为这一声预留的额度，重判等于每一堆队都被自己挡住。

        **音量也取复核那一份**（``decision.volume``）：排队期间用户把音量调到 0，
        这一声就该静音——沿用排队时报下的旧音量等于把用户刚按下的静音吞掉一次。
        """
        decision = self._decide()
        if not decision.play:
            self.last_reason = decision.reason
            self.queued_blocked += 1
            log.debug("动作音效在排队后被挡下（%s），本声不播", decision.reason)
            self._release_reservation(clip, reserved_at)
            return
        try:
            self._play(Path(path), decision.volume)
        except Exception:                   # noqa: BLE001 - 无音频设备：静默降级
            log.debug("动作音效播放失败（静默降级）: %s", path, exc_info=True)

    def _release_reservation(self, clip: str, reserved_at: float | None) -> None:
        """把提交时占下的节流额度还给"没响过"的这一声。

        没发声却留着 ``_last_play_at`` / 冷却时刻，会让同一段动作在冷却期内一声也
        不许响（"因为一次没响，所以 8 秒不许响"）。只回滚**仍属于本次提交**的那
        一格（值相等才动）：后来者已经覆盖过就不许倒退，正常冷却语义不受影响。
        """
        if reserved_at is None:
            return
        if self._last_play_at == reserved_at:
            self._last_play_at = None
        if clip and self._clip_played.get(clip) == reserved_at:
            del self._clip_played[clip]

    # ---------------------------------------------------------------- 诊断
    def status(self, sprite=None) -> dict:
        """空态/素材面诊断（设置页与报告用；不含任何音频内容）。"""
        index = self.index(sprite)
        return {
            "count": len(index),
            "clips": index.clips(),
            "problems": index.problems,
            "enabled": self._enabled(),
            "volume": self._volume(),
            "last_reason": self.last_reason,
            "queued_blocked": self.queued_blocked,
        }
