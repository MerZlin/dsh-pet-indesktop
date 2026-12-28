"""Phase 3A（可视化素材分组编辑器）、Phase 3B（stdio MCP Server）与 Watt Toolkit 加速推荐回归。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

from petcore.cli import main as cli_main
from petcore.config import Config
from petcore.contracts.content import AnimationSpec
from petcore.contracts.enums import AnimatType, GraphType
from petcore.ctl.mcp_server import (
    SERVER_NAME,
    PetcoreMcpServer,
    build_resource_definitions,
    build_tool_definitions,
)
from petcore.engine import animation_groups as ag
from petcore.engine.animation_policy import AnimationPolicy, policy_from_values
from petcore.engine.catalog import GraphCatalog
from petcore.storage.animation_groups import store_for
from petcore.ui.external_links import WATT_TOOLKIT_URL
from petcore.ui.menu_model import MenuModel
from petcore.ui.settings.anim_groups_editor import ITEM_ROLE, AnimationGroupsEditorDialog
from petcore.ui.settings.base import page_search_texts
from petcore.ui.settings.manual_content import AI_PROMPT_TEMPLATE, FAQ_SECTIONS
from petcore.ui.settings.pack_download import PackRow, PackTarget
from petcore.ui.settings.page_about import AboutPage
from petcore.ui.settings.page_dlc import DlcPage
from petcore.ui.settings.page_mods import ModsPage
from petcore.ui.settings.pages_core import GeneralPage, MenuPage
from tests.test_petcore_settings import _host


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _spec(
    name: str,
    graph: GraphType = GraphType.DEFAULT,
    *,
    locate: str = "ground",
    event_group: str = "",
) -> AnimationSpec:
    return AnimationSpec(
        name=name,
        graph=graph,
        animat=AnimatType.SINGLE,
        locate=locate,
        event_group=event_group,
    )


def _sample_catalog() -> GraphCatalog:
    specs: list[AnimationSpec] = [
        _spec("默认待机", GraphType.IDEL),
        _spec("走路", GraphType.MOVE, locate="ground"),
        _spec("吃泡面", GraphType.DEFAULT),
        _spec("吃西瓜", GraphType.DEFAULT),
        _spec("吃蛋糕", GraphType.DEFAULT),
        _spec("吃苹果", GraphType.DEFAULT),
        _spec("摸鱼-发呆", GraphType.DEFAULT),
        _spec("摸鱼-看手机", GraphType.DEFAULT),
        _spec("被禁用动作", GraphType.DEFAULT),
        _spec("余额不足", GraphType.EVENT, event_group="balance"),
    ]
    return GraphCatalog(specs)


def _rpc(server: PetcoreMcpServer, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    msg: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    resp = server.handle_message(msg)
    assert resp is not None
    return resp


# ================================================================ Phase 3A


def test_animation_groups_editor_crud_preview_save_and_blocked_policy(qapp, tmp_path: Path) -> None:
    catalog = _sample_catalog()
    policy = policy_from_values(blocked=["被禁用动作"])
    saved_events: list[str] = []

    dlg = AnimationGroupsEditorDialog(
        root=tmp_path,
        character_id="shenshen",
        character_display="沉沉",
        catalog=catalog,
        policy=policy,
    )
    dlg.saved.connect(saved_events.append)
    try:
        assert dlg.is_dirty() is False
        assert dlg._current_category_id() == "random"

        # 禁用动作不会出现在编辑器可见清单或实时预览中
        assert "被禁用动作" not in dlg._all_visible_names

        # 新建自定义分组、移入动作、改名、设置别名、置顶收藏
        gid = dlg.add_group("干饭时刻")
        assert dlg.move_animation_to_group("吃泡面", gid) is True
        assert dlg.move_animation_to_group("吃西瓜", gid) is True
        assert dlg.rename_group(gid, "干饭时间") is True
        dlg.set_animation_alias("吃泡面", "嗦泡面")
        pin_id = dlg.add_pinned_group("常用收藏", ["吃泡面", "走路"])
        assert pin_id
        assert dlg.is_dirty() is True

        # 实时预览必须立即反映置顶分组、自定义子分组与显示别名
        resolved = ag.resolve_animation_menu(catalog, policy, dlg.current_plan())
        assert resolved.sections[0].kind == "pinned"
        assert resolved.sections[0].label == "常用收藏"
        assert resolved.sections[0].entries[0].label == "嗦泡面"
        random_sec = next(sec for sec in resolved.sections if sec.id == "random")
        assert any(
            isinstance(e, ag.ResolvedSubgroupEntry) and e.label == "干饭时间"
            for e in random_sec.entries
        )

        # 保存到磁盘（animation-groups.json）并清除 dirty
        assert dlg.save_changes() is True
        assert dlg.is_dirty() is False
        assert saved_events == ["shenshen"]
        persisted = store_for(tmp_path).plan_for("shenshen")
        assert persisted is not None
        assert persisted["aliases"]["吃泡面"] == "嗦泡面"

        # 删除分组把动作退回未分组而不删原动画
        assert dlg.delete_group(gid) is True
        assert dlg.remove_pinned_group(pin_id) is True
        assert dlg.is_dirty() is True
    finally:
        dlg.close()
        dlg.deleteLater()


def test_animation_groups_editor_seed_prefix_drag_invariants_and_responsive(qapp, tmp_path: Path) -> None:
    catalog = _sample_catalog()
    dlg = AnimationGroupsEditorDialog(
        root=tmp_path,
        character_id="shenshen",
        character_display="沉沉",
        catalog=catalog,
        policy=AnimationPolicy(),
    )
    try:
        # 一键按前缀生成自定义分组
        count = dlg.seed_groups_from_prefix()
        assert count >= 1

        # 模拟非法拖放：把一个 group 塞到另一个节点下、把一个 anim 丢到顶层
        tree = dlg.group_tree
        stray_group = QTreeWidgetItem(["误嵌套组", ""])
        stray_group.setData(0, ITEM_ROLE, {"kind": "group", "id": "nested", "label": "误嵌套组"})
        tree.topLevelItem(0).addChild(stray_group)

        stray_anim = QTreeWidgetItem(["走路", "动画"])
        stray_anim.setData(0, ITEM_ROLE, {"kind": "anim", "name": "走路"})
        tree.insertTopLevelItem(0, stray_anim)

        tree.normalize_tree()
        top_kinds = [
            (tree.topLevelItem(i).data(0, ITEM_ROLE) or {}).get("kind")
            for i in range(tree.topLevelItemCount())
        ]
        assert "anim" not in top_kinds
        assert top_kinds[-1] == "unassigned"
        assert any(
            (tree.topLevelItem(i).data(0, ITEM_ROLE) or {}).get("id") == "nested"
            for i in range(tree.topLevelItemCount())
        )

        # 响应式方向切换
        dlg.show()
        dlg.resize(680, 520)
        qapp.processEvents()
        assert dlg.splitter.orientation() == Qt.Orientation.Vertical
        dlg.resize(960, 620)
        qapp.processEvents()
        assert dlg.splitter.orientation() == Qt.Orientation.Horizontal
    finally:
        dlg.close()
        dlg.deleteLater()


def test_menu_page_opens_non_modal_editor_and_refreshes_on_save(qapp, tmp_path: Path) -> None:
    cfg = Config(tmp_path)
    cfg.set("character", "shenshen")
    catalog = _sample_catalog()
    win = SimpleNamespace(character_id="shenshen", catalog=catalog)
    host = SimpleNamespace(
        root=tmp_path,
        config=cfg,
        menu_model=MenuModel(),
        window=win,
        character_display_name=lambda cid: "沉沉" if cid == "shenshen" else cid,
    )
    page = MenuPage(host)
    try:
        assert page.dirty() is False
        page._open_animation_groups_editor()
        dlg = page._anim_groups_editor_dialog
        assert dlg is not None
        assert dlg.isModal() is False

        gid = dlg.add_group("干饭")
        dlg.move_animation_to_group("吃泡面", gid)
        assert dlg.save_changes() is True
        assert "已自定义" in page.anim_groups_status.text()
        assert page.anim_groups_reset_button.isEnabled() is True
        assert page.dirty() is False
        dlg.close()
    finally:
        page.deleteLater()


# ================================================================ Phase 3B


def test_mcp_surface_and_describe_cli(tmp_path: Path, capsys) -> None:
    code = cli_main(["ai", "surface", "--root", str(tmp_path)])
    assert code == 0
    surf = json.loads(capsys.readouterr().out)
    domain_names = {d["domain"] for d in surf["domains"]}
    assert "mcp" in domain_names
    assert surf["planned_domains"] == []

    code = cli_main(["mcp", "--describe", "--root", str(tmp_path)])
    assert code == 0
    desc = json.loads(capsys.readouterr().out)
    assert desc["ok"] is True
    assert desc["server"]["name"] == SERVER_NAME
    assert desc["transport"] == "stdio"
    tool_names = {t["name"] for t in desc["tools"]}
    for expected in (
        "petcore_ai",
        "petcore_settings",
        "petcore_catalog",
        "petcore_anim_groups",
        "petcore_menu",
        "petcore_persona",
        "petcore_todo",
        "petcore_memory",
        "petcore_meme",
        "petcore_api_service",
        "petcore_pets",
        "petcore_mods",
        "petcore_autostart",
    ):
        assert expected in tool_names, expected
    assert len(desc["resources"]) == len(build_resource_definitions()) == 4
    assert "mcpServers" in desc["client_config"]


def test_mcp_server_protocol_tools_resources_and_safety(tmp_path: Path) -> None:
    server = PetcoreMcpServer(root=tmp_path)

    # initialize + notification + ping
    init = _rpc(server, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == SERVER_NAME
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert _rpc(server, "ping", req_id=2)["result"] == {}

    # tools/list
    tools_resp = _rpc(server, "tools/list", req_id=3)
    tools = tools_resp["result"]["tools"]
    assert len(tools) == len(build_tool_definitions()) == 13

    # resources/list & resources/read
    res_list = _rpc(server, "resources/list", req_id=4)
    uris = [item["uri"] for item in res_list["result"]["resources"]]
    assert "petcore://ai/surface" in uris
    for uri in uris:
        read_resp = _rpc(server, "resources/read", {"uri": uri}, req_id=5)
        parsed = json.loads(read_resp["result"]["contents"][0]["text"])
        assert isinstance(parsed, dict)

    # settings set dry-run 不写盘；正式写入后 get 读回一致
    dry = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_settings",
            "arguments": {
                "action": "set",
                "positionals": ["scale", "1.25"],
                "dry_run": True,
            },
        },
        req_id=6,
    )
    assert dry["result"]["isError"] is False
    assert dry["result"]["structuredContent"]["dry_run"] is True

    applied = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_settings",
            "arguments": {"action": "set", "positionals": ["scale", "1.25"]},
        },
        req_id=7,
    )
    assert applied["result"]["isError"] is False
    got = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_settings",
            "arguments": {"action": "get", "positionals": ["scale"]},
        },
        req_id=8,
    )
    assert got["result"]["structuredContent"]["value"] == pytest.approx(1.25)

    # menu 系统项保护（modern_settings 默认不可隐藏）
    bad_menu = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_menu",
            "arguments": {
                "action": "set-visible",
                "positionals": ["modern_settings", "false"],
            },
        },
        req_id=9,
    )
    assert bad_menu["result"]["isError"] is True

    # api-service 密钥硬拒绝
    bad_api = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_api_service",
            "arguments": {
                "action": "upsert",
                "positionals": ["test-svc"],
                "payload": {
                    "name": "Test",
                    "base_url": "https://api.example.com/v1",
                    "model": "m1",
                    "api_key": "sk-secret-never-allow",
                },
            },
        },
        req_id=10,
    )
    assert bad_api["result"]["isError"] is True

    # memory 密钥硬拒绝 + 正常写入 + 检索
    bad_mem = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_memory",
            "arguments": {
                "action": "add",
                "character": "shenshen",
                "payload": "我的 key 是 sk-1234567890abcdefghijklmnop",
            },
        },
        req_id=11,
    )
    assert bad_mem["result"]["isError"] is True

    ok_mem = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_memory",
            "arguments": {
                "action": "add",
                "character": "shenshen",
                "payload": "用户偏爱清淡乌龙茶",
                "flags": {"importance": 85, "pinned": True},
            },
        },
        req_id=12,
    )
    assert ok_mem["result"]["isError"] is False

    # todo add + list
    ok_todo = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_todo",
            "arguments": {
                "action": "add",
                "positionals": ["喝温水"],
                "slot": 0,
                "flags": {"kind": "daily", "time": "10:30"},
            },
        },
        req_id=13,
    )
    assert ok_todo["result"]["isError"] is False
    todo_list = _rpc(
        server,
        "tools/call",
        {"name": "petcore_todo", "arguments": {"action": "list", "slot": 0}},
        req_id=14,
    )
    assert any(item["title"] == "喝温水" for item in todo_list["result"]["structuredContent"]["items"])

    # 不允许绕过服务端 --root
    escape = _rpc(
        server,
        "tools/call",
        {
            "name": "petcore_ai",
            "arguments": {"action": "paths", "flags": {"root": str(tmp_path.parent)}},
        },
        req_id=15,
    )
    assert escape["result"]["isError"] is True

    # 只读模式拒绝写入
    ro_server = PetcoreMcpServer(root=tmp_path, read_only=True)
    ro_denied = _rpc(
        ro_server,
        "tools/call",
        {
            "name": "petcore_settings",
            "arguments": {"action": "set", "positionals": ["scale", "1.1"]},
        },
        req_id=16,
    )
    assert ro_denied["result"]["isError"] is True
    assert "只读模式" in ro_denied["result"]["structuredContent"]["error"]

    # serve_streams 处理非法 JSON 与未知方法
    in_buf = io.StringIO(
        "{not valid json\n"
        + json.dumps({"jsonrpc": "2.0", "id": 99, "method": "unknown/method"})
        + "\n"
    )
    out_buf = io.StringIO()
    assert server.serve_streams(in_buf, out_buf) == 0
    lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["error"]["code"] == -32601


def test_mcp_stdio_real_subprocess_pipe_and_zero_qt(tmp_path: Path) -> None:
    """真实 OS 子进程管道端到端跑通 MCP 握手、工具列表、工具调用与资源读取。"""
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "petcore_ai", "arguments": {"action": "paths"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "petcore://ai/surface"},
        },
    ]
    stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "petcore", "mcp", "--root", str(tmp_path)],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert responses[0]["result"]["serverInfo"]["name"] == SERVER_NAME
    assert len(responses[1]["result"]["tools"]) == 13
    assert responses[2]["result"]["isError"] is False
    assert Path(responses[2]["result"]["structuredContent"]["paths"]["data_root"]) == tmp_path
    surf_data = json.loads(responses[3]["result"]["contents"][0]["text"])
    assert surf_data["ok"] is True


# ================================================================ Watt Toolkit 推荐


def test_watt_toolkit_recommended_across_github_download_pages(qapp, tmp_path: Path, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )

    host = _host(tmp_path)
    general = GeneralPage(host)
    dlc = DlcPage(host)
    about = AboutPage(host)
    mods = ModsPage(host)
    try:
        # 1. 常规 → 数据 → GitHub 加速工具
        general.open_watt_toolkit_button.click()
        assert general.dirty() is False
        assert "Watt Toolkit" in " ".join(page_search_texts(general))

        # 2. 资源与 DLC → 按钮 + 失败提示 + 顶部说明
        dlc.watt_toolkit_button.click()
        assert dlc.dirty() is False
        dlc._on_index_failed("TimeoutError")
        assert "Watt Toolkit" in dlc.source_label.text()
        assert "Watt Toolkit" in " ".join(dlc.keywords())

        # 3. 关于与诊断 → Core 更新 → GitHub 加速
        about.watt_toolkit_button.click()
        assert about.dirty() is False
        assert "Watt Toolkit" in " ".join(page_search_texts(about))

        # 4. 扩展管理 → 从链接安装 → GitHub 加速
        mods.watt_toolkit_button.click()
        assert mods.dirty() is False
        assert "Watt Toolkit" in " ".join(page_search_texts(mods))

        assert opened == [WATT_TOOLKIT_URL] * 4
        assert WATT_TOOLKIT_URL == "https://steampp.net/"

        # 5. 旧 PackRow 失败提示也推荐 Watt Toolkit
        row = PackRow(
            general,
            target=PackTarget(pack_id="shenshen", index_url="https://github.com/a/b/i.json", links={}),
        )
        try:
            row._on_failed("github.com TimeoutError")
            assert "Watt Toolkit" in row.panel.status_label.text()
        finally:
            row.dispose()
            row.deleteLater()

        # 6. 使用手册 FAQ 与 AI 提示词同步覆盖 Watt Toolkit 与 MCP
        assert any("Watt Toolkit" in body and WATT_TOOLKIT_URL in body for _t, body in FAQ_SECTIONS)
        assert "petcore mcp" in AI_PROMPT_TEMPLATE
    finally:
        for page in (general, dlc, about, mods):
            if hasattr(page, "dispose"):
                page.dispose()
            page.deleteLater()
