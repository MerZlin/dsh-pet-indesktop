# -*- coding: utf-8 -*-
"""D2.3「DSH 联动连不上」静默失效修复的回归测试（2026-11）。

链路上有 6 道门（装进真正加载的 profile → dsh 装配插件 → 钩子有效 → 事件落进
``%APPDATA%/dsh-pet-bridge`` → 桌宠读盘 → 桌宠判 DSH 在线），任一门关掉症状都一样：
**桌宠不动、界面上零提示**。本文件逐条钉住四个成因的修复：

- A1 端口探活不再是单点否决：近 N 秒有活写入（``_BRIDGE_WRITE_FRESH_S``）也算在线。
  ``dsh --profile headless`` 的 patch 明写「mounts no Host, HTTP server, Web
  runtime」，CLI/headless 用户从来没有任何候选端口在线——旧判据下他们的每条记录
  都被静默丢弃。同时**不许**因此掩盖真死写者（``_maybe_probe_dead_writers`` 的
  pid 探活照旧收口）。
- A5 陈旧桥文件不再骗过「桥没装」诊断：判据从"目录里有没有 ``dsh*.jsonl``"变成
  "近 N 秒有写入，或文件里真有 ``bridge/diagnostic``"；已见过写入的写者文件被钉在
  候选集里（旧实现按 mtime 取前 64，长时间静默的活写者会被挤出扫描集合）。
- A6 读侧异常进日志：读 tail、语义层解析、**桥目录扫描**三处 ``log.debug`` 改成
  每代次一次的 ``log.warning``（INFO 级日志里可见，同类失败按次汇总，不刷屏）。
- A3'/'A2 未覆盖 profile 与三种静默判据变成用户可见状态（每代次一次）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet import agent_link, harness_launcher
from pet.agent_link import AgentLinkManager, DshMonitor
from pet.config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 夹具给"陈旧文件"的年龄：远大于新鲜窗口（也满足"十分钟前"那条口径）。
_STALE_S = 600


def _qapp():
    return QApplication.instance() or QApplication([])


def _monitor(tmp_path, monkeypatch, *, port_online=False, process_running=False,
             stub_backfill=True):
    """构造指向临时桥目录的 DshMonitor（worker 不真起，手动驱动 ``_poll``/``_probe_online``）。

    端口与进程两条判据都钉死：它们是 OS 边界，测试里必须自己说了算——本机真跑着
    桌面端时 ``desktop_process_running()`` 恒真，离线分支根本进不去。
    """
    _qapp()
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(harness_launcher, "is_running", lambda port=None: port_online)
    monkeypatch.setattr(harness_launcher, "desktop_process_running", lambda: process_running)
    mon = DshMonitor("dsh", config_dir)
    mon.events_dir.mkdir(parents=True, exist_ok=True)
    # 扫描节流关掉（scan_interval=0 是产品合法取值）：白盒用例要的是"这一拍就重新
    # 枚举"，不该赌目录 mtime 的更新时序。
    mon._tailer.scan_interval = 0.0
    if stub_backfill:
        mon._tailer._initial_backfill_done = True   # 跳过回填防护，立即读已写入内容
    return mon


def _write(bridge: Path, name: str, *records: dict) -> Path:
    path = bridge / name
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def _age(path: Path, seconds: float) -> None:
    """把文件 mtime 改成 `seconds` 秒之前（模拟"很久没写过的陈旧文件"）。"""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _break_scandir(monkeypatch, directory: Path) -> None:
    """只让 ``directory`` 的枚举失败，其余 ``os.scandir`` 调用照常（真实故障形态）。

    实机 d5g 探针里的形态就是这个：``DirGlobTailer._scan`` 走到 ``os.scandir`` 时
    抛 ``PermissionError``（拒绝访问 / 枚举期被删），而目录本身 ``is_dir()`` 与
    ``stat()`` 都成功——所以不能靠"目录不存在"那条早退分支覆盖。按路径收窄是为了
    不让同一进程里其它枚举（``_bridge_evidence`` 的 glob、写者探活）跟着一起失败，
    否则测的就不是"扫描这一处坏了"。
    """
    real_scandir = os.scandir

    def boom(path=".", *args, **kwargs):
        if Path(path) == Path(directory):
            raise PermissionError(5, "拒绝访问（测试注入）")
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", boom)


# ---------------------------------------------------------------------------
# A1：端口探活降级为参考信号，近 N 秒活写入也算在线
# ---------------------------------------------------------------------------
class TestFreshWriteKeepsMonitorOnline:
    def test_fresh_bridge_write_keeps_monitor_online_without_any_port(self, tmp_path, monkeypatch):
        """有近 N 秒的活写入 + 所有端口不可达 + 无进程 → 仍判在线，记录进收敛器。

        这是 headless/CLI 用户的第一现场：``dsh --profile headless`` 不起任何 HTTP
        server，候选端口 3080/38080/19387 一个都不通，进程名也不是桌面端——旧判据
        判离线后 ``_on_parsed_record`` 整条 return，桌宠永远不动、界面上零提示。
        """
        mon = _monitor(tmp_path, monkeypatch)
        states = []
        mon.dsh_state_changed.connect(lambda from_state, to_state, source="", gen=None: states.append(to_state))
        try:
            _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working", "inst": "boot-a"})
            mon._probe_online()
            assert mon._online is True, "近 N 秒有活写入时必须判在线（端口不是唯一判据）"

            mon._poll()
            assert mon._converger.current_state.value == "working", "记录必须真的进收敛器"
            assert states, "在线基线之后必须有一次收敛输出"
            assert mon._offline_drop_logged is False, "在线时不许走「离线丢弃」那条诊断"
        finally:
            mon.stop()

    def test_stale_bridge_write_goes_offline_without_any_port(self, tmp_path, monkeypatch):
        """文件 mtime 十分钟前 + 端口全 miss → 仍判离线（"陈旧文件不许冒充活写者"）。

        新鲜度窗口必须收得回来：写者真死了（或被卸载后留下的历史文件），桌宠
        不能永远按"在线"跑。
        """
        mon = _monitor(tmp_path, monkeypatch)
        states = []
        mon.dsh_state_changed.connect(lambda from_state, to_state, source="", gen=None: states.append(to_state))
        try:
            path = _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working"})
            _age(path, _STALE_S)

            mon._probe_online()

            assert mon._online is False, "十分钟前的写入不能算在线"
            assert states == ["offline"], states
        finally:
            mon.stop()

    def test_going_stale_after_being_online_flips_back_offline(self, tmp_path, monkeypatch):
        """在线 → 长时间静默 → 收回离线：恢复路径不能把在线判成永久状态。"""
        mon = _monitor(tmp_path, monkeypatch)
        try:
            path = _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working"})
            mon._probe_online()
            assert mon._online is True

            _age(path, _STALE_S)
            mon._probe_online()
            assert mon._online is False, "写者静默超过新鲜窗口后必须收回离线"

            # 再写一次：新鲜度立刻把它拉回在线（不需要等任何重启）
            _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "idle"})
            mon._probe_online()
            assert mon._online is True
        finally:
            mon.stop()

    @pytest.mark.parametrize("env_value", [None, "12345", "not-a-port"])
    def test_dsh_port_env_does_not_change_the_verdict(self, tmp_path, monkeypatch, env_value):
        """外部 ``DSH_PORT`` 取值变化不影响结论（它只是候选端口之一，不是判据）。

        探活一旦被外部环境变量左右，用户看到的就是"我设了端口还是不动/我改了端口
        就坏了"这类无法自证的差异。
        """
        if env_value is None:
            monkeypatch.delenv("DSH_PORT", raising=False)
        else:
            monkeypatch.setenv("DSH_PORT", env_value)
        mon = _monitor(tmp_path, monkeypatch)
        try:
            fresh = _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working"})
            mon._probe_online()
            assert mon._online is True, f"DSH_PORT={env_value!r} 时新鲜写入仍应判在线"
            _ = fresh

            _age(fresh, _STALE_S)
            mon._probe_online()
            assert mon._online is False, f"DSH_PORT={env_value!r} 时陈旧写入仍应判离线"
        finally:
            mon.stop()

    def test_dead_writer_liveness_probe_still_retires_a_dead_writer(self, tmp_path, monkeypatch):
        """新鲜写入判在线**不削弱**既有兜底：pid 探活判死的写者照样被回收。

        活写者持续写盘会让整个监视器保持在线（新鲜度判据），此时另一个写者进程
        已经死掉——它的忙态必须由 ``_maybe_probe_dead_writers`` 收回，否则桌宠
        "永远忙"。
        """
        mon = _monitor(tmp_path, monkeypatch)
        retired = []
        mon.dsh_scope_retired.connect(lambda owner, gen: retired.append(owner))
        limit = mon._DEAD_WRITER_PROBE_LIMIT
        cadence = mon._DEAD_WRITER_PROBE_EVERY_N_POLLS
        monkeypatch.setattr(agent_link, "_bridge_writer_alive",
                            lambda pid: True if pid == 111 else False)
        try:
            _write(mon.events_dir, "dsh-111.jsonl",
                   {"event": "AgentStatus", "state": "working", "inst": "boot-alive"})
            _write(mon.events_dir, "dsh-222.jsonl",
                   {"event": "AgentStatus", "state": "working", "inst": "boot-dead"})
            mon._probe_online()
            assert mon._online is True, "两个新鲜写者都算活写入 → 在线"
            mon._poll()
            assert len(mon._converger.owners_needing_liveness()) == 2
            _ = limit

            mon._dead_probe_tick = 0
            for _ in range(cadence):
                mon._poll()

            assert any("boot-dead" in owner for owner in retired), f"死写者必须被回收：{retired}"
            assert not any("boot-alive" in owner for owner in retired), "活写者不许被连带回收"
            alive_owners = {o for o in mon._owner_files if "boot-alive" in o}
            assert alive_owners, "活写者的探活映射必须保留（否则后续探不到它）"
        finally:
            mon.stop()


# ---------------------------------------------------------------------------
# A5：陈旧文件不再骗过「桥没装」诊断
# ---------------------------------------------------------------------------
class TestStaleFilesDontFoolTheBridgeDiagnosis:
    def _trouble_spy(self, mon):
        seen = []
        mon.bridge_trouble.connect(lambda agent, kind, gen: seen.append(kind))
        return seen

    def test_only_stale_legacy_files_still_report_bridge_absent(self, tmp_path, monkeypatch, caplog):
        """目录里只有旧的 ``dsh.jsonl`` + 旧 ``dsh-pet-control-*.jsonl`` → 仍报「桥没装」。

        旧判据只是 ``any(glob("dsh*.jsonl"))``：本机实测 ``dsh.jsonl``（旧单文件
        时代）与 ``dsh-pet-control-17936.jsonl``（旧 mux 控制队列）都匹配，于是
        "桥没装"的警告永远不触发，用户装没装都看不出来。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        trouble = self._trouble_spy(mon)
        try:
            legacy = _write(mon.events_dir, "dsh.jsonl", {"event": "turn/start", "sessionId": "s1"})
            control = _write(mon.events_dir, "dsh-pet-control-17936.jsonl", {"event": "queued"})
            _age(legacy, _STALE_S)
            _age(control, _STALE_S)

            with caplog.at_level("WARNING"):
                mon._probe_online()
                hits = [r for r in caplog.records if "桥" in r.getMessage()]

            assert mon._bridge_missing is True, "陈旧文件不构成「插件已加载」的证据"
            assert len(hits) == 1, f"必须报一次「桥没装」：{[r.getMessage() for r in hits]}"
            assert trouble == ["absent"], f"用户可见状态必须同步产出：{trouble}"
        finally:
            mon.stop()

    def test_fresh_file_of_any_kind_stops_the_absent_verdict_at_once(self, tmp_path, monkeypatch, caplog):
        """放入新文件（新鲜 mtime）→ 立即停止报警（下一拍就翻，不等 30s 复查节流）。"""
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        trouble = self._trouble_spy(mon)
        try:
            legacy = _write(mon.events_dir, "dsh.jsonl", {"event": "turn/start", "sessionId": "s1"})
            _age(legacy, _STALE_S)
            with caplog.at_level("WARNING"):
                mon._probe_online()
                assert mon._bridge_missing is True
                before = [r for r in caplog.records if "桥" in r.getMessage()]
                assert len(before) == 1

                _write(mon.events_dir, "dsh-7777.jsonl", {"event": "bridge/diagnostic"})
                mon._probe_online()
                after = [r for r in caplog.records if "桥" in r.getMessage()]

            assert mon._bridge_missing is False, "新写入的文件就是「插件真的写了」的证据"
            assert len(after) == len(before), "有证据之后不许再报「桥没装」"
            assert trouble == ["absent"], "同代次只报一次用户可见提示"
        finally:
            mon.stop()

    def test_diagnostic_record_counts_as_evidence_even_when_old(self, tmp_path, monkeypatch, caplog):
        """``bridge/diagnostic`` 是插件 ``apply()`` 写的：文件旧也仍证明插件被加载过。

        判据不能只看新鲜度——DSH 开了一夜没干活时，桥文件同样"旧"。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        try:
            diag = _write(mon.events_dir, "dsh-5150.jsonl", {"event": "bridge/diagnostic"})
            _age(diag, _STALE_S)

            with caplog.at_level("WARNING"):
                mon._probe_online()
                hits = [r for r in caplog.records if "桥" in r.getMessage()]

            assert mon._bridge_missing is False, "有 bridge/diagnostic 就是有证据"
            assert hits == [], [r.getMessage() for r in hits]
        finally:
            mon.stop()

    def test_scan_candidates_pins_a_quiet_writer_that_already_wrote(self, tmp_path, monkeypatch):
        """本代次已见过写入的写者文件被钉在候选集里（不被 mtime 前 64 挤出）。

        实机场景（2026-09-29 同型）：桥目录积了上百个陈旧文件，一个还活着的写者
        静默一会儿（比如在等审批），它的文件 mtime 就掉出"前 64"，从此桌宠一条
        事件都读不到它——活写者被文件数量淹没。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True, stub_backfill=False)
        try:
            max_files = mon._tailer.max_files
            # 先铺满"陈旧但不死"的文件（生产里就是历史上百个 dsh-*.jsonl）
            for index in range(max_files + 2):
                _write(mon.events_dir, f"dsh-{1000 + index}.jsonl",
                       {"event": "AgentStatus", "state": "idle"})
            mon._poll()                     # 全部发现 + 回填（不产生行，也就不钉）

            quiet = _write(mon.events_dir, "dsh-9001.jsonl",
                           {"event": "AgentStatus", "state": "working"})
            mon._poll()                     # 发现 + 回填
            _write(mon.events_dir, "dsh-9001.jsonl", {"event": "AgentStatus", "state": "idle"})
            mon._poll()                     # 这一拍读到它的新行 → 记为"本代次见过写入"
            assert mon._converger.current_state.value == "idle"

            # 写者随后静默（在等审批）：mtime 老化，掉出"最近 64 个"的窗口
            _age(quiet, _STALE_S)
            chosen = {p.name for p in mon._tailer._scan_candidates()}
            assert len(chosen) > max_files, "钉住的写者文件必须挤进候选集（允许超 max_files）"
            assert quiet.name in chosen, f"静默但活着的写者被挤出了扫描集合：{sorted(chosen)[:5]}…"

            # 它再写一条：因为 tailer 还在，这一条必须读得到（旧实现里 tailer 已被删，
            # 重新发现时会回填到末尾，这条 live 记录就丢了）
            _write(mon.events_dir, "dsh-9001.jsonl", {"event": "AgentStatus", "state": "working"})
            mon._poll()
            assert mon._converger.current_state.value == "working", "静默写者恢复写盘后必须仍能读到"
        finally:
            mon.stop()


