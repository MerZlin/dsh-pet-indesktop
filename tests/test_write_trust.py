# -*- coding: utf-8 -*-
"""写文件按次确认：三档授权（2026-10-31，P7）。

**缺口**：`chat_agent_write_enabled` 一开，`fs_write` / `fs_edit` / `fs_move` 全部无确认
（`pet/chat/agent_write.py` 里 `confirm` 零命中）。同一份代码里，执行命令是有逐次确认的
（`chat_agent_exec_trust_mode` + `TrustConfirmBroker`），写文件没有。

本文件钉的是**授权粒度这一层**，不新造任何工具能力：

1. **三档是封闭集合**：`confirm`（逐条确认）/ `workspace`（工作区内免确认）/ `always`
   （完全免确认）；脏值（`True` / `"yes"` / `["workspace"]` / `None` …）一律落回**最严**
   的 `confirm`——"看起来像授权"不是授权，与 `exec_trust.trust_mode` 同一条口径。
2. **破坏性写 ≠ 新增写**：覆盖已有文件与移动（源真的被删掉）比新建危险，
   `workspace` 档下只有新增不问。
3. **无确认面必须 fail-closed**：要确认而没人能回答时**一次都不许写**，并给出可读理由
   （复用既有 `no_surface` / `denied_by_user` 原因码，不新造码）。
4. **免确认记录写不出去 → 回落确认**：证明不了"这次是授权过的写"就不许免确认地写。
5. **`fs_undo` 一个字都不变**：它是自己那次改动的回滚，任何档位都不问、也不写记录。
6. **不出现双重拒绝**：外层的 `destructive_refusal` 与内层的写授权不会各拒一次、
   吐两句不同的话。

原则同 `pet/chat/exec_trust.py`：**这一层只决定"写之前问不问"**，工作区围栏、
备份链、`fs_undo`、原子写、审计一个字都不动。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at
from pet.chat import agent_write as aw
from pet.chat import exec_trust as et
from pet.config import Config

WRITE_TOOLS = ("fs_write", "fs_edit", "fs_move", "fs_undo")

#: 三档 × 三类真写的**决策真值表**（`fs_undo` 故意不在表里：任何档位都不问）。
TRUTH_TABLE = {
    ("confirm", et.WRITE_KIND_CREATE): et.WRITE_ASK,
    ("confirm", et.WRITE_KIND_OVERWRITE): et.WRITE_ASK,
    ("confirm", et.WRITE_KIND_MOVE): et.WRITE_ASK,
    ("workspace", et.WRITE_KIND_CREATE): et.WRITE_ALLOW,
    ("workspace", et.WRITE_KIND_OVERWRITE): et.WRITE_ASK,
    ("workspace", et.WRITE_KIND_MOVE): et.WRITE_ASK,
    ("always", et.WRITE_KIND_CREATE): et.WRITE_ALLOW,
    ("always", et.WRITE_KIND_OVERWRITE): et.WRITE_ALLOW,
    ("always", et.WRITE_KIND_MOVE): et.WRITE_ALLOW,
}


# ---------------------------------------------------------------- 夹具与替身


def _workspace(tmp_path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


class _Confirmer:
    """确认面替身：记下每一次被问到的 `(tool, kind)`，按 `answer` 回答。"""

    def __init__(self, answer=True):
        self.answer = answer
        self.calls: list[tuple[str, str]] = []
        self.asked_tiers: list[str] = []

    def __call__(self, tool, kind, path=""):
        self.calls.append((str(tool), str(kind)))
        return bool(self.answer)


def _registry(workspace, *, trust=None, confirmer=None, record_dir="", **kwargs):
    return at.ToolRegistry(
        aw.write_tools(workspace, (), trust=trust, confirmer=confirmer,
                       record_dir=record_dir),
        **kwargs)


def _records(record_dir) -> list[dict]:
    from pet.chat.exec_trust import write_record_path

    path = write_record_path(record_dir)
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _denied_phases(items) -> list[str]:
    return [item.phase for item in items
            if isinstance(item, at.ToolProgress) and item.phase == ap.PHASE_DENIED]


# ---------------------------------------------------------------- 1. 三档是封闭集合


def test_the_three_write_tiers_are_a_closed_set():
    assert et.WRITE_TRUST_MODES == frozenset({"confirm", "workspace", "always"})
    assert et.WRITE_KINDS == frozenset({"create", "overwrite", "move"})
    assert set(et.WRITE_TRUST_TABLE) == set(et.WRITE_TRUST_MODES)
    for tier, row in et.WRITE_TRUST_TABLE.items():
        assert set(row) == set(et.WRITE_KINDS), f"{tier} 的危险类没对齐：{row}"
    assert et.STRICTEST_WRITE_TRUST == "confirm"
    assert et.write_trust("workspace") == "workspace"
    assert et.write_trust(" always ") == "always"
    assert et.write_trust("CONFIRM") == "confirm"


@pytest.mark.parametrize("dirty", [
    True, 1, 1.0, "true", "on", "yes", "1", ["workspace"], {"tier": "always"},
    ("always",), "", "   ", None, object(), "auto", "workspace_only",
])
def test_a_dirty_write_tier_lands_on_the_strictest_one(dirty):
    """「看起来像授权」不是授权：脏值一律落 `confirm`（最严），绝不被读成更宽的档。"""
    assert et.write_trust(dirty) == "confirm", f"{dirty!r} 竟被读成了更宽的写授权"


def test_the_default_write_tier_is_the_loudest_and_says_so():
    """默认档 = 完全免确认 = **引入本层之前的行为**（逐调用一致）。

    为什么不把默认设成 `confirm`：写文件今天在两个真实装配点（聊天/助手、调度器）都
    没有确认面，把默认设成 `confirm` 等于给默认用户把 `fs_edit` 全拒掉——那不是安全
    加固，是把功能关掉。用户要更严的档，档位由调用方显式传（见报告 §未做到：
    独立的落盘键要过 `docs/SETTINGS-CHANGE-GATES.md`）。
    """
    assert et.DEFAULT_WRITE_TRUST == "always"
    for kind in (et.WRITE_KIND_CREATE, et.WRITE_KIND_OVERWRITE, et.WRITE_KIND_MOVE):
        assert et.write_decision(et.DEFAULT_WRITE_TRUST, kind) == et.WRITE_ALLOW


def test_an_unknown_tier_or_kind_is_always_asked_not_allowed():
    """不认识的档位/类型没有"证明过安全"的理由 → 走确认，绝不默认放行。"""
    assert et.write_decision("whatever", et.WRITE_KIND_CREATE) == et.WRITE_ASK
    assert et.write_decision("always", "delete_everything") == et.WRITE_ASK
    assert et.write_decision(None, None) == et.WRITE_ASK


# ---------------------------------------------------------------- 2. 真值表（三档 × 四类写工具）


@pytest.mark.parametrize("tier,kind,expected", [
    (tier, kind, expected) for (tier, kind), expected in sorted(TRUTH_TABLE.items())
])
def test_the_truth_table_of_three_tiers_by_write_kind(tier, kind, expected):
    assert et.write_decision(tier, kind) == expected


def test_the_tier_copy_names_what_happens_for_writes():
    """三档各自一句人话（设置页与报告共用同一份措辞，不许两处各写一句）。"""
    for tier in et.WRITE_TRUST_MODES:
        assert et.write_tier_copy(tier).strip(), tier
    assert et.write_tier_copy("confirm") != et.write_tier_copy("workspace")
    assert et.write_tier_copy("workspace") != et.write_tier_copy("always")


# ---------------------------------------------------------------- 3. 端到端：四类写工具


def _seed(workspace: Path) -> Path:
    target = workspace / "notes.txt"
    target.write_text("原始内容\n", encoding="utf-8")
    return target


def test_always_tier_never_asks_any_of_the_four_tools(tmp_path):
    workspace = _workspace(tmp_path)
    target = _seed(workspace)
    confirmer = _Confirmer()
    registry = _registry(workspace, trust="always", confirmer=confirmer)

    assert registry.run("fs_write", {"path": "new.txt", "content": "新的\n"}).ok is True
    assert registry.run("fs_write", {"path": "notes.txt", "content": "改过\n"}).ok is True
    assert registry.run("fs_edit", {"path": "notes.txt", "old_text": "改过",
                                    "new_text": "再改"}).ok is True
    assert registry.run("fs_move", {"source": "notes.txt",
                                    "target": "arch/notes.txt"}).ok is True
    assert registry.run("fs_undo", {"path": "arch/notes.txt"}).ok is True
    assert confirmer.calls == [], f"完全免确认档竟然问了：{confirmer.calls}"


def test_workspace_tier_asks_for_overwrites_and_moves_but_not_for_new_files(tmp_path):
    workspace = _workspace(tmp_path)
    target = _seed(workspace)
    confirmer = _Confirmer(answer=True)
    registry = _registry(workspace, trust="workspace", confirmer=confirmer)

    assert registry.run("fs_write", {"path": "new.txt", "content": "新的\n"}).ok is True
    assert confirmer.calls == [], f"新增写不该问：{confirmer.calls}"

    assert registry.run("fs_write", {"path": "notes.txt", "content": "覆盖\n"}).ok is True
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_OVERWRITE)], confirmer.calls

    confirmer.calls.clear()
    assert registry.run("fs_edit", {"path": "notes.txt", "old_text": "覆盖",
                                    "new_text": "编辑"}).ok is True
    assert confirmer.calls == [("fs_edit", et.WRITE_KIND_OVERWRITE)], confirmer.calls

    confirmer.calls.clear()
    assert registry.run("fs_move", {"source": "notes.txt",
                                    "target": "arch/notes.txt"}).ok is True
    assert confirmer.calls == [("fs_move", et.WRITE_KIND_MOVE)], confirmer.calls


def test_confirm_tier_asks_for_every_write_including_a_new_file(tmp_path):
    workspace = _workspace(tmp_path)
    _seed(workspace)
    confirmer = _Confirmer(answer=True)
    registry = _registry(workspace, trust="confirm", confirmer=confirmer)

    assert registry.run("fs_write", {"path": "new.txt", "content": "新的\n"}).ok is True
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_CREATE)], confirmer.calls


def test_the_tier_provider_is_read_per_call_so_a_switch_takes_effect_at_once(tmp_path):
    """档位是**每次写**现读的闭包（与 `TrustConfirmBroker` 同一条口径），不是装配期快照。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    current = {"tier": "always"}

    registry = _registry(workspace, trust=lambda: current["tier"],
                         confirmer=_Confirmer(answer=False))
    assert registry.run("fs_write", {"path": "a.txt", "content": "1"}).ok is True

    current["tier"] = "confirm"
    denied = registry.run("fs_write", {"path": "b.txt", "content": "2"})
    assert denied.ok is False
    assert denied.code == "denied_by_user", denied.code
    assert not (workspace / "b.txt").exists(), "被拒的写一个字节都不许落盘"


