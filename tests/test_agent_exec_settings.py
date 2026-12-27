# -*- coding: utf-8 -*-
"""受控执行 v2：总开关与设置页（阶段三b，SPEC §1.15 / §3 设置 UI / §2.5.6）。

按 `docs/SETTINGS-CHANGE-GATES.md` 的准出清单，覆盖：默认值、布尔归一（手写 `"false"`
不许被误开）、持久化 round trip、依赖（`chat_agent_tools`）、设置页行存在且保存会写盘、
只读状态页的文案（配方表 + latch 恢复条件 + 诚实边界）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.agent_exec import confirm as confirm_module
from pet.chat import exec_runtime as exec_runtime_module
from pet.chat import exec_status_dialog
from pet.config import Config


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _config(tmp_path) -> Config:
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    return cfg


def test_switch_defaults_to_on_but_still_needs_a_confirmation(tmp_path):
    """4.5.0 UX 返工：受控执行默认**开**（用户反馈"安全划太死"）。

    默认开的是能力，不是授权——每次执行仍过一次确认框（那条在
    `tests/test_agent_exec_runtime.py` / `test_assistant_defaults.py` 里钉住）。
    """
    cfg = Config(base=tmp_path / "cfg")
    assert cfg.get("chat_agent_exec") is True
    assert exec_runtime_module.exec_enabled(cfg) is True
    # 依赖仍在：工具总开关关掉，执行也不可用。
    cfg.set("chat_agent_tools", False)
    assert exec_runtime_module.exec_enabled(cfg) is False


def test_string_false_is_not_read_as_enabled(tmp_path):
    """配置手写成 `"false"` 不许被 `bool("false") is True` 误开。"""
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_exec", "false")
    assert cfg.get("chat_agent_exec") is False
    assert exec_runtime_module.exec_enabled(cfg) is False
    cfg.set("chat_agent_exec", "on")
    assert cfg.get("chat_agent_exec") is True


def test_persistence_round_trip(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_exec", True)
    cfg.save()
    reloaded = Config(base=tmp_path / "cfg")
    assert reloaded.get("chat_agent_exec") is True
    reloaded.set("chat_agent_exec", False)
    reloaded.save()
    assert Config(base=tmp_path / "cfg").get("chat_agent_exec") is False


def test_execution_requires_the_tools_switch(tmp_path):
    """§1.15 的依赖：工具总开关关着时，执行开关开着也不可用。"""
    cfg = _config(tmp_path)
    cfg.set("chat_agent_exec", True)
    assert exec_runtime_module.exec_enabled(cfg) is True
    cfg.set("chat_agent_tools", False)
    assert exec_runtime_module.exec_enabled(cfg) is False


def test_the_exec_switch_has_no_settings_row_but_still_rules_the_legacy_engine(
        qt_app, tmp_path):
    """B3 改写（规格 §2.5 #22）：`chat_agent_exec` 从用户面移除，能力与键一个字节没动。

    原用例钉"设置页有一个开关、点了能落盘"。控件撤掉之后，判据换成三件事：
    ① 设置页**没有**那一行（连控件都没有）；② 键仍有出厂默认、运行时照旧读它
    （`exec_runtime.exec_enabled` 仍按它+工具总闸判）；③ 它的当前值在「高级 › 诊断」里
    以只读事实说得出来（能力不静默消失）。
    """
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.turn import capability_facts

    cfg = _config(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert "chat_agent_exec" not in drawer.rows
        assert drawer.findChild(object, "settingRow_chat_agent_exec") is None
        assert cfg.get("chat_agent_exec") is True, "出厂仍是开"
        assert exec_runtime_module.exec_enabled(cfg) is True
        cfg.set("chat_agent_exec", False)
        assert exec_runtime_module.exec_enabled(cfg) is False, "运行时照旧读它"
        texts = [label.text() for label in drawer.fact_labels]
        assert "允许写文件：开 / 允许执行命令：开" in texts or any(
            "允许执行命令" in text for text in texts), texts
        assert capability_facts(cfg).exec is False
    finally:
        drawer.deleteLater()
        qt_app.processEvents()


def test_the_execution_cost_copy_lives_where_the_knob_lives_now(qt_app, tmp_path):
    """B3 改写（原文钉"执行那一行的说明必须写清用户权限/不是沙箱/每次确认/额度"）。

    规格 §2.5 #22 把那枚开关从设置页移除——**代价说明跟着控件走**：
    ① 权限档（能做到哪一步、问不问）只剩顶栏那枚权限按钮，它的三档后果由
       `mode_chip` 的档位文案逐条说清（`exec_tier_copy` / 审批档的人话）；
    ② "不是沙箱、跑的是你账号下的普通进程、工作区外一律拒绝"这几句仍在
       `harness_session.exec_tier_copy` 与能力清单行里，一个字都没少；
    ③ 执行额度那句（默认回合门槛 vs 长配方上限）仍只有一个出处
       （`exec_status_dialog.exec_budget_facts`，由下一条用例守）。
    """
    from pet.agent_exec.recipes import RECIPES
    from pet.assistant import harness_session as session_mod
    from pet.assistant.settings import AssistantSettingsDrawer, approval_copy
    from pet.chat.exec_status_dialog import exec_budget_facts

    cfg = _config(tmp_path)
    page = AssistantSettingsDrawer(cfg)
    try:
        assert page.findChild(object, "settingRow_chat_agent_exec") is None
        # ② 三档执行档的后果仍逐档说清（"不是 OS 沙箱"这句在 workspace / host-auto 两档）
        for tier in session_mod.EXEC_TIERS:
            copy = session_mod.exec_tier_copy(tier)
            assert copy, tier
        host_auto = session_mod.exec_tier_copy(session_mod.EXEC_TIER_HOST_AUTO)
        assert "不是 OS 沙箱" in host_auto, host_auto
        assert "工作区外" in host_auto, host_auto
        # 审批档的人话也还在（每次问我 / 预先批准 / 一律拒绝）
        for mode in ("ask", "allow", "deny"):
            assert approval_copy(mode), mode
        # ③ 额度口径仍从常量与配方表派生
        turn_budget, longs = exec_budget_facts()
        assert turn_budget > 0
        assert longs, "没有长配方这条口径就没有意义：py_pytest/py_module 必须还在"
        assert max(cap for _rid, cap in longs) == max(
            recipe.timeout_cap for recipe in RECIPES if recipe.timeout_cap > turn_budget)
    finally:
        page.deleteLater()
        qt_app.processEvents()


def test_status_row_copy_derives_the_recipe_count(qt_app, tmp_path):
    """「旧引擎配方」入口的条数从配方表**派生**：加一条配方不用改文案也不用改这里。

    B3 改写：行标题与文案换成 `settings_copy` 的逐字版（`旧引擎配方` / `只读：{K} 条内置
    配方，以及它们现在是否被禁用。`），"条数必须派生、不许手抄"这条判据一个字没松；
    措辞里同样不出现引擎内部名词。
    """
    from pet.agent_exec.recipes import RECIPES
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.settings_copy import ADVANCED_RECIPES_DESC
    from pet.assistant.settings_rows import SettingsRow

    cfg = _config(tmp_path)
    page = AssistantSettingsDrawer(cfg)
    try:
        assert ADVANCED_RECIPES_DESC.format(K=len(RECIPES)) == (
            f"只读：{len(RECIPES)} 条内置配方，以及它们现在是否被禁用。"), (
            "条数必须由配方表派生：手抄的数字会跟着配方表一起过期"
        )
        row = page.findChild(SettingsRow, "settingRow_chat_agent_exec_status")
        assert row is not None
        assert ADVANCED_RECIPES_DESC.format(K=len(RECIPES)) == row.desc_label.text()
        assert row.title_text == "旧引擎配方"
        assert "Harness" not in row.desc_label.text()
        assert row.isVisibleTo(page), "它在「工具」组里常显（诊断组才是默认收起的那一组）"
    finally:
        page.deleteLater()
        qt_app.processEvents()


def test_budget_copy_has_one_source_and_no_self_contradiction(qt_app, tmp_path):
    """设置页那一行与状态页说同一套额度，且都是从常量/配方表派生的。

    旧文案把两条不同的规则压成一句「上限 3 次 / 120 秒」：确认预算（3 次/回合）是真的，
    但 120 秒只是**默认回合门槛**，`py_pytest` / `py_module` 单次可以到 600 秒。
    """
    from pet.agent_exec.coordinator import (
        ORIGIN_USER,
        SCHEDULER_CONFIRM_BUDGET,
        TURN_EXEC_BUDGET_S,
        confirm_budget_for,
    )
    from pet.agent_exec.recipes import RECIPES
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.chat import exec_status_dialog

    turn_budget, longs = exec_status_dialog.exec_budget_facts()
    assert turn_budget == float(TURN_EXEC_BUDGET_S)
    assert dict(longs) == {
        recipe.recipe_id: recipe.timeout_cap
        for recipe in RECIPES
        if recipe.timeout_cap > turn_budget
    }, "长配方表必须等于配方表里超预算的那几条（不许手抄一份）"
    assert longs, "没有长配方这条口径就没有意义：py_pytest/py_module 必须还在"

    # B3 改写：设置页那一行（`chat_agent_exec`）已经删除，额度口径只剩状态页这一处
    # 出处（`exec_status_dialog._budget_lines`）——它必须把两个数字都写出来。
    cfg = _config(tmp_path)
    page = AssistantSettingsDrawer(cfg)
    try:
        assert page.findChild(object, "settingRow_chat_agent_exec") is None
        longest = max(cap for _rid, cap in longs)
        status_text = "\n".join(exec_status_dialog._budget_lines())
        assert f"累计用到约 {turn_budget:.0f} 秒" in status_text
        assert f"单次最高 {longest} 秒" in status_text, (
            "长配方额度必须写出来：只写 120 秒就是在说 py_pytest 跑不了")
    finally:
        page.deleteLater()
        qt_app.processEvents()

    # 状态页：确认预算按来源给（用户 3 次、定时 1 次），执行额度写清"门槛 + 长配方"。
    budget_lines = "\n".join(exec_status_dialog._budget_lines(1, 12.5))
    assert "本回合已用：确认 1 次 / 执行 12.5 秒" in budget_lines
    assert f"确认额度：{confirm_budget_for(ORIGIN_USER)} 次/回合" in budget_lines, (
        "确认预算要按来源给（用户回合），不许手抄 3"
    )
    assert f"定时任务每回合 {SCHEDULER_CONFIRM_BUDGET} 次" in budget_lines
    assert f"累计用到约 {turn_budget:.0f} 秒后不再受理新的执行请求" in budget_lines, (
        "默认回合门槛要写成「累计多少秒之后不再受理新请求」，不是每条命令的硬上限"
    )
    assert (
        "、".join(recipe_id for recipe_id, _cap in longs)
        + f" 单次最高 {max(cap for _rid, cap in longs)} 秒"
    ) in budget_lines
    assert f"其余配方不超过 {turn_budget:.0f} 秒" in budget_lines
    assert "跑满之后，本回合再提交执行会被预算挡掉" in budget_lines

    # 设置进程里没有执行器实例（用户打开的多半就是这一份）：额度口径不能跟着消失。
    static = "\n".join(exec_status_dialog._budget_lines())
    assert "读不到已用量" in static
    assert f"确认额度：{confirm_budget_for(ORIGIN_USER)} 次/回合" in static
    assert f"累计用到约 {turn_budget:.0f} 秒后不再受理新的执行请求" in static


def test_status_page_states_the_budget_even_without_a_runtime(tmp_path):
    """没有执行器实例时状态页仍写额度：否则设置页那份唯一的入口一个字都读不到。"""
    exec_runtime_module.reset_exec_runtime()
    cfg = _config(tmp_path)
    if exec_runtime_module.peek_exec_runtime() is not None:
        pytest.skip("本进程已经有执行器实例：这条用例的前提不成立")
    text = exec_status_dialog.status_text(cfg)
    assert "读不到已用量" in text
    assert "确认额度：" in text and "执行额度：" in text


def test_recipes_text_shows_enum_choices_so_the_module_whitelist_is_visible():
    """枚举取值必须出现在只读表里：`py_module` 只放行白名单模块，读不到取值就是读不到能力。"""
    from pet.agent_exec.recipes import RECIPES

    text = exec_status_dialog.recipes_text()
    enums = [
        (recipe.recipe_id, spec)
        for recipe in RECIPES
        for spec in recipe.params
        if spec.choices
    ]
    assert any(recipe_id == "py_module" for recipe_id, _spec in enums), (
        "py_module 的模块白名单必须还在：这条用例的口径才有意义"
    )
    for recipe_id, spec in enums:
        assert f"{spec.name}（{spec.kind}：{' / '.join(spec.choices)}）" in text, (
            f"{recipe_id}: 枚举取值没列出来——用户读不出这条配方放行了哪几个取值"
        )


def test_recipes_text_shows_per_module_caps_because_they_differ():
    """分模块配方的单次上限**逐模块不同**：只写配方级最大值会让 `module=ruff` 的人误判。

    单条请求按 `Recipe.timeout_for` 取模块自己的上限（ruff 120 / mypy 300 / compileall 300），
    所以这张表必须把四个模块各自的数字写出来。
    """
    from pet.agent_exec.recipes import RECIPES

    text = exec_status_dialog.recipes_text()
    multi = [recipe for recipe in RECIPES if recipe.variants]
    assert multi, "没有分模块配方：这条用例的前提不成立"
    for recipe in multi:
        caps = " / ".join(
            f"{variant.module} {variant.timeout_cap or recipe.timeout_cap} 秒"
            for variant in recipe.variants
        )
        assert f"超时上限：{recipe.timeout_cap} 秒（各模块：{caps}）" in text
        # 至少有一个模块的上限与配方级最大值不同，否则「各模块」这层说明就是噪音。
        assert any(
            (variant.timeout_cap or recipe.timeout_cap) != recipe.timeout_cap
            for variant in recipe.variants
        ), f"{recipe.recipe_id}: 各模块上限一致的话不需要写这一层"


def test_the_old_conflicting_budget_phrase_is_gone(tmp_path):
    """「上限 3 次 / 120 秒」不许再出现：它把默认门槛写成了硬上限（旧的矛盾文案）。"""
    cfg = _config(tmp_path)
    exec_runtime_module.reset_exec_runtime()
    cfg.set("chat_agent_exec", True)
    runtime = exec_runtime_module.exec_runtime_for(cfg, enablement=lambda: None) or None
    try:
        if runtime is None:  # 没有执行器实例时状态页只有开关那几行
            return
        text = exec_status_dialog.status_text(cfg)
        assert "上限 3 次 / 120 秒" not in text, (
            "旧文案把默认回合门槛写成了每条命令的硬上限，与 py_pytest 的 600 秒自相矛盾"
        )
        assert "本回合已用：" in text
        assert "确认额度：" in text and "执行额度：" in text, "确认与执行两种额度要分开写"
        assert "长配方用掉的时长照样计入本回合" in text
    finally:
        exec_runtime_module.reset_exec_runtime()


def test_status_text_reports_the_switch_and_the_latch_recovery_rule(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_exec", False)
    text = exec_status_dialog.status_text(cfg)
    assert "受控执行总开关：关" in text
    exec_runtime_module.reset_exec_runtime()
    cfg.set("chat_agent_exec", True)
    runtime = exec_runtime_module.exec_runtime_for(cfg, enablement=lambda: None) or None
    try:
        text = exec_status_dialog.status_text(cfg)
        if runtime is not None:
            assert "已解析的可执行文件" in text
            assert "本回合已用" in text
    finally:
        if runtime is not None:
            runtime.coordinator.latch_up("audit_blocked", str(tmp_path / "cfg"))
            latched = exec_status_dialog.status_text(cfg)
            assert "禁用状态：已禁用" in latched
            assert "重启应用" in latched
            assert "拨开关、改配置、等一段时间都不会清除" in latched
        exec_runtime_module.reset_exec_runtime()


#: §1.13 的配方清单闭集（顺序即设置页只读表的顺序）。Harness P0 新增 `py_module`
#: （`python -m pytest|ruff|mypy|compileall` 的逐模块白名单）⇒ 8 → 9。
_EXPECTED_RECIPE_IDS = (
    "py_version",
    "node_version",
    "uv_version",
    "git_status",
    "git_diff_stat",
    "git_log_oneline",
    "py_run_file",
    "py_pytest",
    "py_module",
)


def test_recipes_text_lists_every_builtin_recipe_and_the_honest_edges():
    """只读配方表：一条不落 + 人话风险档 + 每条的真实副作用，且不漏内部代号。

    这张表是用户判断「模型能替我跑什么」的唯一窗口：配方闭集变了（新增一条、
    或给某条加了参数位），它的档位词、参数、超时、副作用与确认文案必须一起被列出来。
    """
    from pet.agent_exec.recipes import RECIPES

    text = exec_status_dialog.recipes_text()
    assert [recipe.recipe_id for recipe in RECIPES] == list(_EXPECTED_RECIPE_IDS), (
        "配方闭集变了：新配方的档位词、参数、副作用与确认文案必须一起更新这张表"
    )
    for recipe in RECIPES:
        # 方括号里是**人话**风险档，与确认卡标题旁那枚标签共用 `confirm.tier_word`。
        assert (
            f"[{confirm_module.tier_word(int(recipe.min_tier))}] {recipe.recipe_id}" in text
        ), f"{recipe.recipe_id}: 表里没有这一行，或档位词与确认卡不是一个口径"
        assert f"超时上限：{recipe.timeout_cap} 秒" in text, f"{recipe.recipe_id}: 超时上限没列出来"
        if not recipe.params:
            assert "参数：无参数" in text, "无参数配方要写「无参数」，不能留一个空行"
        for spec in recipe.params:
            assert f"{spec.name}（{spec.kind}" in text, f"{recipe.recipe_id}: 参数 {spec.name} 没列出来"
        for effect in recipe.side_effects:
            assert effect in text, f"{recipe.recipe_id}: 副作用「{effect}」被从表里拿掉了"
        if recipe.risk_notice:
            assert f"确认文案：{recipe.risk_notice}" in text
    # P2-c（第三轮复审）：方括号里是**人话**风险档，不是 `L2`/`L3` 这类内部档位标识
    # （确认卡标题旁那枚标签上一轮已经改过来了，这张只读表跟它同一口径）。
    assert "[中风险]" in text and "[高风险]" in text
    internal_tokens = {"L2", "L3"} | {item.min_tier.name for item in RECIPES}
    for token in internal_tokens:
        assert token not in text, f"内部档位标识 {token} 漏进了设置页文案"
    # §1.13：git 三条的确认文案是定死的一句，人话风险句不许被摘要掉。
    assert "Git 会读取仓库配置，可能执行配置里关联的外部程序" in text
    honest = "\n".join(exec_status_dialog._HONEST_LINES)
    assert "不是沙箱" in honest
    assert "不受控" in honest
