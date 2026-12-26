# -*- coding: utf-8 -*-
"""外部工具超时：合法区间只有一处定义，越界值不许透传给引擎，也不许静默消失。

现场（2026-12-01）：设置页允许 0.001–86400 秒并原样写盘，引擎只认 100..=120000 毫秒
（`crates/pet-tools/src/mcp/config.rs` 的 `MCP_MIN_TIMEOUT_MS..=MCP_MAX_TIMEOUT_MS`），
越界的那一台被**整台**判为不可用——工具表里没有它的任何工具，屏幕上却没有一句话。

五条判据：

1. **一处定义**：区间只有 `mcp_settings.TIMEOUT_RANGE_MS` 一份，设置页的输入区间与写盘前
   的校验都读它（页上不再有第二份字面量）。
2. **越界不写盘**：下界/上界照写，越界两侧当场拒绝并给出带区间的理由，盘上文件一个字节不变。
3. **旧盘不静默**：已经越界的旧值读回时给一句看得见的话（哪一台、现在多少、合法区间），
   并允许一键回到默认；**读的时候不改用户数据**。
4. **合法值照旧**：写进盘、进得了交给引擎的那份声明（真引擎那条可跳过，理由写在用例里）。
5. **引擎说"不可用"要说出来**：行上带引擎自己给的那句原因，不另造判据。

2026-12-02 复议补了三条（§6–§8），缺口都在"判据对而路径不通"那一侧：

6. **旧值上直接改**：盘上越界/形状不对时，用户键入合法值、步进、失焦走**同一条**提交语义
   （编辑过就校验并写盘——合法则写、不合法则拒并给理由；没编辑就什么都不做）。改前"先看
   盘上是否越界就早退"把这条编辑路径整条堵死，而行内提示还写着"改成区间内的值"。
7. **形状与引擎逐字对齐**：引擎用 `Value::as_u64()` 取期限，浮点（`100.75`、`120000.0`）
   与存在的 `null` 都过不去，Python 因此不截断、不静默丢弃，也不四舍五入键入的秒数
   （`0.0999`、`120.0004`），`inf` 给可读拒绝而不是 `OverflowError`。
8. **跨语言四点守卫**：固定那一份 `pet-harness.exe`（用例里算出并打印 sha256）对
   `99 / 100 / 120000 / 120001` 的实际回答与 `TIMEOUT_RANGE_MS` 对照——两侧同时漂移才会
   全绿的那种测试不算守卫。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import mcp_settings  # noqa: E402

app = QApplication.instance() or QApplication([])


def _record(server_id: str = "fix", **limits) -> dict:
    record = {
        "serverId": server_id,
        "label": server_id.upper(),
        "enabled": True,
        "transport": {"kind": "stdio", "command": ["python", "-m", "some_server"]},
    }
    if limits:
        record["limits"] = dict(limits)
    return record


def _store(tmp_path) -> mcp_settings.McpSettings:
    return mcp_settings.McpSettings(tmp_path / "mcp.json")


def _legacy(tmp_path, timeout_ms) -> mcp_settings.McpSettings:
    """手写一份「旧盘上已经越界」的清单：不经过 `upsert`（那会当场拒掉）。"""
    document = {
        "version": mcp_settings.STORE_VERSION,
        "servers": [_record("fix", timeoutMs=timeout_ms)],
    }
    (tmp_path / "mcp.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return mcp_settings.McpSettings(tmp_path / "mcp.json")


# =========================================================== 1. 一处定义
def test_the_legal_range_is_one_constant_that_matches_the_engine():
    """区间只有一份：`(100, 120_000)` 毫秒，与引擎那张表同一对数。"""
    assert mcp_settings.TIMEOUT_RANGE_MS == (100, 120_000)
    assert mcp_settings.timeout_range_text() == "0.1–120 秒"
    low, high = mcp_settings.TIMEOUT_RANGE_MS
    assert mcp_settings.seconds_text(low) == "0.1"
    assert mcp_settings.seconds_text(high) == "120"
    assert low <= mcp_settings.DEFAULT_TIMEOUT_MS <= high, "默认值必须落在区间里"


def test_the_settings_row_takes_its_range_from_that_one_constant(tmp_path):
    """设置页的输入区间读同一个常量——页上不再有 0.001 / 86400 这样的第二份字面量。"""
    from pet.assistant import settings_sections

    timing = _timing(tmp_path)
    low, high = mcp_settings.TIMEOUT_RANGE_MS
    assert timing.timeout.minimum() == low / 1000, timing.timeout.minimum()
    assert timing.timeout.maximum() == high / 1000, timing.timeout.maximum()

    source = Path(settings_sections.__file__).read_text(encoding="utf-8")
    for stale in ("0.001", "86400"):
        assert stale not in source, f"设置页还留着旧区间的字面量 {stale!r}"


# =========================================================== 2. 写盘校验
def test_both_bounds_are_written_verbatim(tmp_path):
    low, high = mcp_settings.TIMEOUT_RANGE_MS
    for ms in (low, high):
        store = _store(tmp_path)
        assert store.upsert(_record("fix", timeoutMs=ms)) is None
        assert store.server("fix")["limits"]["timeoutMs"] == ms


def test_a_value_outside_the_range_is_refused_and_the_file_is_not_rewritten(tmp_path):
    """越界值不许写进去再让引擎静默丢掉：当场拒绝，盘上那一份一个字节都不变。"""
    store = _store(tmp_path)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    before = store.store_path.read_bytes()
    for bad in (99, 120_001, 300_000, 0, -1):
        reason = store.upsert(_record("fix", timeoutMs=bad))
        assert reason and "0.1–120 秒" in reason, (bad, reason)
        assert "整台" in reason and "引擎" in reason, reason
        assert store.server("fix")["limits"]["timeoutMs"] == 10_000, bad
        assert store.store_path.read_bytes() == before, bad


def test_a_non_numeric_timeout_is_refused_instead_of_being_dropped(tmp_path):
    """非数字的 `limits.timeoutMs` 也不许"静默当成没写"：说一句，且不落盘。"""
    store = _store(tmp_path)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    before = store.store_path.read_bytes()
    for bad in ("ten", "10秒", "300"):
        reason = store.upsert(_record("fix", timeoutMs=bad))
        assert reason and "0.1–120 秒" in reason, (bad, reason)
        assert store.server("fix")["limits"]["timeoutMs"] == 10_000, bad
        assert store.store_path.read_bytes() == before, bad


def test_a_missing_timeout_is_still_allowed_to_mean_the_default():
    """没写 `timeoutMs` 是"用默认"，不是坏输入：这条既有口径不许被上面的校验顺手收走。"""
    normalized, reason = mcp_settings.normalize_record(_record("fix"))
    assert reason == "" and "limits" not in normalized, (normalized, reason)


def test_the_page_input_is_parsed_once_for_digits_and_empty_and_junk():
    """设置页那一格的三类坏输入各有确定的一句话（非数字 / 空值 / 越界）。"""
    assert mcp_settings.timeout_ms_from_text("12.5") == (12_500, "")

    for empty in ("", "   "):
        ms, reason = mcp_settings.timeout_ms_from_text(empty)
        assert ms is None and "空" in reason, (empty, reason)

    for junk in ("abc", "1a2", "--3"):
        ms, reason = mcp_settings.timeout_ms_from_text(junk)
        assert ms is None and "数字" in reason, (junk, reason)

    for bad in ("0.05", "300", "120.001"):
        ms, reason = mcp_settings.timeout_ms_from_text(bad)
        assert ms is None and "0.1–120 秒" in reason, (bad, reason)


# =========================================================== 3. 旧盘
def test_an_old_out_of_range_value_is_named_on_read_and_left_alone(tmp_path):
    """旧盘上的 300 秒：读回时有一句看得见的话，用户数据**不被改写**。"""
    store = _legacy(tmp_path, 300_000)
    before = store.store_path.read_bytes()

    notice = mcp_settings.timeout_notice(store.server("fix"))
    assert "FIX" in notice and "fix" in notice, notice                 # 哪一台
    assert "300 秒" in notice, notice                                   # 现在多少
    assert "0.1–120 秒" in notice and "100–120000" in notice, notice    # 合法区间

    # 读一遍（含交出去的那份声明）之后，盘上还是原样
    assert store.declaration()["servers"][0]["limits"]["timeoutMs"] == 300_000
    assert store.rows(probe=lambda declaration: {"servers": []})
    assert store.store_path.read_bytes() == before


def test_a_legal_value_has_no_notice(tmp_path):
    store = _store(tmp_path)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    assert mcp_settings.timeout_notice(store.server("fix")) == ""
    assert mcp_settings.timeout_notice({}) == ""


def test_the_notice_is_readable_for_a_non_numeric_legacy_value(tmp_path):
    """`limits.timeoutMs` 写成字符串的旧盘同样要点名（不能只说"有问题"）。"""
    store = _legacy(tmp_path, "300 秒")
    notice = mcp_settings.timeout_notice(store.server("fix"))
    assert "FIX" in notice and "0.1–120 秒" in notice, notice


# =========================================================== 4. 合法值照旧
def test_a_legal_value_reaches_the_declaration_the_engine_reads(tmp_path):
    store = _store(tmp_path)
    assert store.upsert(_record("fix", timeoutMs=20_250)) is None
    assert store.declaration()["servers"][0]["limits"]["timeoutMs"] == 20_250


def test_a_legal_value_is_accepted_by_a_real_engine(tmp_path, monkeypatch):
    """真引擎那一条：合法值递过去，引擎不说它越界。

    跳过理由：要有本机的 `pet-harness` 构建产物（`locate_pet_harness()` 找到的那一份）与
    Rust 侧的夹具脚本。缺任一样就跳过——声明的那条用例已经守住"值原样递出去"。
    """
    from pet.harness_client import locate

    fixture = (
        Path(__file__).resolve().parent.parent
        / ".." / "dsh-pet-4.5" / "worktrees" / "harness-4.5"
        / "crates" / "pet-tools" / "tests" / "fixtures" / "mcp_stdio_server.py"
    )
    if not fixture.is_file():
        pytest.skip(f"夹具不在 {fixture}")
    monkeypatch.delenv(locate.ENV_BIN, raising=False)
    try:
        locate.locate_pet_harness()
    except locate.HarnessBinaryMissing:
        pytest.skip("这台机器上没有 pet-harness 构建产物")

    state = tmp_path / "state"
    state.mkdir()
    record = _record("fix", timeoutMs=mcp_settings.TIMEOUT_RANGE_MS[0])
    record["transport"] = {
        "kind": "stdio",
        "command": [sys.executable, str(fixture), "--state", str(state)],
    }
    payload = mcp_settings.default_probe({"servers": [record]})
    problems = json.dumps(payload.get("problems") or [], ensure_ascii=False)
    assert "outside" not in problems, problems
    assert payload["servers"], payload


# =========================================================== 5. 引擎说"不可用"
def test_a_row_says_why_the_engine_rejected_the_declaration(tmp_path):
    """引擎把整台判掉时，行上带它自己给的那句话——不是"没连上"，也不另造判据。"""
    store = _legacy(tmp_path, 300_000)
    said = "`limits.timeoutMs` 300000 is outside 100..=120000"

    def probe(declaration):
        return {"servers": [], "problems": [f"servers[0]: {said}"], "toolNames": [], "ok": True}

    row = store.rows(probe=probe)[0]
    assert row["enabled"] is True
    assert said in row["reasonText"], row["reasonText"]
    assert said in row["reasonDetail"], row["reasonDetail"]
    assert "工具" in row["reasonText"], row["reasonText"]
    assert row["reasonText"] != "这一次没有它的状态：还没连上，或者它没有回答"


def test_a_problem_is_not_pinned_on_the_wrong_server(tmp_path):
    """`problems` 的下标按**发过去的那一份**对回 serverId；有状态的行用它自己的原因。

    声明级问题（不带 `servers[<下标>]:` 前缀的）谁都不许认领——猜一个归属比不显示更糟。
    """
    store = _store(tmp_path)
    store.upsert(_record("good", timeoutMs=10_000))
    store.upsert(_record("bad", timeoutMs=10_000))
    said = "`transport.command` must not be empty"

    def probe(declaration):
        return {
            "servers": [{"serverId": "good", "status": "ready", "toolCount": 2}],
            "problems": ["`mcp.whatever` is not a field", "servers[1]: " + said],
        }

    rows = {row["serverId"]: row for row in store.rows(probe=probe)}
    assert said not in rows["good"]["reasonText"], rows["good"]["reasonText"]
    assert "mcp.whatever" not in rows["good"]["reasonText"]
    assert rows["good"]["toolCount"] == 2
    assert said in rows["bad"]["reasonText"], rows["bad"]["reasonText"]


# =========================================================== 页面（真控件）
def _timing(tmp_path, store=None):
    """只要那一行控件：`ToolTimingSettings` 是这一格的宿主，设置页只是把它挂上去。"""
    from pet.assistant.settings_sections import ToolTimingSettings

    page = mcp_settings.McpPage(store if store is not None else _store(tmp_path))
    timing = ToolTimingSettings(page)
    timing.rows()
    return timing


def _store_of(timing) -> mcp_settings.McpSettings:
    from pet.assistant.settings_sections import mcp_settings_of

    return mcp_settings_of(timing.mcp)


def _type(spin, text: str) -> None:
    """照用户键入那样塞原文：`setText` 不发射 `textEdited`，而产品正是靠它留住"用户到底打了
    什么"——数字框在失焦/回车时会把越界文本静默换回旧值。"""
    spin.lineEdit().setText(text)
    spin.lineEdit().textEdited.emit(text)