def test_a_raising_tier_provider_is_treated_as_confirmation_required(tmp_path):
    """档位读不出来 → 最严（fail-closed），绝不因为"读崩了"而放行。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)

    def boom():
        raise RuntimeError("配置炸了")

    registry = _registry(workspace, trust=boom, confirmer=_Confirmer(answer=False))
    outcome = registry.run("fs_write", {"path": "a.txt", "content": "1"})
    assert outcome.ok is False
    assert outcome.code == "denied_by_user", outcome.code
    assert not (workspace / "a.txt").exists()


# ---------------------------------------------------------------- 4. 无确认面 → 拒绝


def test_asking_with_no_surface_refuses_and_touches_nothing(tmp_path):
    workspace = _workspace(tmp_path)
    target = _seed(workspace)
    before = target.read_bytes()
    mtime = target.stat().st_mtime_ns
    registry = _registry(workspace, trust="workspace")  # confirmer=None = 没有确认面

    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "偷偷改\n"})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert target.read_bytes() == before, "被拒的覆盖竟然改了文件"
    assert target.stat().st_mtime_ns == mtime, "被拒的覆盖竟然碰了文件"
    text = outcome.text
    assert "没有可用的确认窗口" in text, text
    assert "没有执行" in text, text
    assert "笔记" not in text and "notes.txt" not in text, f"理由里不该回显路径：{text}"


def test_the_refusal_is_denied_not_failed_in_the_broadcast(tmp_path):
    """拒绝档不是失败档：播报里两条路必须分开（同 `destructive_refusal` 的口径）。

    **已知差异**：外层 `destructive_refusal` 在注册表里、先于 `start` 判定；写授权在
    handler 里，所以拒绝之前已经先发了一条 `start`（"正在写"）。终态是 `denied`、
    文件一个字节没动，但那一行"正在写"确实早了——把判定上移进
    `ToolRegistry.run_stream` 才能完全对齐，那个文件不在本批范围里（报告 §未做到）。
    """
    workspace = _workspace(tmp_path)
    _seed(workspace)
    registry = _registry(workspace, trust="confirm")

    items = list(registry.run_stream("fs_edit", {"path": "notes.txt", "old_text": "原始",
                                                 "new_text": "改"}))
    assert _denied_phases(items) == [ap.PHASE_DENIED], [i.phase for i in items
                                                        if isinstance(i, at.ToolProgress)]
    assert items[-1].ok is False and items[-1].code == "no_surface"
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "原始内容\n"


# ---------------------------------------------------------------- 5. fs_undo 一个字不变


def test_fs_undo_is_never_gated_under_any_tier(tmp_path):
    """`fs_undo` 是**自己那次改动的回滚**：任何档位都不问、也不写记录，结果逐字节一致。"""
    results = []
    for tier in sorted(et.WRITE_TRUST_MODES):
        workspace = tmp_path / tier / "workspace"
        workspace.mkdir(parents=True)
        target = workspace / "notes.txt"
        original = "第一版\n第二行\n".encode("utf-8")
        target.write_bytes(original)
        aw.fs_write({"path": "notes.txt", "content": "第二版\n"}, workspace)

        confirmer = _Confirmer(answer=False)
        registry = _registry(workspace, trust=tier, confirmer=confirmer,
                             record_dir=tmp_path / f"rec-{tier}")
        outcome = registry.run("fs_undo", {"path": "notes.txt"})

        assert outcome.ok is True, outcome.text
        assert target.read_bytes() == original, "fs_undo 恢复的内容不一致"
        assert confirmer.calls == [], f"{tier} 档下 fs_undo 竟然问了：{confirmer.calls}"
        assert _records(tmp_path / f"rec-{tier}") == [], "fs_undo 不该写免确认记录"
        results.append(target.read_bytes())
    assert len(set(results)) == 1, "三档下 fs_undo 的结果不再是同一份"


# ---------------------------------------------------------------- 6. 免确认记录（fail-closed）


def test_the_record_is_written_before_the_write_and_carries_no_path_or_text(tmp_path):
    workspace = _workspace(tmp_path)
    record_dir = tmp_path / "cfg"
    record_dir.mkdir()
    registry = _registry(workspace, trust="always", record_dir=record_dir)

    outcome = registry.run("fs_write", {"path": "秘密.txt", "content": "机密正文"})
    assert outcome.ok is True, outcome.text

    records = _records(record_dir)
    assert len(records) == 1, records
    record = records[0]
    assert record["kind"] == "auto_write", record
    assert record["tool"] == "fs_write", record
    assert record["write_kind"] == et.WRITE_KIND_CREATE, record
    assert record["tier"] == "always", record
    assert record["path_digest"] and len(record["path_digest"]) >= 16, record
    blob = json.dumps(record, ensure_ascii=False)
    assert "秘密" not in blob and "机密正文" not in blob, f"记录里不许出现路径/正文：{blob}"
    assert isinstance(record["ts"], float), record


def test_an_unwritable_record_falls_back_to_confirming(tmp_path):
    """证明不了"这次是授权过的写"就不许免确认地写：回落确认，没人能确认就拒绝。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("我是文件，不是目录", encoding="utf-8")

    registry = _registry(workspace, trust="always", record_dir=not_a_dir)
    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "原始内容\n"


