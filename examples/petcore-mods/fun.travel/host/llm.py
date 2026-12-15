"""经 HostPorts.api 生成个性化旅行明信片（零 Qt、零网络库导入）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Sequence

from .catalog import BagItem, Destination
from .engine import build_llm_messages, sanitize_llm_letter

log = logging.getLogger("fun.travel")

DEFAULT_WHALE_PROMPT = (
    "你是陪伴在主人身旁的桌面宠物，说话自然亲切、温暖有生活感。"
)


def _pet_display_name(pet: Any) -> str:
    cfg = getattr(pet, "config", None)
    if cfg is not None:
        for key in ("pet_name", "character"):
            raw = str(cfg.get(key, "") or "").strip()
            if raw:
                if raw == "shenshen":
                    return "小肥鱼"
                return raw
    slot = int(getattr(pet, "slot", 0) or 0)
    return "小肥鱼" if slot == 0 else f"小肥鱼 {slot} 号"


def _resolve_persona_prompt(pet: Any, data_root: Path | None) -> str:
    cfg = getattr(pet, "config", None)
    if cfg is None:
        return DEFAULT_WHALE_PROMPT
    persona_id = str(cfg.get("ai_persona", "") or "").strip()
    custom_prompt = str(cfg.get("ai_system_prompt", "") or "").strip()
    if persona_id == "custom" and custom_prompt:
        return custom_prompt
    if data_root is not None:
        try:
            from petcore.storage.personas import PersonaStore

            store = PersonaStore(
                Path(data_root) / "feature-data" / "ai.chat" / "personas",
                fallback_prompt=DEFAULT_WHALE_PROMPT,
                lock_root=Path(data_root),
            )
            presets = store.load_all()
            chosen = next((item for item in presets if item.id == persona_id), None)
            if chosen is not None and chosen.prompt:
                return chosen.prompt
        except Exception:
            log.debug("persona lookup fell back to default", exc_info=True)
    return custom_prompt or DEFAULT_WHALE_PROMPT


def pick_api_service_id(ports: Any, pet: Any) -> tuple[str, str]:
    api = getattr(ports, "api", None)
    if api is None:
        return "", ""
    cfg = getattr(pet, "config", None)
    preferred = str(cfg.get("ai_service", "") or "").strip() if cfg is not None else ""
    model = str(cfg.get("ai_model", "") or "").strip() if cfg is not None else ""
    try:
        services = tuple(api.services() or ())
    except Exception:
        return "", ""
    if not services:
        return "", ""
    if preferred:
        for svc in services:
            if str(getattr(svc, "id", "")) == preferred:
                return preferred, model
    first = services[0]
    return str(getattr(first, "id", "") or ""), model


def draft_postcard_text(
    ports: Any,
    pet: Any,
    dest: Destination,
    bag_items: Sequence[BagItem],
    *,
    data_root: Path | None = None,
    cancel: Any = None,
    timeout: float = 25.0,
) -> str | None:
    """调用 HostPorts.api.stream_chat 现写明信片；不可用/失败返回 None 供离线回退。"""
    api = getattr(ports, "api", None)
    if api is None:
        return None
    service_id, model = pick_api_service_id(ports, pet)
    if not service_id:
        return None

    pet_name = _pet_display_name(pet)
    persona = _resolve_persona_prompt(pet, data_root)
    messages = build_llm_messages(
        dest,
        bag_items,
        pet_name=pet_name,
        persona_prompt=persona,
    )
    chunks: list[str] = []

    def _on_delta(piece: str) -> None:
        if piece:
            chunks.append(str(piece))

    try:
        result = api.stream_chat(
            service_id,
            messages,
            model=model,
            temperature=0.85,
            timeout=timeout,
            on_delta=_on_delta,
            cancel=cancel,
        )
    except Exception as exc:
        log.info("travel postcard llm fallback: %s", type(exc).__name__)
        return None

    text = "".join(chunks).strip()
    if not text and isinstance(result, str):
        text = result.strip()
    elif not text and result is not None:
        for attr in ("content", "text", "reply"):
            candidate = getattr(result, attr, None)
            if isinstance(candidate, str) and candidate.strip():
                text = candidate.strip()
                break
    return sanitize_llm_letter(text)