# ---------------------------------------------------------------------------
# A6：读侧异常进日志（INFO 级可见、每代次一次、不刷屏）
# ---------------------------------------------------------------------------
class _RaisingTailer:
    """必抛异常的 tailer stub（模拟读侧真实故障：句柄/权限/编码/并发重命名）。"""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc or RuntimeError("tail 读失败（测试注入）")
        self.calls = 0

    def read_new_lines_with_cursors(self):
        self.calls += 1
        raise self.exc

    def take_confirmed_dead(self):
        return set()


class TestReadFailuresAreVisible:
    def test_read_failure_logs_one_warning_at_info_level(self, tmp_path, monkeypatch, caplog):
        """注入必抛异常的 tailer stub → INFO 级出现 warning，且只出现一次。

        旧实现是 ``log.debug``，而 ``pet/app.py::_setup_logging`` 配的是 INFO——
        读侧怎么坏都不可观测，这与"桌宠不动、零提示"是同一件事。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        mon._tailer = _RaisingTailer()
        try:
            with caplog.at_level("INFO"):
                for _ in range(5):
                    mon._poll()
                records = [r for r in caplog.records if r.levelname == "WARNING" and "读取" in r.getMessage()]

            assert len(records) == 1, f"读失败必须报一次 warning（实际 {len(records)}）：{[r.getMessage() for r in caplog.records]}"
            assert mon._tailer.calls == 5, "读失败不许中断后续节拍（探活/存活探活仍要跑）"
        finally:
            mon.stop()

    def test_unified_event_parse_failure_logs_one_warning(self, tmp_path, monkeypatch, caplog):
        """语义层解析失败同样要进日志（旧实现也是 ``log.debug``）。"""
        mon = _monitor(tmp_path, monkeypatch, port_online=True)

        def boom(*_a, **_kw):
            raise ValueError("语义层解析失败（测试注入）")

        monkeypatch.setattr(agent_link, "normalize_event", boom)
        try:
            with caplog.at_level("INFO"):
                mon._probe_online()
                _write(mon.events_dir, "dsh-4242.jsonl", {"event": "tool/call", "tool": "bash"})
                mon._poll()
                _write(mon.events_dir, "dsh-4242.jsonl", {"event": "tool/call", "tool": "bash"})
                mon._poll()
                records = [r for r in caplog.records if "解析失败" in r.getMessage()]

            assert len(records) == 1, f"解析失败只报一次（实际 {len(records)}）：{[r.getMessage() for r in caplog.records]}"
            assert records[0].levelname == "WARNING"
        finally:
            mon.stop()

    def test_read_failure_warning_is_rearmed_per_generation(self, tmp_path, monkeypatch, caplog):
        """每代次重新武装：关开联动之后新代次的失败仍要报一次。"""
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        mon._tailer = _RaisingTailer()
        try:
            with caplog.at_level("INFO"):
                mon._poll()
                mon._poll()
                first = [r for r in caplog.records if "读取" in r.getMessage()]
                mon._reset_diagnostic_flags()
                mon._poll()
                second = [r for r in caplog.records if "读取" in r.getMessage()]

            assert len(first) == 1
            assert len(second) == 2, "新代次的第一条失败必须再报一次"
        finally:
            mon.stop()


class TestDirectoryScanFailuresAreVisible:
    """``DirGlobTailer._scan`` 的枚举失败也走同一可见诊断（A6 的第三处）。

    实机 d5g 证据：目录扫描异常原先只有 ``log.debug("桥目录扫描异常")``，而生产
    日志是 INFO 级 ⇒ 桥目录枚举坏掉时（拒绝访问、枚举期目录被删）用户看到的是
    「联动开着、桌宠一条都不动」，日志里一个字都没有——与读 tail 失败、语义层
    解析失败是同一种静默，而修复前只有那两处接进了 ``_note_read_error``。
    """

    def test_scan_failure_logs_one_warning_with_stack_at_info_level(
            self, tmp_path, monkeypatch, caplog):
        """枚举每拍都失败 → INFO 级出现一条带栈的 WARNING，且只出现一次。"""
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        try:
            _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "idle"})
            _break_scandir(monkeypatch, mon.events_dir)
            with caplog.at_level("INFO"):
                for _ in range(5):
                    mon._poll()
                records = [r for r in caplog.records
                           if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]

            assert len(records) == 1, (
                "目录扫描失败必须报一次可见告警（实际 "
                f"{len(records)}）：{[r.getMessage() for r in caplog.records]}")
            assert records[0].exc_info is not None, "这条告警必须带栈（exc_info）"
            assert records[0].exc_info[0] is PermissionError
            assert records[0].exc_info[2] is not None, "带栈 = 真有 traceback，不是只报一行字"
        finally:
            mon.stop()

    def test_scan_failure_warning_is_rearmed_per_generation(self, tmp_path, monkeypatch, caplog):
        """每代次重新武装：关开联动之后新代次的扫描失败仍要报一次。"""
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        try:
            _break_scandir(monkeypatch, mon.events_dir)
            with caplog.at_level("INFO"):
                mon._poll()
                mon._poll()
                first = [r for r in caplog.records
                         if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]
                mon._reset_diagnostic_flags()
                mon._poll()
                second = [r for r in caplog.records
                          if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]

            assert len(first) == 1, f"两拍持续失败只许报一次（实际 {len(first)}）"
            assert len(second) == 2, "新代次的第一条扫描失败必须再报一次"
        finally:
            mon.stop()

    def test_one_failure_kind_does_not_swallow_another_kinds_first_warning(
            self, tmp_path, monkeypatch, caplog):
        """告警计数按故障类别分开：读失败先报过，扫描失败的"首次"仍必须出现。

        共用同一个计数器时，另一类持续故障会把新一类的首次告警吃掉（计数落在既不是
        1、也不是汇总倍数的位置），于是新出现的故障形态永远不进日志——与"只有
        ``log.debug``"是同一种静默，只是更难发现。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        try:
            _break_scandir(monkeypatch, mon.events_dir)
            with caplog.at_level("INFO"):
                try:
                    raise RuntimeError("读失败（测试注入）")
                except RuntimeError as exc:
                    # 生产里这条也发生在 ``except`` 块内（``_poll`` 的读侧失败）
                    mon._note_read_error("桥目录读取失败", exc)
                mon._poll()
                scan = [r for r in caplog.records
                        if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]

            assert len(scan) == 1, (
                "另一类失败先报过，不能把扫描失败的首次告警吃掉（实际 "
                f"{len(scan)}）：{[r.getMessage() for r in caplog.records]}")
        finally:
            mon.stop()

    def test_scan_failure_without_a_reporter_still_reports_once(self, tmp_path, monkeypatch, caplog):
        """没人接这个异常时也不许回到静默：``DirGlobTailer`` 自己按一次告警兜底。

        生产里接的是 ``DshMonitor._note_read_error``，但兜底分支存在的理由就是
        "以后有人直接 new 一个 tailer"——一旦兜底退回 ``log.debug``，这条静默失效
        就会从另一个入口重新长出来。
        """
        directory = tmp_path / "bridge"
        directory.mkdir()
        tailer = agent_link.DirGlobTailer(directory, scan_interval=0.0)
        _break_scandir(monkeypatch, directory)
        with caplog.at_level("INFO"):
            for _ in range(3):
                assert tailer.read_new_lines_with_cursors() == []
            records = [r for r in caplog.records
                       if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]

        assert len(records) == 1, f"兜底也必须可见且只报一次（实际 {len(records)}）"
        assert records[0].exc_info is not None

    def test_scan_failure_does_not_stop_reading_known_files(self, tmp_path, monkeypatch, caplog):
        """扫描失败不中断其余 poll：已建立 tailer 的文件照旧读到新行。

        ``_scan`` 失败只意味着"本轮不发现新文件"，绝不能把整条读取链一起打掉——
        目录枚举坏了但文件本身还能读，是一条真实存在的形态（枚举权限 vs 文件权限）。
        """
        mon = _monitor(tmp_path, monkeypatch, port_online=True)
        try:
            _write(mon.events_dir, "dsh-4242.jsonl",
                   {"event": "AgentStatus", "state": "working", "inst": "boot-a"})
            mon._probe_online()
            mon._poll()
            assert mon._converger.current_state.value == "working", "首拍必须读到已写入的记录"

            _break_scandir(monkeypatch, mon.events_dir)
            with caplog.at_level("INFO"):
                _write(mon.events_dir, "dsh-4242.jsonl",
                       {"event": "AgentStatus", "state": "idle", "inst": "boot-a"})
                mon._poll()

            assert mon._converger.current_state.value == "idle", (
                "扫描失败的那一拍里，已建立 tailer 的文件仍必须被读到")
            hits = [r for r in caplog.records
                    if r.levelname == "WARNING" and "桥目录扫描" in r.getMessage()]
            assert len(hits) == 1, "扫描失败本身仍要留一条可见告警"
        finally:
            mon.stop()