def test_typing_a_value_outside_the_range_is_refused_in_the_open_and_nothing_is_written(tmp_path):
    timing = _timing(tmp_path)
    store = _store_of(timing)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    timing.refresh()
    before = store.store_path.read_bytes()

    for typed in ("300", "0.05", "99999"):
        _type(timing.timeout, f"{typed} 秒")
        timing.timeout.editingFinished.emit()
        assert timing.note.isHidden() is False, typed
        said = timing.note.text()
        assert "0.1–120 秒" in said and "整台" in said, (typed, said)
        assert store.server("fix")["limits"]["timeoutMs"] == 10_000, typed
        assert store.store_path.read_bytes() == before, typed
        assert timing.timeout.text() == "10 秒", (typed, timing.timeout.text())


def test_junk_and_an_empty_box_are_refused_in_the_open(tmp_path):
    timing = _timing(tmp_path)
    store = _store_of(timing)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    timing.refresh()
    before = store.store_path.read_bytes()

    _type(timing.timeout, "abc 秒")
    timing.timeout.editingFinished.emit()
    assert "数字" in timing.note.text(), timing.note.text()

    _type(timing.timeout, " 秒")
    timing.timeout.editingFinished.emit()
    assert "空" in timing.note.text(), timing.note.text()

    assert store.server("fix")["limits"]["timeoutMs"] == 10_000
    assert store.store_path.read_bytes() == before


