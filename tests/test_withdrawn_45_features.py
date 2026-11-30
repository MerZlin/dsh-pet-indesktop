# -*- coding: utf-8 -*-
"""4.5 完善裁定的**撤出**守卫（2026-11-18，两包累计）。

被撤出的不是"默认关"，而是**完整撤出**：入口、配置有效读写、启动轮询、专属实现
与仅为它引入的依赖一起走。因此这里的守卫分四组，缺一组就不算撤干净：

1. **文件与引用**：专属模块文件必须不存在，``pet/`` / ``tools/`` / ``packaging/`` /
   ``scripts/`` 里不得再出现它们的名字或符号（含函数级延迟 import：那样写照样能跑）。
2. **配置面**：被撤出的键不得留在出厂表、reload 白名单、``FEATURES`` 声明、
   ``module.toml`` 与设置页默认值标记表里——**键留着就是死开关**。
   同时：旧 ``config.json`` 里残留的坏值/``true`` **读回是 None**（不启用），
   并且**不被静默删除**（替用户删他手写的值比留着更糟，与 ``pnpm_bin`` 先例一致）。
3. **不误删共用件**：系统媒体/灵动岛控制、内置抓屏、本地 RapidOCR、通用角色机制、
   四路内置 Agent 与 `custom_agents` 只读通道、DSH 桥接与外部对话都必须还在，
   而且**签名里不再带撤出参数**。
4. **旧数据不崩、不迁移**：``character == "companion"`` 这种旧开发配置走**通用**
   角色回退（缺素材 ⇒ 回退默认角色重试一次），不新造专属迁移玩法，也不删用户角色包。

第二包（Astra2620 范围复审后主控采纳）追加两条判据：

- **#245 第五路 `external`**（快照协议 + 自家 hook 安装链）整条撤；**用户自己
  ``custom_agents`` 里 key=external 的只读 JSONL 条目是另一条通道，必须照旧有效**
  （`_AGENT_LINK_BUILTIN_KEYS` 恢复四路就是为了把它放回来）。
- **#326 波点**：曲目源、媒体键控制、启动项、路径行一起撤；通用 SMTC / foobar
  标题源 / 其余四个可启动播放器 / lrclib 质量闸一行不动。
"""

from __future__ import annotations

import ast
import inspect
import json
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PET = REPO / "pet"
TOOLS = REPO / "tools"

#: 七项撤出各自带走的模块文件（相对仓库根）。文件不存在是"删干净"的第一条。
WITHDRAWN_MODULE_FILES = (
    # #299 手机联动（电脑端协议面 + 设置块 + 协议面那一格的状态摊平）
    "pet/agent_link/mobile_link.py",
    "pet/agent_link/mobile_link_dialog.py",
    "pet/agent_link/live_status.py",
    # #232 专属伙伴形态
    "pet/companion_form.py",
    # #156 屏幕二维码
    "pet/screen_qr.py",
    # #396 外部命令截图后端
    "pet/vision_capture.py",
    "pet/settings_vision_capture.py",
    # #363 AI 超分 / 素材增强
    "pet/asset_upscale.py",
    "tools/upscale_assets.py",
    # #415 独立网易云浮控
    "pet/music/floatbar.py",
    # #397 洛雪专属歌词进度源
    "pet/music/lxmusic.py",
    # #245 第五路 external（快照协议 + 自家 hook 安装链）
    "pet/agent_link/agent_snapshot.py",
    "pet/agent_link/external_hook_install.py",
    # #326 波点曲目源 + 媒体键控制
    "pet/music/bodian.py",
    "pet/music/bodian_control.py",
)