# ---------------------------------------------------------------------------
# 用户可见状态（A2/A3'）：信号 → 气泡，文案走 _dialogue 预设面
# ---------------------------------------------------------------------------
class _DummyWin:
    cats = {"acts": ["写代码"], "idles": ["待机呼吸"]}
    _bubble_busy_until = 0.0
    _alert_current = None
    _alert_queue: list = []
    _sticky_bubble_active = False

    def __init__(self) -> None:
        self.bubbles: list[str] = []

    def isVisible(self):
        return True

    def mark_activity(self):
        pass

    def _switch(self, name):
        pass

    def request_link_anim(self, name):
        pass

    def request_link_idle(self):
        pass

    def show_bubble(self, text, duration_ms=3000, **_kw):
        self.bubbles.append(str(text))

    def show_alert(self, text, *, alert_id="", **_kw):
        return str(alert_id)

    def resolve_alert(self, alert_id):
        pass

    def hide_bubble(self):
        pass

    def _pick(self, lst):
        return lst[0]


def _rig(tmp_path, monkeypatch, *, port_online=False):
    """真 manager（真 DshMonitor，worker 不启动、手动驱动）+ 假窗口。"""
    _qapp()
    monkeypatch.setattr(harness_launcher, "is_running", lambda port=None: port_online)
    monkeypatch.setattr(harness_launcher, "desktop_process_running", lambda: False)
    win = _DummyWin()
    cfg = Config(base=tmp_path / "cfg")
    cfg.save()
    mgr = AgentLinkManager(win, cfg, min_interval=0.0, clock=lambda: 1000.0)
    mon = mgr.monitors["dsh"]
    mon._running = True
    mon.events_dir.mkdir(parents=True, exist_ok=True)
    mon._tailer.scan_interval = 0.0
    mon._tailer._initial_backfill_done = True
    return mgr, mon, win