def test_an_unwritable_record_still_writes_when_a_surface_can_confirm(tmp_path):
    """回落确认之后**有人能答**：照常写（回落的是"问一句"，不是"一律拒绝"）。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("我是文件，不是目录", encoding="utf-8")
    confirmer = _Confirmer(answer=True)

    registry = _registry(workspace, trust="always", record_dir=not_a_dir,
                         confirmer=confirmer)
    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_OVERWRITE)], confirmer.calls
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "改\n"


def test_a_write_with_confirmation_is_not_recorded_as_auto(tmp_path):
    """记录只证明"没问就写了"。被确认过的那一次不是免确认，不该落成 auto_write。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    record_dir = tmp_path / "cfg"
    record_dir.mkdir()
    registry = _registry(workspace, trust="workspace", record_dir=record_dir,
                         confirmer=_Confirmer(answer=True))

    assert registry.run("fs_write", {"path": "notes.txt", "content": "改\n"}).ok is True
    assert _records(record_dir) == [], "被确认过的写不该记成免确认"


# ---------------------------------------------------------------- 7. 不双重拒绝


def test_the_outer_destructive_gate_speaks_alone(tmp_path):
    """外层 `destructive_refusal` 先拒时，内层写授权**一个字节都不许再拒一次**。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    confirmer = _Confirmer(answer=True)
    registry = _registry(workspace, trust="confirm", confirmer=confirmer,
                         destructive_confirmed=False)

    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert confirmer.calls == [], f"外层已经拒了，内层不该再问：{confirmer.calls}"
    assert "是破坏性动作" in outcome.text, outcome.text
    assert "按当前授权" not in outcome.text, f"同一个动作被拒了两次、两句不同的话：{outcome.text}"


def test_the_inner_write_gate_speaks_alone(tmp_path):
    """外层放行（装配方已建立既有条件）时，内层只拒**一次**、只说**一句**。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    registry = _registry(workspace, trust="workspace")  # destructive_confirmed 默认 True

    items = list(registry.run_stream("fs_write", {"path": "notes.txt", "content": "改\n"}))
    text = items[-1].text
    assert items[-1].ok is False
    assert items[-1].code == "no_surface"
    assert _denied_phases(items) == [ap.PHASE_DENIED]
    assert text.count("没有执行") == 1, f"同一句拒绝说了两遍：{text}"
    assert "是破坏性动作" not in text, f"外层不该在这条路上说话：{text}"