#: 生产树里**任何一行**都不许再出现的名字（模块名 / 符号名 / 用户可见名字）。
WITHDRAWN_TOKENS = (
    "mobile_link",
    "MobileLink",
    "live_status",
    "live_agent_report",
    "companion_form",
    "CompanionForm",
    "COMPANION_TOGGLE",
    "COMPANION_HINT",
    "联动伙伴形态",
    "screen_qr",
    "vision_capture",
    "capture_command",
    "asset_upscale",
    "upscale_assets",
    "upscale-frame-v1",
    "UPSCALE_FORMAT",
    "UPSCALE_ENCODERS",
    "UPSCALE_PIPELINES",
    "upscale_note",
    "floatbar",
    "create_floatbar",
    "lxmusic",
    "LX_APP_ID",
    "洛雪",
    # #245 第五路 external（保留 custom_agents 的 key=external —— 那不是同一个东西）
    "ExternalAgentMonitor",
    "external_hook_install",
    "agent_snapshot",
    "dsh-pet-external-hook",
    "external_plugin_dir",
    "external_state_file",
    "external_state_path",
    # #326 波点（曲目源 / 媒体键 / 启动项 / 设置行 / 菜单文案）
    "bodian",
    "BODIAN",
    "allow_bodian",
    "music_open_bodian",
    "波点音乐歌词",
    "打开波点并播放",
)

#: 被撤出的持久键（键留着就是死开关）。
WITHDRAWN_CONFIG_KEYS = ("lxmusic_enabled", "vision_capture_command",
                        "bodian_lyrics_enabled")

#: 被撤出的 **agent_link 子键**（在 ``agent_link`` 那棵字典里，不在顶层）。
WITHDRAWN_AGENT_LINK_KEYS = ("external", "external_state_path")

#: 这些目录里的 ``*.py`` / ``*.toml`` / ``*.spec`` / ``*.iss`` / ``*.json`` 都在扫描面内。
SCAN_SUFFIXES = (".py", ".toml", ".spec", ".iss", ".json", ".yml", ".txt")


def _iter_scan_files():
    for root in (PET, TOOLS, REPO / "packaging", REPO / "scripts"):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix not in SCAN_SUFFIXES or not path.is_file():
                continue
            if "__pycache__" in path.parts:
                continue
            yield path


# --------------------------------------------------------------- 1. 文件与引用
@pytest.mark.parametrize("relative", WITHDRAWN_MODULE_FILES)
def test_withdrawn_module_files_are_gone(relative):
    """撤出 = 文件不存在（防"删了又被静默合回来"）。"""
    assert not (REPO / relative).exists(), f"{relative} 回潮：该项已按 4.5 完善裁定撤出"


def test_production_tree_has_zero_withdrawn_references():
    """整棵生产树零引用（含函数级延迟 import 与 from pet.xxx 写法）。"""
    offenders = []
    for path in _iter_scan_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for token in WITHDRAWN_TOKENS:
                if token in line:
                    offenders.append(f"{path.relative_to(REPO)}:{lineno}: {token} → {line.strip()}")
    assert not offenders, "撤出项的回潮引用：\n" + "\n".join(offenders)