class TestBridgeTroubleBecomesVisible:
    def test_bridge_absent_becomes_one_bubble_per_generation(self, tmp_path, monkeypatch):
        """桥没装：一次用户可见提示（带目录），同代次只报一次。"""
        mgr, mon, win = _rig(tmp_path, monkeypatch, port_online=True)
        try:
            seen = []
            mon.bridge_trouble.connect(lambda agent, kind, gen: seen.append(kind))
            mon._probe_online()
            mon._probe_online()

            assert seen == ["absent"], f"每代次只报一次：{seen}"
            assert len(win.bubbles) == 1, f"必须有一条用户可见提示：{win.bubbles}"
            text = win.bubbles[0]
            assert "桥" in text and str(mon.events_dir) in text, text
        finally:
            mgr.shutdown()

    def test_bridge_no_events_becomes_a_bubble_after_the_grace_window(self, tmp_path, monkeypatch):
        """桥有证据、在线，但这一代次一条记录都没读到 → 观察窗过后提示一次。"""
        mgr, mon, win = _rig(tmp_path, monkeypatch, port_online=True)
        try:
            _write(mon.events_dir, "dsh-5150.jsonl", {"event": "bridge/diagnostic"})
            seen = []
            mon.bridge_trouble.connect(lambda agent, kind, gen: seen.append(kind))

            mon._probe_online()
            assert seen == [], "观察窗内不许报（刚开联动的正常状态）"

            mon._generation_started_at -= (agent_link._NO_EVENTS_GRACE_S + 5.0)
            mon._probe_online()
            mon._probe_online()

            assert seen == ["no_events"], f"每代次只报一次：{seen}"
            assert len(win.bubbles) == 1 and "事件" in win.bubbles[0], win.bubbles
        finally:
            mgr.shutdown()

    def test_offline_dropped_records_become_a_bubble(self, tmp_path, monkeypatch):
        """判离线却仍有记录（既无端口也无近期写入）：log 与用户可见提示都要有。"""
        mgr, mon, win = _rig(tmp_path, monkeypatch, port_online=False)
        try:
            seen = []
            mon.bridge_trouble.connect(lambda agent, kind, gen: seen.append(kind))
            path = _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working"})
            mon._poll()                       # 回填/建 tailer
            mon._probe_online()               # 新鲜写入 → 在线
            assert mon._online is True

            _age(path, _STALE_S)
            mon._probe_online()               # 既无端口/进程、也无近期写入 → 离线
            assert mon._online is False
            _write(mon.events_dir, "dsh-4242.jsonl", {"event": "AgentStatus", "state": "working"})
            _age(path, _STALE_S)
            mon._poll()
            mon._poll()

            assert "offline_dropped" in seen, f"丢弃必须变成可见状态：{seen}"
            assert seen.count("offline_dropped") == 1, f"每代次只报一次：{seen}"
            assert any("DSH_PORT" in text for text in win.bubbles), win.bubbles
        finally:
            mgr.shutdown()