def test_the_number_box_lets_the_user_finish_typing_an_out_of_range_value(tmp_path):
    """真按键：越界的那一串要留得住。

    `QDoubleSpinBox` 默认会把超上界的键入**在第三个键上吃掉**（打 300 留下 30），失焦时又把
    越界文本静默换回旧值——两种都把"用户打了什么"抹平，于是没有任何话可说。
    """
    from PySide6.QtTest import QTest

    timing = _timing(tmp_path)
    store = _store_of(timing)
    assert store.upsert(_record("fix", timeoutMs=10_000)) is None
    timing.refresh()

    spin = timing.timeout
    spin.setFocus()
    spin.selectAll()
    QTest.keyClicks(spin.lineEdit(), "300")
    app.processEvents()
    assert spin.cleanText() == "300", spin.cleanText()

    spin.editingFinished.emit()
    assert "0.1–120 秒" in timing.note.text(), timing.note.text()
    assert store.server("fix")["limits"]["timeoutMs"] == 10_000


def test_an_old_out_of_range_value_is_shown_with_a_one_click_way_back(tmp_path):
    store = _legacy(tmp_path, 300_000)
    timing = _timing(tmp_path, store=store)
    before = store.store_path.read_bytes()

    assert timing.note.isHidden() is False, "旧盘越界值必须有一句看得见的话"
    said = timing.note.text()
    assert "FIX" in said and "300 秒" in said and "0.1–120 秒" in said, said
    assert timing.reset_button.isHidden() is False, "要有一步能回到默认"
    assert timing.timeout.cleanText() == "300", timing.timeout.cleanText()
    assert timing.timeout.value() == timing.timeout.maximum(), "步进键从边界起步，不从 0.1 起"
    assert store.store_path.read_bytes() == before, "读回来不许改用户数据"

    # 没键入就提交（点一下再点走）：这一趟没有"用户的改动"，一个字节都不许动
    timing.timeout.editingFinished.emit()
    assert store.store_path.read_bytes() == before
    assert timing.note.isHidden() is False, "话还在"

    timing.reset_button.click()
    assert store.server("fix")["limits"]["timeoutMs"] == mcp_settings.DEFAULT_TIMEOUT_MS
    assert timing.note.isHidden() is True, timing.note.text()
    assert timing.reset_button.isHidden() is True
    assert timing.timeout.text() == "10 秒", timing.timeout.text()