def test_removed_config_keys_are_not_read_by_any_code():
    """被撤出的键不许再有任何读点（读到就意味着有东西还靠它工作）。"""
    offenders = []
    for path in sorted(PET.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for key in WITHDRAWN_CONFIG_KEYS:
            if key in text:
                offenders.append(f"{path.relative_to(REPO)}: {key}")
    assert not offenders, "被撤出的键仍有读点：\n" + "\n".join(offenders)


# ------------------------------------------------------------------ 2. 配置面
def test_removed_keys_are_absent_from_defaults_and_reload_whitelist():
    """出厂表与 reload 白名单里都不许再有这两个键。"""
    from pet.config import Config

    fresh = Config(instance_id="")
    for key in WITHDRAWN_CONFIG_KEYS:
        assert key not in fresh.data, f"{key} 仍在出厂默认表里（死开关）"

    source = inspect.getsource(type(fresh).reload)
    for key in WITHDRAWN_CONFIG_KEYS:
        assert key not in source, f"{key} 仍在 reload 白名单里"


def test_removed_keys_are_absent_from_feature_declarations():
    """``FEATURES`` 与包内 ``module.toml`` 两处声明都不许再列这两个键。"""
    from pet import features

    music_keys = features.FEATURES["music"].config_keys
    vision_keys = features.FEATURES["vision"].config_keys
    assert "lxmusic_enabled" not in music_keys
    assert "vision_capture_command" not in vision_keys

    for pkg, removed in (("music", "lxmusic_enabled"), ("vision", "vision_capture_command")):
        raw = tomllib.loads((PET / pkg / "module.toml").read_text(encoding="utf-8"))
        assert removed not in raw["module"]["config_keys"], f"{pkg}/module.toml 仍声明 {removed}"


def test_removed_rows_are_absent_from_settings_default_marks():
    """设置页默认值标记表按行键索引：撤掉的行不该还留在这里。"""
    from pet import settings_default_marks as marks

    flattened = json.dumps(marks._ROW_DEFAULT_PATHS, ensure_ascii=False, default=str)
    for row_key in ("lxmusic", "bodian", "vision_capture"):
        assert row_key not in flattened, row_key


def test_legacy_true_values_read_back_as_none_and_are_not_deleted(tmp_path):
    """旧 ``true`` / 坏值**不能启用**任何东西，但也不替用户删掉他手写的值。"""
    from pet import config as config_mod

    path = tmp_path / config_mod.APP_DIR_NAME / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        "lxmusic_enabled": True,
        "vision_capture_command": "C:/some/tool.exe {out}",
        "bodian_lyrics_enabled": True,
        "music_lyric_enabled": True,
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    cfg = config_mod.Config(tmp_path, instance_id="")
    for key in WITHDRAWN_CONFIG_KEYS:
        assert cfg.get(key) is None, f"{key} 的旧值被当作有效配置读回来了"

    # 无关键照旧生效（撤出没有顺手打坏相邻功能）
    assert cfg.get("music_lyric_enabled") is True

    # 落盘一次也不许把它们抹掉：用户在盘上手写过的值留着，只是没人读
    cfg.set("music_lyric_enabled", True)
    assert cfg.save() is True
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk.get("lxmusic_enabled") is True
    assert on_disk.get("bodian_lyrics_enabled") is True
    assert on_disk.get("vision_capture_command") == legacy["vision_capture_command"]


def test_settings_page_guide_has_no_withdrawn_sections():
    """撤掉的区块不该在组说明里留条目（反方向的过期条目守卫在同族用例里）。"""
    from pet.settings_page_guide import SECTION_GUIDE

    assert "桌宠形态" not in SECTION_GUIDE
    assert "截图来源（高级）" not in SECTION_GUIDE


# ------------------------------------------------------------ 3. 不误删共用件
def test_system_media_controls_survive_the_floatbar_withdrawal():
    """网易云浮控撤出，但**既有的**系统媒体采样与传输控制必须还在。

    灵动岛/右键菜单的音乐控制复用的就是这几个入口：它们属于通用能力，不是浮条的
    专属实现。同时采样入口的签名里不许再留着 ``allow_lxmusic`` 这类撤出参数。
    """
    from pet.music import now_playing

    signature = inspect.signature(now_playing.get_now_playing)
    assert "allow_lxmusic" not in signature.parameters
    assert callable(now_playing.get_now_playing)
    assert callable(now_playing.skip_track)
    assert callable(now_playing.toggle_play_pause)

    # 右键菜单与歌词链路仍靠它们（撤浮条不许波及这两处）
    shared = (PET / "context_menus" / "shared.py").read_text(encoding="utf-8")
    assert "now_playing.toggle_play_pause" in shared
    lyric = (PET / "music" / "lyric_controller.py").read_text(encoding="utf-8")
    assert "now_playing.get_now_playing" in lyric


def test_withdrawn_player_sources_leave_the_existing_source_switches():
    """专属源均撤出，原有浏览器/foobar 设置及其写回映射仍完整。"""
    from pet.music import settings as music_settings

    assert not hasattr(music_settings, "bodian_rows")
    assert not hasattr(music_settings, "bodian_supported")
    assert callable(music_settings.foobar_lyrics_rows)
    assert ("bodian_check", "bodian_lyrics_enabled") not in music_settings._SOURCE_SWITCHES
    assert any(key == "foobar_lyrics_enabled"
               for _control, key in music_settings._SOURCE_SWITCHES)


def test_builtin_screen_capture_survives_and_has_no_external_command_seam():
    """外部命令后端撤出后回到**简单内置路径**：抓屏入口不再收命令参数。"""
    from pet import vision

    assert "capture_command" not in inspect.signature(vision.capture_screen_image).parameters
    assert "capture_command" not in inspect.signature(vision.capture_screen_bytes).parameters
    reply_sig = inspect.signature(vision.look_at_screen_reply)
    assert "capture_command" not in reply_sig.parameters


def test_local_ocr_worker_survives_the_qr_withdrawal():
    """只撤二维码分支：本地 RapidOCR 那条路（含 cv2 解码 PNG）必须原样还在。"""
    from pet.screen_capture import ocr_worker

    for name in ("main", "run", "to_blocks", "decode_png", "write_result", "read_frame"):
        assert hasattr(ocr_worker, name), f"OCR 工作端少了 {name}（撤二维码不许动 OCR 主链）"
    for name in ("QR_FLAG", "run_qr", "decode_qr", "cv2_problem", "write_codes"):
        assert not hasattr(ocr_worker, name), f"二维码分支残留：{name}"

    # cv2 / onnxruntime 是 RapidOCR 的运行时依赖，不许跟着二维码一起删
    requirements = (REPO / "requirements.txt").read_text(encoding="utf-8")
    assert "opencv-python-headless" in requirements
    assert "onnxruntime" in requirements
    assert "rapidocr" in requirements


def test_generic_agent_link_chain_is_untouched():
    """通用 Agent 状态联动与 `custom_agents` 只读通道仍在（撤第五路不许波及它们）。"""
    from pet.agent_link import AgentLinkManager

    assert callable(AgentLinkManager._on_agent_state)
    assert callable(AgentLinkManager.any_busy)
    init_source = (PET / "agent_link" / "__init__.py").read_text(encoding="utf-8")
    # 自定义通道仍是通用配置面
    assert "custom_agents" in init_source
    # 手机联动那一格（协议面专用）已撤：它只是 _last_raw 的一个只读投影
    assert not hasattr(AgentLinkManager, "live_agent_report")


def _native_index_payload(cp, **extra):
    payload = {
        "schema": cp.SCHEMA,
        "id": "companion",
        "name": "companion",
        "canvas": [720, 1280],
        "fps": 30,
        "parts": ["core"],
        "clips": [{
            "name": "idle", "category": "idle", "dir": "anim/idle", "frames": 2,
            "content_sha": "0" * 64, "bytes": 1,
        }],
        "format": "lossless-frame-v1",
        "pipeline": "unblend-white-v6",
    }
    payload.update(extra)
    return payload


def test_upscale_pack_format_is_refused_but_native_is_not():
    """撤的是**超分格式本身**：`upscale-frame-v1` 拒收，原生素材照旧收下。"""
    from pet import character_pack as cp

    assert cp.SUPPORTED_FORMATS == frozenset({"lossless-frame-v1"})
    index = cp.parse_index(_native_index_payload(cp))
    assert index.format == "lossless-frame-v1", "原生素材必须照旧收下"

    for pipeline in ("upscale-ai-x2", "upscale-resample-x2"):
        with pytest.raises(cp.IndexError_):
            cp.parse_index(_native_index_payload(
                cp, format="upscale-frame-v1", pipeline=pipeline))


def test_native_pack_with_harmless_source_metadata_still_loads():
    """撤超分 **不等于**"出现来源元数据就拒"（第一包那条禁令过宽，已纠正）。

    判据：产品的准入面是**格式 + 处理链**；索引里多出来的说明性键（包括当年超分产物
    用过的那块 `provenance` 形状）对原生包无害，必须原样放行——否则未来任何普适的
    来源/出处元数据都会踩到一条为撤一个工具而设的禁令。
    """
    from pet import character_pack as cp

    payload = _native_index_payload(
        cp,
        provenance={"kind": "ai-upscale", "ai": True, "factor": 2},
        source="someone-elses-pipeline",
        origin_note={"tool": "irrelevant"},
    )
    index = cp.parse_index(payload)
    assert index.format == "lossless-frame-v1"
    assert index.pipeline == "unblend-white-v6"
    # 产品不认识也不展示它：索引对象上没有 provenance 这一栏（撤出后不再解析）
    assert not hasattr(index, "provenance")


# --------------------------------------------------- 4. 旧数据不崩、不迁移
def test_legacy_companion_character_falls_back_to_the_generic_role_path(monkeypatch):
    """旧 ``character == "companion"``：走**通用**缺素材回退，不新造专属迁移。

    判据是产品既有那一条（``AppShell._create_ui_with_character_fallback``）：
    非默认角色缺素材 ⇒ 回退默认角色重试一次。这里用替身宿主直接调它——不起 Qt、
    不建窗口，只验那一条分支。
    """
    from pet import catalog
    from pet.app import AppShell

    created: list[str] = []

    class _Instance:
        def _create_ui(self, character_id: str) -> None:
            created.append(character_id)
            if character_id != catalog.DEFAULT_CHARACTER:
                raise FileNotFoundError(character_id)

    class _Config:
        def __init__(self) -> None:
            self.written: dict[str, object] = {}

        def set(self, key, value) -> None:
            self.written[key] = value

    class _Host:
        def __init__(self) -> None:
            self.instance = _Instance()
            self.config = _Config()

    host = _Host()
    AppShell._create_ui_with_character_fallback(host, "companion")

    assert created == ["companion", catalog.DEFAULT_CHARACTER]
    assert host.config.written == {"character": catalog.DEFAULT_CHARACTER}

    # 专属形态不是保留 id：它只是普通角色 id，由通用发现链决定装没装
    assert catalog.is_reserved_character_id("companion") is False


def test_missing_companion_material_does_not_raise_from_the_resolver(tmp_path, monkeypatch):
    """素材不在盘上时解析器也**不抛**：回退内置素材目录，角色包一个字节不动。"""
    from pet import character_pack as cp
    from pet import catalog

    monkeypatch.setattr(catalog, "character_pack_active", lambda _cid: None)
    monkeypatch.setattr(catalog, "external_character_dirs", lambda: [])
    assert catalog.resolve_character_video_dir("companion") == catalog.character_video_dir("companion")


# =========================================== 5. #245 第五路 external 的撤出
def _agent_link_class_ast():
    """``AgentLinkManager`` 的 AST 节点（不 import 它：那是 Qt 模块）。"""
    tree = ast.parse((PET / "agent_link" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "AgentLinkManager":
            return node
    raise AssertionError("pet/agent_link/__init__.py 里找不到 AgentLinkManager")


FOUR_BUILTIN_AGENTS = {"dsh", "claude", "cursor", "opencode"}


def test_agent_link_declares_exactly_four_builtin_channels():
    """第五路撤出后，内置通道回到四路——AGENT_NAMES 是设置页与气泡共用的那张表。"""
    cls = _agent_link_class_ast()
    names = None
    for node in cls.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "AGENT_NAMES" for t in node.targets):
            names = ast.literal_eval(node.value)
    assert names is not None, "AGENT_NAMES 不见了（改名请同步本守卫）"
    assert set(names) == FOUR_BUILTIN_AGENTS
    assert "external" not in names


def test_agent_link_constructs_only_the_four_builtin_monitors():
    """``monitors`` 字典字面量里不许再出现第五路（它在 apply_config 里被逐个启停）。"""
    cls = _agent_link_class_ast()
    keys = set()
    for node in ast.walk(cls):
        # 带注解的赋值（``self.monitors: dict[str, BaseAgentMonitor] = {...}``）是
        # AnnAssign，不带注解的是 Assign——两种都要看，否则守卫会"什么都没找到"就绿。
        if isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign):
            target = node.targets[0] if len(node.targets) == 1 else None
            value = node.value
        else:
            continue
        if not (isinstance(target, ast.Attribute) and target.attr == "monitors"):
            continue
        assert isinstance(value, ast.Dict), "monitors 不再是字面量字典（守卫要同步）"
        keys |= {k.value for k in value.keys if isinstance(k, ast.Constant)}
    assert keys == FOUR_BUILTIN_AGENTS, keys


def test_external_fifth_route_surface_is_gone():
    """安装面 / 快照面 / 开关分支三处一起没了（撤的是整条通道，不是默认关）。"""
    src = (PET / "agent_link" / "__init__.py").read_text(encoding="utf-8")
    for gone in ("external_plugin_dir", "external_state_file",
                 'agent_key == "external"', "external_hook_install"):
        assert gone not in src, f"第五路残留：{gone}"
    assert not (REPO / "integrations" / "dsh-pet-external-hook").exists()


def test_removed_agent_link_keys_are_absent_from_defaults_and_declarations():
    from pet import features
    from pet.config import Config

    fresh = Config(instance_id="")
    for key in WITHDRAWN_AGENT_LINK_KEYS:
        assert key not in fresh.data["agent_link"], f"agent_link.{key} 仍在出厂表里"

    declared = set(features.FEATURES["agent_link"].config_keys)
    for key in WITHDRAWN_AGENT_LINK_KEYS:
        assert f"agent_link.{key}" not in declared

    raw = tomllib.loads((PET / "agent_link" / "module.toml").read_text(encoding="utf-8"))
    for key in WITHDRAWN_AGENT_LINK_KEYS:
        assert f"agent_link.{key}" not in raw["module"]["config_keys"]


def test_four_builtin_agent_keys_are_the_reserved_set_again():
    """保留键恢复四路：第五路占掉的那个名字（external）重新空出来给用户用。"""
    from pet import config as config_mod

    assert tuple(config_mod._AGENT_LINK_BUILTIN_KEYS) == ("dsh", "claude", "cursor", "opencode")


def test_user_custom_agent_named_external_survives_the_cleaner():
    """**不许**顺手吃掉用户自己那条 key=external 的 ``custom_agents`` 条目。

    这两件事完全不同：第五路内置通道（快照 + hook 安装）已撤；``custom_agents`` 是
    用户自己指路的一条**只读 JSONL** 通道，它的 key 是自由命名——把 external 留在
    内置保留键里的后果正是这条用户配置被 ``_clean_custom_agents`` 静默丢弃。
    """
    from pet import config as config_mod

    raw = {
        "custom_agents": [
            {"key": "external", "name": "我的外部 Agent", "path": "~/agent-events.jsonl"},
            {"key": "claude", "name": "撞内置键的条目", "path": "~/x.jsonl"},
        ],
        "dsh": True,
        "external": True,
        "external_state_path": "",
    }
    cleaned = config_mod._clean_agent_link_data(raw)

    assert cleaned["custom_agents"] == [
        {"key": "external", "name": "我的外部 Agent", "path": "~/agent-events.jsonl"},
    ], "用户的 key=external 条目被吞了（或内置保留键没恢复四路）"
    assert cleaned["dsh"] is True
    # 旧布尔值原样留在字典里（不替用户删他手写的值），但没有任何通道认它
    assert cleaned.get("external") is True


def test_legacy_external_true_loads_without_starting_anything(tmp_path):
    """旧只布尔 ``external: true``：读得回来、不报错，也不指向任何监视器。"""
    from pet import config as config_mod

    path = tmp_path / config_mod.APP_DIR_NAME / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "agent_link": {
            "external": True,
            "external_state_path": "D:/somewhere/snapshot.json",
            "claude": True,
        },
    }), encoding="utf-8")

    cfg = config_mod.Config(tmp_path, instance_id="")
    agent_cfg = cfg.data["agent_link"]
    # 相邻通道照旧生效
    assert agent_cfg["claude"] is True
    # 旧值既没被"合法化"成通道，也没被静默抹掉
    assert agent_cfg.get("external") is True
    assert agent_cfg.get("external_state_path") == "D:/somewhere/snapshot.json"
    # 真正决定"起不起通道"的那张表里没有它（见上面两条 AST 守卫）