class TestUnregisteredProfileIsVisible:
    def test_unregistered_profile_yields_a_visible_hint_and_no_install(self, tmp_path, monkeypatch):
        """profile 存在但没登记 → 用户可见提示（带 profile 名），**且绝不替用户安装**。

        自检的不变量是"只刷新已登记的副本，绝不新建安装"（安装需要用户同意）。
        旧实现这条分支只 ``log.info``：用户装了/换了 profile 之后「联动开着、桌宠
        不动」，日志里没有一句人话。
        """
        mgr, mon, win = _rig(tmp_path, monkeypatch, port_online=True)
        home = tmp_path / "dsh-home"
        profile = home / "profiles" / "desktop"
        profile.mkdir(parents=True)
        manifest = profile / "package.json"
        manifest.write_text(json.dumps({"name": "dsh-desktop"}), encoding="utf-8")
        plugin = REPO_ROOT / "integrations" / "dsh-pet-bridge"
        assert (plugin / "package.json").is_file(), "夹具不成立：随包插件目录缺失"
        monkeypatch.setattr(agent_link, "DSH_PROFILE_HOME", home)
        monkeypatch.setattr(DshMonitor, "bundled_plugin_dir", classmethod(lambda cls: plugin))
        try:
            mon._bridge_selfcheck_worker()

            assert any("desktop" in text for text in win.bubbles), f"提示必须带 profile 名：{win.bubbles}"
            assert "装" in win.bubbles[0], win.bubbles[0]
            # 不变量：自检绝不替用户安装
            assert not (profile / "node_modules").exists(), "自检不许替用户安装副本"
            pkg = json.loads(manifest.read_text(encoding="utf-8"))
            assert agent_link.DSH_PLUGIN_NAME not in (pkg.get("dependencies") or {})
        finally:
            mgr.shutdown()

    def test_registered_profile_makes_no_hint(self, tmp_path, monkeypatch):
        """profile 里登记过 → 不许报"未覆盖"（自检照旧只刷新它，不提示未覆盖）。"""
        mgr, mon, win = _rig(tmp_path, monkeypatch, port_online=True)
        home = tmp_path / "dsh-home"
        profile = home / "profiles" / "web"
        profile.mkdir(parents=True)
        manifest = profile / "package.json"
        manifest.write_text(json.dumps({
            "name": "dsh-web",
            "dependencies": {agent_link.DSH_PLUGIN_NAME: "*"},
            "dsh": {"profile": {"bundles": [agent_link.DSH_PLUGIN_NAME]}},
        }), encoding="utf-8")
        plugin = REPO_ROOT / "integrations" / "dsh-pet-bridge"
        monkeypatch.setattr(agent_link, "DSH_PROFILE_HOME", home)
        monkeypatch.setattr(DshMonitor, "bundled_plugin_dir", classmethod(lambda cls: plugin))
        try:
            mon._bridge_selfcheck_worker()
            unregistered = [text for text in win.bubbles if "profile" in text or "覆盖" in text]
            assert unregistered == [], f"登记过的 profile 不许报未覆盖：{win.bubbles}"
            # 登记过但它自己的副本没刷过 → 自检按既有口径刷新它（不变量的另一半）
            assert (profile / "node_modules" / "@dsh-pet" / "bridge").is_dir(), \
                "登记过的 profile 必须仍被刷新（不许因为可见化改动而停手）"
        finally:
            mgr.shutdown()