# ---------------------------------------------------------------- 8. 路径围栏的理由不被顶掉


def test_the_fence_still_speaks_for_an_out_of_workspace_path(tmp_path):
    """写授权只决定"问不问"，不接管**能不能**：工作区外的路径要由围栏如实拒（三档都一样）。"""
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    for tier in sorted(et.WRITE_TRUST_MODES):
        registry = _registry(workspace, trust=tier)
        outcome = registry.run("fs_write", {"path": str(outside), "content": "越界"})
        assert outcome.ok is False, tier
        assert outcome.code != "no_surface", (
            f"{tier} 档下围栏的理由被授权层顶掉了：{outcome.code}")
        assert "工作区" in outcome.text, outcome.text
        assert not outside.exists()


def test_an_outside_path_is_refused_before_any_confirm_card(tmp_path):
    """围栏早于授权询问：工作区外路径在**有确认面**时也不许先弹卡。

    2026-11-02 部署旅程实测：`confirm` 档写 `../escape-outside.txt` 先弹了一张
    「要让肥鱼新建 escape-outside.txt 吗？」，用户不点它、超时后工具报
    `denied_by_user`，真正的 `fs_outside_workspace` 被这张卡顶掉了。判据：三档都不弹卡
    （`confirmer.calls == []`），原因码必须是围栏那条，盘上零副作用。
    """
    workspace = _workspace(tmp_path)
    for tier in ("workspace", "confirm"):
        for existing in (False, True):
            name = f"outside-{tier}-{int(existing)}.txt"
            outside = tmp_path / name
            if existing:
                outside.write_text("旧内容\n", encoding="utf-8")
            confirmer = _Confirmer(answer=True)
            registry = _registry(workspace, trust=tier, confirmer=confirmer)
            outcome = registry.run(
                "fs_write", {"path": str(outside), "content": "越界\n"})
            assert outcome.ok is False, (tier, existing)
            assert outcome.code == "fs_outside_workspace", (
                tier, existing, outcome.code)
            assert confirmer.calls == [], (
                f"{tier} 档（目标{'已存在' if existing else '不存在'}）弹了确认卡："
                f"{confirmer.calls}")
            if existing:
                assert outside.read_text(encoding="utf-8") == "旧内容\n", (tier, existing)
            else:
                assert not outside.exists(), (tier, existing)


