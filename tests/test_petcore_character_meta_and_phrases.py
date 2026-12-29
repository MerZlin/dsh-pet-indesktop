"""PetCore 角色包扩展元数据契约与角色台词（phrases.json / self-talk）回归测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from petcore.config import Config
from petcore.content.character_pack import build_character_pack, validate_character_source
from petcore.content.collect import collect_characters
from petcore.content.legacy import load_character
from petcore.content.phrases import (
    EMPTY_CHARACTER_PHRASES,
    MAX_PHRASES_FILE_BYTES,
    clear_phrases_cache,
    load_character_phrases,
    load_interaction_phrases,
)
from petcore.contracts.content import CharacterSpec
from petcore.mods.manifest import load_manifest


def _load_self_talk_module():
    name = "petcore_p2_self_talk_factory_test"
    if name in sys.modules:
        return sys.modules[name]
    factory_path = (
        Path(__file__).resolve().parents[1]
        / "petcore"
        / "builtin"
        / "features"
        / "fun.self-talk"
        / "host"
        / "factory.py"
    )
    spec = importlib.util.spec_from_file_location(name, factory_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _make_source(root: Path, manifest: dict, *, phrases=None, interaction=None) -> Path:
    source = root / "src_char"
    videos = source / "videos"
    videos.mkdir(parents=True)
    (videos / "idle.webm").write_bytes(b"")
    (source / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    if phrases is not None:
        (videos / "phrases.json").write_text(
            json.dumps(phrases, ensure_ascii=False), encoding="utf-8"
        )
    if interaction is not None:
        (videos / "interaction_phrases.json").write_text(
            json.dumps(interaction, ensure_ascii=False), encoding="utf-8"
        )
    return source


# ------------------------------------------------------------------ Legacy & Pack 元数据


def test_legacy_load_character_parses_extended_metadata_and_rejects_escape(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "secret.json"
    outside.write_text(json.dumps(["leaked"]), encoding="utf-8")

    char_dir = tmp_path / "chars" / "hakimi"
    videos = char_dir / "videos"
    videos.mkdir(parents=True)
    (videos / "idle.webm").write_bytes(b"")
    (videos / "phrases.json").write_text(
        json.dumps({"daily": ["本猫今天也要写代码"], "states": {"work": ["专注敲键盘中～"]}}),
        encoding="utf-8",
    )
    (videos / "interaction_phrases.json").write_text(
        json.dumps({"stack_land": ["稳稳落背！"], "cuddle": ["蹭蹭～"]}),
        encoding="utf-8",
    )
    (char_dir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "哈基米",
                "canvas": [800, 600],
                "body_box": [100, 100, 700, 560],
                "stack_box": [160, 140, 640, 560],
                "stack_mass": 1.35,
                "default_agent_source": " AGY ",
                "phrases": "../../secret.json",
                "interaction_phrases": "videos/interaction_phrases.json",
            }
        ),
        encoding="utf-8",
    )

    spec = load_character("hakimi", root=tmp_path / "chars", frameseq_mode="off")
    assert spec is not None
    assert spec.canvas == (800, 600)
    assert spec.body_box == (100, 100, 700, 560)
    assert spec.stack_box == (160, 140, 640, 560)
    assert spec.stack_mass == 1.35
    assert spec.default_agent_source == "agy"
    # 逃逸的 manifest.phrases 被拒绝后，安全回退到包内 videos/phrases.json
    assert spec.phrases_path == (videos / "phrases.json").resolve()
    assert spec.interaction_phrases_path == (videos / "interaction_phrases.json").resolve()


def test_legacy_invalid_extended_metadata_falls_back_safely(tmp_path: Path) -> None:
    char_dir = tmp_path / "chars" / "badmeta"
    videos = char_dir / "videos"
    videos.mkdir(parents=True)
    (videos / "idle.webm").write_bytes(b"")
    (char_dir / "manifest.json").write_text(
        json.dumps(
            {
                "canvas": [640, 360],
                "stack_box": [0, 0, 999, 360],
                "stack_mass": True,
                "default_agent_source": "../bad source!",
            }
        ),
        encoding="utf-8",
    )
    spec = load_character("badmeta", root=tmp_path / "chars", frameseq_mode="off")
    assert spec is not None
    assert spec.stack_box is None
    assert spec.stack_mass is None
    assert spec.default_agent_source == ""


def test_character_pack_validates_packs_and_collects_custom_canvas_metadata(
    tmp_path: Path,
) -> None:
    source = _make_source(
        tmp_path,
        {
            "name": "大画布角色",
            "canvas": [900, 500],
            "body_box": [120, 80, 780, 470],
            "head_box": [200, 60, 700, 240],
            "stack_box": [180, 120, 720, 470],
            "stack_mass": 0.85,
            "default_agent_source": "dsh",
        },
        phrases={"daily": ["自定义画布台词"]},
        interaction={"stack_land": ["落地成功"]},
    )
    assert validate_character_source(source) == []

    out = tmp_path / "mods" / "character.wide"
    ok, message = build_character_pack(source, out, link=False)
    assert ok, message

    manifest_obj, errors = load_manifest(out)
    assert errors == [] and manifest_obj is not None

    characters, _res = collect_characters(
        root=tmp_path / "data", mod_dirs=(tmp_path / "mods",), frameseq_mode="off"
    )
    wide = next(c for c in characters if c.id == "wide")
    assert wide.canvas == (900, 500)
    assert wide.body_box == (120, 80, 780, 470)
    assert wide.head_box == (200, 60, 700, 240)
    assert wide.stack_box == (180, 120, 720, 470)
    assert wide.stack_mass == 0.85
    assert wide.default_agent_source == "dsh"
    assert wide.phrases_path == (out / "videos" / "phrases.json").resolve()
    assert wide.interaction_phrases_path == (out / "videos" / "interaction_phrases.json").resolve()


def test_validate_source_and_manifest_reject_bad_extended_fields(tmp_path: Path) -> None:
    bad_mass = _make_source(tmp_path / "m1", {"stack_mass": -2.0})
    assert any("invalid stack_mass" in err for err in validate_character_source(bad_mass))

    bad_box = _make_source(tmp_path / "m2", {"stack_box": [10, 10, 900, 200]})
    assert any("invalid stack_box" in err for err in validate_character_source(bad_box))

    bad_src = _make_source(tmp_path / "m3", {"default_agent_source": "bad/src"})
    assert any(
        "invalid default_agent_source" in err for err in validate_character_source(bad_src)
    )

    # mod.json 中 interaction_phrases 路径逃逸必须被 manifest 校验拦截
    pack = tmp_path / "mods" / "character.escape"
    (pack / "videos").mkdir(parents=True)
    (pack / "videos" / "idle.webm").write_bytes(b"")
    (pack / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "character.escape",
                "kind": "content",
                "name": "Escape",
                "version": "1.0.0",
                "api_version": "1",
                "core_requires": ">=0.1.0,<1.0.0",
                "character": {
                    "media": "videos",
                    "interaction_phrases": "../../outside.json",
                },
            }
        ),
        encoding="utf-8",
    )
    _manifest, errors = load_manifest(pack)
    assert any("interaction_phrases" in err and "escapes pack" in err for err in errors)


# ------------------------------------------------------------------ 台词加载器


def test_phrases_loader_supports_formats_bounds_and_root_guard(tmp_path: Path) -> None:
    clear_phrases_cache()
    pack = tmp_path / "pack"
    pack.mkdir()
    p_dict = pack / "phrases.json"
    p_dict.write_text(
        json.dumps(
            {
                "daily": ["第一句", "  ", "第一句"],
                "self_talk": ["第二句"],
                "states": {"work": ["搬砖中", ""], "idle": ["摸鱼中"]},
                "click": ["别戳啦"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = load_character_phrases(p_dict, allowed_root=pack)
    assert loaded.daily == ("第一句", "第二句")
    assert loaded.states == {"work": ("搬砖中",), "idle": ("摸鱼中",)}
    assert loaded.click == ("别戳啦",)

    p_list = pack / "list.json"
    p_list.write_text(json.dumps(["纯列表句一", "纯列表句二"]), encoding="utf-8")
    assert load_character_phrases(p_list, allowed_root=pack).daily == (
        "纯列表句一",
        "纯列表句二",
    )

    # 越界路径被拦截
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(["不应读出"]), encoding="utf-8")
    assert load_character_phrases(outside, allowed_root=pack) == EMPTY_CHARACTER_PHRASES

    # 损坏与超限文件静默回退
    broken = pack / "broken.json"
    broken.write_text("{broken", encoding="utf-8")
    assert load_character_phrases(broken, allowed_root=pack) == EMPTY_CHARACTER_PHRASES

    huge = pack / "huge.json"
    huge.write_bytes(b"[" + b'"a",' * (MAX_PHRASES_FILE_BYTES // 3) + b'"z"]')
    assert load_character_phrases(huge, allowed_root=pack) == EMPTY_CHARACTER_PHRASES

    # 互动台词加载
    inter = pack / "interaction_phrases.json"
    inter.write_text(
        json.dumps({"stack_land": ["稳！", "稳！"], "bicker": ["别挤我！"]}),
        encoding="utf-8",
    )
    assert load_interaction_phrases(inter, allowed_root=pack) == {
        "stack_land": ("稳！",),
        "bicker": ("别挤我！",),
    }


# ------------------------------------------------------------------ self-talk 接线


def test_self_talk_prefers_user_custom_then_character_pack_then_builtin(
    tmp_path: Path,
) -> None:
    clear_phrases_cache()
    factory = _load_self_talk_module()

    pack_a = tmp_path / "char_a"
    pack_a.mkdir()
    phrases_a = pack_a / "phrases.json"
    phrases_a.write_text(
        json.dumps(
            {
                "daily": ["A角色专属日常一", "A角色专属日常二"],
                "states": {"work": ["A角色专属工作台词"]},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    char_a = CharacterSpec(
        id="char_a",
        name="角色A",
        root=pack_a,
        media_kind="mod",
        animations=(),
        phrases_path=phrases_a,
    )
    char_b = CharacterSpec(
        id="char_b",
        name="角色B",
        root=tmp_path / "char_b",
        media_kind="mod",
        animations=(),
        phrases_path=None,
    )

    cfg_a = Config(tmp_path / "cfg_a")
    cfg_b = Config(tmp_path / "cfg_b")
    pet_a = SimpleNamespace(
        slot=0,
        config=cfg_a,
        window=SimpleNamespace(character=char_a, bubble_state_key="work"),
    )
    pet_b = SimpleNamespace(
        slot=1,
        config=cfg_b,
        window=SimpleNamespace(character=char_b, bubble_state_key="work"),
    )
    context = SimpleNamespace(
        owner="fun.self-talk",
        host=SimpleNamespace(config=cfg_a, window=pet_a.window),
        ports=SimpleNamespace(
            pets=SimpleNamespace(pets=lambda: (pet_a, pet_b)),
            storage=SimpleNamespace(data_dir=lambda _owner: tmp_path / "data"),
            scheduler=SimpleNamespace(call_later=lambda *_a: "h", cancel=lambda _h: None),
            presentation=SimpleNamespace(say=lambda *_a, **_k: True),
        ),
    )
    rt = factory.SelfTalkRuntime(context)

    # 1) 默认模式：角色A优先读自身角色包，角色B平滑回退全局内置池
    assert rt._daily_pool(cfg_a, pet=pet_a) == ("A角色专属日常一", "A角色专属日常二")
    assert rt._daily_pool(cfg_b, pet=pet_b) == factory.daily_pool.load_pool()
    assert rt._state_queue(cfg_a, pet_a, 0) == ["A角色专属工作台词"]
    assert set(rt._state_queue(cfg_b, pet_b, 1)) == set(factory.state_lines("work"))

    # 2) 用户显式自定义始终优先于角色包台词
    cfg_a.set("self_talk_daily_texts", ["用户手动写的每日句"])
    assert rt._daily_pool(cfg_a, pet=pet_a) == ("用户手动写的每日句",)
    cfg_a.set("self_talk_state_pools", {"work": {"mode": "custom", "lines": ["用户工作台词"]}})
    assert rt._state_queue(cfg_a, pet_a, 0) == ["用户工作台词"]
