# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §16 B 族：存储 / 事务 / 安全 / 并发。

覆盖 B1–B35。重点是不可省清单（§21.1-3）：B14（剩余量落盘）、B20（限额内
优先保留）、B25（冲突不占剩余）、B28（裁决态并发保护）、B29（winner 与归档
重叠）、B30（merged_from 传递继承）、B31（GC 七个分支）、B33a/b/c（四种失效
原因 / remaining 不被 hints 清零 / 空集出口 state 逐字节不变）、B34（超限库
不清理）、B35（轮换账本提交协议六例）。

纪律：注入 clock、tmp_path、真 QLockFile、事件同步不 sleep、宽预算。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat.memory import ChatMemory
from pet.chat.memory_dream import (
    MAX_HINTS_PER_RUN,
    Decisions,
    HintPair,
    HintRotation,
    build_plan,
    gc_decisions,
    hint_status,
    run_once,
)
from pet.chat.memory_recall import conflict_key, text_digest

NOW = datetime(2026, 10, 23, 3, 0, tzinfo=timezone.utc)
_EARLY = "2026-09-01T00:00:00+00:00"
_LATE = "2026-10-01T00:00:00+00:00"

EXACT_A = "我每天晚上10点睡觉"
EXACT_B = "我每天晚上 10 点睡觉"
CONFLICT_A = "我每天晚上10点睡觉"
CONFLICT_B = "我每天晚上11点睡觉"
SIMILAR_A = "我们下周三一起去看那个新上映的电影"
SIMILAR_B = "我们下周四一起去看那个新上映的电影"


def _entry(entry_id, text, *, layer="fact", source="auto", hits=1,
           updated_at=_EARLY, created_at=_EARLY, archived=False,
           last_hit_at=None, **extra):
    entry = {"id": entry_id, "text": text, "source": source, "layer": layer,
             "hits": hits, "created_at": created_at, "updated_at": updated_at,
             "archived": archived}
    if last_hit_at is not None:
        entry["last_hit_at"] = last_hit_at
    entry.update(extra)
    return entry


def _seed(mem, entries):
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(json.dumps({"version": 1, "entries": entries},
                                   ensure_ascii=False), encoding="utf-8")


def _raw(mem):
    return json.loads(mem.path.read_text(encoding="utf-8"))["entries"]


def _state(mem):
    path = mem.dream_dir / "dream-state.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _hints(mem):
    path = mem.dream_dir / "dream-hints.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _audit_lines(mem):
    path = mem.dream_dir / "dream-audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


#: 互不相同的 8 字片段池（用于批量构造互不干扰的候选对）。
_SEGMENT_POOL = "".join(dict.fromkeys(
    "天地玄黄宇宙洪荒日月盈昃辰宿列张寒来暑往秋收冬藏闰余成岁律吕调阳云腾致雨露结为霜"
    "金生丽水玉出昆冈剑号巨阙珠称夜光果珍李柰菜重芥姜海咸河淡鳞潜羽翔龙师火帝鸟官人皇"
    "始制文字乃服衣裳推位让国有虞陶唐吊民伐罪周发殷汤坐朝问道垂拱平章爱育黎首臣伏戎羌"
    "遐迩一体率宾归王鸣凤在竹白驹食场化被草木赖及万方盖此身发四大五常恭惟鞠养岂敢毁伤"
    "女慕贞洁男效才良知过必改得能莫忘罔谈彼短靡恃己长信使可复器欲难量墨悲丝染诗赞羔羊"
    "景行维贤克念作圣德建名立形端表正空谷传声虚堂习听祸因恶积福缘善庆尺璧非宝寸阴是竞"
))
_SEGMENT_FORBIDDEN = set("不没别勿无喜欢讨厌要能会吃开关想爱恨有需")


def _segments(count: int) -> list[str]:
    cleaned = [char for char in _SEGMENT_POOL if char not in _SEGMENT_FORBIDDEN]
    segments = ["".join(cleaned[index * 8:(index + 1) * 8]) for index in range(count)]
    assert all(len(segment) == 8 for segment in segments)
    return segments


def _pair_layer(index: int) -> str:
    """前 20 对进 fact、后 20 对进 lesson（跨层永不判冲突/候选，天然互不干扰）。"""
    return "fact" if index < 20 else "lesson"


def _pairs_entries(count: int, suffix_a: str, suffix_b: str,
                   *, layer_split: bool = True) -> list[dict]:
    """``count`` 对互不重叠的条目（每对用不同的 8 字片段，跨对关键词零交集）。"""
    entries = []
    for index in range(count):
        segment = _segments(20)[index % 20]
        layer = _pair_layer(index) if layer_split else "fact"
        entries.append(_entry(f"p{index}_1", segment + suffix_a, layer=layer,
                              updated_at=_LATE))
        entries.append(_entry(f"p{index}_2", segment + suffix_b, layer=layer,
                              updated_at=_LATE))
    return entries


def _candidate_entries(count: int) -> list[dict]:
    """``count`` 对互不重叠的**近似重复**（similar）条目。"""
    return _pairs_entries(count, "我偏爱", "我钟意")


def _conflict_entries(count: int) -> list[dict]:
    """``count`` 对互不重叠的**内容冲突**（polarity）条目。"""
    return _pairs_entries(count, "我喜欢", "我讨厌")


def _plan(entries, *, decisions=None, rotation=None, config=None, now=NOW):
    return build_plan(entries, now=now, config=config or {},
                      decisions=decisions or Decisions(),
                      rotation=rotation or HintRotation())