# ---------------------------------------------------------------- 9. 既有键与默认值不变


def test_no_existing_key_default_or_vocabulary_changed(tmp_path):
    """既有键与默认值一个字都没动；新增的只有写授权这一个键（2026-10-31 改写）。

    原文最后两条是::

        assert config_mod._AUTHORIZATION_KEYS == frozenset({"chat_agent_exec_trust_mode"}), (
            "新增授权键必须先过 docs/SETTINGS-CHANGE-GATES.md，本批不许偷偷加")
        assert not hasattr(cfg, "chat_agent_write_trust_mode")
        assert "chat_agent_write_trust_mode" not in cfg.data

    开档批次正是来加这个键的（出厂默认 `always`、进 `_AUTHORIZATION_RULES`、进 reload
    白名单、设置页唯一三态入口），所以两条"不许有"变成"必须有且默认是 always"。原有的
    **三条不许动**的断言（写开关默认、执行档位默认、执行的档位闭集）一条没改。
    """
    from pet import config as config_mod

    cfg = Config(base=tmp_path / "cfg")
    assert cfg.get("chat_agent_write_enabled") is True, "写开关的出厂默认不许动"
    assert cfg.get("chat_agent_exec_trust_mode") == "confirm"
    assert config_mod.EXEC_TRUST_MODES == frozenset({"confirm", "always"})
    # 授权键集合 = 四个，且每个都出自同一张规则表（键名与清洗器/缺省值不许分开维护）
    assert config_mod._AUTHORIZATION_KEYS == frozenset(
        {"chat_agent_exec_trust_mode", "chat_agent_write_trust_mode",
         "assistant_harness_approval", "assistant_harness_exec_tier"})
    assert set(config_mod._AUTHORIZATION_RULES) == set(config_mod._AUTHORIZATION_KEYS)
    # 新增的那一个：出厂默认 always（= 引入写授权之前的行为），脏值落最严 confirm
    assert cfg.get("chat_agent_write_trust_mode") == "always"
    assert config_mod.WRITE_TRUST_MODES == frozenset({"confirm", "workspace", "always"})
    assert config_mod._clean_write_trust_mode("yes") == "confirm"
    # 两个键的 cleaner 不许串用：workspace 在执行的闭集里不存在，套错会读成 confirm
    assert config_mod._clean_authorization("chat_agent_write_trust_mode", "workspace") == (
        "workspace")
    assert config_mod._clean_authorization("chat_agent_exec_trust_mode", "workspace") == (
        "confirm")


