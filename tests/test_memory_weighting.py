# -*- coding: utf-8 -*-
"""批 10C W1–W4：静默记忆权重与设置减法（先红用例）。

合同：``.scratch/assistant-45-completion/MEMORY-WEIGHT-CONTRACT-V2.md``。

本文件钉的是**多维权重**这一层新增的公开语义（改前这些名字都不存在，所以本文件
在实现之前是红的）：

- ``entry_weight(entry, now)`` 的逐因子单调性：source_authority / stability /
  use_value / recency / conflict 各一条，且 ``hits`` 走 ``log1p`` 而不是线性；
- ``recency`` 按层半衰期（user 180 / lesson 120 / fact 30 / topic 14 天）；
- ``conflict_penalties()`` 只降权**落败方**：用户最新明确纠正的那条赢，旧推断降权；
- ``heat_tier()`` 的 热/温/冷 三档；
- ``ChatMemory._enforce_limits`` 的淘汰顺序（低权重/冷条目先走，受保护项仍最后）；
- 注入预算（600 / 600 / 1200 字符、top-3）一个字都没放宽；
- 普通设置页搜不到任何记忆入口，但配置键、默认值和控件写回全部保留。

不测进程工作集回收（``pet/memory_trim.py``）：那是另一件事，本批禁止触碰。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from pet.chat.memory import (
    INJECT_CHAR_LIMIT,
    MAX_ENTRIES,
    ChatMemory,
    _is_priority_protected,
    injection_text,
    memory_payload,
    render_injection,
)
from pet.chat.memory_recall import (
    CONFLICT_PENALTY,
    LAYER_HALF_LIFE_DAYS,
    RECALL_CHAR_LIMIT,
    RECALL_TOP_K,
    TOPIC_ARCHIVE_DAYS,
    USER_CHAR_LIMIT,
    content_conflict,
    conflict_penalties,
    entry_weight,
    heat_tier,
    importance,
    is_archived,
    rank_entries,
    recall,
    render_user_snapshot,
)

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)

#: 冲突对的两种说法（数字信号：10 点 vs 11 点），与 dream 族的既有夹具同款。
SLEEP_OLD = "我每天晚上10点整就上床睡觉休息"
SLEEP_NEW = "我每天晚上11点整就上床睡觉休息"


def _qapp():
    app = QApplication.instance()
    return app or QApplication([])


def _entry(
    text: str,
    *,
    layer: str = "fact",
    source: str = "manual",
    hits: int = 1,
    days: float = 0.0,
    entry_id: str | None = None,
    **extra,
) -> dict:
    stamp = (NOW - timedelta(days=days)).isoformat()
    item = {
        "id": entry_id or f"id-{text}",
        "text": text,
        "source": source,
        "layer": layer,
        "created_at": stamp,
        "updated_at": stamp,
        "hits": hits,
    }
    item.update(extra)
    return item


def _weight(entry: dict, *, now: datetime = NOW, conflict: bool = False) -> float:
    return entry_weight(entry, now, conflict=conflict)[0]


def _factors(entry: dict, *, now: datetime = NOW, conflict: bool = False) -> dict:
    return entry_weight(entry, now, conflict=conflict)[1]


def _seed(mem: ChatMemory, entries: list[dict]) -> None:
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(
        json.dumps({"version": 1, "entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )


# ==================================================================== W1 单因子
def test_source_authority_orders_manual_over_repeated_over_stable_over_inferred():
    """单因子：只差 source 的四条（同层/同 hits/同时间）分数严格递减。"""
    manual = _entry("甲", source="manual")
    repeated = _entry("乙", source="repeated")
    stable = _entry("丙", source="auto")
    inferred = _entry("丁", source="inferred")
    scores = [_weight(item) for item in (manual, repeated, stable, inferred)]
    assert scores[0] > scores[1] > scores[2] > scores[3], scores
    # 因子值本身就是四档（不是靠其它因子凑出来的顺序）
    assert [_factors(item)["source_authority"]
            for item in (manual, repeated, stable, inferred)] == [
        1.0, 0.8, 0.6, 0.3]
    # manual 同时也是 long_term（显式记住的内容本来就该更长寿，这是有意的耦合）；
    # 其余三条在稳定性上持平，所以上面的分数差只可能来自 source_authority。
    assert [_factors(item)["stability"] for item in (manual, repeated, stable, inferred)] == [
        1.0, 0.6, 0.6, 0.6]


def test_repeated_source_sits_between_manual_and_stable():
    """``repeated`` 是独立一档，不是"manual 减一点"或"auto 加一点"。"""
    repeated = _factors(_entry("甲", source="repeated"))["source_authority"]
    manual = _factors(_entry("甲", source="manual"))["source_authority"]
    stable = _factors(_entry("甲", source="auto"))["source_authority"]
    assert stable < repeated < manual


def test_recall_hits_do_not_raise_source_authority():
    """hits 是“被召回”不是“用户反复确认”（Astra P2）：auto 不会因 hits 升权威。

    真正表示重复确认的只有磁盘上的 ``source="repeated"``；召回次数已经在
    ``use_value`` 里按 log1p 计过一次，不能再拿来抬来源。
    """
    once = _entry("甲", source="auto", hits=1)
    many_recalls = _entry("甲", source="auto", hits=500)
    assert _factors(once)["source_authority"] == 0.6
    assert _factors(many_recalls)["source_authority"] == 0.6
    assert _factors(_entry("乙", source="repeated"))["source_authority"] == 0.8


def test_stability_orders_long_term_over_project_over_one_off():
    """单因子：同来源/同 hits/同龄，只差层 → long_term > project > one_off。"""
    long_term = _entry("甲", layer="user", source="auto")
    project = _entry("乙", layer="fact", source="auto")
    one_off = _entry("丙", layer="topic", source="auto")
    assert [_factors(item)["stability"]
            for item in (long_term, project, one_off)] == [1.0, 0.6, 0.3]
    scores = [_weight(item) for item in (long_term, project, one_off)]
    assert scores[0] > scores[1] > scores[2], scores


def test_use_value_is_logarithmic_not_linear():
    """反例：hits 100 vs 10 的分差必须**远小于** 10 倍线性。"""
    ten = _entry("甲", hits=10)
    hundred = _entry("甲", hits=100)
    ratio = _weight(hundred) / _weight(ten)
    assert 1.0 < ratio < 2.0, ratio          # 实测 1.65（线性会是 10.0）
    assert ratio < 10.0 / 3.0


def test_use_value_is_capped_and_never_rewards_zero_hits():
    """封顶之后不再加分；hits=0 不出现"负分"（use_value 恒 ≥1）。"""
    assert _factors(_entry("甲", hits=0))["use_value"] == 1.0
    assert _weight(_entry("甲", hits=10_000)) == pytest.approx(
        _weight(_entry("甲", hits=1_000)), rel=1e-9)


@pytest.mark.parametrize("layer", ["user", "lesson", "fact", "topic"])
def test_recency_halves_at_each_layer_half_life(layer):
    """分层半衰期：每一层在自己的半衰期上正好衰减一半（全局 14 天已废除）。"""
    half = LAYER_HALF_LIFE_DAYS[layer]
    fresh = _entry("甲", layer=layer)
    old = _entry("甲", layer=layer, days=half)
    factors_fresh = _factors(fresh)
    factors_old = _factors(old)
    assert factors_fresh["recency"] == pytest.approx(1.0)
    assert factors_old["recency"] == pytest.approx(0.5)
    assert factors_old["stability"] == factors_fresh["stability"]


def test_recency_layer_order_at_the_same_age():
    """四层同龄 → recency 顺序 user > lesson > fact > topic（半衰期越长越抗衰减）。"""
    recencies = {
        layer: _factors(_entry("甲", layer=layer, days=30))["recency"]
        for layer in ("user", "lesson", "fact", "topic")
    }
    assert (recencies["user"] > recencies["lesson"] > recencies["fact"]
            > recencies["topic"]), recencies
    assert recencies["fact"] == pytest.approx(0.5)
    assert recencies["topic"] == pytest.approx(0.5 ** (30 / TOPIC_ARCHIVE_DAYS))


def test_future_timestamp_counts_as_age_zero():
    """未来时间（时钟回拨）按 0 天算，不出现 recency > 1 的奖励。"""
    future = _entry("甲")
    future["updated_at"] = (NOW + timedelta(days=30)).isoformat()
    assert _factors(future)["recency"] == pytest.approx(1.0)


def test_importance_delegates_to_entry_weight():
    """旧签名保留、单一真源：``importance`` 就是 ``entry_weight`` 的分数。"""
    for entry in (
        _entry("甲"),
        _entry("乙", source="auto", hits=9, days=40),
        _entry("丙", layer="lesson", source="auto", days=200),
        _entry("丁", layer="user", source="manual", days=365),
    ):
        assert importance(entry) == pytest.approx(entry_weight(entry)[0])


# ==================================================================== W1 冲突
def test_conflict_penalty_only_hits_the_losing_side():
    """未决冲突里只降**落败方**；用户最新明确纠正的那条不降权。"""
    old_inference = _entry(SLEEP_OLD, source="inferred", hits=40, days=60,
                           entry_id="old")
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new")
    assert content_conflict(old_inference, correction) is True
    penalized = conflict_penalties([old_inference, correction], now=NOW)
    assert penalized == frozenset({"old"})
    assert _factors(correction)["conflict"] == 1.0
    assert _factors(old_inference, conflict=True)["conflict"] == CONFLICT_PENALTY
    assert _weight(old_inference) > _weight(old_inference, conflict=True)


def test_user_correction_wins_and_old_inference_is_not_injected():
    """旧推断 hits 更高也不能压过用户最新纠正；落败方是冷档、不注入。"""
    old_inference = _entry(SLEEP_OLD, source="inferred", hits=40, days=60,
                           entry_id="old", keywords=["睡觉", "上床"])
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new", keywords=["睡觉", "上床"])
    ranked = rank_entries([old_inference, correction], "晚上几点上床睡觉", now=NOW)
    assert [entry["id"] for _score, entry in ranked] == ["new"]
    # 也不是"两边一起降权"的假修复
    assert _weight(correction, conflict=False) == pytest.approx(
        _weight(correction))


def test_auto_high_hits_does_not_beat_manual_correction():
    """Astra P1 反例：近期高 hits 的 auto 旧说法，不能把 manual 纠正降成冷档。"""
    old_auto = _entry(SLEEP_OLD, source="auto", hits=40, days=1,
                      entry_id="old-auto", keywords=["睡觉", "上床"])
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new-manual", keywords=["睡觉", "上床"])
    penalized = conflict_penalties([old_auto, correction], now=NOW)
    assert penalized == frozenset({"old-auto"})
    ranked = rank_entries([old_auto, correction], "晚上几点上床睡觉", now=NOW)
    assert [entry["id"] for _score, entry in ranked] == ["new-manual"]


def test_resolved_conflict_is_not_penalized():
    """用户裁过（dismissed）的冲突不再降权——降权只针对「未决」。"""
    from pet.chat.memory_recall import conflict_key

    old_inference = _entry(SLEEP_OLD, source="inferred", hits=40, days=60,
                           entry_id="old")
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new")
    key = conflict_key(old_inference, correction)
    assert conflict_penalties([old_inference, correction], now=NOW) == frozenset({"old"})
    assert conflict_penalties(
        [old_inference, correction], now=NOW, dismissed=frozenset({key})) == frozenset()


def test_conflict_loser_is_cold_until_resolved():
    """未决冲突的落败方进冷档（不注入），纠正方仍是温/热。"""
    old_inference = _entry(SLEEP_OLD, source="inferred", hits=40, days=60,
                           entry_id="old")
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new")
    assert heat_tier(old_inference, NOW) == "warm"
    assert heat_tier(old_inference, NOW, conflict=True) == "cold"
    assert heat_tier(correction, NOW, conflict=False) == "warm"


def test_recall_applies_dismissed_to_real_injection_path():
    """Astra P1：``dismissed`` 必须贯穿真实 recall，不能只传提示渲染。"""
    from pet.chat.memory_recall import conflict_key

    old_auto = _entry(SLEEP_OLD, source="auto", hits=40, days=1,
                      entry_id="old-auto", keywords=["睡觉", "上床"])
    correction = _entry(SLEEP_NEW, source="manual", hits=1, days=0,
                        entry_id="new-manual", keywords=["睡觉", "上床"])
    key = conflict_key(old_auto, correction)

    unresolved = recall([old_auto, correction], "晚上几点上床睡觉", now=NOW)
    assert [entry["id"] for entry in unresolved.entries] == ["new-manual"]
    resolved = recall([old_auto, correction], "晚上几点上床睡觉", now=NOW,
                      dismissed=frozenset({key}))
    assert "old-auto" in [entry["id"] for entry in resolved.entries]


def test_user_snapshot_excludes_cold_conflict_loser():
    """Astra P1：冷档不注入也必须落在真实 user 快照路径。"""
    old_auto = _entry(SLEEP_OLD, layer="user", source="auto", hits=40, days=1,
                      entry_id="old-auto")
    correction = _entry(SLEEP_NEW, layer="user", source="manual", hits=1, days=0,
                        entry_id="new-manual")
    text = render_user_snapshot([old_auto, correction], now=NOW)
    assert SLEEP_NEW in text
    assert SLEEP_OLD not in text


# ==================================================================== W3 淘汰
def test_eviction_drops_the_lowest_weight_entry_first(tmp_path):
    """容量压力：低权重自动事实先走，高 hits 的手钉留下。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry("手钉", source="manual", hits=9, days=1, entry_id="keep-manual"),
        _entry("常聊", source="auto", hits=6, days=2, entry_id="keep-high"),
        _entry("冷门", source="auto", hits=1, days=3, entry_id="drop-low"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert "drop-low" not in kept
    assert {"keep-manual", "keep-high"} <= kept


def test_eviction_keeps_protected_entries_until_only_they_remain(tmp_path, caplog):
    """受保护项仍最后淘汰：全库只剩受保护条目时照旧硬生效 + 一条 warning。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=2)
    _seed(mem, [
        _entry("钉一", source="manual", days=1, entry_id="m1"),
        _entry("钉二", source="manual", days=2, entry_id="m2"),
        _entry("叮", layer="lesson", source="auto", days=3, entry_id="l1"),
    ])
    assert all(_is_priority_protected(entry) for entry in mem.load())
    with caplog.at_level(logging.WARNING, logger="pet.chat.memory"):
        mem.add("新钉一句", layer="fact")
    entries = mem.load()
    assert len(entries) == 2
    assert any("受保护" in record.getMessage() for record in caplog.records)


def test_user_layer_entries_are_priority_protected():
    """合同 W3：user 层（身份/稳定偏好）即使是自动提炼也必须最后淘汰。

    Astra/DS 审查指出的旧缝隙：只保护 manual，会漏掉后台提炼进 user 层的长期
    身份。这里直接钉判据，不依赖淘汰样本。
    """
    assert _is_priority_protected({"layer": "user", "source": "auto"}) is True
    assert _is_priority_protected({"layer": "user", "source": "agent"}) is True
    assert _is_priority_protected({"layer": "lesson", "source": "auto"}) is True
    assert _is_priority_protected({"layer": "fact", "source": "auto"}) is False
    assert _is_priority_protected({"layer": "topic", "source": "auto"}) is False


def test_eviction_evicts_cold_entries_before_live_ones(tmp_path):
    """已归档（不再注入）的条目哪怕 hits 更高也先腾位置——它已经不参与任何注入。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry("忘掉的旧事", source="auto", hits=50, days=1, entry_id="cold",
               archived=True, archived_reason="user_forget"),
        _entry("在用的事实", source="auto", hits=1, days=400, entry_id="live"),
        _entry("还在用的另一条", source="auto", hits=1, days=390, entry_id="live2"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert len(kept) == 3
    assert "cold" not in kept
    assert {"live", "live2"} <= kept


def test_eviction_never_drops_the_entry_just_added(tmp_path):
    """「刚加入条目 protected」的既有语义不许退化。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=2)
    _seed(mem, [
        _entry("老事实甲", source="auto", days=1, entry_id="a"),
        _entry("老事实乙", source="auto", days=2, entry_id="b"),
    ])
    added, created = mem.add("刚说的新事实", layer="fact")
    assert created is True
    kept = {entry["id"] for entry in mem.load()}
    assert added["id"] in kept


def test_eviction_keeps_the_manual_correction_over_the_old_inference(tmp_path):
    """冲突对里用户纠正的那条不许被先淘汰（旧推断先走）。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry(SLEEP_OLD, source="inferred", hits=40, days=60, entry_id="old"),
        _entry(SLEEP_NEW, source="manual", hits=1, days=0, entry_id="new"),
        _entry("无关事实", source="auto", hits=1, days=90, entry_id="other"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert "new" in kept
    assert "old" not in kept


# ==================================================================== W2 注入
def test_user_snapshot_stays_within_its_hard_char_limit():
    """热层：user 层恒定注入，字符上限一个字都没放宽。"""
    entries = [
        _entry("我" + "很在意这件事" * 6 + f"第{index}条", layer="user",
               hits=MAX_ENTRIES - index)
        for index in range(30)
    ]
    text = render_user_snapshot(entries, now=NOW)
    assert text
    assert len(text) <= USER_CHAR_LIMIT
    assert f"/{USER_CHAR_LIMIT} 字符" in text


def test_recall_top_k_and_char_limit_are_unchanged():
    """温层：top-3 与 600 字符上限不变，只换权重。"""
    entries = [
        _entry(f"事实第{index}号要去医院复查", hits=index + 1,
               days=index % 5)
        for index in range(20)
    ]
    result = recall(entries, "去医院复查", now=NOW)
    assert len(result.entries) <= RECALL_TOP_K
    assert len(result.text) <= RECALL_CHAR_LIMIT
    best = max(entries, key=_weight)
    assert result.entries[0]["id"] == best["id"]


def test_render_injection_hard_char_limit_is_unchanged():
    """旧注入段（提炼 prompt 用）的上限也不许被权重改动顺手放宽。"""
    entries = [_entry("我" + "x" * 200 + f"第{index}条", hits=index)
               for index in range(10)]
    section = render_injection(entries)
    assert len(section) <= INJECT_CHAR_LIMIT


# ==================================================================== W4 设置减法
MEMORY_ROW_KEYS = (
    "chat_memory_enabled",
    "chat_memory_auto_extract",
    "chat_memory_extract_interval",
    "chat_memory_manage",
    "chat_memory_dream_enabled",
    "chat_memory_dream_idle_hours",
    "chat_memory_dream_min_interval_hours",
    "chat_memory_dream_fact_archive_days",
    "chat_memory_dream_manage",
)

REMOVED_TITLES = ("记住用户的事", "自动整理记忆", "提炼频率", "记忆管理", "立即整理")


def _settings_page(tmp_path, monkeypatch):
    import pet.modern_settings_dialog as settings_mod
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    config = Config(tmp_path)
    page = _AiSettingsPage(config)
    return config, page


def test_settings_page_shows_no_memory_rows(tmp_path, monkeypatch):
    """普通设置页：九个记忆行一个都不建（因此也不会有可点入口/可搜文案）。"""
    from pet.settings_widgets import SettingRow

    config, page = _settings_page(tmp_path, monkeypatch)
    try:
        rows = {row.objectName() for row in page.findChildren(SettingRow)}
        assert not {f"settingRow_{key}" for key in MEMORY_ROW_KEYS} & rows
        labels = [label.text() for label in page.findChildren(QLabel)]
        for title in REMOVED_TITLES:
            assert not any(title in text for text in labels), (title, labels)
        # 两个"入口按钮"整个删掉，不是隐藏
        assert not hasattr(page, "chat_memory_manage_btn")
        assert not hasattr(page, "chat_memory_dream_manage_btn")
        # 依赖显隐（dream 组跟总开关灰）是纯呈现逻辑，随入口一起撤掉
        assert not hasattr(page, "_dream_controls")
    finally:
        page.deleteLater()


def test_settings_page_keeps_the_controls_the_save_path_writes(tmp_path, monkeypatch):
    """控件对象必须还在：save() 要靠它们把旧配置原样写回（不新增、不删键）。"""
    config, page = _settings_page(tmp_path, monkeypatch)
    try:
        assert page.chat_memory_enabled.isChecked() is True
        assert page.chat_memory_auto_extract.isChecked() is True
        assert page.chat_memory_extract_interval.value() == 5
        assert page.chat_memory_dream_enabled.isChecked() is False
        assert page.chat_memory_dream_idle_hours.value() == 3
        assert page.chat_memory_dream_min_interval_hours.value() == 24
        assert page.chat_memory_dream_fact_archive_days.value() == 120
    finally:
        page.deleteLater()


def test_settings_dialog_has_no_memory_group(tmp_path, monkeypatch):
    """新设置窗（域装配）里也不许出现「记忆」组或它的行。"""
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config
    from pet.modern_settings_dialog import ModernSettingsDialog, SettingRow

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dialog = ModernSettingsDialog(Config(tmp_path), include_ai=True)
    try:
        titles = [label.text() for label in dialog.findChildren(QLabel)]
        assert "记忆" not in titles
        for title in REMOVED_TITLES:
            assert not any(title in text for text in titles), title
        rows = {row.objectName() for row in dialog.findChildren(SettingRow)}
        assert not {f"settingRow_{key}" for key in MEMORY_ROW_KEYS} & rows
        assert "待分类（开发期）" not in titles
    finally:
        dialog.close()
        dialog.deleteLater()


def test_old_memory_config_values_survive_a_save(tmp_path, monkeypatch):
    """以前关过/改过的记忆配置，保存设置时**不得**被页面默认值覆盖。"""
    from pet.config import Config

    _qapp()
    import pet.modern_settings_dialog as settings_mod

    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    config = Config(tmp_path)
    config.set("chat_memory_enabled", False)
    config.set("chat_memory_auto_extract", False)
    config.set("chat_memory_extract_interval", 2)
    config.set("chat_memory_dream_enabled", True)
    config.set("chat_memory_dream_idle_hours", 7)
    assert config.save() is True

    from pet.chat.ai_settings_page import _AiSettingsPage

    page = _AiSettingsPage(config)
    try:
        assert page.chat_memory_enabled.isChecked() is False   # 读盘，不是读默认
        assert page.chat_memory_extract_interval.value() == 2
        assert page.chat_memory_dream_idle_hours.value() == 7
        page.save()
        assert config.save() is True
    finally:
        page.deleteLater()

    raw = json.loads(config.path.read_text(encoding="utf-8"))
    assert raw["chat_memory_enabled"] is False
    assert raw["chat_memory_auto_extract"] is False
    assert raw["chat_memory_extract_interval"] == 2
    assert raw["chat_memory_dream_enabled"] is True
    assert raw["chat_memory_dream_idle_hours"] == 7
    assert raw["chat_memory_dream_min_interval_hours"] == 24
    assert raw["chat_memory_dream_fact_archive_days"] == 120


def test_disabled_memory_key_still_disables_injection_and_extraction(tmp_path):
    """配置键仍生效（静默不等于失效）：关掉 = 不注入、不提炼。"""
    from pet.chat.memory_extract import schedule_extraction
    from pet.config import Config

    config = Config(tmp_path)
    config.set("chat_memory_enabled", False)
    assert config.save() is True
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我不吃辣", layer="user")
    payload = memory_payload(mem, bool(config.get("chat_memory_enabled", True)))
    assert payload.text == ""
    assert payload.entries == []
    assert injection_text(
        bool(config.get("chat_memory_enabled", True)), tmp_path, "",
        str(config.get("character"))) == ""
    assert schedule_extraction(
        config=config, memory_path=tmp_path / "memory.json",
        user_text="我今天想说的是很长的一段用户正文内容", reply_text="好的",
        provider=None, provider_config=None) is False


# ==================================================================== 显式记住/忘掉
def test_explicit_remember_still_writes_and_receipts(tmp_path, monkeypatch):
    """「记住：……」不受设置减法影响：照旧写盘 + 照旧有确认气泡。"""
    from tests.test_chat_memory import _modern_window

    window, sent = _modern_window(tmp_path, monkeypatch)
    try:
        window.input.setPlainText("记住：我不吃辣")
        window.send_message()
        assert sent == []                       # 零网络
        entries = ChatMemory(
            window.store.root / window.character_id / "memory.json").load()
        assert [entry["text"] for entry in entries] == ["我不吃辣"]
        assert entries[0]["source"] == "manual"
        assert "记住" in window._bubbles[-1].content
    finally:
        window.close()
        window.deleteLater()


def test_explicit_forget_still_soft_archives_and_disappears(tmp_path):
    """「忘掉」照旧是可逆软封存：不注入、正文一字不动、可恢复。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我不吃辣", layer="user")
    assert mem.apply_ops([{"op": "FORGET", "text": "我不吃辣"}]) is True
    entries = mem.load()
    assert len(entries) == 1
    stored = entries[0]
    assert stored["text"] == "我不吃辣"
    assert stored["archived"] is True
    assert stored["archived_reason"] == "user_forget"
    assert is_archived(stored) is True
    assert render_user_snapshot(entries, now=NOW) == ""


def test_action_red_line_honours_user_dismissed_decisions(monkeypatch):
    """Astra P1 残项：动作红线必须带上用户裁决（与对话注入同一口径）。

    红线不走 ``recall``，所以 ``dismissed`` 必须由注册表另行提供；漏传的后果是把
    用户已裁决「都留着」的冲突方当成未决冷档，凭空砍掉一条本该生效的教训。
    """
    from pet.chat import agent_tools as at
    from pet.chat.memory_recall import conflict_key

    old_auto = _entry(SLEEP_OLD, layer="lesson", source="inferred", hits=40, days=60,
                      entry_id="old-auto")
    correction = _entry(SLEEP_NEW, layer="lesson", source="manual", hits=1, days=0,
                        entry_id="new-manual")
    key = conflict_key(old_auto, correction)
    # 查询词固定，免得把断言绑在「工具名 → 人话」的词表上。
    monkeypatch.setattr(at, "action_query", lambda name, args: "晚上几点上床睡觉")

    def registry(dismissed_source):
        return at.ToolRegistry(
            [at.ToolSpec(
                "fs_write", "把文本写进工作区文件",
                {"type": "object", "properties": {"path": {"type": "string"}},
                 "required": ["path"]},
                lambda args: at.ToolOutcome("已写入"))],
            lesson_source=lambda: [old_auto, correction],
            dismissed_source=dismissed_source,
        )

    block, hit_ids = registry(lambda: frozenset())._action_constraints("fs_write", {})
    assert "new-manual" in hit_ids
    assert "old-auto" not in hit_ids, "未裁决的落败方不该进红线"
    assert SLEEP_OLD not in block

    resolved, resolved_ids = registry(
        lambda: frozenset({key}))._action_constraints("fs_write", {})
    assert "old-auto" in resolved_ids, "用户裁过「都留着」就必须修回红线"
    assert SLEEP_OLD in resolved


def test_action_red_line_survives_a_broken_decision_reader(monkeypatch):
    """裁决读失败 = 退回未裁决（红线照常工作），绝不让记忆读取挡住工具。"""
    from pet.chat import agent_tools as at

    def boom():
        raise OSError("memory.json 正被占用")

    monkeypatch.setattr(at, "action_query", lambda name, args: "晚上几点上床睡觉")
    registry = at.ToolRegistry(
        [at.ToolSpec(
            "fs_write", "把文本写进工作区文件",
            {"type": "object", "properties": {"path": {"type": "string"}},
             "required": ["path"]},
            lambda args: at.ToolOutcome("已写入"))],
        lesson_source=lambda: [_entry(SLEEP_OLD, layer="lesson", source="manual",
                                      entry_id="only")],
        dismissed_source=boom,
    )
    block, hit_ids = registry._action_constraints("fs_write", {})
    assert hit_ids == ["only"]
    assert SLEEP_OLD in block


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