def test_generic_agent_link_pieces_survive_the_fifth_route_withdrawal():
    """**保留面**：基类 / 自定义监视器 / 桥接安装 / DSH 桥接 / 外部对话。"""
    src = (PET / "agent_link" / "__init__.py").read_text(encoding="utf-8")
    assert "class BaseAgentMonitor" in src
    assert "class CustomAgentMonitor(BaseAgentMonitor)" in src
    assert "CustomAgentMonitor(" in src, "自定义通道的构造点被删了"
    assert (PET / "agent_link" / "bridge_install.py").is_file()
    assert (REPO / "integrations" / "dsh-pet-bridge").is_dir()
    assert (PET / "agent_link" / "dsh_channel.py").is_file()
    assert (PET / "agent_link" / "channel_dialog.py").is_file()


# ============================================== 6. #326 波点的撤出
def _function_arg_names(path: Path, function_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            args = node.args
            return {a.arg for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)}
    raise AssertionError(f"{path.name} 里找不到 {function_name}")


def test_bodian_modules_are_gone_and_players_registry_is_clean():
    from pet.music import players

    assert "bodian" not in players.PLAYERS
    # 原有四家可启动播放器一个不少（撤的只是波点那一格）
    assert set(players.PLAYERS) == {"netease", "qqmusic", "kugou", "soda"}