# ---------------------------------------------------------------- 10. 设置页说的是真的


def test_the_settings_page_quotes_the_effective_write_tier(tmp_path):
    """写文件那一行必须说出**当前**档位对写文件意味着什么（不许只说"能撤销"）。"""
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pet.assistant.settings import AssistantSettingsDrawer

    app = QApplication.instance() or QApplication([])
    page = AssistantSettingsDrawer(Config(base=tmp_path / "cfg"))
    try:
        # B3：`chat_agent_write_enabled` 那一行整行删除（§2.5 #21），"当前档位意味着什么"
        # 由分段按钮自己的 tooltip / 可访问描述说（同一个 `write_tier_copy` 出处）。
        picker = page.rows["chat_agent_write_trust_mode"]
        for tier, button in picker.buttons().items():
            assert et.write_tier_copy(tier) in button.accessibleDescription(), tier
        assert picker.value() == et.DEFAULT_WRITE_TRUST
        assert et.write_tier_copy(et.DEFAULT_WRITE_TRUST) in (
            picker.buttons()[et.DEFAULT_WRITE_TRUST].toolTip())
    finally:
        page.deleteLater()
        app.processEvents()


def test_the_per_write_classification_does_not_run_the_full_fence(tmp_path, monkeypatch):
    """授权判定只问"目标在不在"：**不许**把围栏那四道检查再跑一遍（那是写自己的正事）。

    结构性守卫而不是时间阈值：本机实测围栏解析约 0.8 ms，每次写先跑一遍等于把写放大
    一半。时间数字在报告里，这里钉的是"根本没调用"。
    """
    workspace = _workspace(tmp_path)
    _seed(workspace)
    calls: list = []
    real = aw.resolve_workspace_path

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(aw, "resolve_workspace_path", spy)
    authorizer = aw.WriteAuthorizer(trust=et.WRITE_TRUST_ALWAYS)
    for args in ({"path": "notes.txt", "content": "x"},
                 {"path": "brand-new.txt", "content": "x"}):
        kind, target = aw.write_kind_and_target("fs_write", args, workspace)
        authorizer.check("fs_write", kind, target=target)
    assert calls == [], f"授权判定跑了围栏解析：{calls}"


def test_a_write_authorization_check_has_a_coarse_upper_bound(tmp_path):
    """再给一条很松的**时间**上界（只防有人往里塞磁盘/网络 I/O，不当性能基准用）。

    真数字见报告 §性能分析：本机实测 `write_kind_and_target + check` 约 90–160 µs，
    其中大头是文件系统的一次 `exists()`。这里留 30 倍余量给 CI 慢 runner。
    """
    workspace = _workspace(tmp_path)
    _seed(workspace)
    authorizer = aw.WriteAuthorizer(trust=et.WRITE_TRUST_ALWAYS)
    args = {"path": "notes.txt", "content": "x"}
    loops = 200
    kind, target = aw.write_kind_and_target("fs_write", args, workspace)
    authorizer.check("fs_write", kind, target=target)
    started = time.perf_counter()
    for _ in range(loops):
        kind, target = aw.write_kind_and_target("fs_write", args, workspace)
        authorizer.check("fs_write", kind, target=target)
    elapsed_us = (time.perf_counter() - started) / loops * 1e6
    assert elapsed_us < 5000, f"一次授权判定 {elapsed_us:.2f} µs（含 I/O？）"
