# -*- coding: utf-8 -*-
"""模型能力（context window / max output）从产品设置传到 Rust Harness 的验收。

这一层只回答三件事：

1. **缺省不猜值**：服务商没声明模型能力时，`ProviderConfig` 里就是 `None`（未声明），
   落盘形状与加字段之前**逐字节相同**（旧配置不会多出 `null` 键）。
2. **按字段补全，窗口仍然不猜**（F8）：窗口是模型事实，只有用户/服务商说过才有，缺了就
   拒绝并点明缺的是窗口；输出上限这一半可以由产品补（`--max-output-tokens`），所以「只
   声明了窗口」不再拒整轮。用户单次输出偏好 `max_tokens` 仍然只作**窄化**
   （`--max-tokens`），超过可用额度时按额度裁小并在 `model_limits["notes"]` 里留下
   「由 X 调为 Y」，而不是拒掉这一轮。
3. **未声明就还是自动发现**：argv 与接线之前完全一致（不出现任何新参数）。
   用户的 `max_tokens` 是偏好，**绝不**被当成模型的 `maxOutputTokens`。

设置面另有一半：现代设置页「生成参数（高级）」两个可留空的数字项，草稿/切换/复制/
保存都不丢值；旧 `ChatSettingsDialog` 不增控件，但保存时不许把新字段抹掉。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from pet.chat.models import ProviderConfig
from pet.token_scale import compact_tokens
from pet.settings_widgets import SettingRow


# ---------------------------------------------------------------- 1. 模型层
def test_an_old_provider_config_declares_no_model_limits():
    """旧配置（没有这两个键）→ 未声明，而且**不落盘 null**（旧文件形状不变）。"""
    provider = ProviderConfig.from_dict("openai-main", {"name": "DeepSeek", "model": "m"})

    assert provider.context_window is None
    assert provider.max_output_tokens is None
    assert "context_window" not in provider.to_dict()
    assert "max_output_tokens" not in provider.to_dict()


def test_declaring_both_limits_survives_a_persist_round_trip():
    """声明的两个数字 → `to_dict` → `from_dict` 原样回来（持久化往返）。"""
    provider = ProviderConfig.from_dict(
        "openai-main", {"model": "m", "context_window": 65536, "max_output_tokens": 8192}
    )
    assert (provider.context_window, provider.max_output_tokens) == (65536, 8192)

    payload = provider.to_dict()
    assert payload["context_window"] == 65536
    assert payload["max_output_tokens"] == 8192
    again = ProviderConfig.from_dict("openai-main", payload)
    assert (again.context_window, again.max_output_tokens) == (65536, 8192)


def test_a_half_declaration_is_kept_as_declared_and_never_completed():
    """只写一个数字时，另一个**保持未声明**（不替用户补一个默认窗口）。"""
    provider = ProviderConfig.from_dict("openai-main", {"model": "m", "context_window": 32768})

    assert provider.context_window == 32768
    assert provider.max_output_tokens is None


@pytest.mark.parametrize("raw", ["abc", "", "  ", 0, -1, -8192, True, False, None, [], {}])
def test_a_value_that_is_not_a_positive_integer_is_not_a_declaration(raw):
    """手改成垃圾/0/负数/布尔 → 当作**没声明**，不拿它去算窗口。"""
    provider = ProviderConfig.from_dict(
        "openai-main", {"model": "m", "context_window": raw, "max_output_tokens": raw}
    )

    assert provider.context_window is None
    assert provider.max_output_tokens is None


def test_numeric_strings_and_floats_are_read_as_the_numbers_they_are():
    """JSON 里写成字符串/浮点的同一件事仍读得出（只是一次解析，不是猜测）。"""
    provider = ProviderConfig.from_dict(
        "openai-main", {"context_window": "65536", "max_output_tokens": 8192.0}
    )

    assert (provider.context_window, provider.max_output_tokens) == (65536, 8192)


# ---------------------------------------------------------------- 2. CLI 接线
from pet.assistant import harness_session as session_mod


class _Provider:
    """一份**不读真实配置**的服务商替身（凭据是假的，绝不发请求）。"""

    base_url = "https://example.invalid/v1"
    model = "fake-model"
    api_key = "sk-test-only-not-a-real-key"
    api_key_ref = ""

    def __init__(self, *, context_window=None, max_output_tokens=None, max_tokens=2048):
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        self.max_tokens = max_tokens


class _Config:
    dir = ""

    def __init__(self, provider):
        self._provider = provider

    def chat_settings(self):
        provider = self._provider

        class _Settings:
            active_config = provider

        return _Settings()

    def get(self, key, default=None):
        return default


def _flag_value(args, flag):
    """argv 里某个 flag 的值（没有就返回 ``None``）。"""
    tokens = [str(item) for item in args]
    for index, token in enumerate(tokens):
        if token == flag:
            return tokens[index + 1] if index + 1 < len(tokens) else ""
        name, sep, inline = token.partition("=")
        if sep and name == flag:
            return inline
    return None


def test_the_declared_window_and_output_cap_reach_the_harness_argv():
    """两个都声明 → 两个参数都到 argv；密钥仍然只在环境变量里。"""
    args, env = session_mod.provider_cli(
        _Config(_Provider(context_window=65536, max_output_tokens=8192))
    )

    assert _flag_value(args, "--context-window") == "65536"
    assert _flag_value(args, "--max-output-tokens") == "8192"
    # AUTO-MODEL Task A：出厂的 `max_tokens=2048` **不是**用户偏好，不许变成 `--max-tokens`。
    # 只有用户真的设过（`max_tokens_explicit`）才作为**窄化**交过去。
    assert _flag_value(args, "--max-tokens") is None
    assert env.get(session_mod.PROVIDER_KEY_ENV) == "sk-test-only-not-a-real-key"
    assert "sk-test-only-not-a-real-key" not in " ".join(args)


def test_undeclared_limits_leave_the_auto_discovery_path_byte_identical():
    """未声明 → 与接线之前逐字相同（不出现任何新参数），也不产生拒绝理由。"""
    args, env = session_mod.provider_cli(_Config(_Provider()))
    detail_args, detail_env, refusal = session_mod.provider_cli_detail(_Config(_Provider()))

    assert refusal == ""
    assert detail_args == args and detail_env == env
    for flag in ("--context-window", "--max-output-tokens", "--max-tokens"):
        assert _flag_value(args, flag) is None, f"未声明时不该出现 {flag}"


def test_the_output_preference_never_stands_in_for_the_model_capability():
    """`max_tokens` 是偏好：没有声明时它**不许**出现在 max-output-tokens 的位置。"""
    args, _env = session_mod.provider_cli(_Config(_Provider(max_tokens=131072)))

    assert _flag_value(args, "--max-output-tokens") is None
    assert _flag_value(args, "--max-tokens") is None


@pytest.mark.parametrize(
    "provider",
    [
        # 只声明上限 / 窗口写成 0 / 窗口是垃圾值：都不是"不能用的声明"，只是窗口还没有。
        _Provider(max_output_tokens=8192),
        _Provider(context_window=0, max_output_tokens=8192),
        _Provider(context_window="abc", max_output_tokens=8192),
    ],
)
def test_a_missing_window_is_not_a_product_side_refusal(provider):
    """窗口未知 → 产品不拒绝（Harness 现场向接口要，要不到它自己拒绝并点名窗口）。

    这三条正是 Task A 删掉的"半声明拒绝"：用户没有义务把两个数字都填上。
    """
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == "", f"缺窗口不是产品侧的拒绝点：{refusal!r}"
    assert _flag_value(args, "--context-window") is None, "产品绝不编一个窗口"


def test_a_self_contradicting_declaration_is_still_refused_visibly():
    """反方向：模型最大输出大于窗口仍是**事实写错**，这一条照旧当面拒绝。

    2026-11-23 收口（测试债）：这句话早已人话化，而且普通模型页**没有**「最大输出」输入框
    ——所以旧断言"必须出现技术字段名 `maxOutputTokens`"是陈旧期望，它期待的东西产品刻意
    不写。判据改成三件**用户真能核对的事**：拒绝仍然真实、矛盾的两个数看得见、
    给的恢复动作是他真做得到的那一步（去「模型」页点「获取模型」重新识别一次）。
    """
    args, _env, refusal = session_mod.provider_cli_detail(
        _Config(_Provider(context_window=8192, max_output_tokens=16384))
    )

    # ① 拒绝仍然真实（不因为换了措辞就变成静默放行）
    assert refusal, "自相矛盾的声明必须有可见的拒绝理由"
    # ② 矛盾本身看得见：两个数都在，而且说的是"输出上限比窗口还大"这件事
    assert "自相矛盾" in refusal, refusal
    assert compact_tokens(16384) in refusal, refusal
    assert compact_tokens(8192) in refusal, refusal
    assert "输出上限" in refusal and "比上下文窗口" in refusal, refusal
    # ③ 恢复动作是可执行的那一步（不是"去改一个已经不存在的输入框"）
    assert "获取模型" in refusal, refusal
    assert "重新识别" in refusal, refusal
    # ④ 技术字段名与内部 flag 一律不许上屏（人话化是刻意的）
    for banned in ("maxOutputTokens", "contextWindow", "context_window",
                   "max_output_tokens", "--max-output-tokens", "--context-window",
                   "--max-tokens", "请改小"):
        assert banned not in refusal, (banned, refusal)
    # ⑤ 拒绝到底：一个 flag 都不许发出去（不猜、不裁、不假装已修正）
    assert _flag_value(args, "--context-window") is None
    assert _flag_value(args, "--max-output-tokens") is None
    assert _flag_value(args, "--max-tokens") is None


def test_the_refusal_reaches_the_submit_seam_instead_of_a_quiet_fallback():
    """拒绝理由走到 `submit_refusal()` 与 `submit_turn()`（面板就能照实说出来）。"""
    assistant = session_mod.HarnessAssistant(
        _Config(_Provider(context_window=8192, max_output_tokens=16384)),
        engine=session_mod.ENGINE_STDIO,
    )
    try:
        assert assistant.submit_refusal(), "自相矛盾的声明必须拒绝提交"
        with pytest.raises(session_mod.HarnessUnavailable):
            assistant.submit_turn("hi", session_id="capabilities", turn_id="turn-capabilities")
    finally:
        assistant.close()


def test_a_usable_declaration_leaves_the_submit_seam_open():
    """声明能用时不许误伤：提交不被拒。"""
    assistant = session_mod.HarnessAssistant(
        _Config(_Provider(context_window=65536, max_output_tokens=8192)),
        engine=session_mod.ENGINE_STDIO,
    )
    try:
        assert assistant.submit_refusal() == ""
        assert _flag_value(assistant.args, "--context-window") == "65536"
        assert _flag_value(assistant.args, "--max-output-tokens") == "8192"
    finally:
        assistant.close()


def test_a_script_provider_is_not_pulled_into_the_declaration_check():
    """脚本 provider（开发/测试形态）本就不过 provider 参数：不被能力声明拦下。"""
    assistant = session_mod.HarnessAssistant(
        _Config(_Provider(context_window=65536)),
        engine=session_mod.ENGINE_STDIO,
        script="script.json",
    )
    try:
        assert assistant.submit_refusal() == ""
        assert _flag_value(assistant.args, "--context-window") is None
    finally:
        assistant.close()


# ---------------------------------------------------------------- 3. 设置面
def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _stored_config(cfg):
    """写进 config.json 的那份 chat.providers（读盘，不看内存）。"""
    return json.loads(cfg.path.read_text(encoding="utf-8"))["chat"]["providers"]


def test_the_modern_settings_page_only_exposes_context_window_override(tmp_path):
    """普通用户可选择上下文覆盖档位；模型最大输出不是用户填写项。"""
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    _qapp()
    cfg = Config(base=tmp_path)
    page = _AiSettingsPage(cfg)
    try:
        row = page.findChild(SettingRow, "settingRow_context_window")
        assert row is not None
        assert page.findChild(SettingRow, "settingRow_max_output_tokens") is None
        assert not hasattr(page, "max_output_tokens")
        assert page.context_window.currentData() == "auto"
        assert tuple(page.context_window.itemData(i) for i in range(page.context_window.count())) == (
            "auto", 1_000_000, 700_000, 500_000, 256_000, "custom")
        page.save()
        assert cfg.save()
    finally:
        page.close()
        _qapp().processEvents()

    provider = _stored_config(cfg)["openai-main"]
    assert "context_window" not in provider
    assert "max_output_tokens" not in provider


def test_the_modern_settings_page_keeps_drafts_across_switches_and_saves_them(tmp_path):
    """填了数字 → 切到另一个服务商再切回不丢（草稿）→ 复制带过去 → 保存落盘。"""
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    _qapp()
    cfg = Config(base=tmp_path)
    settings = cfg.chat_settings()
    settings.active_config.max_tokens = 4096
    settings.active_config.max_output_tokens = 8192
    cfg.set_chat_settings(settings)
    assert cfg.save()
    page = _AiSettingsPage(cfg)
    try:
        first = page.settings.active_provider
        page.set_context_window_override(65536)
        # 切走再切回：草稿不许被"配置里的旧值"顶掉。
        page._add_provider()
        copied = page.settings.active_provider
        assert copied != first
        assert page.context_window.currentData() == "custom", "复制服务商应带上已声明的模型事实"
        assert page.context_window_custom.text() == "65536"
        page.provider_combo.setCurrentData(first)
        assert page.context_window.currentData() == "custom"
        assert page.context_window_custom.text() == "65536"
        page.save()
        assert cfg.save()
    finally:
        page.close()
        _qapp().processEvents()

    stored = _stored_config(cfg)
    assert stored[first]["context_window"] == 65536
    assert stored[first]["max_tokens"] == 4096
    assert "max_output_tokens" not in stored[first]
    assert stored[copied]["context_window"] == 65536
    assert stored[copied]["max_tokens"] == 4096
    assert "max_output_tokens" not in stored[copied]


def test_the_legacy_settings_dialog_has_no_widgets_but_never_erases_the_declaration(tmp_path):
    """旧对话框不增控件；它保存一次之后新字段仍在（值不被抹掉）。"""
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    _qapp()
    cfg = Config(base=tmp_path)
    settings = cfg.chat_settings()
    provider = settings.providers["openai-main"]
    provider.context_window = 65536
    provider.max_output_tokens = 8192
    cfg.set_chat_settings(settings)
    assert cfg.save()

    dialog = ChatSettingsDialog(cfg)
    try:
        for key in ("context_window", "max_output_tokens"):
            assert dialog.findChild(SettingRow, f"settingRow_{key}") is None
        assert not hasattr(dialog, "context_window")
        dialog.save()
    finally:
        dialog.close()
        _qapp().processEvents()

    stored = _stored_config(cfg)["openai-main"]
    assert stored["context_window"] == 65536
    assert stored["max_output_tokens"] == 8192


def test_only_context_override_is_in_the_advanced_group(tmp_path):
    """上下文覆盖保留高级入口，模型最大输出不再交给用户配置。"""
    from pet.config import Config
    from pet.modern_settings_dialog import ModernSettingsDialog
    from pet.settings_widgets import SettingsSection

    app = _qapp()
    dialog = ModernSettingsDialog(Config(base=tmp_path), include_ai=True)
    try:
        sections = {}
        for section in dialog.findChildren(SettingsSection):
            title = section.toggle.text() if section.toggle is not None else ""
            sections.setdefault(title, section)
        group = sections.get("生成参数（高级）")
        assert group is not None
        keys = [row.objectName() for row in group.rows]
        assert "settingRow_context_window" in keys
        assert "settingRow_max_output_tokens" not in keys
        leftovers = sections.get("待分类（开发期）")
        if leftovers is not None:
            leftover_keys = [row.objectName() for row in leftovers.rows]
            assert "settingRow_context_window" not in leftover_keys
            assert "settingRow_max_output_tokens" not in leftover_keys
    finally:
        dialog.close()
        app.processEvents()


def test_the_legacy_dialog_copies_the_declaration_onto_a_duplicated_provider(tmp_path):
    """「添加」= 复制当前服务商：模型事实跟着复制，不是静默清空。"""
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    _qapp()
    cfg = Config(base=tmp_path)
    settings = cfg.chat_settings()
    provider = settings.providers["openai-main"]
    provider.context_window = 65536
    provider.max_output_tokens = 8192
    cfg.set_chat_settings(settings)
    assert cfg.save()

    dialog = ChatSettingsDialog(cfg)
    try:
        dialog._add_provider()
        copy_id = dialog.settings.active_provider
        dialog.save()
    finally:
        dialog.close()
        _qapp().processEvents()

    stored = _stored_config(cfg)[copy_id]
    assert stored["context_window"] == 65536
    assert stored["max_output_tokens"] == 8192