def test_the_notice_and_the_reset_button_sit_on_the_row_the_user_reads(tmp_path):
    """提示挂在那一行里（不是悬空的 QLabel）：旧的 `self.note` 谁都没放进布局，等于没有。"""
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.config import Config

    drawer = AssistantSettingsDrawer(Config(base=tmp_path / "cfg"))
    row = drawer._rows_by_key["assistant_mcp_timeout"]
    assert row.isAncestorOf(drawer.timing.note), "提示必须挂在「外部工具超时」那一行里"
    assert row.isAncestorOf(drawer.timing.reset_button), "回到默认那一步也必须挂在这一行里"


# =========================================================== 6. 旧值上直接改（真实键盘）
#
# 现场反例（2026-12-02 复议）：旧盘 300000 毫秒时，用真键盘键入合法的 12 秒并回车，盘上
# 仍是 300000，而行内提示写着"改成区间内的值，或者写回默认"——提示与行为互相矛盾。
# 成因不是校验太严，而是**值流有两条**：先看 `stored` 是否越界就早退，再另算 spinbox 的值，
# 于是"用户这一次真的编辑了"这件事在越界旧值上永远走不出去。


def _drawer(tmp_path):
    """真的设置抽屉：真控件树、真写盘，只有配置目录是临时的。"""
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.config import Config

    drawer = AssistantSettingsDrawer(Config(base=tmp_path / "cfg"))
    drawer.show()
    app.processEvents()
    return drawer