def test_now_playing_lost_the_bodian_source_and_its_parameter():
    now_playing = PET / "music" / "now_playing.py"
    for fn in ("get_now_playing", "_read_async"):
        assert "allow_bodian" not in _function_arg_names(now_playing, fn), fn
    src = now_playing.read_text(encoding="utf-8")
    for gone in ("_read_bodian_playback", "bodian_control", "sampled_from_bodian",
                 "_read_lx_playback", "allow_lxmusic"):
        assert gone not in src, f"撤出参数/来源残留：{gone}"


def test_lyric_controller_lost_the_bodian_switch():
    src = (PET / "music" / "lyric_controller.py").read_text(encoding="utf-8")
    assert "_bodian_enabled" not in src
    assert "bodian_lyrics_enabled" not in src


def test_bodian_menu_and_settings_surface_are_gone():
    from pet import features
    from pet import settings_default_marks as marks
    from pet.settings_page_guide import SECTION_GUIDE

    spec = features.FEATURES["music"]
    assert "music_open_bodian" not in spec.menu_action_ids
    assert "bodian_lyrics_enabled" not in spec.config_keys

    raw = tomllib.loads((PET / "music" / "module.toml").read_text(encoding="utf-8"))
    assert "music_open_bodian" not in raw["module"]["menu_action_ids"]
    assert "bodian_lyrics_enabled" not in raw["module"]["config_keys"]

    template = json.loads(
        (PET / "menu_templates" / "modern-default-v1.json").read_text(encoding="utf-8"))
    ids: set[str] = set()

    def _walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("id"), str):
                ids.add(node["id"])
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for value in node:
                _walk(value)

    _walk(template)
    assert "music_open_bodian" not in ids

    assert "bodian" not in marks._ROW_DEFAULT_PATHS
    assert all("波点" not in text for text in SECTION_GUIDE.values())