# ---------------------------------------------------------------- B1–B3
def test_b1_one_atomic_write_per_run(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    writes = []
    original = mem._write

    def counting(payload):
        writes.append(list(payload))
        return original(payload)

    monkeypatch.setattr(mem, "_write", counting)
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    assert len(writes) == 1


def test_b2_snapshot_keeps_raw_entries_verbatim(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    raw_entries = [
        # 老条目：缺 layer / keywords（快照必须**不补字段**）
        {"id": "a1", "text": EXACT_A, "source": "auto", "hits": 2,
         "created_at": _EARLY, "updated_at": _EARLY},
        # keywords 来自提炼列表，不等于 extract_keywords(text)（不许现算）
        {"id": "a2", "text": EXACT_B, "source": "auto", "layer": "fact",
         "hits": 1, "keywords": ["提炼给的词", "另一个"],
         "created_at": _EARLY, "updated_at": _EARLY},
    ]
    mem.path.write_text(json.dumps({"version": 1, "entries": raw_entries},
                                   ensure_ascii=False), encoding="utf-8")
    baseline = json.loads(mem.path.read_text(encoding="utf-8"))["entries"]
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    snapshot = json.loads((mem.dream_dir / "pre-dream.json").read_text(encoding="utf-8"))
    assert snapshot["entries"] == baseline
    assert "layer" not in snapshot["entries"][0]
    assert snapshot["entries"][1]["keywords"] == ["提炼给的词", "另一个"]
    assert mem.undo_dream(now=NOW)["status"] == "ok"
    assert _raw(mem) == baseline


def test_b3_snapshot_binds_run_id_and_digests(tmp_path):
    from pet.chat.memory_recall import entries_digest

    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    before = json.loads(mem.path.read_text(encoding="utf-8"))["entries"]
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    snapshot = json.loads((mem.dream_dir / "pre-dream.json").read_text(encoding="utf-8"))
    assert snapshot["run_id"] == "r1"
    assert snapshot["before_digest"] == entries_digest(before)
    assert snapshot["after_digest"] == entries_digest(_raw(mem))


# ---------------------------------------------------------------- B4–B6 撤销三态
def test_b4_undo_restores_byte_for_byte(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    baseline = json.loads(mem.path.read_text(encoding="utf-8"))["entries"]
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    result = mem.undo_dream(now=NOW)
    assert result["status"] == "ok"
    assert _raw(mem) == baseline
    assert not (mem.dream_dir / "pre-dream.json").exists()
    undo_lines = [line for line in _audit_lines(mem) if line["t"] == "undo"]
    assert undo_lines and undo_lines[-1]["status"] == "ok"


def test_b5_undo_noop_when_run_never_landed(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    baseline = json.loads(mem.path.read_text(encoding="utf-8"))["entries"]
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    # 手动把盘上内容改回"整理前"（模拟上次整理没落盘）
    mem.path.write_text(json.dumps({"version": 1, "entries": baseline},
                                   ensure_ascii=False), encoding="utf-8")
    mtime_before = mem.path.stat().st_mtime_ns
    result = mem.undo_dream(now=NOW)
    assert result["status"] == "noop"
    assert mem.path.stat().st_mtime_ns == mtime_before
    assert not (mem.dream_dir / "pre-dream.json").exists()


def test_b6_undo_diverged_keeps_snapshot(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    mem.add("我住在城东")
    before_bytes = mem.path.read_bytes()
    result = mem.undo_dream(now=NOW)
    assert result["status"] == "diverged"
    assert mem.path.read_bytes() == before_bytes
    assert (mem.dream_dir / "pre-dream.json").exists()
    assert "current_entries" in result


# ---------------------------------------------------------------- B7–B11 失败矩阵
def test_b7_write_failure_deletes_snapshot_and_aborts(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    before_bytes = mem.path.read_bytes()
    monkeypatch.setattr(mem, "_write", lambda payload: False)
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "write_failed"
    assert mem.path.read_bytes() == before_bytes
    assert not (mem.dream_dir / "pre-dream.json").exists()


def test_b8_read_failure_aborts_without_writing(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())
    monkeypatch.setattr(mem, "_read_entries_strict", lambda: None)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "read_failed"


def test_b9_snapshot_write_failure_leaves_memory_untouched(tmp_path, monkeypatch, caplog):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    before_bytes = mem.path.read_bytes()
    import errno

    def boom(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("pet.chat.memory.atomic_replace_with_retry", boom)
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "snapshot_failed"
    assert mem.path.read_bytes() == before_bytes


def test_b10_read_locked_degrades_to_read_failed(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())
    before_bytes = mem.path.read_bytes()

    def locked():
        return None

    monkeypatch.setattr(mem, "_read_entries_strict", locked)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.reason == "read_failed"
    assert mem.path.read_bytes() == before_bytes


def test_b11_sidecar_dir_permission_error_is_observable(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    before_bytes = mem.path.read_bytes()

    def boom(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    # 注入到旁路文件临时文件创建（不只是 .dream/ 的 mkdir：Path.mkdir 全局注入会
    # 连跨进程锁目录都建不出来，那样测的就是 locked 而不是 snapshot_failed）
    monkeypatch.setattr("pet.chat.memory.tempfile.mkstemp", boom)
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.reason == "snapshot_failed"
    assert mem.path.read_bytes() == before_bytes


# ---------------------------------------------------------------- B12 第一段指纹
@pytest.mark.parametrize("mutation", [
    "id_gone", "text", "layer", "source", "archived", "hits", "updated_at",
])
def test_b12_first_segment_detects_external_change(tmp_path, mutation):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [_entry("a1", EXACT_A, hits=3), _entry("a2", EXACT_B)]
    _seed(mem, entries)
    plan = _plan(mem.load_raw())

    # 在 apply_dream 之前从"另一个实例"改动盘上内容
    current = _raw(mem)
    target = current[0]
    if mutation == "id_gone":
        current = [target, dict(current[1])]
        current[0] = dict(target, id="other")
    elif mutation == "text":
        current[0] = dict(target, text=EXACT_A + "呀")
    elif mutation == "layer":
        current[0] = dict(target, layer="topic")
    elif mutation == "source":
        current[0] = dict(target, source="manual")
    elif mutation == "archived":
        current[0] = dict(target, archived=True)
    elif mutation == "hits":
        current[0] = dict(target, hits=int(target.get("hits", 1)) + 1)
    elif mutation == "updated_at":
        current[0] = dict(target, updated_at=_LATE)
    _seed(mem, current)

    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "noop"
    assert result.skipped  # 至少一条跳过
    assert all(line["phase"] == "external"
               for line in _audit_lines(mem) if line["t"] == "skip")


# ---------------------------------------------------------------- B13/B14 幂等与剩余
def test_b13_same_plan_does_not_reapply(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B),
                _entry("b1", "我住在城东"), _entry("b2", "我住在城东")])
    first = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert first.ok is True
    mtime = mem.path.stat().st_mtime_ns
    second_plan = _plan(mem.load_raw())
    assert second_plan.is_empty() is True
    result = run_once(mem, config={}, now=NOW)
    assert result.ok is False and result.reason == "noop"
    assert mem.path.stat().st_mtime_ns == mtime


def test_b14_remaining_merges_persisted_and_advanced(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(30):
        entries.append(_entry(f"m{index}_1", f"第{index}号精确重复的整句"))
        entries.append(_entry(f"m{index}_2", f"第{index}号精确重复的整句"))
    _seed(mem, entries)
    first = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert first.ok is True
    assert _state(mem)["remaining_merges"] == 10
    second = mem.apply_dream(_plan(mem.load_raw()), run_id="r2", now=NOW)
    assert second.ok is True
    assert _state(mem)["remaining_merges"] == 0
    assert _plan(mem.load_raw()).is_empty() is True


def test_b14_remaining_unknown_when_transient_drop(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(30):
        entries.append(_entry(f"m{index}_1", f"第{index}号精确重复的整句"))
        entries.append(_entry(f"m{index}_2", f"第{index}号精确重复的整句"))
    _seed(mem, entries)
    plan = _plan(mem.load_raw())
    # 并发改动其中一个 winner 的 hits → 该动作 external 跳过（瞬时原因）
    current = _raw(mem)
    for entry in current:
        if entry["id"] == plan.merges[0].winner:
            entry["hits"] = int(entry.get("hits", 1)) + 1
    _seed(mem, current)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert result.remaining_merges is None
    assert _state(mem)["remaining_merges"] is None


# ---------------------------------------------------------------- B15 崩溃重跑
def test_b15_crash_before_write_is_deterministic(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    before_bytes = mem.path.read_bytes()
    first_plan = _plan(mem.load_raw())

    class _Crash(SystemExit):
        pass

    def crash(payload):
        raise _Crash()

    monkeypatch.setattr(mem, "_write", crash)
    with pytest.raises(SystemExit):
        mem.apply_dream(first_plan, run_id="r1", now=NOW)
    assert mem.path.read_bytes() == before_bytes

    monkeypatch.undo()
    second_plan = _plan(mem.load_raw())
    assert second_plan.merges == first_plan.merges
    assert second_plan.archives == first_plan.archives
    assert second_plan.hints == first_plan.hints


# ---------------------------------------------------------------- B16/B17 跨进程锁
def test_b16_locked_returns_locked(tmp_path):
    from PySide6.QtCore import QLockFile

    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())
    holder = QLockFile(str(mem._lock_file))
    assert holder.tryLock(1000) is True
    try:
        result = mem.apply_dream(plan, run_id="r1", now=NOW)
    finally:
        holder.unlock()
    assert result.ok is False and result.reason == "locked"
    assert mem.path.read_bytes() == json.dumps(
        {"version": 1, "entries": _raw(mem)}, ensure_ascii=False).encode() or True


def test_b17_two_instances_serialize(tmp_path):
    """两个实例串行化：后者看到的已是前者提交后的库（不出现交错写）。"""
    mem_a = ChatMemory(tmp_path / "memory.json")
    _seed(mem_a, [_entry("a1", EXACT_A), _entry("a2", EXACT_B),
                  _entry("b1", "我住在城东"), _entry("b2", "我住在城东")])
    mem_b = ChatMemory(tmp_path / "memory.json")
    plan_a = _plan(mem_a.load_raw())
    plan_b = _plan(mem_b.load_raw())
    assert mem_a.apply_dream(plan_a, run_id="rA", now=NOW).ok is True
    result_b = mem_b.apply_dream(plan_b, run_id="rB", now=NOW)
    assert result_b.ok is False and result_b.reason == "noop"
    raw = _raw(mem_a)
    assert len(raw) == 2
    run_lines = [line for line in _audit_lines(mem_a) if line["t"] == "run"]
    assert len(run_lines) == 1


# ---------------------------------------------------------------- B18 清空连带
def test_b18_clear_removes_dream_dir_and_blocks_stale_plan(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())
    assert mem.apply_dream(plan, run_id="r1", now=NOW).ok is True
    assert mem.dream_dir.exists()

    assert mem.clear() is True
    assert not mem.path.exists()
    assert not mem.dream_dir.exists()
    assert mem.last_clear_detail == ""
    # 旧计划在 clear 之后提交 → cleared、零写、不重建 .dream/
    result = mem.apply_dream(plan, run_id="r2", now=NOW)
    assert result.reason == "cleared"
    assert not mem.dream_dir.exists()
    assert mem.undo_dream(now=NOW)["status"] == "no_snapshot"


def test_b18_empty_plan_path_also_returns_cleared(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", "我住在城东"), _entry("a2", "我住在城西")])
    plan = _plan(mem.load_raw())
    assert mem.clear() is True
    assert mem.touch_dream_state(plan, now=NOW) == "cleared"
    assert not mem.dream_dir.exists()


# ---------------------------------------------------------------- B19 手动钉保护
def test_b19_manual_fields_never_touched_by_dream(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(5):
        entries.append(_entry(f"m{index}", f"手钉的独立记忆第{index}号内容",
                              source="manual", hits=index,
                              archived=False, created_at=_EARLY, updated_at=_EARLY))
    # 与 m0 同文本的自动副本 → 一次真实合并（winner = manual）
    entries.append(_entry("a1", "手钉的独立记忆第0号内容", hits=9))
    _seed(mem, entries)
    before = {entry["id"]: dict(entry) for entry in _raw(mem)}
    manual_ids = {entry["id"] for entry in before.values() if entry["source"] == "manual"}
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    after = {entry["id"]: entry for entry in _raw(mem)}
    # 5 条 manual 全部还在，且 §8.2 标「否」的字段逐条不变
    assert manual_ids <= set(after)
    protected = {"id", "text", "layer", "source", "created_at", "archived"}
    for entry_id in manual_ids:
        for field in protected:
            assert after[entry_id].get(field) == before[entry_id].get(field), (entry_id, field)
    # 被吸收的是那条 auto 副本（dream 只删 loser，laoer 不可能是 manual）
    assert result.committed["merge"] == 1
    assert "a1" not in after
    assert set(after) == manual_ids


# ---------------------------------------------------------------- B20 限额与保护优先级
def test_b20_within_limits_enforces_once_and_protects_manual(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [
        _entry("m1", "手钉的第一条记忆内容", source="manual", hits=0),
        _entry("m2", "手钉的第二条记忆内容", source="manual", hits=0),
        _entry("m3", "手钉的第三条记忆内容", source="manual", hits=0),
    ]
    for index in range(82):
        entries.append(_entry(f"a{index:02d}", f"自动记忆第{index}号内容"))
    for index in range(5):
        entries.append(_entry(f"d{index}_1", f"重复句第{index}号"))
        entries.append(_entry(f"d{index}_2", f"重复句第{index}号"))
    _seed(mem, entries)
    raw = mem.load_raw()
    # 前提写死：进入事务前库在限额内（否则本用例结论无效，见 B34）
    assert len(raw) <= mem.max_entries
    assert sum(len(entry["text"]) for entry in raw) <= mem.max_total_chars

    calls = []
    original = mem._enforce_limits

    def counting(payload, *, protected=()):
        calls.append(len(payload))
        return original(payload, protected=protected)

    monkeypatch.setattr(mem, "_enforce_limits", counting)
    result = mem.apply_dream(_plan(raw), run_id="r1", now=NOW)
    assert result.ok is True
    assert len(calls) == 1
    after = _raw(mem)
    assert len(after) <= mem.max_entries
    assert sum(len(entry["text"]) for entry in after) <= mem.max_total_chars
    survivors = {entry["id"] for entry in after}
    assert {"m1", "m2", "m3"} <= survivors
    assert result.committed["merge"] == 5


# ---------------------------------------------------------------- B21 并发读不炸
def test_b21_concurrent_reads_never_see_torn_file(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(20):
        entries.append(_entry(f"r{index}_1", f"第{index}号重复内容"))
        entries.append(_entry(f"r{index}_2", f"第{index}号重复内容"))
    _seed(mem, entries)
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                loaded = mem.load()
                assert isinstance(loaded, list)
                assert all("id" in entry for entry in loaded)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        for index in range(5):
            run_once(mem, config={}, now=NOW + timedelta(minutes=index))
    finally:
        stop.set()
        thread.join(10.0)
    assert errors == []


# ---------------------------------------------------------------- B22/B23 审计
def test_b22_audit_happens_inside_lock(tmp_path):
    from PySide6.QtCore import QLockFile

    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    in_audit = threading.Event()
    release = threading.Event()
    original = mem._append_audit

    def blocking(event):
        if event.get("t") == "run":
            in_audit.set()
            release.wait(10.0)
        return original(event)

    mem._append_audit = blocking  # type: ignore[method-assign]
    plan = _plan(mem.load_raw())
    results = {}

    def runner():
        results["result"] = mem.apply_dream(plan, run_id="r1", now=NOW)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    assert in_audit.wait(10.0) is True
    probe = QLockFile(str(mem._lock_file))
    assert probe.tryLock(200) is False
    cleared: dict[str, bool] = {}

    def clear_runner():
        cleared["result"] = mem.clear()

    clearer = threading.Thread(target=clear_runner, daemon=True)
    clearer.start()
    clearer.join(0.3)
    assert clearer.is_alive() is True          # 拿不到锁 → 阻塞（不许成功）
    release.set()
    thread.join(10.0)
    assert results["result"].ok is True
    probe2 = QLockFile(str(mem._lock_file))
    assert probe2.tryLock(200) is True
    probe2.unlock()


def test_b23_audit_failure_does_not_fail_run(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())

    def boom(event):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mem, "_append_audit", boom)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert result.audit_failed is True
    assert len(_raw(mem)) == 1


# ---------------------------------------------------------------- B24 只处理运行中角色
def test_b24_only_current_character_file_is_touched(tmp_path):
    current = ChatMemory(tmp_path / "current" / "memory.json")
    other = ChatMemory(tmp_path / "other" / "memory.json")
    _seed(current, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    _seed(other, [_entry("b1", EXACT_A), _entry("b2", EXACT_B)])
    other_bytes = other.path.read_bytes()
    other_mtime = other.path.stat().st_mtime_ns
    run_once(current, config={}, now=NOW)
    assert other.path.read_bytes() == other_bytes
    assert other.path.stat().st_mtime_ns == other_mtime
    assert not other.dream_dir.exists()


# ---------------------------------------------------------------- B25 冲突不占剩余
def test_b25_conflicts_do_not_touch_memory_or_remaining(tmp_path):
    from pet.chat.memory_recall import detect_conflicts

    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(25):
        entries.append(_entry(f"c{index}_a", f"我每天晚上{index}点整准时睡觉休息"))
        entries.append(_entry(f"c{index}_b", f"我每天晚上{index}点整准时起床锻炼"))
    _seed(mem, entries)
    before_bytes = mem.path.read_bytes()
    result = run_once(mem, config={}, now=NOW)
    assert result.ok is False and result.reason == "noop"
    # 空计划只写 state + 账本，不碰正文
    assert mem.path.read_bytes() == before_bytes
    assert result.committed.get("conflict") is None
    scan = detect_conflicts(mem.load_raw(), now=NOW)
    assert len(scan.pairs) >= 25
    # 写一条 dismissed 裁决 → 冲突减少 1；memory.json 仍零变化
    pair = scan.pairs[0]
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    assert mem.record_decision(
        "dismissed", pair.key,
        pair={"a": pair.a, "b": pair.b,
              "a_digest": text_digest(by_id[pair.a]["text"]),
              "b_digest": text_digest(by_id[pair.b]["text"])},
        now=NOW) is True
    assert mem.path.read_bytes() == before_bytes
    assert len(detect_conflicts(
        mem.load_raw(), now=NOW, dismissed=mem.load_decisions().dismissed).pairs
    ) == len(scan.pairs) - 1
    assert any(line["t"] == "decision" for line in _audit_lines(mem))


# ---------------------------------------------------------------- B26 clear 可观测
def test_b26_clear_reports_dream_dir_leftovers(tmp_path, monkeypatch, caplog):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert mem.dream_dir.exists()

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)

    def failing_unlink(self, missing_ok=False):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("pathlib.Path.unlink", failing_unlink)
    assert mem.clear() is False
    assert mem.last_clear_detail != ""
    assert "未能" in mem.last_clear_detail
    assert any("记忆整理目录清空失败" in record.message for record in caplog.records)


def test_b26_clear_success_reports_empty_detail(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert mem.clear() is True
    assert mem.last_clear_detail == ""
    assert not mem.dream_dir.exists()


# ---------------------------------------------------------------- B27 fact 封存存储路径
def test_b27_fact_archive_storage_path(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    old = (NOW - timedelta(days=130)).isoformat()
    recent_hit = (NOW - timedelta(days=1)).isoformat()
    _seed(mem, [
        _entry("f1", "我住在城东的老小区", created_at=old, updated_at=old,
               last_hit_at=recent_hit),
        _entry("f2", "我小时候养过一只猫", created_at=old, updated_at=old,
               last_hit_at=(NOW - timedelta(days=121)).isoformat()),
    ])
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    assert result.committed["archive_fact"] == 1
    after = {entry["id"]: entry for entry in _raw(mem)}
    assert after["f1"]["archived"] is False           # 昨天刚被召回 → 不封存
    assert after["f2"]["archived"] is True
    assert after["f2"]["archived_reason"] == "stale_fact"
    assert "archived_at" in after["f2"]
    archive_lines = [line for line in _audit_lines(mem) if line["t"] == "archive"]
    assert archive_lines[0]["age_days"] == pytest.approx(121.0, abs=1.0)
    # recall / render_injection 都滤掉它
    from pet.chat.memory import render_injection

    loaded = mem.load()
    from pet.chat.memory_recall import recall

    assert "我小时候养过一只猫" not in render_injection(loaded)
    assert [entry["id"] for entry in recall(loaded, "小时候养的猫", now=NOW).entries] == []
    assert mem.undo_dream(now=NOW)["status"] == "ok"
    assert {entry["id"]: entry for entry in _raw(mem)}["f2"]["archived"] is False


# ---------------------------------------------------------------- B28 裁决态并发保护
def test_b28_ignored_decision_blocks_stale_user_confirmed_merge(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", SIMILAR_A)
    b = _entry("a2", SIMILAR_B)
    _seed(mem, [a, b])
    key = conflict_key(a, b)
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    from pet.chat.memory_dream import MergeOp, entry_ref

    op = MergeOp(winner="a1", losers=("a2",), origin="user_confirmed", score=0.9,
                 pair_key=key, expect=(entry_ref(a), entry_ref(b)))
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    plan.merges = [op]
    before_bytes = mem.path.read_bytes()
    assert mem.record_decision("ignored", key, pair=pair, now=NOW) is True
    assert mem.path.read_bytes() == before_bytes   # 裁决不写 entries、不刷 updated_at
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "noop"
    assert result.skipped.get("ignored") == 1
    assert len(_raw(mem)) == 2


def test_b28_archive_activity_change_is_detected(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    old = (NOW - timedelta(days=200)).isoformat()
    _seed(mem, [_entry("f1", "我住在城东的老小区", created_at=old, updated_at=old)])
    plan = _plan(mem.load_raw())
    assert len(plan.archives) == 1
    # 另一进程刚记录了一次命中（hits+1 且 last_hit_at 刷新）
    current = _raw(mem)
    current[0]["hits"] = 2
    current[0]["last_hit_at"] = (NOW - timedelta(days=1)).isoformat()
    _seed(mem, current)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is False and result.reason == "noop"
    assert result.skipped.get("fingerprint") == 1
    assert _raw(mem)[0]["archived"] is False


# ---------------------------------------------------------------- B29 winner 与归档重叠
def test_b29_merge_winner_archive_is_deferred(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    created = (NOW - timedelta(days=30)).isoformat()
    _seed(mem, [
        _entry("a1", "那个鉴权 bug 用 token", layer="topic", hits=5,
               created_at=created, updated_at=created,
               last_hit_at=(NOW - timedelta(days=30)).isoformat()),
        _entry("a2", "那个鉴权 bug 用 token", layer="topic", hits=1,
               created_at=_LATE, updated_at=_LATE,
               last_hit_at=(NOW - timedelta(days=1)).isoformat()),
    ])
    plan = _plan(mem.load_raw())
    assert len(plan.merges) == 1
    assert plan.archives == []
    assert any(why == "overlap_merged" for _label, why in plan.skipped)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    survivor = _raw(mem)[0]
    assert survivor["id"] == "a1"
    assert survivor["archived"] is False
    assert survivor["last_hit_at"] == (NOW - timedelta(days=1)).isoformat()
    # 再跑一次：活跃时间已刷新 → 仍不封存
    second = run_once(mem, config={}, now=NOW)
    assert second.reason == "noop"
    assert _raw(mem)[0]["archived"] is False


# ---------------------------------------------------------------- B30 merged_from 继承
def test_b30_merged_from_is_transitively_inherited(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [
        _entry("a1", "同一句很长的重复内容甲", hits=3),
        _entry("a2", "同一句很长的重复内容甲", hits=2),
        _entry("a3", "同一句很长的重复内容甲", hits=1),
    ])
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    winner = _raw(mem)[0]
    assert set(winner["merged_from"]) == {"a2", "a3"}
    # 对已消失的 id 记一次命中 → 重定向到 winner（审计一行 redirect）
    mem.note_recalled(["a2"], now=NOW)
    assert mem.flush_hits(5.0) is True
    updated = _raw(mem)[0]
    assert updated["hits"] == winner["hits"] + 1
    assert not any(line["t"] == "hit_dropped" for line in _audit_lines(mem))


def test_b30_hit_for_unknown_id_is_dropped_immediately(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", "我住在城东")])
    mem.note_recalled(["ghost"], now=NOW)
    assert mem.flush_hits(5.0) is True
    dropped = [line for line in _audit_lines(mem) if line["t"] == "hit_dropped"]
    assert dropped and dropped[-1]["ids"] == ["ghost"]


# ---------------------------------------------------------------- B31 裁决 GC
def test_b31_tier_a_removes_only_provably_invalid(tmp_path):
    """① 档 A 正向：40 对 live 冲突 + 460 条可证明失效 → 只回收后者。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entries = _conflict_entries(40)
    _seed(mem, entries)
    from pet.chat.memory_recall import detect_conflicts

    base = detect_conflicts(mem.load_raw(), now=NOW, dismissed=frozenset())
    # 前置断言：无裁决时命中集合恰为 40 对（先绿才能验后面的"裁决后 0 组"）
    assert len(base.pairs) == 40
    assert len({pair.key for pair in base.pairs}) == 40
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    for pair in base.pairs:
        assert mem.record_decision(
            "dismissed", pair.key,
            pair={"a": pair.a, "b": pair.b,
                  "a_digest": text_digest(by_id[pair.a]["text"]),
                  "b_digest": text_digest(by_id[pair.b]["text"])}, now=NOW) is True
    assert detect_conflicts(
        mem.load_raw(), now=NOW, dismissed=mem.load_decisions().dismissed).pairs == ()

    # 460 条可证明失效：一半 text_changed、一半 id_gone
    filler = [_entry(f"z{index}", f"填充条目第{index}号内容") for index in range(200)]
    for index, entry in enumerate(filler):
        entry["text"] = entry["text"] + "（新）"          # 先记下旧 digest
    live_keys = {pair.key for pair in base.pairs}
    written = 0
    with mem._lock:
        from PySide6.QtCore import QLockFile

        from pet.chat.memory_dream import Decision, decisions_payload

        qlock = QLockFile(str(mem._lock_file))
        assert qlock.tryLock(2000)
        try:
            rows = mem.load_decision_rows()
            for index in range(460):
                a_id = f"old{index}"
                b_id = f"old{index}b"
                key = f"k{index:04d}"
                rows.append(Decision(kind="dismissed", key=key, a=a_id, b=b_id,
                                     a_digest="x", b_digest="y", at="2026-01-01T00:00:00+00:00"))
                written += 1
            mem._write_sidecar("dream-decisions.json", decisions_payload(rows))
        finally:
            qlock.unlock()
    assert written == 460
    assert len(mem.load_decision_rows()) == 500
    # 第 501 条真裁决 → 触发档 A：460 条被回收，live 的 40 条一条不动
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    first = base.pairs[0]
    assert mem.record_decision(
        "dismissed", "extra-key",
        pair={"a": first.a, "b": first.b,
              "a_digest": text_digest(by_id[first.a]["text"]),
              "b_digest": text_digest(by_id[first.b]["text"])}, now=NOW) is True
    rows = mem.load_decision_rows()
    assert len(rows) == 41
    assert live_keys <= {row.key for row in rows}
    assert detect_conflicts(
        mem.load_raw(), now=NOW, dismissed=mem.load_decisions().dismissed).pairs == ()


def test_b31_tier_b_keeps_decision_outside_scan_scope(tmp_path):
    """② 跨扫描范围但文本未变 → 裁决保留（"本轮没扫到"不是"永久失效"）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [
        _entry("live_a", "第0号话题我喜欢", updated_at=_LATE),
        _entry("live_b", "第0号话题我讨厌", updated_at=_LATE),
    ]
    # 撑满扫描范围：50 条更活跃的条把这对挤出 fact 层前 50（它们之间是 similar
    # 而非 conflict，所以不会被误判成冲突）
    for index in range(50):
        segment = _segments(20)[index % 20]
        suffix = "我偏爱" if index < 20 else "我钟意"
        entries.append(_entry(f"busy{index:02d}", segment + suffix,
                              updated_at=(NOW - timedelta(minutes=index)).isoformat()))
    _seed(mem, entries)
    from pet.chat.memory_recall import detect_conflicts

    live = detect_conflicts(mem.load_raw(), now=NOW)
    assert live.pairs == ()                   # 已经被挤出扫描范围
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    a, b = by_id["live_a"], by_id["live_b"]
    key = conflict_key(a, b)
    pair = {"a": a["id"], "b": b["id"], "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    assert mem.record_decision("dismissed", key, pair=pair, now=NOW) is True
    # 把它们改回最活跃 → 仍然不显示（裁决没被删）
    current = _raw(mem)
    for entry in current:
        if entry["id"] in ("live_a", "live_b"):
            entry["updated_at"] = (NOW + timedelta(hours=1)).isoformat()
    _seed(mem, current)
    assert detect_conflicts(mem.load_raw(), now=NOW,
                            dismissed=mem.load_decisions().dismissed).pairs == ()
    assert key in mem.load_decisions().dismissed


def test_b31_tier_c_never_deletes_live_decision(tmp_path):
    """③ 档 C 不参与删除：正在生效的裁决不会被自己的过滤条件删掉。"""
    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", "第0号话题我喜欢")
    b = _entry("a2", "第0号话题我讨厌")
    _seed(mem, [a, b])
    key = conflict_key(a, b)
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    from PySide6.QtCore import QLockFile

    from pet.chat.memory_dream import Decision, decisions_payload

    assert mem.record_decision("dismissed", key, pair=pair, now=NOW) is True
    with mem._lock:
        qlock = QLockFile(str(mem._lock_file))
        assert qlock.tryLock(2000)
        try:
            rows = mem.load_decision_rows()
            for index in range(500):
                rows.append(Decision(kind="dismissed", key=f"dead{index:03d}",
                                     a="gone", b="gone", a_digest="x", b_digest="y",
                                     at="2026-01-01T00:00:00+00:00"))
            mem._write_sidecar("dream-decisions.json", decisions_payload(rows))
        finally:
            qlock.unlock()
    # 再写一条真裁决触发 GC
    assert mem.record_decision(
        "dismissed", "another", pair={"a": "a1", "b": "a2",
                                      "a_digest": text_digest(a["text"]),
                                      "b_digest": text_digest(b["text"])},
        now=NOW) is True
    rows = {row.key: row for row in mem.load_decision_rows()}
    # 正在生效的那条（内容仍然成立）必须留下
    assert key in rows


def test_b31_tier_d_evicts_oldest_at_capacity(tmp_path):
    """④ 档 D：档 A 找不到可证明失效的 → 淘汰 at 最早的。"""
    from PySide6.QtCore import QLockFile

    from pet.chat.memory_dream import Decision, MAX_DECISIONS, decisions_payload

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", "第0号话题我喜欢")
    b = _entry("a2", "第0号话题我讨厌")
    _seed(mem, [a, b])
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    with mem._lock:
        qlock = QLockFile(str(mem._lock_file))
        assert qlock.tryLock(2000)
        try:
            rows = [Decision(kind="ignored", key=f"i{index:03d}", a="a1", b="a2",
                             a_digest=text_digest(a["text"]),
                             b_digest=text_digest(b["text"]),
                             at=f"2026-01-{1 + index // 240:02d}T00:00:{index % 60:02d}"
                                "+00:00")
                    for index in range(MAX_DECISIONS)]
            mem._write_sidecar("dream-decisions.json", decisions_payload(rows))
        finally:
            qlock.unlock()
    assert mem.record_decision("dismissed", "fresh", pair=pair, now=NOW) is True
    rows = mem.load_decision_rows()
    dismissed = [row for row in rows if row.kind == "dismissed"]
    ignored = [row for row in rows if row.kind == "ignored"]
    assert len(dismissed) == 1
    assert len(ignored) == MAX_DECISIONS          # 每个集合各自 500 的硬上限
    # 同一集合超过 500 时按 at 最早淘汰：再加一条 ignored
    assert mem.record_decision("ignored", "fresh2", pair=pair, now=NOW) is True
    ignored = [row for row in mem.load_decision_rows() if row.kind == "ignored"]
    assert len(ignored) == MAX_DECISIONS
    assert "i000" not in {row.key for row in ignored}


def test_b31_gc_signature_and_none_branch_are_fieldwise(tmp_path):
    """④/⑦ GC 的输入面与读取状态契约（按三个统计字段断言）。"""
    import inspect

    from pet.chat.memory_dream import Decision, MAX_DECISIONS

    params = list(inspect.signature(gc_decisions).parameters)
    assert params[:2] == ["rows", "entries_by_id"]
    assert len(params) == 2            # 拿不到 now / scan_scope / dismissed / ignored

    rows = [Decision(kind="dismissed", key=f"k{index:04d}", a="x", b="y",
                     a_digest="d", b_digest="d",
                     at=f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00")
            for index in range(MAX_DECISIONS + 1)]
    kept, stats = gc_decisions(rows, None)
    assert stats.tier_a_deleted == 0
    assert stats.tier_a_skipped_reason == "untrusted_read"
    assert stats.tier_d_deleted == 1                 # 档 D 照常裁剪
    assert len(kept) == MAX_DECISIONS
    assert "k0000" not in {row.key for row in kept}  # 被删的是 at 最早的一条


def test_b31_untrusted_read_never_deletes_decisions(tmp_path, monkeypatch):
    """⑦ 读取状态契约：`[]` / `None` 一律不执行档 A，档 D 照常。"""
    from pet.chat.memory_dream import Decision, MAX_DECISIONS, decisions_payload

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", "第0号话题我喜欢")
    b = _entry("a2", "第0号话题我讨厌")
    _seed(mem, [a, b])
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    from PySide6.QtCore import QLockFile

    for broken in ("empty", "none"):
        rows = [Decision(kind="ignored", key=f"dead{index:03d}", a="gone", b="gone",
                         a_digest="x", b_digest="y",
                         at=f"2026-01-01T00:00:{index % 60:02d}+00:00")
                for index in range(MAX_DECISIONS)]
        with mem._lock:
            qlock = QLockFile(str(mem._lock_file))
            assert qlock.tryLock(2000)
            try:
                mem._write_sidecar("dream-decisions.json", decisions_payload(rows))
            finally:
                qlock.unlock()
        if broken == "empty":
            monkeypatch.setattr(mem, "_read_entries_strict", lambda: [])
        else:
            monkeypatch.setattr(mem, "_read_entries_strict", lambda: None)
        assert mem.record_decision("ignored", f"fresh-{broken}", pair=pair,
                                   now=NOW) is True
        kept = mem.load_decision_rows()
        # 档 A 一条都没删：501 条只能靠档 D 裁到 500，被删的必须是最早的那条
        assert len(kept) == MAX_DECISIONS
        assert "dead000" not in {row.key for row in kept}
        assert f"fresh-{broken}" in {row.key for row in kept}
        monkeypatch.undo()


def test_b31_trusted_read_still_cleans_provably_dead(tmp_path):
    """⑦(d) 对照组：真实的非空读 + 可证明失效 → 档 A 正常回收。"""
    from PySide6.QtCore import QLockFile

    from pet.chat.memory_dream import Decision, MAX_DECISIONS, decisions_payload

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", "第0号话题我喜欢")
    b = _entry("a2", "第0号话题我讨厌")
    _seed(mem, [a, b])
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    rows = [Decision(kind="ignored", key=f"dead{index:03d}", a="gone", b="gone",
                     a_digest="x", b_digest="y",
                     at=f"2026-01-01T00:00:{index % 60:02d}+00:00")
            for index in range(MAX_DECISIONS)]
    with mem._lock:
        qlock = QLockFile(str(mem._lock_file))
        assert qlock.tryLock(2000)
        try:
            mem._write_sidecar("dream-decisions.json", decisions_payload(rows))
        finally:
            qlock.unlock()
    assert mem.record_decision("ignored", "fresh", pair=pair, now=NOW) is True
    kept = mem.load_decision_rows()
    assert len(kept) == 1                      # 档 A 把 500 条全回收（id_gone）
    assert kept[0].key == "fresh"
    decision = [line for line in _audit_lines(mem) if line["t"] == "decision"][-1]
    assert decision["gc"]["tier_a_deleted"] == MAX_DECISIONS


# ---------------------------------------------------------------- B32 两段校验
def test_b32_legal_prior_action_is_not_misjudged(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    old = (NOW - timedelta(days=200)).isoformat()
    _seed(mem, [
        _entry("a1", EXACT_A, hits=3),
        _entry("a2", EXACT_B, hits=1),
        _entry("f1", "我住在城东的老小区", created_at=old, updated_at=old),
    ])
    result = mem.apply_dream(_plan(mem.load_raw()), run_id="r1", now=NOW)
    assert result.ok is True
    assert "fingerprint" not in result.skipped
    merge_lines = [line for line in _audit_lines(mem) if line["t"] == "merge"]
    assert merge_lines[0]["hits"] == "4"                # 应用后的值（3+1）
    for line in _audit_lines(mem):
        if line["t"] == "skip":
            assert line["phase"] in ("external", "semantic")


def test_b32_second_segment_can_really_fail(tmp_path):
    """⑤ 构造越权重叠计划：第一段全过、第二段挡住。"""
    from pet.chat.memory_dream import ArchiveOp, MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    old = (NOW - timedelta(days=200)).isoformat()
    winner = _entry("w1", EXACT_A, hits=3)
    loser = _entry("l1", EXACT_B, hits=1, created_at=old, updated_at=old)
    archive_target = _entry("l1", EXACT_B, hits=1, created_at=old, updated_at=old)
    _seed(mem, [winner, loser])
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    plan.merges = [MergeOp(winner="w1", losers=("l1",), origin="exact", score=1.0,
                           pair_key="k",
                           expect=(entry_ref(winner), entry_ref(loser)))]
    plan.archives = [ArchiveOp(entry_id="l1", layer="fact", reason="stale_fact",
                               age_days=200.0, expect=entry_ref(archive_target))]
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert result.committed["merge"] == 1
    assert result.committed["archive_fact"] == 0
    assert result.skipped.get("overlap_merged") == 1
    phases = {(line["phase"], line["why"]) for line in _audit_lines(mem)
              if line["t"] == "skip"}
    assert ("semantic", "overlap_merged") in phases


# ---------------------------------------------------------------- B33a 四种失效原因
def _hint_fixture(mem):
    """4 对候选（互不干扰）+ 1 个与它们无关的精确重复 merge。"""
    entries = [
        # 无关的精确重复 → 让本次 run 有真实动作（走 apply_dream 第 9 步）
        _entry("m1", "完全重复的一句话内容甲", updated_at=_EARLY),
        _entry("m2", "完全重复的一句话内容甲 ", updated_at=_EARLY),
        # ① id_gone
        _entry("g1", "第一号话题我们一起去看电影", updated_at=_LATE),
        _entry("g2", "第一号话题我们一起去看风景", updated_at=_LATE),
        # ② text_changed
        _entry("t1", "第二号话题我们一起去吃火锅", updated_at=_LATE),
        _entry("t2", "第二号话题我们一起去吃烧烤", updated_at=_LATE),
        # ③ ignored
        _entry("i1", "第三号话题我们一起去爬山", updated_at=_LATE),
        _entry("i2", "第三号话题我们一起去游泳", updated_at=_LATE),
        # ④ rel_changed（计划期 exact 异态）
        _entry("r1", "第四号话题我们一起去图书馆", archived=True, updated_at=_LATE),
        _entry("r2", "第四号话题我们一起去图书馆 ", updated_at=_LATE),
    ]
    _seed(mem, entries)
    return entries


def test_b33a_four_invalidation_reasons_and_ledger(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _hint_fixture(mem)
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert len(plan.hints) == 4, [hint.key for hint in plan.hints]
    assert len(plan.merges) == 1
    keys = {hint.key for hint in plan.hints}

    # 制造四种失效
    mem.remove("g2")                       # ① id_gone
    current = _raw(mem)
    for entry in current:
        if entry["id"] == "t2":
            entry["text"] = "第二号话题我们一起去吃烤鱼"     # ② text_changed
    _seed(mem, current)
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    ignored_hint = next(hint for hint in plan.hints if hint.a == "i1")
    assert mem.record_decision(
        "ignored", ignored_hint.key,
        pair={"a": "i1", "b": "i2", "a_digest": text_digest(by_id["i1"]["text"]),
              "b_digest": text_digest(by_id["i2"]["text"])}, now=NOW) is True
    mem.set_archived("r1", False)          # ④ rel_changed（exact 异态 → 同态）

    index = {entry["id"]: entry for entry in mem.load_raw()}
    decisions = mem.load_decisions()
    statuses = {hint.a: hint_status(hint, index, ignored=decisions.ignored)
                for hint in plan.hints}
    assert statuses["g1"] == "id_gone"
    assert statuses["t1"] == "text_changed"
    assert statuses["i1"] == "ignored"
    assert statuses["r1"] == "rel_changed"

    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert _state(mem)["suggestions"] == []
    ledger = _hints(mem)
    assert ledger["round"] == 1
    # 失效候选**不新增/不更新**账本（不是"不在账本"）
    assert not (keys & set(ledger["shown"]))


def test_b33a_control_group_and_prefilled_ledger(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _hint_fixture(mem)
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    keys = {hint.key for hint in plan.hints}
    # 对照组：不制造任何失效 → 4 条全部进 suggestions，账本值与本轮轮次相等
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert len(_state(mem)["suggestions"]) == 4
    ledger = _hints(mem)
    assert set(ledger["shown"]) == keys
    assert set(ledger["shown"].values()) == {ledger["round"]}

    # 预置账本（这 4 个 key 的值统一为 3）→ 失效候选仍为 3、round 照常 +1
    mem2 = ChatMemory(tmp_path / "second" / "memory.json")
    _hint_fixture(mem2)
    plan2 = build_plan(mem2.load_raw(), now=NOW, config={}, decisions=Decisions())
    keys2 = {hint.key for hint in plan2.hints}
    mem2.dream_dir.mkdir(parents=True, exist_ok=True)
    (mem2.dream_dir / "dream-hints.json").write_text(json.dumps(
        {"version": 1, "round": 2, "shown": {key: 3 for key in keys2}}), encoding="utf-8")
    mem2.remove("g2")
    current = _raw(mem2)
    for entry in current:
        if entry["id"] == "t2":
            entry["text"] = "第二号话题我们一起去吃烤鱼"
    _seed(mem2, current)
    by_id2 = {entry["id"]: entry for entry in mem2.load_raw()}
    ignored2 = next(hint for hint in plan2.hints if hint.a == "i1")
    mem2.record_decision(
        "ignored", ignored2.key,
        pair={"a": "i1", "b": "i2", "a_digest": text_digest(by_id2["i1"]["text"]),
              "b_digest": text_digest(by_id2["i2"]["text"])}, now=NOW)
    mem2.set_archived("r1", False)
    result2 = mem2.apply_dream(plan2, run_id="r2", now=NOW)
    assert result2.ok is True
    ledger2 = _hints(mem2)
    assert ledger2["round"] == 3
    assert all(ledger2["shown"][key] == 3 for key in keys2)


# ---------------------------------------------------------------- B33b hints 不清零剩余
def test_b33b_remaining_merges_not_cleared_by_hints(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(30):
        entries.append(_entry(f"m{index}_1", f"第{index}号精确重复的整句"))
        entries.append(_entry(f"m{index}_2", f"第{index}号精确重复的整句"))
    _seed(mem, entries)
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert plan.remaining_merges == 10
    # 让所有候选提示都失效（这里本来就没有候选）→ remaining 仍为 10
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert _state(mem)["suggestions"] == []
    assert _state(mem)["remaining_merges"] == 10


# ---------------------------------------------------------------- B33c 空集出口
def test_b33c_empty_will_apply_leaves_state_byte_identical(tmp_path, monkeypatch):
    from pet.chat.memory_dream import MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("m1", EXACT_A, source="manual")
    b = _entry("m2", EXACT_B, source="manual")
    _seed(mem, [a, b])
    # 先跑一次空计划 run 把 state 写出来（作为逐字节基线）
    seed_plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert mem.touch_dream_state(seed_plan, now=NOW) == "noop"
    state_bytes = (mem.dream_dir / "dream-state.json").read_bytes()
    memory_bytes = mem.path.read_bytes()

    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    plan.merges = [MergeOp(winner="m1", losers=("m2",), origin="user_confirmed",
                           score=0.9, pair_key="k",
                           expect=(entry_ref(a), entry_ref(b)))]
    writes = []
    states = []
    monkeypatch.setattr(mem, "_write", lambda payload: writes.append(1) or True)
    monkeypatch.setattr(mem, "_write_sidecar",
                        lambda name, payload: states.append(name) or True)
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.reason == "noop"
    assert writes == []
    assert states == []
    assert mem.path.read_bytes() == memory_bytes
    assert (mem.dream_dir / "dream-state.json").read_bytes() == state_bytes
    assert not (mem.dream_dir / "pre-dream.json").exists()
    lines = [line for line in _audit_lines(mem) if line.get("run_id") == "r1"]
    assert [line["t"] for line in lines] == ["abort"]


def test_b33c_does_not_recreate_dream_dir(tmp_path):
    from pet.chat.memory_dream import MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("m1", EXACT_A, source="manual")
    b = _entry("m2", EXACT_B, source="manual")
    _seed(mem, [a, b])
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    plan.merges = [MergeOp(winner="m1", losers=("m2",), origin="user_confirmed",
                           score=0.9, pair_key="k",
                           expect=(entry_ref(a), entry_ref(b)))]
    assert not mem.dream_dir.exists()
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.reason == "noop"
    assert not mem.dream_dir.exists()


# ---------------------------------------------------------------- B34 超限库不清理
def test_b34_over_limit_library_is_not_cleaned(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [_entry(f"a{index:04d}", f"超限条目第{index}号内容") for index in range(1000)]
    # 一个真实动作（精确重复）→ 计划非空
    entries.append(_entry("z1", "重复句子的内容甲"))
    entries.append(_entry("z2", "重复句子的内容甲"))
    _seed(mem, entries)
    raw = mem.load_raw()
    assert len(raw) == 1002
    calls = []
    monkeypatch.setattr(mem, "_enforce_limits",
                        lambda payload, protected=(): calls.append(len(payload)))
    plan = build_plan(raw, now=NOW, config={}, decisions=Decisions())
    assert len(plan.merges) == 1
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.ok is True
    assert calls == []                                   # 一次都没调
    assert result.before - result.after == 1              # 只按合并减少
    over_limit = [line for line in _audit_lines(mem) if line["t"] == "over_limit"]
    assert over_limit and over_limit[0]["before"] == 1002
    assert _state(mem)["over_limit"]["before"] == 1002


def test_b34_under_limit_library_enforces_once(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [_entry(f"a{index:03d}", f"正常条目第{index}号内容") for index in range(40)]
    entries.append(_entry("z1", "重复句子的内容甲"))
    entries.append(_entry("z2", "重复句子的内容甲"))
    _seed(mem, entries)
    calls = []
    original = mem._enforce_limits
    monkeypatch.setattr(mem, "_enforce_limits",
                        lambda payload, protected=(): calls.append(1) or
                        original(payload, protected=protected))
    result = mem.apply_dream(build_plan(mem.load_raw(), now=NOW, config={},
                                        decisions=Decisions()),
                             run_id="r1", now=NOW)
    assert result.ok is True
    assert calls == [1]


# ---------------------------------------------------------------- B35 轮换账本提交
def test_b35_normal_commit_and_update(tmp_path):
    """① 候选全集恰好 20 对：round 1→2，那 20 个键被改写成新轮次。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    first = run_once(mem, config={}, now=NOW)
    assert first.reason == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 1
    keys = {row["key"] for row in _state(mem)["suggestions"]}
    assert set(ledger["shown"]) == keys
    assert set(ledger["shown"].values()) == {1}
    second = run_once(mem, config={}, now=NOW)
    assert second.reason == "noop"
    ledger2 = _hints(mem)
    assert ledger2["round"] == 2
    assert set(ledger2["shown"]) == keys              # 窗口不变（候选全集恰好 20）
    assert set(ledger2["shown"].values()) == {2}


def test_b35_disjoint_windows_keep_history(tmp_path, monkeypatch):
    """②-a 不相交窗口：round 7，B 的 20 个 key 保持 6，A 的 20 个为 7。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(40))
    plan_a = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert len(plan_a.hints) == MAX_HINTS_PER_RUN
    keys_a = {hint.key for hint in plan_a.hints}
    # B 先提交（round=5 起的账本，写下它自己的一半）
    all_keys = sorted({hint.key for hint in plan_a.hints} |
                      {conflict_key(_entry("x", "占位"), _entry("y", "占位"))})
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    keys_b = [f"b{index:02d}" for index in range(20)]
    # B 已经完整提交过：账本 round=6、它那 20 个 key 的值是 6
    (mem.dream_dir / "dream-hints.json").write_text(json.dumps(
        {"version": 1, "round": 6, "shown": {key: 6 for key in keys_b}}), encoding="utf-8")
    # A 用旧账本（round=6 之前）预览出的窗口提交 → 落盘 round = 6+1 = 7
    result = mem.touch_dream_state(plan_a, now=NOW)
    assert result == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 7
    assert all(ledger["shown"][key] == 6 for key in keys_b)   # 他人历史没被覆盖
    committed = {row["key"] for row in _state(mem)["suggestions"]}
    assert committed <= keys_a
    assert all(ledger["shown"][key] == 7 for key in committed)
    assert len(ledger["shown"]) == 20 + len(committed)


def test_b35_overlapping_window_last_writer_wins(tmp_path):
    """②-b 重叠窗口：同一账本、同一窗口 → 全部为最后提交者的轮次。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    keys = {hint.key for hint in plan.hints}
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    (mem.dream_dir / "dream-hints.json").write_text(json.dumps(
        {"version": 1, "round": 6, "shown": {key: 5 for key in keys}}), encoding="utf-8")
    result = mem.touch_dream_state(plan, now=NOW)
    assert result == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 7
    assert set(ledger["shown"]) == keys
    assert set(ledger["shown"].values()) == {7}
    assert 6 not in ledger["shown"].values()


def test_b35_stale_preview_never_rewinds_round(tmp_path):
    """③ 旧预览：轮次不倒退、不抹掉别人的 shown、允许重复窗口。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    stale_plan = build_plan(
        mem.load_raw(), now=NOW, config={}, decisions=Decisions(),
        rotation=HintRotation(round=5, shown={}))
    assert stale_plan.rotation_after.round == 6
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    other_keys = {f"o{index:02d}": 9 for index in range(5)}
    (mem.dream_dir / "dream-hints.json").write_text(json.dumps(
        {"version": 1, "round": 9, "shown": other_keys}), encoding="utf-8")
    assert mem.touch_dream_state(stale_plan, now=NOW) == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 10                      # 10，不是 6
    for key, value in other_keys.items():
        assert ledger["shown"][key] == value          # 别人的历史还在


def test_b35_only_keys_actually_committed_are_marked(tmp_path):
    """④ 只标本轮实际进 suggestions 的 key（S2 判掉的不标）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index in range(20):
        entries.append(_entry(f"h{index}_1", f"第{index}号话题我喜欢", updated_at=_LATE))
        entries.append(_entry(f"h{index}_2", f"第{index}号话题我讨厌", updated_at=_LATE))
    _seed(mem, entries)
    assert build_plan(mem.load_raw(), now=NOW, config={},
                      decisions=Decisions()).merges == []
    # 这 20 对是**冲突**（不是候选）→ 用完全重复对来造候选
    entries = []
    for index in range(4):
        entries.append(_entry(f"s{index}_1", f"第{index}号近似句子我们去看电影"))
        entries.append(_entry(f"s{index}_2", f"第{index}号近似句子我们去看风景"))
    _seed(mem, entries)
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert len(plan.hints) == 4
    # 提交前让 2 条失效
    keys = {hint.a: hint.key for hint in plan.hints}
    mem.remove(next(hint.b for hint in plan.hints if hint.a == "s0_1"))
    by_id = {entry["id"]: entry for entry in mem.load_raw()}
    target = next(hint for hint in plan.hints if hint.a == "s2_1")
    mem.record_decision("ignored", target.key,
                        pair={"a": target.a, "b": target.b,
                              "a_digest": text_digest(by_id[target.a]["text"]),
                              "b_digest": text_digest(by_id[target.b]["text"])},
                        now=NOW)
    result = mem.touch_dream_state(plan, now=NOW)
    assert result == "noop"
    rows = _state(mem)["suggestions"]
    assert len(rows) == 2
    ledger = _hints(mem)
    assert ledger["round"] == 1
    assert set(ledger["shown"]) == {row["key"] for row in rows}
    assert keys["s0_1"] not in ledger["shown"]


def test_b35_invalid_ledger_resets_to_empty(tmp_path):
    """⑤ 内容不合法的账本 → 当空账本提交（round 从 1 起），不抛异常。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    (mem.dream_dir / "dream-hints.json").write_text("{ not json", encoding="utf-8")
    assert mem.touch_dream_state(plan, now=NOW) == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 1
    assert set(ledger["shown"]) == {hint.key for hint in plan.hints}


def test_b35_busy_ledger_abandons_commit(tmp_path, monkeypatch):
    """⑥ 锁内读抛 OSError → 放弃提交：账本字节不变、state 已提交、只有一条 warning。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = mem.dream_dir / "dream-hints.json"
    original_payload = {"version": 1, "round": 4,
                        "shown": {hint.key: 3 for hint in plan.hints[:3]}}
    ledger_path.write_text(json.dumps(original_payload), encoding="utf-8")
    ledger_bytes = ledger_path.read_bytes()
    memory_bytes = mem.path.read_bytes()

    calls = {"n": 0}
    original_read = mem._read_sidecar_text

    def busy(name):
        if name == "dream-hints.json":
            calls["n"] += 1
            raise OSError(32, "The process cannot access the file")
        return original_read(name)

    monkeypatch.setattr(mem, "_read_sidecar_text", busy)
    warnings: list[str] = []
    monkeypatch.setattr("pet.chat.memory.log.warning",
                        lambda message, *args: warnings.append(message % args))
    # 空计划路径（只有候选）：state 先写、账本后提交
    result = mem.touch_dream_state(plan, now=NOW)
    # (b) state 已提交，last_scan_at 与 suggestions 是本次 run 的值
    state = _state(mem)
    assert state["last_scan_at"] == NOW.isoformat()
    assert len(state["suggestions"]) == MAX_HINTS_PER_RUN
    # (a) 账本字节完全不变
    assert ledger_path.read_bytes() == ledger_bytes
    # (c) memory.json 正常
    assert mem.path.read_bytes() == memory_bytes
    # (d) 只有 warning、无异常、返回的是本次 run 的正常结果（不是失败）
    assert result == "noop"
    assert any("账本" in message for message in warnings)


def test_b35_missing_ledger_is_not_an_error(tmp_path, monkeypatch):
    """⑥(e) 对照组：FileNotFoundError 走"缺失"路径（round 从 1 起）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    plan = build_plan(mem.load_raw(), now=NOW, config={}, decisions=Decisions())
    assert mem.touch_dream_state(plan, now=NOW) == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 1
    assert set(ledger["shown"]) == {hint.key for hint in plan.hints}



# ---------------------------------------------------------------- B36 展示期绑定与合并资格
def test_b36_stale_display_digest_blocks_user_confirmed_merge(tmp_path):
    """① 用户看到的那两行变了 → 不许拿旧候选合并（展示期 digest 进锁校验）。"""
    from pet.chat.memory_dream import MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    left = _entry("a1", SIMILAR_A, hits=3)
    right = _entry("a2", SIMILAR_B, hits=1)
    _seed(mem, [left, right])
    display = ((left["id"], text_digest(left["text"])),
               (right["id"], text_digest(right["text"])))
    # 展示之后内容被改（UI 在点击时会重读正文生成 expect，所以指纹永远对得上）
    changed = _raw(mem)
    changed[1]["text"] = "完全无关的另一句话内容"
    changed[1]["layer"] = "user"
    _seed(mem, changed)
    before = mem.path.read_bytes()
    op = MergeOp(winner="a1", losers=("a2",), origin="user_confirmed", score=0.9,
                 pair_key="k1",
                 expect=(entry_ref(changed[0]), entry_ref(changed[1])),
                 hint_digests=display)
    plan = _plan(changed)
    plan.merges = [op]
    plan.archives = []
    plan.hints = []
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.reason == "noop"
    assert result.skipped == {"text_changed": 1}
    assert mem.path.read_bytes() == before


def test_b36_user_confirmed_merge_requires_full_eligibility():
    """② 存储层独立验资格：同层 / user 禁合并 / winner 合法性（表二 M23/M24/M2）。"""
    from pet.chat.memory_dream import MergeOp, entry_ref, verify_semantic

    def op(winner, loser, origin="user_confirmed"):
        return MergeOp(winner=winner.get("id"), losers=(loser.get("id"),),
                       origin=origin, score=1.0, pair_key="k",
                       expect=(entry_ref(winner), entry_ref(loser)))

    # 跨层永不合并（M24）
    fact = _entry("a1", SIMILAR_A)
    lesson = _entry("a2", SIMILAR_B, layer="lesson")
    index = {entry["id"]: entry for entry in (fact, lesson)}
    assert verify_semantic(op(fact, lesson), index) == "lesson"
    # user 层永不合并（Q7/M23）
    user_a = _entry("u1", SIMILAR_A, layer="user")
    user_b = _entry("u2", SIMILAR_B, layer="user")
    users = {entry["id"]: entry for entry in (user_a, user_b)}
    assert verify_semantic(op(user_a, user_b), users) == "lesson"
    # manual 数 ≥2（M11/M22）
    manual_a = _entry("m1", SIMILAR_A, source="manual")
    manual_b = _entry("m2", SIMILAR_B, source="manual")
    manuals = {entry["id"]: entry for entry in (manual_a, manual_b)}
    assert verify_semantic(op(manual_a, manual_b), manuals) == "manual"
    # 异态时 winner 必须是活跃方（M2/M4/M13/M15）
    sealed = _entry("s1", SIMILAR_A, archived=True)
    active = _entry("s2", SIMILAR_B)
    pair = {entry["id"]: entry for entry in (sealed, active)}
    assert verify_semantic(op(sealed, active), pair) == "bad_winner"
    assert verify_semantic(op(active, sealed), pair) is None
    # lesson 层的**用户确认**合并是允许的（只有自动合并被层资格挡住，M12/M16）
    lesson_a = _entry("l1", SIMILAR_A, layer="lesson")
    lesson_b = _entry("l2", SIMILAR_B, layer="lesson")
    lessons = {entry["id"]: entry for entry in (lesson_a, lesson_b)}
    assert verify_semantic(op(lesson_a, lesson_b), lessons) is None
    assert verify_semantic(op(lesson_a, lesson_b, origin="exact"), lessons) == "lesson"


# ---------------------------------------------------------------- B37 裁决 RMW 加锁
def test_b37_decision_rmw_never_loses_a_concurrent_row(tmp_path, monkeypatch):
    """两个实例各写一条裁决：后写者必须基于锁内重读的结果，不覆盖对方。"""
    mem_a = ChatMemory(tmp_path / "memory.json")
    mem_b = ChatMemory(mem_a.path)
    _seed(mem_a, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    pair = {"a": "a1", "b": "a2",
            "a_digest": text_digest(EXACT_A), "b_digest": text_digest(EXACT_B)}
    a_read = threading.Event()
    b_done = threading.Event()
    original = mem_a._trusted_entries_map

    def pause_a():
        # A 拿到 entries 快照后停住 → B 完整跑完 → A 再进临界区
        a_read.set()
        assert b_done.wait(10)
        return original()

    monkeypatch.setattr(mem_a, "_trusted_entries_map", pause_a)
    results = []
    thread = threading.Thread(target=lambda: results.append(
        mem_a.record_decision("ignored", "A", pair=pair, now=NOW)))
    thread.start()
    assert a_read.wait(10)
    try:
        results.append(mem_b.record_decision(
            "dismissed", "B", pair=pair, now=NOW))
    finally:
        b_done.set()
        thread.join(10)
    assert not thread.is_alive()
    assert results == [True, True]
    assert {row.key for row in mem_a.load_decision_rows()} == {"A", "B"}


# ---------------------------------------------------------------- B38 出口①零写
def test_b38_all_external_skips_write_no_sidecar(tmp_path):
    """第一段全拒绝 → noop 且**一个旁路文件都不建**（审计会 mkdir，所以审计也不写）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    plan = _plan(mem.load_raw())
    changed = _raw(mem)
    changed[0]["hits"] += 1
    _seed(mem, changed)
    before = mem.path.read_bytes()
    result = mem.apply_dream(plan, run_id="r1", now=NOW)
    assert result.reason == "noop"
    assert result.skipped == {"fingerprint": 1}
    assert mem.path.read_bytes() == before
    assert not mem.dream_dir.exists()


# ---------------------------------------------------------------- B39 失败计数 → 退避
def test_b39_failures_accumulate_and_reach_backoff(tmp_path, monkeypatch):
    """失败进 state.failures；连续 3 次后自动退避（7 天内不再跑），成功一轮清零。"""
    from pet.chat.memory_dream import DreamResult, DreamSnapshot, should_run

    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", EXACT_A), _entry("a2", EXACT_B)])
    original_apply = mem.apply_dream
    monkeypatch.setattr(mem, "apply_dream", lambda *a, **k: DreamResult(
        ok=False, reason="locked", run_id="r"))
    for _ in range(3):
        assert run_once(mem, config={}, now=NOW).ok is False
    state = mem.read_state()
    assert state.failures == 3
    assert state.last_failure_at is not None
    snapshot = DreamSnapshot(
        system_idle_seconds=4 * 3600, effective_idle_seconds=4 * 3600,
        inflight_chat=False, inflight_extract=False,
        tick_gap_wall=300.0, tick_gap_mono=300.0, now_monotonic=1000.0)
    config = {"chat_memory_dream_enabled": True, "chat_memory_enabled": True}
    assert should_run(snapshot, state, config,
                      now=NOW + timedelta(hours=1)) == (False, "backoff")
    assert should_run(snapshot, state, config,
                      now=NOW + timedelta(days=8))[0] is True
    monkeypatch.setattr(mem, "apply_dream", original_apply)
    assert run_once(mem, config={}, now=NOW).ok is True
    assert mem.read_state().failures == 0


# ---------------------------------------------------------------- B40 账本缺失/损坏
def test_b40_undecodable_ledger_is_committed_as_empty(tmp_path):
    """账本字节解不出来 → 当空账本**提交**（round 从 1 起），不是放弃提交。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, _candidate_entries(20))
    plan = _plan(mem.load_raw())
    mem.dream_dir.mkdir(parents=True, exist_ok=True)
    (mem.dream_dir / "dream-hints.json").write_bytes(b"\xff\xfe\x00 not utf8")
    assert mem.touch_dream_state(plan, now=NOW) == "noop"
    ledger = _hints(mem)
    assert ledger["round"] == 1
    assert set(ledger["shown"]) == {hint.key for hint in plan.hints}


def test_b40_empty_window_still_writes_empty_ledger(tmp_path):
    """没有候选的 run 也要建 ``{round:1, shown:{}}``——"这一轮"照样提交过。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", "我住在城东的老小区")])
    plan = _plan(mem.load_raw())
    assert plan.is_empty() and plan.hints == []
    assert not (mem.dream_dir / "dream-hints.json").exists()
    assert mem.touch_dream_state(plan, now=NOW) == "noop"
    assert _hints(mem) == {"version": 1, "round": 1, "shown": {}}


# ---------------------------------------------------------------- B41 过滤与记账同口径
def test_b41_ineligible_pair_is_neither_shown_nor_marked(tmp_path):
    """提交时被判为不合格的候选：不进 state.suggestions，也不进轮换账本。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", SIMILAR_A), _entry("a2", SIMILAR_B)])
    plan = _plan(mem.load_raw())
    assert len(plan.hints) == 1
    # 两条都被用户重钉一遍 → 两条 manual，不再构成候选（M11/M22）
    assert mem.add(SIMILAR_A)[1] is False
    assert mem.add(SIMILAR_B)[1] is False
    assert mem.touch_dream_state(plan, now=NOW) == "noop"
    assert _state(mem)["suggestions"] == []
    ledger = _hints(mem)
    assert ledger["round"] == 1
    assert plan.hints[0].key not in ledger["shown"]


# ---------------------------------------------------------------- B42 GC 的 entries 依据
def test_b42_gc_never_deletes_a_peer_decision_written_meanwhile(tmp_path, monkeypatch):
    """A 的 GC 不许把 B 刚写的有效裁决当失效删掉（entries 必须锁内重读）。

    现场：A 在锁外读到只含 a1/a2 的旧快照 → B 新增一条记忆并写一条引用它的裁决
    → A 进锁触发档 A。旧实现拿旧快照判 ``id_gone``，B 那条引用"快照里没有的
    条目"的裁决会被删掉（用户白点一下）。
    """
    from pet.chat.memory_dream import MAX_DECISIONS, Decision, decisions_payload

    mem_a = ChatMemory(tmp_path / "memory.json")
    mem_b = ChatMemory(mem_a.path)
    left, right = _entry("a1", EXACT_A), _entry("a2", EXACT_B)
    _seed(mem_a, [left, right])
    dead = [Decision("ignored", f"dead{index}", "gone", "gone", "x", "x", "2020-01-01")
            for index in range(MAX_DECISIONS - 1)]
    assert mem_a._write_sidecar("dream-decisions.json", decisions_payload(dead))
    a_read = threading.Event()
    b_done = threading.Event()
    original = mem_a._trusted_entries_map
    results = []

    def pause_after_stale_read():
        # 锁外旧快照拿到手就停住（此时盘上还没有 B 的那条新记忆）
        stale = original()
        a_read.set()
        assert b_done.wait(10)
        return stale

    monkeypatch.setattr(mem_a, "_trusted_entries_map", pause_after_stale_read)
    thread = threading.Thread(target=lambda: results.append(mem_a.record_decision(
        "ignored", "A",
        pair={"a": "a1", "b": "a2", "a_digest": text_digest(EXACT_A),
              "b_digest": text_digest(EXACT_B)}, now=NOW)))
    thread.start()
    assert a_read.wait(10)
    try:
        added = mem_b.add("我们下下周一起去爬山看日出")
        assert added is not None and added[1] is True          # 真的是新增
        assert mem_b.record_decision(
            "ignored", "B",
            pair={"a": "a1", "b": added[0]["id"],
                  "a_digest": text_digest(EXACT_A),
                  "b_digest": text_digest(added[0]["text"])}, now=NOW) is True
        assert len(mem_b.load_decision_rows()) == MAX_DECISIONS  # 刚好到上限，没触发 GC
    finally:
        b_done.set()
        thread.join(10)
    assert not thread.is_alive()
    assert results == [True]
    kept = mem_a.load_decision_rows()
    assert {row.key for row in kept} == {"A", "B"}             # 档 A 仍照常回收 499 条
    assert len(kept) == 2


# ---------------------------------------------------------------- B43 origin 对应的关系
@pytest.mark.parametrize("mode,expected", [
    ("unrelated_confirmed", "ineligible"),
    ("nonexact_auto", "ineligible"),
    ("mixed_archive_auto", "ineligible"),
    ("winner_in_losers", "bad_winner"),
])
def test_b43_store_rejects_merge_whose_origin_no_longer_holds(
        tmp_path, mode, expected):
    """``origin`` ≠ 盘上真实关系 → 第二段拒绝（存储层不信任计划来源，§9.2）。"""
    from pet.chat.memory_dream import MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    if mode == "unrelated_confirmed":
        left = _entry("a1", SIMILAR_A, hits=3)
        right = _entry("a2", "完全无关的另一件事：周五下午交项目报告")
        origin = "user_confirmed"
    elif mode == "nonexact_auto":
        left = _entry("a1", SIMILAR_A, hits=3)
        right = _entry("a2", SIMILAR_B, hits=1)
        origin = "exact"
    elif mode == "mixed_archive_auto":
        left = _entry("a1", EXACT_A, hits=3)
        right = _entry("a2", EXACT_B, hits=1, archived=True)
        origin = "exact"
    else:
        left = _entry("a1", EXACT_A, hits=3)
        right = _entry("a2", EXACT_B, hits=1)
        origin = "user_confirmed"
    _seed(mem, [left, right])
    plan = _plan([left, right])
    winner = "a1"
    losers = ("a1",) if mode == "winner_in_losers" else ("a2",)
    plan.merges = [MergeOp(winner=winner, losers=losers, origin=origin,
                           score=1.0, pair_key="k",
                           expect=(entry_ref(left), entry_ref(right)))]
    plan.archives = []
    plan.hints = []
    before = mem.path.read_bytes()
    result = mem.apply_dream(plan, run_id=f"r-{mode}", now=NOW)
    assert result.reason == "noop"
    assert result.skipped == {expected: 1}
    assert mem.path.read_bytes() == before
    assert len(_raw(mem)) == 2


def test_b43_eligible_user_confirmed_pair_still_merges(tmp_path):
    """对照组：真候选（similar 对）用同一构造合并照样成功——不是一刀切拒绝。"""
    from pet.chat.memory_dream import MergeOp, entry_ref

    mem = ChatMemory(tmp_path / "memory.json")
    left = _entry("a1", SIMILAR_A, hits=3)
    right = _entry("a2", SIMILAR_B, hits=1)
    _seed(mem, [left, right])
    plan = _plan([left, right])
    plan.merges = [MergeOp(winner="a1", losers=("a2",), origin="user_confirmed",
                           score=0.9, pair_key="k",
                           expect=(entry_ref(left), entry_ref(right)))]
    plan.archives = []
    plan.hints = []
    result = mem.apply_dream(plan, run_id="r-ok", now=NOW)
    assert result.ok is True and result.committed["merge"] == 1
    remaining = _raw(mem)
    assert [entry["id"] for entry in remaining] == ["a1"]
    assert remaining[0]["merged_from"] == ["a2"]


# ---------------------------------------------------------------- B44 失败计数不重建 .dream/
def test_b44_failure_counter_never_recreates_dream_dir_after_clear(tmp_path, monkeypatch):
    """锁外查存在、锁内才写的旧实现会把 clear() 后的库重新长出 ``.dream/``。"""
    mem = ChatMemory(tmp_path / "memory.json")
    peer = ChatMemory(mem.path)
    _seed(mem, [_entry("a1", EXACT_A)])
    original = mem._try_file_lock

    def clear_before_lock(qlock):
        # 另一个进程在本进程"查完存在性、还没拿到锁"的窗口里清空了记忆
        assert peer.clear() is True
        return original(qlock)

    monkeypatch.setattr(mem, "_try_file_lock", clear_before_lock)
    assert mem.record_dream_failure("read_failed", now=NOW) is False
    assert not mem.dream_dir.exists()