def _seed_disk(drawer, timeout_ms, *, command=None) -> Path:
    """把一份「旧盘」写进抽屉真正读的那个文件（不经过 `upsert`：它现在会拒）。"""
    path = _store_of(drawer.timing).store_path
    path.parent.mkdir(parents=True, exist_ok=True)
    record = _record("fix", timeoutMs=timeout_ms)
    if command is not None:
        record["transport"] = {"kind": "stdio", "command": command}
    document = {"version": mcp_settings.STORE_VERSION, "servers": [record]}
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    drawer.timing.refresh()
    app.processEvents()
    return path


def _keys(spin, text: str, *, commit: bool = True) -> None:
    """真键盘事件：选中整格 → 逐键输入 → 回车（`QTest` 发的是真的按键事件）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    spin.setFocus()
    spin.selectAll()
    app.processEvents()
    QTest.keyClicks(spin.lineEdit(), text)
    app.processEvents()
    if commit:
        QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Return)
        app.processEvents()


def _stored_timeout(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))["servers"][0]["limits"]["timeoutMs"]


def test_typing_a_legal_value_over_an_old_out_of_range_one_is_written(tmp_path):
    """旧盘 300000 → 真键盘键入 12 秒 + 回车 → 盘上是 12000（不是"只能重置"）。"""
    drawer = _drawer(tmp_path)
    path = _seed_disk(drawer, 300_000)
    timing = drawer.timing
    assert timing.note.isHidden() is False, "旧值越界要先有一句话"
    before = path.read_bytes()

    _keys(timing.timeout, "12")

    assert path.read_bytes() != before, "这一次用户真的改了值，盘上必须变"
    assert _stored_timeout(path) == 12_000
    assert '"timeoutMs": 12000' in path.read_text(encoding="utf-8"), "盘上的字节要是整数毫秒"
    assert mcp_settings.timeout_notice(mcp_settings.McpSettings(path).server("fix")) == ""
    assert timing.note.isHidden() is True, timing.note.text()
    assert timing.reset_button.isHidden() is True
    assert timing.timeout.text() == "12 秒", timing.timeout.text()


def test_typing_an_out_of_range_value_over_an_old_out_of_range_one_is_refused(tmp_path):
    """旧值越界时，用户这一次打进去的越界值同样拒写：理由要给，原文件字节不动。"""
    drawer = _drawer(tmp_path)
    path = _seed_disk(drawer, 300_000)
    before = path.read_bytes()

    _keys(drawer.timing.timeout, "300")

    assert path.read_bytes() == before, "越界值一个字节都不许写"
    said = drawer.timing.note.text()
    assert "0.1–120 秒" in said and "整台" in said, said
    assert drawer.timing.timeout.text() == "300 秒", "格子要退回盘上的真值，不夹成 120 冒充"


def test_stepping_the_box_commits_through_the_same_way(tmp_path):
    """步进（上下键）也是"这一次的编辑"：同一条校验、同一条写盘口。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    drawer = _drawer(tmp_path)
    path = _seed_disk(drawer, 10_000)
    spin = drawer.timing.timeout
    assert spin.text() == "10 秒", spin.text()

    spin.setFocus()
    spin.selectAll()
    app.processEvents()
    QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Up)
    app.processEvents()
    assert spin.text() == "11 秒", spin.text()
    QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Return)
    app.processEvents()

    assert _stored_timeout(path) == 11_000, "步进过的值必须走同一条提交语义写进去"


