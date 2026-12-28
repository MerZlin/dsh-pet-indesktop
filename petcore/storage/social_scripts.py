"""双宠互聊预制台词库存储与 LLM 批量生成解析（零 Qt、零网络）。

内置只读词库位于 ``petcore/content/data/pet_social_scripts.json``（运行期永不写回）；
用户通过 AI 批量生成扩充的词库落盘于 ``<data_root>/pet-social-scripts.json``（原子替换）。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

CUSTOM_FILENAME = "pet-social-scripts.json"
BUILTIN_FILENAME = "pet_social_scripts.json"
SCHEMA_VERSION = 1

VALID_THEMES = frozenset({"eat", "giggle", "chat", "greet", "play"})
VALID_ANIMS = frozenset({"eat", "giggle", "greet", "chat", "slam", "idle"})

MIN_DURATION_MS = 2200
MAX_DURATION_MS = 5500
DEFAULT_DURATION_MS = 3400
MAX_TEXT_CHARS = 60
MAX_CUSTOM_SCRIPTS = 500

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")

#: mtime 缓存内置词库，避免重复读盘。
_BUILTIN_CACHE: dict[str, tuple[int, tuple["SocialScript", ...]]] = {}


@dataclass(frozen=True)
class SocialTurn:
    speaker: int  # 0 or 1
    text: str
    anim: str = "chat"
    duration_ms: int = DEFAULT_DURATION_MS

    def to_dict(self) -> dict:
        return {
            "speaker": int(self.speaker),
            "text": str(self.text),
            "anim": str(self.anim),
            "duration_ms": int(self.duration_ms),
        }


@dataclass(frozen=True)
class SocialScript:
    id: str
    theme: str
    turns: tuple[SocialTurn, ...]

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "theme": str(self.theme),
            "turns": [turn.to_dict() for turn in self.turns],
        }


def builtin_scripts_path() -> Path:
    return Path(__file__).resolve().parent.parent / "content" / "data" / BUILTIN_FILENAME


def custom_scripts_path(root: Path | str) -> Path:
    return Path(root) / CUSTOM_FILENAME


def _clean_text(value: object) -> str:
    text = _SPACE_RE.sub(" ", str(value or "").strip())
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    return text


def _normalize_duration(value: object) -> int:
    try:
        ms = int(round(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_DURATION_MS
    return max(MIN_DURATION_MS, min(MAX_DURATION_MS, ms))


def _normalize_anim(value: object, fallback_theme: str = "chat") -> str:
    raw = str(value or "").strip().lower()
    if raw in VALID_ANIMS:
        return raw
    if fallback_theme in VALID_ANIMS:
        return fallback_theme
    return "chat"


def _normalize_theme(value: object) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in VALID_THEMES else "chat"


def _fingerprint(script: SocialScript) -> tuple[str, ...]:
    return tuple(_SPACE_RE.sub("", turn.text) for turn in script.turns)


def _parse_script_dict(raw: object, *, fallback_id: str) -> SocialScript | None:
    if not isinstance(raw, dict):
        return None
    raw_turns = raw.get("turns")
    if not isinstance(raw_turns, list) or not (2 <= len(raw_turns) <= 4):
        return None
    theme = _normalize_theme(raw.get("theme"))
    turns: list[SocialTurn] = []
    for idx, item in enumerate(raw_turns):
        if not isinstance(item, dict):
            return None
        speaker_raw = item.get("speaker", idx % 2)
        if isinstance(speaker_raw, bool) or speaker_raw not in (0, 1, "0", "1"):
            return None
        speaker = int(speaker_raw)
        text = _clean_text(item.get("text"))
        if not text:
            return None
        anim = _normalize_anim(item.get("anim"), fallback_theme=theme)
        duration_ms = _normalize_duration(item.get("duration_ms"))
        turns.append(SocialTurn(speaker=speaker, text=text, anim=anim, duration_ms=duration_ms))
    script_id = str(raw.get("id") or "").strip() or fallback_id
    return SocialScript(id=script_id, theme=theme, turns=tuple(turns))


def _parse_payload_scripts(payload: object, *, id_prefix: str = "s") -> tuple[list[SocialScript], int]:
    if isinstance(payload, dict):
        raw_list = payload.get("scripts")
    elif isinstance(payload, list):
        raw_list = payload
    else:
        return [], 0
    if not isinstance(raw_list, list):
        return [], 0
    valid: list[SocialScript] = []
    seen: set[tuple[str, ...]] = set()
    skipped = 0
    for idx, item in enumerate(raw_list, start=1):
        parsed = _parse_script_dict(item, fallback_id=f"{id_prefix}-{idx:03d}")
        if parsed is None:
            skipped += 1
            continue
        fp = _fingerprint(parsed)
        if fp in seen:
            skipped += 1
            continue
        seen.add(fp)
        valid.append(parsed)
    return valid, skipped


def load_builtin_scripts(path: Path | str | None = None) -> tuple[SocialScript, ...]:
    target = Path(path) if path is not None else builtin_scripts_path()
    try:
        stat = target.stat()
    except OSError:
        return ()
    key = str(target)
    cached = _BUILTIN_CACHE.get(key)
    if cached is not None and cached[0] == int(stat.st_mtime_ns):
        return cached[1]
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    scripts, _skipped = _parse_payload_scripts(payload, id_prefix="builtin")
    result = tuple(scripts)
    _BUILTIN_CACHE[key] = (int(stat.st_mtime_ns), result)
    return result


def load_custom_scripts(root: Path | str) -> tuple[SocialScript, ...]:
    target = custom_scripts_path(root)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    scripts, _skipped = _parse_payload_scripts(payload, id_prefix="custom")
    return tuple(scripts)


def load_all_scripts(root: Path | str | None = None) -> tuple[SocialScript, ...]:
    builtin = list(load_builtin_scripts())
    if root is None:
        return tuple(builtin)
    custom = list(load_custom_scripts(root))
    if not custom:
        return tuple(builtin)
    seen = {_fingerprint(s) for s in builtin}
    merged = list(builtin)
    for item in custom:
        fp = _fingerprint(item)
        if fp not in seen:
            seen.add(fp)
            merged.append(item)
    return tuple(merged)


def save_custom_scripts(root: Path | str, scripts: Sequence[SocialScript]) -> None:
    target = custom_scripts_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "schema": SCHEMA_VERSION,
        "scripts": [s.to_dict() for s in scripts[:MAX_CUSTOM_SCRIPTS]],
    }
    encoded = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
    handle, temp_name = tempfile.mkstemp(
        prefix="social.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded)
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def append_custom_scripts(
    root: Path | str,
    new_scripts: Iterable[SocialScript],
    *,
    max_custom: int = MAX_CUSTOM_SCRIPTS,
) -> tuple[int, int]:
    """去重追加自定义双宠对话脚本，返回 ``(新增条数, 自定义总条数)``。"""
    existing = list(load_custom_scripts(root))
    seen = {_fingerprint(s) for s in load_builtin_scripts()}
    seen.update(_fingerprint(s) for s in existing)
    next_index = len(existing) + 1
    added = 0
    for item in new_scripts:
        if len(existing) >= max_custom:
            break
        fp = _fingerprint(item)
        if fp in seen:
            continue
        seen.add(fp)
        existing.append(
            SocialScript(
                id=f"custom-{next_index:04d}",
                theme=item.theme,
                turns=item.turns,
            )
        )
        next_index += 1
        added += 1
    if added:
        save_custom_scripts(root, existing)
    return added, len(existing)


def clear_custom_scripts(root: Path | str) -> bool:
    target = custom_scripts_path(root)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def build_llm_batch_prompt(count: int = 12, theme_hint: str = "") -> list[dict[str, str]]:
    """构造让用户已配置的 LLM 批量生成双宠互动预制气泡脚本的提示词。"""
    n = max(4, min(24, int(count)))
    extra = f"本次请重点围绕主题「{theme_hint.strip()}」创作。" if str(theme_hint or "").strip() else ""
    system = (
        "你是桌面宠物「大肥鱼」的互动台词编剧。请为两只靠近聊天的桌宠批量生成自然、可爱、"
        "轻松有趣的短气泡多轮对话。只输出严格合法的 JSON，不要夹带多余解释。\n"
        'JSON 格式：{"scripts": [{"theme": "eat|giggle|chat|greet|play", "turns": ['
        '{"speaker": 0, "text": "不超过28字的短句", "anim": "eat|giggle|greet|chat|idle", '
        '"duration_ms": 3400}]}]}\n'
        "要求：\n"
        "1. 每组 2 到 3 轮，speaker 在 0 和 1 之间交替；\n"
        "2. anim 按语义选：吃东西用 eat，捂嘴笑/偷笑用 giggle，打招呼用 greet，聊天碎碎念用 chat；\n"
        "3. 口语自然、不要说教、每句简洁有画面感，且各组内容互不重复。"
    )
    user = f"请一次性批量生成 {n} 组全新的双宠靠近聊天预制气泡脚本。{extra}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _extract_json_object(raw_text: str) -> object | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    for match in _FENCE_RE.finditer(text):
        candidate = match.group(1).strip()
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    try:
        return json.loads(text)
    except ValueError:
        pass
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except ValueError:
                continue
    return None


def parse_llm_scripts_response(raw_text: str) -> tuple[list[SocialScript], int]:
    """容错解析 LLM 批量生成的预制对话 JSON，返回 ``(有效脚本列表, 跳过条数)``。"""
    payload = _extract_json_object(raw_text)
    if payload is None:
        return [], 0
    return _parse_payload_scripts(payload, id_prefix="ai")
