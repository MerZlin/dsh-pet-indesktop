# -*- coding: utf-8 -*-
"""v3 数据模型与策略层用例（§2.1 schema、§2.5 静默白名单、§2.9 常量）。

两条漂移守卫值得单独说明：

1. **工具能力表必须与工具层同源**：`policy.TOOL_CAPABILITIES` 是"工具 → 分级/外发"的
   唯一落点（v0.5 的工具没有 tier 声明）。这里断言表里每个名字都真的出现在对应工具
   装配模块的源码里——工具改名/删除时这张表不许悄悄留在原地。
2. **文案纪律**（B2）：面板/卡片/拒绝提示都不许暗示"训练过的任务会被自动批准"。
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone

import pytest

from pet.catalog import DEFAULT_CHARACTER
from pet.chat import agent_screen, agent_tools, agent_write
from pet.scheduler import engine, model, policy, timeline

UTC = timezone.utc
NOW = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------- 策略层

def test_tool_capability_table_matches_the_tool_layers():
    sources = "\n".join(
        inspect.getsource(module) for module in (agent_tools, agent_write, agent_screen)
    )
    for name in policy.TOOL_CAPABILITIES:
        assert f"'{name}'" in sources or f'"{name}"' in sources, (
            f"TOOL_CAPABILITIES 里的 {name} 已经不在工具层源码里了（改名/删除后必须同步）"
        )


def test_silent_eligibility_matrix():
    assert policy.is_silent_eligible({"class": "notify", "text": "喝水"}) is True
    assert policy.is_silent_eligible({"class": "tool", "tool": "fs_read", "args": {}}) is True
    assert policy.is_silent_eligible({"class": "tool", "tool": "web_search", "args": {}}) is True
    assert policy.is_silent_eligible(
        {"class": "tool", "tool": "fs_write", "args": {"path": "a", "text": "b"}}
    ) is False
    assert policy.is_silent_eligible(
        {"class": "tool", "tool": "memory_remember", "args": {"text": "x"}}
    ) is False
    assert policy.is_silent_eligible({"class": "exec", "recipe_id": "py_version"}) is False
    assert policy.is_silent_eligible(None) is False


def test_action_rows_and_catchup_defaults():
    notify = {"class": "notify", "text": "x"}
    read = {"class": "tool", "tool": "fs_read", "args": {}}
    write = {"class": "tool", "tool": "fs_write", "args": {"path": "a", "text": "b"}}
    execution = {"class": "exec", "recipe_id": "py_version", "params": {}}
    assert policy.action_row(notify) == policy.ROW_NOTIFY
    assert policy.action_row(read) == policy.ROW_TOOL_READ
    assert policy.action_row(write) == policy.ROW_TOOL_WRITE
    assert policy.action_row(execution) == policy.ROW_EXEC
    assert policy.catchup_default(notify) == policy.CATCHUP_ONCE_WITHIN_GRACE
    assert policy.catchup_default(read) == policy.CATCHUP_ONCE_WITHIN_GRACE
    assert policy.catchup_default(write) == policy.CATCHUP_NONE
    assert policy.catchup_default(execution) == policy.CATCHUP_NONE


def test_effective_tier_comes_from_the_v2_tables():
    assert policy.effective_tier({"class": "tool", "tool": "fs_read", "args": {}}) == 0
    assert policy.effective_tier(
        {"class": "tool", "tool": "fs_write", "args": {"path": "a", "text": "b"}}
    ) == 1
    assert policy.effective_tier({"class": "exec", "recipe_id": "py_version", "params": {}}) == 2
    assert policy.effective_tier({"class": "exec", "recipe_id": "git_status", "params": {}}) == 3
    assert policy.effective_tier({"class": "exec", "recipe_id": "no_such", "params": {}}) is None
    assert policy.effective_tier({"class": "tool", "tool": "exec_shell", "args": {}}) is None


def test_label_discipline_never_promises_auto_approval():
    texts = [
        policy.row_label(row)
        for row in (policy.ROW_NOTIFY, policy.ROW_TOOL_READ, policy.ROW_TOOL_WRITE, policy.ROW_EXEC)
    ]
    texts.append(policy.absent_policy_label({"class": "exec", "recipe_id": "py_version"}))
    for text in texts:
        for banned in ("自动批准", "以后都", "无需确认", "已授权"):
            assert banned not in text, f"分级文案不许出现 {banned}"
    assert "每次都会弹确认" in policy.row_label(policy.ROW_EXEC)


def test_presence_rules_use_the_injected_idle_cap():
    assert policy.presence_present(engine.presence_snapshot()) is True
    assert policy.presence_present(engine.presence_snapshot(idle_s=100)) is True
    assert policy.presence_present(engine.presence_snapshot(idle_s=model.PRESENCE_IDLE_S)) is False
    assert policy.presence_present(engine.presence_snapshot(quiet=True)) is False
    assert policy.presence_present(engine.presence_snapshot(suspended=True)) is False


# ---------------------------------------------------------------- 模型层

def _draft(**overrides) -> dict:
    draft = {
        "title": "开会",
        "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(NOW + timedelta(minutes=10))},
        "action": {"class": "notify", "text": "该开会了"},
        "character": DEFAULT_CHARACTER,
    }
    draft.update(overrides)
    return draft


def test_build_task_round_trip_has_every_documented_field():
    task, code = model.build_task(_draft(), now=NOW)
    assert code == ""
    assert set(task) == model.TASK_FIELDS
    assert task["state"] == model.STATE_ENABLED
    assert task["v"] == model.TASK_SCHEMA_VERSION
    assert task["catchup"] == policy.CATCHUP_ONCE_WITHIN_GRACE
    assert task["condition"] == {"type": "always", "params": {}}
    assert task["delivery"] == {"channel": "bubble", "coalesce": True}


def test_task_id_is_always_generated_by_the_trusted_side():
    first, _ = model.build_task(_draft(task_id="model-id"), now=NOW)
    second, _ = model.build_task(_draft(task_id="model-id"), now=NOW)
    assert first["task_id"] != "model-id"
    assert first["task_id"] != second["task_id"]


def test_after_is_converted_to_an_absolute_instant():
    task, code = model.build_task(
        _draft(kind="after", schedule={"delay_s": 600}), now=NOW
    )
    assert code == ""
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    assert planned == NOW + timedelta(seconds=600), "after 必须换算成绝对瞬时落盘"


def test_every_period_and_anchor_shapes():
    period_task, code = model.build_task(
        _draft(kind="every", schedule={"period_s": 300}), now=NOW
    )
    assert code == ""
    assert period_task["schedule"]["period_s"] == 300
    assert period_task["schedule"]["anchor_utc"] == timeline.format_iso_utc(NOW)

    anchor_task, code = model.build_task(
        _draft(kind="every", schedule={"anchor_local_hhmm": "09:00", "days": [1, 3]}),
        now=NOW,
    )
    assert code == ""
    assert anchor_task["schedule"]["days"] == [1, 3]
    assert anchor_task["catchup"] == policy.CATCHUP_ONCE_WITHIN_GRACE


def test_side_effect_actions_cannot_opt_into_catchup():
    task, code = model.build_task(
        _draft(
            action={"class": "exec", "recipe_id": "py_version", "params": {}},
            catchup="once_within_grace",
        ),
        now=NOW,
    )
    assert code == model.REJECT_SCHEMA_INVALID


def test_egress_grant_only_makes_sense_for_egress_tools():
    task, code = model.build_task(_draft(allow_absent_egress=True), now=NOW)
    assert code == model.REJECT_SCHEMA_INVALID
    task, code = model.build_task(
        _draft(
            action={"class": "tool", "tool": "web_search", "args": {"query": "x"}},
            allow_absent_egress=True,
        ),
        now=NOW,
    )
    assert code == ""


def test_action_schema_rejects_free_form_commands():
    for action in (
        {"class": "tool", "tool": "fs_read", "args": {"path": "a", "cwd": "/"}},
        {"class": "tool", "tool": "fs_read", "args": {"path": "a", "env": {}}},
        {"class": "tool", "tool": "fs_read", "args": {"path": "../../etc/passwd"}},
        {"class": "exec", "recipe_id": "py_run_file", "params": {"relpath": "a.py", "argv": ["-c"]}},
        {"class": "notify", "text": "x", "command": "rm -rf /"},
    ):
        _task, code = model.build_task(_draft(action=action), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, action


def test_state_cleaning_round_trip_and_corruption():
    state = model.empty_state()
    runtime = model.task_runtime(state, "t1")
    runtime["fired"] = [f"k{index}" for index in range(80)]
    runtime["deny_streak"] = 2
    runtime["last_end"] = {"status": "failed", "code": "tool_error", "ts_wall": "", "planned_utc": ""}
    cleaned = model.clean_state(state)
    assert len(cleaned["tasks"]["t1"]["fired"]) == model.MAX_OCCURRENCE_RECORDS
    assert cleaned["tasks"]["t1"]["deny_streak"] == 2
    assert cleaned["tasks"]["t1"]["last_end"]["status"] == "failed"
    assert model.clean_state({"tasks": "nope"}) is None
    assert model.clean_state("nope") is None


def test_fired_ring_keeps_the_newest_records():
    runtime = model.new_runtime()
    for index in range(model.MAX_OCCURRENCE_RECORDS + 3):
        model.remember_fired(runtime, f"k{index}")
    assert len(runtime["fired"]) == model.MAX_OCCURRENCE_RECORDS
    assert runtime["fired"][-1] == f"k{model.MAX_OCCURRENCE_RECORDS + 2}"
    assert "k0" not in runtime["fired"]


# ---------------------------------------------------------------- 定时记忆（2026-10-24）

def _memory_action(text: str = "周会改到周四下午三点") -> dict:
    return {"class": "tool", "tool": "memory_remember", "args": {"text": text}}


def test_memory_remember_is_allowed_on_one_shot_schedules_only():
    """`at`/`after` 可以；`every` 拒绝——周期重申会把条目 `source` 翻成 manual。"""
    for kind, schedule in (
        ("at", {"at_utc": timeline.format_iso_utc(NOW + timedelta(minutes=10))}),
        ("after", {"delay_s": 600}),
    ):
        task, code = model.build_task(
            _draft(kind=kind, schedule=schedule, action=_memory_action()), now=NOW)
        assert code == "", (kind, code)
        assert task["action"]["tool"] == "memory_remember"

    for schedule in ({"period_s": 300}, {"anchor_local_hhmm": "09:00", "days": "daily"}):
        _task, code = model.build_task(
            _draft(kind="every", schedule=schedule, action=_memory_action()), now=NOW)
        assert code == model.REJECT_MEMORY_ONESHOT_ONLY, schedule


def test_memory_forget_is_not_a_scheduler_capability():
    """忘记是删除，没有确认面能补救删错的长期记忆：创建期就拒（不在能力表里）。"""
    assert "memory_forget" not in policy.TOOL_CAPABILITIES
    _task, code = model.build_task(
        _draft(action={"class": "tool", "tool": "memory_forget", "args": {"text": "x"}}),
        now=NOW,
    )
    assert code == model.REJECT_SCHEMA_INVALID


def test_new_reject_codes_are_in_the_closed_set_and_have_hints():
    """新增拒绝码三处同步：模型层封闭集合、工具层提示语、用例（本文件）。"""
    from pet.scheduler import tools

    assert model.REJECT_MEMORY_CREDENTIAL in model.REJECT_CODES
    assert model.REJECT_MEMORY_ONESHOT_ONLY in model.REJECT_CODES
    assert len(set(model.REJECT_CODES)) == len(model.REJECT_CODES), "拒绝族不许重复"
    missing = [code for code in model.REJECT_CODES if code not in tools._HINTS]  # noqa: SLF001
    assert missing == [], f"这些拒绝码还没有对模型的提示语：{missing}"
    assert "schema" not in tools.hint_for(model.REJECT_MEMORY_ONESHOT_ONLY)
    assert "一次性" in tools.hint_for(model.REJECT_MEMORY_ONESHOT_ONLY)


def test_card_text_cleaning_keeps_the_sentence_and_drops_control_characters():
    """确认卡上的正文：控制字符清掉、超长截断，且**只影响显示**。"""
    assert model.clean_text("周会\x00改到\n周四", limit=40) == "周会改到周四"
    assert model.clean_text("一" * 200, limit=model.CARD_PARAM_CHARS) == "一" * model.CARD_PARAM_CHARS
    assert model.clean_title("  开会  ") == "开会"
    assert len(model.clean_title("标" * 200)) == model.MAX_TITLE_CHARS


def test_limits_are_code_constants_not_config_keys():
    """D16：这些上限/时长全部写死在代码里（配置键只有 `scheduler_enabled` 一个）。"""
    assert model.MAX_TASKS == 50
    assert model.MAX_PERIODIC == 20
    assert model.MIN_PERIOD_S == 300
    assert model.MAX_PERIOD_S == 7 * 86400
    assert model.MIN_LEAD_S == 30
    assert model.MISSED_GRACE_S == 1800
    assert model.PRESENCE_IDLE_S == 300
    assert model.MAX_REARM_MS == 60000
    assert model.MIN_ARM_MS == 100
    assert model.DENY_STREAK_PAUSE == 2
    assert model.FAIL_STREAK_PAUSE == 5
    assert model.MAX_OCCURRENCE_RECORDS == 50
    assert model.MAX_SCHEDULE_CONFIRMS_PER_TURN == 3
    # 用户确认窗口只有一份预算：任务卡与写确认条共用它（`USER_CONFIRM_TIMEOUT_S`）。
    assert model.USER_CONFIRM_TIMEOUT_S == 120
    assert model.SCHEDULE_CONFIRM_TIMEOUT_S == model.USER_CONFIRM_TIMEOUT_S
    assert model.MAX_BUBBLES_PER_REPLAN == 1
    assert model.MAX_CHARACTER_ID_CHARS == 128
    from pet import config as config_mod

    source = inspect.getsource(config_mod.Config._initial_data)
    assert '"scheduler_enabled": False' in source


# ---------------------------------------------------------------- character = 角色 id

def test_character_is_a_character_id_not_a_numeric_slot():
    """`character` 是角色 id 字符串（与聊天侧 `character_id` 同一命名空间）。

    曾经这里是 `str(draft.get("character", "0") or "0")` + `isdigit()`：默认角色
    （`shenshen`）窗口里创建的「到点记一句话」，记忆被写进 `sessions/0/memory.json`，
    聊天窗口永远看不到，而用户填真实角色 id 反而被 `schema_invalid` 拒。
    """
    task, code = model.build_task(_draft(), now=NOW)
    assert code == ""
    assert task["character"] == DEFAULT_CHARACTER

    task, code = model.build_task(_draft(character="big_blue_fat_fish"), now=NOW)
    assert code == "" and task["character"] == "big_blue_fat_fish"


def test_a_missing_character_is_refused_instead_of_defaulted():
    """不填 character → 拒绝（默认值就是缺陷本身：绝不猜一个角色）。"""
    draft = _draft()
    draft.pop("character")
    _task, code = model.build_task(draft, now=NOW)
    assert code == model.REJECT_SCHEMA_INVALID

    for empty in ("", "   ", None, 0):
        _task, code = model.build_task(_draft(character=empty), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, empty


def test_illegal_character_ids_are_refused_at_creation():
    """单段目录名规则：跳目录 / 分隔符 / 盘符 / 超长 / 控制字符一律拒。"""
    bad = [
        "../x",              # 上跳
        "..",
        ".",
        "a/b",               # 分隔符
        "a\\b",
        "C:evil",            # 盘符
        "C:\\Windows",
        "/etc",
        "shen\nshen",        # 控制字符
        "x" * (model.MAX_CHARACTER_ID_CHARS + 1),
    ]
    for value in bad:
        assert model.valid_character_id(value) is False, value
        _task, code = model.build_task(_draft(character=value), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, value

    assert model.valid_character_id(DEFAULT_CHARACTER) is True
    assert model.valid_character_id("x" * model.MAX_CHARACTER_ID_CHARS) is True


def test_superscript_device_names_are_reserved_too():
    """Windows 同样保留上标数字写法：`COM¹` / `LPT².txt` 也是设备名。

    上标 `¹²³`（U+00B9/B2/B3）是 Unicode `No` 类别，既不是控制/格式字符也过得了
    `_safe_component`，于是 `character="COM¹"` 创建成功、记忆目录落到设备名行为上。
    判据按 NFKC 归一后比对，兼容形式（上标 / 全角）一起覆盖。
    """
    bad = ["COM¹", "COM²", "COM³", "com¹", "LPT¹", "LPT².txt", "lpt³",
           "ＣＯＭ１", "ＣＯＮ"]  # 全角字母数字
    for value in bad:
        assert model.valid_character_id(value) is False, repr(value)
        _task, code = model.build_task(_draft(character=value), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, repr(value)
        assert model._is_reserved_device_name(value) is True, repr(value)  # noqa: SLF001

    # 不能把普通字符一起判成设备名
    for value in ("COM", "COM¹⁰", "LPT", "COM0", "⁴COM1", "shenshen"):
        assert model._is_reserved_device_name(value) is False, repr(value)  # noqa: SLF001


def test_character_ids_must_also_be_legal_windows_directory_names():
    """`_safe_component` 挡不住的 Windows 名字：保留设备名 / 尾点 / DEL / 格式字符。

    为什么这条必须单独守：`valid_character_id` 被当成"挡住所有非法 Windows 组件"用，
    而它复用的 `_safe_component` 只拒 `空 / . / .. / 分隔符 / 盘符 / ord<32`。上面这些
    都能通过，于是任务创建成功、到点写不进记忆（设备名/非法字符建目录失败），或者
    两个不同的 id 落进同一个目录（尾点被 Windows 别名掉）。
    """
    bad = [
        "CON",                 # Windows 保留设备名
        "con",                 # 大小写不敏感
        "CON.txt",             # 带扩展名同样是设备名
        "PRN", "AUX", "NUL",
        "COM1", "com9",
        "LPT1", "lpt9",
        "shenshen.",           # 尾点：Windows 会别名成 shenshen
        "shenshen..",
        "x\x7f",               # DEL 0x7F（Cc，但 ord >= 32，_safe_component 放行）
        "she\u200bnshen",      # U+200B 零宽空格（Cf）
        "x\u202ey",            # U+202E 方向覆盖（Cf）
        "\ue000x",             # 私用区（Co）
        "\U000f0000x",         # 私用区（Co，补充私用平面）
        "a<b", 'a>b', 'a"b', "a|b", "a?b", "a*b",  # Windows 文件名非法字符
    ]
    for value in bad:
        assert model.valid_character_id(value) is False, repr(value)
        _task, code = model.build_task(_draft(character=value), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, repr(value)

    # 真实角色 id 一个都不许被误杀；"像设备名但不是"的不受影响
    for value in (DEFAULT_CHARACTER, "big_blue_fat_fish", "COM0", "CONSOLE",
                  "lpt", "fish.2", "a b"):
        assert model.valid_character_id(value) is True, repr(value)


def test_a_padded_character_is_normalized_not_stored_verbatim():
    """前后空白只会被归一（落盘的那个字符串必须与聊天侧的目录名逐字相同）。"""
    task, code = model.build_task(_draft(character=" shenshen "), now=NOW)
    assert code == ""
    assert task["character"] == DEFAULT_CHARACTER


# ---------------------------------------------------------------- 参数名与真实工具同源

def test_fs_write_is_created_with_content_not_text():
    """真实 `fs_write` 只读 `content`；创建期也认 `content`，`text` 不再放行。

    旧能力表写的是 `("path", "text")`：模型照 schema 传 `text`，到点工具读到空
    `content` → 创建空文件 / 清空已有文件，还报成功。
    """
    ok_task, code = model.build_task(
        _draft(action={"class": "tool", "tool": "fs_write",
                       "args": {"path": "notes.txt", "content": "正文"}}),
        now=NOW,
    )
    assert code == "", code
    assert ok_task["action"]["args"] == {"path": "notes.txt", "content": "正文"}

    for args in ({"path": "notes.txt", "text": "正文"}, {"path": "notes.txt"}):
        _task, code = model.build_task(
            _draft(action={"class": "tool", "tool": "fs_write", "args": args}), now=NOW)
        assert code == model.REJECT_SCHEMA_INVALID, args


def test_fs_edit_requires_the_texts_it_will_replace():
    """`fs_edit` 缺 `old_text`/`new_text` 时创建期就拒（否则到点必失败）。"""
    _task, code = model.build_task(
        _draft(action={"class": "tool", "tool": "fs_edit", "args": {"path": "notes.txt"}}),
        now=NOW,
    )
    assert code == model.REJECT_SCHEMA_INVALID

    task, code = model.build_task(
        _draft(action={"class": "tool", "tool": "fs_edit",
                       "args": {"path": "notes.txt", "old_text": "旧", "new_text": "新"}}),
        now=NOW,
    )
    assert code == ""
    assert task["action"]["args"]["old_text"] == "旧"


# ---------------------------------------------------------------- 装配不到的工具

def test_tools_the_scheduler_cannot_mount_are_refused_at_creation():
    """屏幕工具需要 GUI 抓屏通道，调度器没有：创建期就拒，不让用户白等一天。"""
    assert policy.UNMOUNTED_TOOLS, "这份清单不该是空的（屏幕工具就是装配不到的那两个）"
    for tool in sorted(policy.UNMOUNTED_TOOLS):
        assert policy.tool_mounted(tool) is False
        _task, code = model.build_task(
            _draft(action={"class": "tool", "tool": tool, "args": {}}), now=NOW)
        assert code == model.REJECT_TOOL_NOT_MOUNTED, tool

    assert model.REJECT_TOOL_NOT_MOUNTED in model.REJECT_CODES
    for tool in ("fs_read", "fs_write", "memory_remember"):
        assert policy.tool_mounted(tool) is True


def test_state_cleaning_keeps_the_persisted_failure_reason_and_tolerates_old_state():
    """`last_end.detail` 进白名单；**旧 state 没有这个字段**照样加载（向后兼容）。

    向后兼容是硬要求：上次升级前落盘的 state 里没有 `detail` 键，读侧不许炸，
    也不许把整份 state 判成损坏（那会把所有任务转成暂停）。
    """
    # 新形态：原因码读得回来
    state = model.empty_state()
    runtime = model.task_runtime(state, "t1")
    runtime["last_end"] = {"status": "failed", "code": "tool_error", "ts_wall": "",
                           "planned_utc": "", "detail": "tool_args_type"}
    cleaned = model.clean_state(state)
    assert cleaned["tasks"]["t1"]["last_end"]["detail"] == "tool_args_type"

    # 旧形态：没有 detail 键（升级前的盘上文件）
    legacy = model.empty_state()
    legacy_runtime = model.task_runtime(legacy, "t2")
    legacy_runtime["last_end"] = {"status": "failed", "code": "tool_error",
                                  "ts_wall": "", "planned_utc": ""}
    cleaned_legacy = model.clean_state(legacy)
    assert cleaned_legacy is not None
    assert cleaned_legacy["tasks"]["t2"]["last_end"]["status"] == "failed"
    assert cleaned_legacy["tasks"]["t2"]["last_end"]["detail"] == ""

    # 畸形 detail（非字符串 / 超长垃圾）→ 清洗成空串或限长文本，不炸
    dirty = model.empty_state()
    dirty_runtime = model.task_runtime(dirty, "t3")
    dirty_runtime["last_end"] = {"status": "failed", "code": "tool_error",
                                 "ts_wall": "", "planned_utc": "", "detail": {"x": 1}}
    assert model.clean_state(dirty)["tasks"]["t3"]["last_end"]["detail"] == ""