def test_no_edit_at_all_still_writes_nothing(tmp_path):
    """没编辑就提交：什么都不做（提示也照旧留着），这是唯一允许"不写"的情形。"""
    drawer = _drawer(tmp_path)
    path = _seed_disk(drawer, 300_000)
    before = path.read_bytes()

    drawer.timing.timeout.editingFinished.emit()
    app.processEvents()

    assert path.read_bytes() == before
    assert drawer.timing.note.isHidden() is False, "旧值的那句话还在"


# =========================================================== 7. 旧盘的形状（浮点 / null / inf）
#
# 引擎（`H/crates/pet-tools/src/mcp/config.rs` 的 `parse_limits`）用 `Value::as_u64()` 取期限：
# `100.75`、`120000.0`（JSON 浮点）与存在的 `null` 都过不去，整台服务器被判掉。Python 侧
# 因此**不许截断**：同一份输入要在写盘前被拒，并且说清是哪一台、现在是什么值。


def test_a_fractional_millisecond_on_disk_is_refused_instead_of_truncated(tmp_path):
    """旧盘 `100.75`：不截成 100、不静默，拒绝并点名（哪一台、现在多少）。"""
    store = _legacy(tmp_path, 100.75)
    before = store.store_path.read_bytes()
    record = store.server("fix")

    notice = mcp_settings.timeout_notice(record)
    assert "FIX" in notice and "100.75" in notice, notice
    assert "整数毫秒" in notice, notice

    reason = store.upsert(record)
    assert reason and "100.75" in reason and "FIX" in reason, reason
    assert store.store_path.read_bytes() == before, "被拒的那一份一个字节都不许改"