def test_foobar_title_source_keeps_the_seam_but_drops_the_bodian_exception():
    """``TITLE_OPAQUE_PLAYER_EXES`` 这个**接缝**留着（对账判据要落点），波点那一项没了。"""
    from pet.music import foobar, players

    assert foobar.TITLE_OPAQUE_PLAYER_EXES == frozenset()
    exes = {exe.lower() for _n, exe, _d in players.PLAYERS.values()}
    assert foobar.TITLE_OPAQUE_PLAYER_EXES <= exes
    # 注册表里每个可启动播放器要么进标题源、要么在那张表里署名——判据没被撤出打断
    assert exes <= set(foobar.KNOWN_MUSIC_EXES) | set(foobar.TITLE_OPAQUE_PLAYER_EXES)


def test_generic_music_chain_survives_the_bodian_withdrawal():
    """通用 SMTC / 标题源 / 传输控制 / 质量闸一行不动，且**不许**模拟键盘。"""
    from pet.music import now_playing

    for name in ("get_now_playing", "skip_track", "toggle_play_pause", "is_window_source",
                 "is_supplementary_source"):
        assert callable(getattr(now_playing, name)), name
    src = (PET / "music" / "now_playing.py").read_text(encoding="utf-8")
    assert "SendInput" not in src, "媒体控制不许退化成模拟键盘"

    window_pb = now_playing.Playback(
        track=now_playing.Track("t", "a"), position=None, updated_at=0.0,
        app_id="foobar2000.exe", window_source=True)
    assert now_playing.is_supplementary_source(window_pb) is True
    assert now_playing.is_window_source(window_pb) is True

    # 兼容读法：旧替身只有 app_id 时仍按补充源判（判据只有一份）
    legacy_pb = now_playing.Playback(
        track=now_playing.Track("t", "a"), position=None, updated_at=0.0,
        app_id="foobar2000.exe")
    assert now_playing.is_supplementary_source(legacy_pb) is True

    # 走 SMTC 的网易云不是补充源（按来源标记判，不按"是不是已知 exe"）
    smtc_pb = now_playing.Playback(
        track=now_playing.Track("t", "a"), position=None, updated_at=0.0,
        app_id="cloudmusic.exe")
    assert now_playing.is_supplementary_source(smtc_pb) is False