def test_a_float_that_looks_whole_is_still_refused(tmp_path):
    """`120000.0` 的值是整数，但 JSON 类型是浮点：引擎照拒，Python 不再替它"修好"。"""
    store = _legacy(tmp_path, 120_000.0)
    before = store.store_path.read_bytes()
    record = store.server("fix")

    notice = mcp_settings.timeout_notice(record)
    assert "120000.0" in notice and "整数毫秒" in notice, notice

    reason = store.upsert(record)
    assert reason and "120000.0" in reason, reason
    assert store.store_path.read_bytes() == before


def test_a_null_timeout_means_the_same_thing_on_both_sides(tmp_path):
    """`null` 只有一个意思：键在且是 null 就是形状不对（引擎照拒），键不在才是"用默认"。"""
    store = _legacy(tmp_path, None)
    before = store.store_path.read_bytes()
    record = store.server("fix")

    notice = mcp_settings.timeout_notice(record)
    assert "FIX" in notice and "null" in notice, notice
    reason = store.upsert(record)
    assert reason and "null" in reason, reason
    assert store.store_path.read_bytes() == before, "null 不许被静默丢掉"

    normalized, reason = mcp_settings.normalize_record(_record("fix"))
    assert reason == "" and "limits" not in normalized, (normalized, reason)


def test_an_infinite_or_nan_second_count_is_refused_without_raising():
    """`inf` / `nan`：可读的拒绝，不是 `OverflowError` / `ValueError` 崩在 parser 里。"""
    for body in ("inf", "-inf", "Infinity", "nan"):
        ms, reason = mcp_settings.timeout_ms_from_text(body)
        assert ms is None, (body, ms)
        assert "数字" in reason, (body, reason)


def test_a_sub_millisecond_input_is_refused_instead_of_being_rounded():
    """`0.0999` / `120.0004`：不许先四舍五入成 100 / 120000 再判为合法。"""
    assert mcp_settings.timeout_ms_from_text("0.1") == (100, "")
    for body in ("0.0999", "120.0004", "0.10075"):
        ms, reason = mcp_settings.timeout_ms_from_text(body)
        assert ms is None, (body, ms)
        assert "毫秒" in reason, (body, reason)


# =========================================================== 8. 跨语言四点守卫（真引擎）
#
# 判据不是"Python 跟自己的数字比"，而是同一个二进制对 99 / 100 / 120000 / 120001 的实际
# 回答，并与 `mcp_settings.TIMEOUT_RANGE_MS` 对照：Rust 侧放宽下限或上界两向漂移都必须红。

_HARNESS_BIN = Path(
    "D:/dsh-pet-4.5/worktrees/harness-4.5/target/release/pet-harness.exe")
_HARNESS_FIXTURE = Path(
    "D:/dsh-pet-4.5/worktrees/harness-4.5/crates/pet-tools/tests/fixtures/mcp_stdio_server.py")


def _pinned_engine():
    """本机固定那一份引擎 + 它的 sha256（写进报告的"用的是哪一份"）。"""
    if not _HARNESS_BIN.is_file():
        pytest.skip(f"本机没有固定二进制 {_HARNESS_BIN}：跨语言守卫这一条要有它才谈得上")
    if not _HARNESS_FIXTURE.is_file():
        pytest.skip(f"夹具不在 {_HARNESS_FIXTURE}")
    digest = hashlib.sha256(_HARNESS_BIN.read_bytes()).hexdigest()
    assert len(digest) == 64
    return _HARNESS_BIN, digest


def _pinned_probe(monkeypatch, declaration: dict) -> dict:
    from pet.harness_client import locate

    binary, _digest = _pinned_engine()
    monkeypatch.setenv(locate.ENV_BIN, str(binary))
    return mcp_settings.default_probe(declaration)


def _engine_record(state: Path, **limits) -> dict:
    record = _record("fix", **limits)
    record["transport"] = {
        "kind": "stdio",
        "command": [sys.executable, str(_HARNESS_FIXTURE), "--state", str(state)],
    }
    return record


def test_the_engine_and_this_module_agree_on_all_four_timeout_points(tmp_path, monkeypatch):
    """99 拒 / 100 收 / 120000 收 / 120001 拒：两侧对同一批数字说同一句话。"""
    binary, digest = _pinned_engine()
    print(f"\n跨语言四点守卫用的引擎：{binary}\nsha256={digest}")
    low, high = mcp_settings.TIMEOUT_RANGE_MS
    state = tmp_path / "state"
    state.mkdir()

    for ms, accepted in ((low - 1, False), (low, True), (high, True), (high + 1, False)):
        payload = _pinned_probe(
            monkeypatch, {"servers": [_engine_record(state, timeoutMs=ms)]})
        problems = [str(item) for item in payload.get("problems") or ()]
        if accepted:
            assert problems == [], (ms, problems)
            assert [row.get("serverId") for row in payload["servers"]] == ["fix"], (ms, payload)
        else:
            assert payload["servers"] == [], (ms, payload)
            assert problems, (ms, payload)
            outside = re.search(r"outside (\d+)\.\.=(\d+)", problems[0])
            assert outside, problems
            assert (int(outside.group(1)), int(outside.group(2))) == (low, high), (
                "引擎自己的区间与 TIMEOUT_RANGE_MS 漂开了", problems)
        assert (mcp_settings.timeout_problem(ms) == "") is accepted, ms


def test_the_real_engine_accepts_the_value_the_page_just_wrote(tmp_path, monkeypatch):
    """缺口一的收口：页上键入 12 秒写进盘的那一份，引擎真的读得进去。"""
    drawer = _drawer(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    path = _seed_disk(
        drawer, 300_000,
        command=[sys.executable, str(_HARNESS_FIXTURE), "--state", str(state)])
    _pinned_engine()

    _keys(drawer.timing.timeout, "12")
    assert _stored_timeout(path) == 12_000

    store = mcp_settings.McpSettings(path)
    payload = _pinned_probe(monkeypatch, store.declaration())
    problems = [str(item) for item in payload.get("problems") or ()]
    assert problems == [], problems
    assert [row.get("serverId") for row in payload["servers"]] == ["fix"], payload


def test_the_engine_rejects_every_shape_this_module_refuses(tmp_path, monkeypatch):
    """`100.75` / `120000.0` / `null`：引擎说整毫秒，Python 也拒同一批输入。"""
    state = tmp_path / "state"
    state.mkdir()
    _pinned_engine()

    for value in (100.75, 120_000.0, None):
        payload = _pinned_probe(
            monkeypatch, {"servers": [_engine_record(state, timeoutMs=value)]})
        problems = [str(item) for item in payload.get("problems") or ()]
        assert payload["servers"] == [], (value, payload)
        assert any("whole number of milliseconds" in item for item in problems), (value, problems)
        assert mcp_settings.timeout_problem(value), value


def test_typing_the_same_number_repairs_a_float_on_disk(tmp_path):
    """盘上 `120000.0`、提示说"改成区间内的值就会写进去"：键入 120 秒要真写（改成整数）。

    数值相等不等于形状相同：`120000.0` 与 `120000` 在 JSON 里是两个类型，引擎只收后者。
    """
    drawer = _drawer(tmp_path)
    path = _seed_disk(drawer, 120_000.0)
    assert drawer.timing.note.isHidden() is False, "旧盘的浮点要先有一句话"

    _keys(drawer.timing.timeout, "120")

    assert _stored_timeout(path) == 120_000
    assert '"timeoutMs": 120000' in path.read_text(encoding="utf-8"), "写回去的要是整数毫秒"
    assert drawer.timing.note.isHidden() is True, drawer.timing.note.text()
