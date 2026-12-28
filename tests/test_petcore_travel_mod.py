"""旅行肥鱼扩展（fun.travel）单元测试、运行时状态机与 PySide6 UI 回归。"""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from petcore.contracts.host import HostPorts
from petcore.mods.feature import FeatureManager, import_entrypoint
from petcore.mods.manifest import load_manifest
from tests import petcore_mod_entries as mod_entries

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples" / "petcore-mods" / "fun.travel"
MOD_ID = "fun.travel"


def _load_mod_module(name: str):
    factory = import_entrypoint(PACK, mod_entries.PACKAGE_CREATE_HOST, MOD_ID)
    import importlib

    pkg = factory.__module__.rsplit(".", 1)[0]
    return importlib.import_module(f"{pkg}.{name}")


class _FakeConfig:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


class _FakePet:
    def __init__(self, slot: int = 0, name: str = "shenshen", config=None):
        self.slot = slot
        self.is_primary = slot == 0
        self.config = _FakeConfig({"character": name, **(config or {})})
        self.visible = True
        self.played: list[str] = []

    def show(self) -> None:
        self.visible = True

    def hide(self) -> None:
        self.visible = False

    def animations(self) -> tuple[str, ...]:
        return ("待机", "点击回应-元气挥手", "吃东西-干饭")

    def play_animation(self, name: str) -> bool:
        self.played.append(name)
        return True


class _FakePets:
    def __init__(self, pets):
        self._pets = tuple(pets)

    def pets(self):
        return self._pets

    def primary(self):
        return self._pets[0] if self._pets else None

    def active(self):
        return self._pets[0] if self._pets else None


class _FakePresentation:
    def __init__(self, *, allow_show_image: bool = True, allow_say: bool = True):
        self.allow_show_image = allow_show_image
        self.allow_say = allow_say
        self.said: list[tuple[int, str, bool]] = []
        self.images: list[tuple[int, Path, str, bool]] = []
        self.notified: list[tuple[int, str, str]] = []

    def for_slot(self, slot: int):
        parent = self

        class _SlotView:
            def say(self, text, *, duration_ms=4000, force=False, subtitle="", owner=""):
                if not parent.allow_say and not force:
                    return False
                parent.said.append((slot, str(text), bool(force)))
                return True

            def show_image(self, path, caption="", *, duration_ms=4000, scale=1.0, force=False, owner=""):
                if not parent.allow_show_image:
                    return False
                parent.images.append((slot, Path(path), str(caption), bool(force)))
                return True

            def notify(self, title, message, *, force=False, on_click=None):
                parent.notified.append((slot, str(title), str(message)))
                return True

        return _SlotView()


class _FakeScheduler:
    def __init__(self):
        self.counter = 0
        self.later: dict[str, tuple[int, object]] = {}
        self.every: dict[str, tuple[int, object]] = {}

    def call_later(self, delay_ms: int, callback):
        self.counter += 1
        handle = f"later-{self.counter}"
        self.later[handle] = (int(delay_ms), callback)
        return handle

    def call_every(self, interval_ms: int, callback):
        self.counter += 1
        handle = f"every-{self.counter}"
        self.every[handle] = (int(interval_ms), callback)
        return handle

    def cancel(self, handle: str) -> None:
        self.later.pop(handle, None)
        self.every.pop(handle, None)

    def cancel_owner(self, _owner: str) -> None:
        self.later.clear()
        self.every.clear()

    def flush_later(self) -> int:
        count = 0
        while self.later:
            items = list(self.later.items())
            self.later.clear()
            for _handle, (_delay, cb) in items:
                cb()
                count += 1
        return count


class _FakeStorage:
    def __init__(self, root: Path):
        self._root = root

    def data_dir(self, owner: str) -> Path:
        path = self._root / "feature-data" / owner
        path.mkdir(parents=True, exist_ok=True)
        return path

    def config_dir(self, owner: str) -> Path:
        return self.data_dir(owner)

    def data_root(self) -> Path:
        return self._root


class _FakeQuiet:
    def __init__(self, active: bool = False):
        self.active = active

    def quiet_active(self) -> bool:
        return self.active


class _FakeMemory:
    def __init__(self):
        self.entries: list[dict] = []

    def remember(self, text: str, **kwargs) -> bool:
        self.entries.append({"text": text, **kwargs})
        return True


class _FakeSpeech:
    def __init__(self):
        self.spoken: list[str] = []

    def speak(self, req, **kwargs):
        self.spoken.append(req.text)
        return "tok-1"


class _FakeApi:
    def __init__(self, reply: str | Exception = ""):
        self.reply = reply
        self.calls: list[dict] = []

    def services(self):
        return (SimpleNamespace(id="svc-test", name="TestLLM"),)

    def stream_chat(self, service_id, messages, **kwargs):
        self.calls.append({"service_id": service_id, "messages": messages, **kwargs})
        if isinstance(self.reply, Exception):
            raise self.reply
        on_delta = kwargs.get("on_delta")
        if callable(on_delta) and self.reply:
            on_delta(self.reply)
        return self.reply


def _make_runtime(tmp_path: Path, *, now_box=None, api=None, quiet=False, pets=None):
    runtime_mod = _load_mod_module("runtime")
    now_ref = now_box if now_box is not None else [1_765_000_000.0]
    fake_pets = pets or [_FakePet(0, "shenshen")]
    presentation = _FakePresentation()
    scheduler = _FakeScheduler()
    memory = _FakeMemory()
    speech = _FakeSpeech()
    quiet_port = _FakeQuiet(quiet)
    ports = HostPorts(
        presentation=presentation,
        scheduler=scheduler,
        storage=_FakeStorage(tmp_path),
        pets=_FakePets(fake_pets),
        quiet=quiet_port,
        memory=memory,
        speech=speech,
        api=api,
    )
    ctx = SimpleNamespace(owner=MOD_ID, ports=ports, config={})
    rt = runtime_mod.TravelRuntime(ctx, now=lambda: now_ref[0], rng=random.Random(42))
    return rt, SimpleNamespace(
        now_ref=now_ref,
        pets=fake_pets,
        presentation=presentation,
        scheduler=scheduler,
        memory=memory,
        speech=speech,
        quiet=quiet_port,
        api=api,
    )


# ---------------------------------------------------------------- 清单与词库完整性


def test_manifest_and_catalog_integrity() -> None:
    manifest, problems = load_manifest(PACK)
    assert problems == []
    assert manifest is not None
    assert manifest.id == MOD_ID
    assert manifest.kind == "feature"
    assert manifest.name_zh == "旅行肥鱼"

    catalog_mod = _load_mod_module("catalog")
    cat = catalog_mod.load_catalog()

    assert len(cat.snacks()) == 18
    assert len(cat.charms()) == 8
    assert sum(1 for item in cat.snacks() if item.free_default) == 6
    assert sum(1 for item in cat.charms() if item.free_default) == 3
    # 所有带图的零食/便当均指向真实存在的透明 WebP
    bag_imgs = [item.image_rel for item in cat.bag_items if item.image_rel]
    assert len(bag_imgs) >= 13
    for rel in bag_imgs:
        p = catalog_mod.resolve_bundled_image(cat.resources_dir, rel)
        assert p is not None and p.is_file(), rel

    friends = cat.friends()
    parties = cat.parties()
    anecdotes = cat.anecdotes()
    witnesses = cat.witnesses()
    assert len(friends) == 10
    assert len(parties) == 7
    assert len(anecdotes) == 5
    assert len(witnesses) == 8
    assert len(cat.destinations) == 30

    friend_names = {item.name for item in friends}
    expected_names = {
        "GPT 娘",
        "Gemini 娘",
        "GLM 娘",
        "豆包娘",
        "千问娘",
        "MiniMax 娘",
        "Claude 娘",
        "咕咕嘎嘎小企鹅",
        "Doro",
        "别人家的小肥鱼",
    }
    assert friend_names == expected_names
    assert {"joke_liang", "joke_altman", "joke_dario", "joke_three_ceos", "joke_gpu_queue"} == {
        item.id for item in anecdotes
    }
    assert "party_allstar_picnic" in {item.id for item in parties}
    assert "party_double_fatfish" in {item.id for item in parties}

    total_letters = sum(len(d.offline_letters) for d in cat.destinations)
    assert total_letters >= 90
    for friend in friends:
        assert len(friend.offline_letters) >= 3
        assert len(friend.return_visit_lines) >= 3
    for party in parties:
        assert len(party.offline_letters) >= 3
        assert len(party.return_visit_lines) >= 3
    for anecdote in anecdotes:
        assert len(anecdote.offline_letters) >= 3
        assert anecdote.return_visit_lines == ()
    for witness in witnesses:
        assert len(witness.offline_letters) >= 3
        assert "旁观" in witness.llm_hint or "见证" in witness.llm_hint

    # 30 张随包 WebP 均存在、合法 768x432、总大小远小于预算
    total_bytes = 0
    for dest in cat.destinations:
        img = catalog_mod.resolve_bundled_image(cat.resources_dir, dest.image_rel)
        assert img is not None and img.is_file(), dest.image_rel
        total_bytes += img.stat().st_size
        with Image.open(img) as im:
            assert im.size == (768, 432), (dest.id, im.size)
    assert total_bytes < 4 * 1024 * 1024

    # 路径逃逸拦截
    assert catalog_mod.resolve_bundled_image(cat.resources_dir, "../mod.json") is None


# ---------------------------------------------------------------- 纯引擎逻辑


def test_engine_bag_weighting_and_bystander_prompt() -> None:
    catalog_mod = _load_mod_module("catalog")
    engine_mod = _load_mod_module("engine")
    cat = catalog_mod.load_catalog()

    # 雪地红纸糖显著提高明日方舟旁观见证权重
    weights_candy = engine_mod.destination_weights(cat, ["snow_candy"])
    weights_fish = engine_mod.destination_weights(cat, ["fish_biscuits"])
    assert weights_candy["ak_frostnova"] > weights_fish["ak_frostnova"] * 2.5

    # 鲜甜大橘子显著提高 Doro、咕咕嘎嘎小企鹅与橘子坡竞速权重
    weights_orange = engine_mod.destination_weights(cat, ["big_orange"])
    assert weights_orange["doro"] > weights_orange["glm"] * 2.0
    assert weights_orange["gugugaga"] > weights_orange["glm"] * 2.0
    assert weights_orange["party_orange_derby"] > weights_orange["glm"] * 2.0

    # 聚会分享拼盘显著提高多人聚会权重；吃瓜龙井瓜子显著提高 AI 圈趣事权重
    weights_party = engine_mod.destination_weights(cat, ["party_platter"])
    assert weights_party["party_allstar_picnic"] > weights_fish["party_allstar_picnic"] * 2.0
    weights_joke = engine_mod.destination_weights(cat, ["longjing_melon_seeds"])
    assert weights_joke["joke_liang"] > weights_fish["joke_liang"] * 2.0
    assert weights_joke["joke_three_ceos"] > weights_fish["joke_three_ceos"] * 2.0

    # 近期去过降权
    weights_recent = engine_mod.destination_weights(cat, [], recent_ids=["doro"])
    assert weights_recent["doro"] < engine_mod.destination_weights(cat, [])["doro"]

    # 旁观者 / 吃瓜趣事 / 多人聚会 Prompt 守卫与记忆摘要
    theresa = cat.destination_by_id("ak_theresa")
    msgs = engine_mod.build_llm_messages(theresa, (), pet_name="小肥鱼")
    assert "旁观见证者" in msgs[0]["content"]
    assert "绝不介入" in msgs[0]["content"]

    liang = cat.destination_by_id("joke_liang")
    joke_msgs = engine_mod.build_llm_messages(liang, (), pet_name="小肥鱼")
    assert "旁观" in joke_msgs[0]["content"]
    assert "趣事" in joke_msgs[0]["content"]
    assert "吃瓜围观" in engine_mod.build_memory_line(liang, "小肥鱼")

    picnic = cat.destination_by_id("party_allstar_picnic")
    party_msgs = engine_mod.build_llm_messages(picnic, (), pet_name="小肥鱼")
    assert "聚会" in party_msgs[0]["content"]
    assert "旅行聚会" in engine_mod.build_memory_line(picnic, "小肥鱼")

    # LLM 输出清洗
    assert engine_mod.sanitize_llm_letter("```\n「今天去橘子坡晒太阳，Doro塞给我一颗超级甜的大橘子！」\n```") == (
        "今天去橘子坡晒太阳，Doro塞给我一颗超级甜的大橘子！"
    )
    assert engine_mod.sanitize_llm_letter("太短") is None
    assert engine_mod.affinity_tier(0) == ("未拜访", 0)
    assert engine_mod.affinity_tier(2) == ("初识", 1)
    assert engine_mod.affinity_tier(4) == ("常客", 2)
    assert engine_mod.affinity_tier(6) == ("挚友", 3)


# ---------------------------------------------------------------- 持久化与自愈


def test_store_atomic_corruption_favorites_and_custom_cover(tmp_path: Path) -> None:
    store_mod = _load_mod_module("store")
    store = store_mod.TravelStore(tmp_path / "travel")

    # 损坏 JSON 自动备份并恢复默认
    store.state_path.parent.mkdir(parents=True, exist_ok=True)
    store.state_path.write_text("{broken json", encoding="utf-8")
    state = store.state()
    assert state["trips"] == {}
    assert any(p.name.startswith("state.json.corrupt.") for p in store.root.iterdir())

    # 收藏明信片永不因上限淘汰
    fav = store.add_postcard({"id": "fav-1", "body": "珍藏回忆", "favorite": True})
    assert fav["id"] == "fav-1"
    for i in range(65):
        store.add_postcard({"id": f"card-{i}", "body": f"正文 {i}", "favorite": False})
    ids = {c["id"] for c in store.postcards()}
    assert "fav-1" in ids
    assert len(ids) == 61  # 60 non-fav + 1 fav

    # 自定义封面安全复制与恢复默认
    sample_png = tmp_path / "custom.png"
    Image.new("RGB", (64, 36), (120, 180, 150)).save(sample_png)
    rel = store.save_custom_cover("doro", sample_png)
    assert rel == "covers/doro.png"
    assert store.has_custom_cover("doro")
    resolved = store.resolve_cover_path("doro", None)
    assert resolved is not None and resolved.is_file()
    sample_png.unlink()  # 原文件删除不影响已拷贝封面
    assert store.resolve_cover_path("doro", None) is not None
    assert store.clear_custom_cover("doro") is True
    assert not store.has_custom_cover("doro")

    with pytest.raises(ValueError):
        store.save_custom_cover("../escape", sample_png)


# ---------------------------------------------------------------- 运行时全链路


def test_runtime_depart_complete_hide_restore_and_restart_recovery(tmp_path: Path) -> None:
    now_box = [1_765_000_000.0]
    rt, env = _make_runtime(tmp_path, now_box=now_box)
    rt.start()

    # 出发并开启暂离桌面
    ok, _msg = rt.depart(
        0,
        target_id="other_fatfish",
        bag_ids=["fish_biscuits", "clover_bookmark"],
        duration_minutes=15,
        hide_pet=True,
    )
    assert ok is True
    assert "点击回应-元气挥手" in env.pets[0].played
    assert env.presentation.said  # 告别气泡

    # 触发延迟隐藏定时器（HIDE_DELAY_MS=2200）
    hide_handles = [
        (h, cb) for h, (delay, cb) in list(env.scheduler.later.items()) if delay == 2200
    ]
    assert hide_handles
    hide_handles[0][1]()
    assert env.pets[0].visible is False

    # 半途动态
    now_box[0] += 8 * 60
    rt._send_mid_glimpse(0)
    assert len(env.presentation.said) >= 2

    # 正常到达结算：恢复显示 + 图文气泡 + 写入记忆 + 落盘明信片与邮戳
    now_box[0] += 10 * 60
    ok2, _msg2 = rt.complete_trip(0)
    assert ok2 is True
    assert env.pets[0].visible is True
    assert len(env.presentation.images) == 1
    assert env.presentation.images[0][1].name == "other_fatfish.webp"
    assert len(env.memory.entries) == 1
    assert "别人家的小肥鱼" in env.memory.entries[0]["text"]
    assert len(rt.store().postcards()) == 1
    assert rt.store().state()["stamps"]["other_fatfish"]["count"] == 1

    # 跨重启补发已到期行程
    ok3, _ = rt.depart(0, target_id="ak_theresa", duration_minutes=5, hide_pet=True)
    assert ok3 is True
    rt.stop()
    assert env.pets[0].visible is True  # stop 自动恢复被旅行隐藏的桌宠

    now_box[0] += 10 * 60  # 行程在关闭期间已到期
    rt2, env2 = _make_runtime(tmp_path, now_box=now_box)
    rt2.start()
    env2.scheduler.flush_later()
    assert len(rt2.store().postcards()) == 2
    assert rt2.store().postcards()[0]["target_id"] == "ak_theresa"
    assert rt2.store().postcards()[0]["kind"] == "witness"
    rt2.stop()


def test_runtime_llm_success_and_offline_fallback_and_friend_visit(tmp_path: Path) -> None:
    # 1) LLM 成功分支
    llm_reply = "我今天去橘子坡找 Doro 玩啦，她笑眯眯塞给我一颗比脑袋还大的甜橘子，一路滚着回来送给你！"
    api_ok = _FakeApi(reply=llm_reply)
    rt, env = _make_runtime(tmp_path, api=api_ok)
    rt.start()
    ok, _ = rt.depart(0, target_id="doro", duration_minutes=10)
    assert ok
    ok_recall, _ = rt.recall(0)
    assert ok_recall
    # 等待后台线程结束并刷回调度队列
    pair = rt._draft_jobs.get(0)
    if pair is not None:
        pair[1].join(timeout=5.0)
    env.scheduler.flush_later()
    cards = rt.store().postcards()
    assert len(cards) == 1
    assert cards[0]["source"] == "llm"
    assert cards[0]["body"] == llm_reply

    # 2) LLM 失败无缝降级离线精品库
    api_fail = _FakeApi(reply=RuntimeError("network down"))
    rt2, env2 = _make_runtime(tmp_path / "fail", api=api_fail)
    rt2.start()
    rt2.depart(0, target_id="gugugaga", duration_minutes=10)
    rt2.recall(0)
    pair2 = rt2._draft_jobs.get(0)
    if pair2 is not None:
        pair2[1].join(timeout=5.0)
    env2.scheduler.flush_later()
    cards2 = rt2.store().postcards()
    assert len(cards2) == 1
    assert cards2[0]["source"] == "offline"
    assert "咕咕" in cards2[0]["body"] or "塔卫二" in cards2[0]["body"]

    # 3) 好友回访（支持单人 AI 娘与多人聚会组合，拒绝纯旁观趣事/方舟见证）与免打扰守卫
    assert rt2.trigger_friend_visit("gugugaga", slot=0, manual=True) is True
    assert rt2.trigger_friend_visit("party_allstar_picnic", slot=0, manual=True) is True
    assert rt2.trigger_friend_visit("joke_liang", slot=0, manual=True) is False
    assert len(env2.presentation.images) >= 3
    env2.quiet.active = True
    assert rt2.trigger_friend_visit("gugugaga", slot=0, manual=True) is False
    rt.stop()
    rt2.stop()


def test_runtime_cancel_trip_restores_visibility(tmp_path: Path) -> None:
    rt, env = _make_runtime(tmp_path)
    rt.start()
    rt.depart(0, target_id="claude", duration_minutes=15, hide_pet=True)
    rt._hidden_by_travel.add(0)
    env.pets[0].hide()
    ok, _ = rt.cancel_trip(0)
    assert ok is True
    assert env.pets[0].visible is True
    assert rt.store().active_trip(0) is None
    rt.stop()


# ---------------------------------------------------------------- PySide6 UI 回归


def test_travel_panel_and_settings_page_ui(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication, QScrollArea

    app = QApplication.instance() or QApplication([])

    rt, _env = _make_runtime(tmp_path)
    rt.start()
    # 先造四条明信片（单人串门 + 聚会组合 + AI 圈趣事 + 方舟见证）覆盖全部分类渲染
    for target_id in ("other_fatfish", "party_allstar_picnic", "joke_liang", "ak_theresa"):
        rt.depart(0, target_id=target_id, duration_minutes=5)
        rt.complete_trip(0)

    panel_mod = _load_mod_module("panel")
    for dark, size in ((False, (640, 720)), (True, (640, 720)), (False, (440, 540))):
        dlg = panel_mod.TravelJournalDialog(rt, initial_slot=0, dark=dark)
        dlg.resize(*size)
        dlg.show()
        app.processEvents()

        # Tab 0: 小屋大厅（普通 / 布置抽屉 / 墙面挂画 + 15fps 计时器仅在小屋页激活）
        dlg.switch_tab(0)
        app.processEvents()
        assert dlg.room_canvas.is_timer_running() is True
        dlg._toggle_decorate_drawer()
        app.processEvents()
        for area in dlg.findChildren(QScrollArea):
            if area.isVisible():
                assert area.horizontalScrollBar().maximum() == 0, (dark, size, "home_decorate")
        dlg._toggle_decorate_drawer()
        dlg._toggle_wall_picker()
        app.processEvents()
        for area in dlg.findChildren(QScrollArea):
            if area.isVisible():
                assert area.horizontalScrollBar().maximum() == 0, (dark, size, "home_wall")
        dlg._toggle_wall_picker()

        # Tab 1: 遍历 5 种出发筛选态（切离 Tab 0 后画布定时器立即停转）
        dlg.switch_tab(1)
        app.processEvents()
        assert dlg.room_canvas.is_timer_running() is False
        for dfilt in ("random", "visit", "party", "anecdote", "witness"):
            dlg._set_dest_filter(dfilt)
            app.processEvents()
            for area in dlg.findChildren(QScrollArea):
                if area.isVisible():
                    assert area.horizontalScrollBar().maximum() == 0, (dark, size, "depart", dfilt)

        # Tab 2: 杂货与福引摇奖（家具 / 便当车票）
        dlg.switch_tab(2)
        for ssub in ("furniture", "bag"):
            dlg._set_shop_subtab(ssub)
            app.processEvents()
            for area in dlg.findChildren(QScrollArea):
                if area.isVisible():
                    assert area.horizontalScrollBar().maximum() == 0, (dark, size, "shop", ssub)

        # Tab 3: 遍历 6 种明信片筛选态
        dlg.switch_tab(3)
        for cfilt in ("all", "favorite", "visit", "party", "anecdote", "witness"):
            dlg._set_postcard_filter(cfilt)
            app.processEvents()
            for area in dlg.findChildren(QScrollArea):
                if area.isVisible():
                    assert area.horizontalScrollBar().maximum() == 0, (dark, size, "cards", cfilt)

        # Tab 4: 图鉴页（邮戳 / 称号簿 / 特产柜）
        dlg.switch_tab(4)
        for asub in ("stamps", "titles", "pantry"):
            dlg._set_album_subtab(asub)
            app.processEvents()
            for area in dlg.findChildren(QScrollArea):
                if area.isVisible():
                    assert area.horizontalScrollBar().maximum() == 0, (dark, size, "album", asub)

        # 测试出发 → 旅途倒计时页切换
        if not dark and size == (640, 720):
            dlg.switch_tab(1)
            dlg._set_dest_filter("party")
            dlg._select_destination("party_allstar_picnic")
            dlg._on_depart_clicked()
            app.processEvents()
            assert dlg.depart_stack.currentIndex() == 1
            dlg._on_cancel_trip_clicked()
            app.processEvents()
            assert dlg.depart_stack.currentIndex() == 0

        dlg.switch_tab(0)
        app.processEvents()
        assert dlg.room_canvas.is_timer_running() is True
        dlg.hide()
        app.processEvents()
        assert dlg.room_canvas.is_timer_running() is False
        dlg.close()
        app.processEvents()
        assert dlg.room_canvas.is_timer_running() is False

    # SettingsPage 契约：dirty / confirm_save / discard_changes / keywords
    settings_mod = _load_mod_module("settings_page")
    fake_host = SimpleNamespace(window=SimpleNamespace(slot=0), data_root=tmp_path)
    page = settings_mod.TravelSettingsPage(fake_host, runtime=rt)
    assert page.dirty() is False
    assert "旅行肥鱼" in page.keywords()
    assert "小屋" in page.keywords()
    assert "三叶草" in page.keywords()
    assert "家具" in page.keywords()
    assert "别人家的小肥鱼" in page.keywords()
    assert "梁文峰" in page.keywords()
    assert "聚会" in page.keywords()

    page.hide_cb.setChecked(True)
    assert page.dirty() is True
    assert rt.preferences()["hide_pet_while_traveling"] is True

    page.discard_changes()
    assert page.dirty() is False
    assert page.hide_cb.isChecked() is False
    assert rt.preferences()["hide_pet_while_traveling"] is False

    page.auto_cb.setChecked(True)
    page.duration_spin.setValue(30)
    assert page.dirty() is True
    page.confirm_save()
    assert page.dirty() is False
    reloaded = json.loads(rt.store().prefs_path.read_text(encoding="utf-8"))
    assert reloaded["auto_travel_enabled"] is True
    assert reloaded["default_duration_min"] == 30
    page.close()
    rt.stop()


def test_feature_manager_loads_fun_travel() -> None:
    manager = FeatureManager(HostPorts())
    manifest, problems = load_manifest(PACK)
    assert problems == []
    assert manifest is not None
    diagnostics = manager.load(
        pack=PACK,
        owner=manifest.id,
        entrypoint=manifest.entrypoint,
        config={},
    )
    assert diagnostics == []
    assert any(c.id == "open" for f, c in manager.menu_contributions() if f.owner == MOD_ID)
    assert any(s.owner == MOD_ID for s in manager.settings_pages())


# ---------------------------------------------------------------- v2.0 小屋大厅与完整循环


def test_v2_home_catalog_and_rgba_assets() -> None:
    catalog_mod = _load_mod_module("catalog")
    cat = catalog_mod.load_catalog()

    assert cat.schema == 2
    assert len(cat.furniture) == 37
    assert len(cat.visitors) == 10
    assert len(cat.titles) == 12
    assert len(cat.starter_furniture_ids()) == 5
    assert len(cat.lottery_furniture_items()) == 3

    # 日夜小屋底图 960x600
    for name in ("images/room/room_day.webp", "images/room/room_night.webp"):
        path = catalog_mod.resolve_bundled_image(cat.resources_dir, name)
        assert path is not None and path.is_file(), name
        with Image.open(path) as im:
            assert im.size == (960, 600), (name, im.size)

    # 22 张透明食物素材全部被 catalog 引用且无遗漏
    foods_dir = cat.resources_dir / "images" / "foods"
    food_files = sorted(f"images/foods/{p.name}" for p in foods_dir.glob("*.webp"))
    assert len(food_files) == 22
    referenced_rels = {
        f.image_rel for f in cat.furniture if f.image_rel
    } | {b.image_rel for b in cat.bag_items if b.image_rel}
    assert set(food_files) <= referenced_rels

    # 35 件透明家具精灵（除 2 个矢量相框）+ 10 位透明坐垫访客均带真实透明四角
    sprite_rels = [f.image_rel for f in cat.furniture if f.image_rel] + [
        v.sprite_rel for v in cat.visitors
    ]
    assert len(sprite_rels) == 45
    for rel in sprite_rels:
        path = catalog_mod.resolve_bundled_image(cat.resources_dir, rel)
        assert path is not None and path.is_file(), rel
        with Image.open(path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            assert max(w, h) <= 220
            corners = [
                rgba.getpixel((0, 0))[3],
                rgba.getpixel((w - 1, 0))[3],
                rgba.getpixel((0, h - 1))[3],
                rgba.getpixel((w - 1, h - 1))[3],
            ]
            assert corners == [0, 0, 0, 0], (rel, corners)


def test_v2_clover_shop_lottery_pity_and_titles(tmp_path: Path) -> None:
    home_mod = _load_mod_module("home_engine")
    now_box = [1_765_000_000.0]
    rt, _env = _make_runtime(tmp_path, now_box=now_box)
    rt.start()

    # 初次打开自带 12 株三叶草（含 1 株金四叶草）、60 草、5 券
    home = rt.home_state()
    assert home["clovers"] == home_mod.INITIAL_CLOVERS
    assert home["tickets"] == home_mod.INITIAL_TICKETS
    grown, four = home_mod.count_grown_clovers(home)
    assert grown == home_mod.INITIAL_GROWN_SPROUTS
    assert four == 1

    # 一键收草：获得三叶草 + 金闪闪四叶草护身符
    res = rt.harvest_all_clovers()
    assert res["harvested"] == 12
    assert res["four_leaf"] == 1
    assert res["clovers"] == 11 * home_mod.CLOVER_NORMAL_REWARD + home_mod.CLOVER_FOUR_LEAF_BONUS
    home2 = rt.home_state()
    assert home2["inventory"]["golden_four_leaf"] == 1
    assert home_mod.count_grown_clovers(home2)[0] == 0

    # 推进 35 分钟应新长出 3 株三叶草
    now_box[0] += 35 * 60
    home3 = rt.home_state()
    assert home_mod.count_grown_clovers(home3)[0] == 3

    # 购买商店家具与消耗品，并守卫余额不足/限定不可直购
    ok, _ = rt.buy_furniture("toy_rubik")
    assert ok is True
    assert "toy_rubik" in rt.home_state()["owned_furniture"]
    ok_dup, _ = rt.buy_furniture("toy_rubik")
    assert ok_dup is False
    ok_lot, _ = rt.buy_furniture("bed_kotatsu")
    assert ok_lot is False

    # 摆放与收起家具
    ok_eq, _ = rt.equip_furniture("rug_toy", "toy_rubik")
    assert ok_eq is True
    assert rt.home_state()["placed_furniture"]["rug_toy"] == "toy_rubik"
    ok_un, _ = rt.unequip_furniture("rug_toy")
    assert ok_un is True
    assert "rug_toy" not in rt.home_state()["placed_furniture"]

    # 福引摇奖：连续 10 抽验证 8 抽金球保底 & 解锁「天灵灵地灵灵」称号
    h = rt.home_state()
    h["tickets"] = 50
    rt.store().save_home_state(h)
    gold_hits = 0
    for _ in range(10):
        ok_s, _msg, out = rt.spin_lottery()
        assert ok_s is True and out is not None
        if out["tier"] == "gold":
            gold_hits += 1
    assert gold_hits >= 1
    assert rt.home_state()["tickets"] == 0
    assert "lucky_spinner" in rt.home_state()["titles_unlocked"]

    # 佩戴称号并生效加成
    ok_t, _ = rt.equip_title("lucky_spinner")
    assert ok_t is True
    assert home_mod.equipped_title_bonus(rt.catalog(), rt.home_state()) == "clover_rate"
    rt.stop()


def test_v2_table_bento_auto_depart_and_directional_tickets(tmp_path: Path) -> None:
    now_box = [1_765_000_000.0]
    rt, _env = _make_runtime(tmp_path, now_box=now_box)
    rt.start()

    # 购买一张「泰拉观测车票」并验证未买时出发被拦截
    ok_bad, _ = rt.depart(0, target_id="", bag_ids=["fish_biscuits", "ticket_witness"])
    assert ok_bad is False

    h = rt.home_state()
    h["clovers"] = 200
    rt.store().save_home_state(h)
    assert rt.buy_bag_item("ticket_witness")[0] is True
    assert rt.home_state()["inventory"]["ticket_witness"] == 1

    # 摆上小屋餐桌留粮，时间到后 maintenance_tick 自动消耗车票并必定前往 witness
    ok_b, _ = rt.save_table_bento(
        enabled=True,
        snack_id="fish_biscuits",
        charm_id="ticket_witness",
        duration_min=10,
    )
    assert ok_b is True
    now_box[0] += 95 * 60
    rt._maintenance_tick()

    trip = rt.store().active_trip(0)
    assert trip is not None
    dest = rt.catalog().destination_by_id(trip["dest_id"])
    assert dest is not None and dest.kind == "witness"
    assert rt.home_state()["inventory"].get("ticket_witness", 0) == 0
    assert rt.home_state()["table_bento"]["enabled"] is False
    rt.stop()


def test_v2_visitor_hosting_and_pantry_feeding(tmp_path: Path) -> None:
    now_box = [1_765_000_000.0]
    rt, _env = _make_runtime(tmp_path, now_box=now_box)
    rt.start()

    # 完成一次旅行：获得三叶草、抽奖券与可投喂特产库存
    c_before = rt.home_state()["clovers"]
    t_before = rt.home_state()["tickets"]
    rt.depart(0, target_id="doro", duration_minutes=10)
    rt.complete_trip(0)
    after = rt.home_state()
    assert after["clovers"] > c_before
    assert after["tickets"] > t_before
    assert after["pantry"].get("souvenir_doro", 0) == 1
    assert "first_trip" in after["titles_unlocked"]
    assert "quick_stroll" in after["titles_unlocked"]

    # 邀请 Doro 坐到小屋软垫并投喂她最爱的「笑脸特大号橘子」
    ok_inv, _msg, visitor = rt.invite_room_visitor("doro")
    assert ok_inv is True and visitor is not None
    c_pre_feed = rt.home_state()["clovers"]
    ok_feed, _fmsg, detail = rt.feed_room_visitor("souvenir_doro")
    assert ok_feed is True and detail is not None
    assert detail["tier"] == "favorite"
    assert detail["clovers"] >= 24
    assert rt.home_state()["clovers"] == c_pre_feed + detail["clovers"]
    # 投喂只消耗特产柜，绝不删除永久伴手礼图鉴
    assert rt.home_state()["pantry"].get("souvenir_doro", 0) == 0
    assert rt.store().state()["souvenirs"]["souvenir_doro"]["count"] == 1
    assert rt.store().state()["stamps"]["doro"]["count"] == 2
    rt.stop()


def test_v2_v11_state_migration(tmp_path: Path) -> None:
    # 模拟旧版 v1.1.0 state.json（不含 home 字段）
    data_dir = tmp_path / "feature-data" / MOD_ID
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "schema": 1,
        "trips": {},
        "stamps": {
            "gpt": {"count": 2, "first_at": "2026-12-15 10:00:00", "last_at": "2026-12-15 10:30:00"}
        },
        "souvenirs": {
            "souvenir_gpt": {"count": 2, "first_at": "2026-12-15 10:00:00", "last_at": "2026-12-15 10:30:00"}
        },
        "recent_dest_ids": ["gpt"],
        "custom_covers": {},
    }
    (data_dir / "state.json").write_text(json.dumps(legacy), encoding="utf-8")

    rt, _env = _make_runtime(tmp_path)
    rt.start()
    home = rt.home_state()
    assert home["pantry"]["souvenir_gpt"] == 2
    assert home["stats"]["total_trips"] == 2
    assert set(rt.catalog().starter_furniture_ids()) <= set(home["owned_furniture"])
    assert "first_trip" in home["titles_unlocked"]

    # 再完成 1 次旅行不应把旧数据重复计入
    rt.depart(0, target_id="gpt", duration_minutes=10)
    rt.complete_trip(0)
    assert rt.home_state()["pantry"]["souvenir_gpt"] == 3
    assert rt.home_state()["stats"]["total_trips"] == 3
    rt.stop()


def test_v2_room_agent_behavior_transitions() -> None:
    catalog_mod = _load_mod_module("catalog")
    home_mod = _load_mod_module("home_engine")
    cat = catalog_mod.load_catalog()
    rng = random.Random(7)
    placed = {
        "rug_toy": "toy_car",
        "table_food": "food_lunch",
        "desk_corner": "desk_code",
    }
    agent = home_mod.RoomPetAgent()
    assert agent.direct_to_slot("rug_toy", placed, cat, rng=rng) is True
    assert agent.state == "walk"

    # 步进直到走到玩具汽车并进入 interact 状态
    for _ in range(120):
        agent.step(0.1, placed, cat, is_traveling=False, rng=rng)
        if agent.state == "interact":
            break
    assert agent.state == "interact"
    assert "玩玩具汽车" in agent.anim_keywords
    assert agent.bubble_text != ""

    # 点击互动立即进入 react
    msg = agent.on_pet_clicked(rng=rng)
    assert msg != ""
    assert agent.state == "react"

    # 出门旅行时隐藏为 away，归来自动恢复
    agent.step(0.1, placed, cat, is_traveling=True, rng=rng)
    assert agent.state == "away"
    agent.step(0.1, placed, cat, is_traveling=False, rng=rng)
    assert agent.state == "idle"


def test_shop_bag_and_room_direction(tmp_path: Path):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    rt, _ = _make_runtime(tmp_path)
    rt.start()
    dlg = _load_mod_module("panel").TravelJournalDialog(rt, initial_slot=0)
    try:
        dlg.show()
        app.processEvents()
        canvas = dlg.room_canvas
        canvas.agent.facing = 1
        assert canvas.sprite_mirrored()
        canvas.agent.facing = -1
        assert not canvas.sprite_mirrored()
        dlg.switch_tab(1)
        dlg._snack_btns["caramel_waffle"].click()
        assert dlg._selected_snack == "caramel_waffle"
        dlg.bag_slots["charm"].click()
        assert not dlg._selected_charm
        dlg._jump_to_shop_bag()
        assert dlg.shop_buy.isVisible()
        dlg._set_shop_subtab("charm")
        dlg.shop_tiles["ticket_visit"].click()
        assert "串门" in dlg.shop_detail.text()
        assert dlg._selected_snack == "caramel_waffle"
        dlg.shop_return.click()
        assert dlg._selected_snack == "caramel_waffle"
        assert dlg.pages.currentIndex() == 1
    finally:
        dlg.close()
        rt.stop()


def test_setup_bongo_optional_and_trusted():
    iss = (ROOT / "packaging/petcore/petcore.iss").read_text(encoding="utf-8-sig")
    assert 'Name: "mod_bongo"' in iss
    assert 'DestDir: "{app}\\mods\\fun.bongo-feiyu"; DestName: ".trusted"' in iss
    assert '旅行青蛙' not in iss


def test_cancelled_trip_timer_cannot_complete_replacement(tmp_path):
    rt, env = _make_runtime(tmp_path)
    rt.start()
    try:
        assert rt.depart(0, target_id="doro", duration_minutes=10)[0]
        old_callback = next(cb for delay, cb in env.scheduler.later.values() if delay == 600_000)
        assert rt.cancel_trip(0)[0]
        assert rt.depart(0, target_id="doro", duration_minutes=15)[0]
        replacement = rt.store().active_trip(0)["trip_id"]
        old_callback()  # cancellation may race a timer which is already ready
        assert rt.store().active_trip(0)["trip_id"] == replacement
        assert not rt.store().postcards()
    finally:
        rt.stop()


def test_retired_draft_does_not_remove_current_recall_job(tmp_path, monkeypatch):
    import threading

    rt, env = _make_runtime(tmp_path, api=_FakeApi(reply="draft"))
    module = _load_mod_module("runtime")
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    calls = []

    def draft(*args, **kwargs):
        index = len(calls)
        calls.append(kwargs["cancel"])
        entered[index].set()
        assert release[index].wait(10)
        return "draft"

    monkeypatch.setattr(module.llm_mod, "draft_postcard_text", draft)
    rt.start()
    threads = []
    try:
        assert rt.depart(0, target_id="doro", duration_minutes=10)[0]
        trip_id = rt.store().active_trip(0)["trip_id"]
        rt._prefetch_llm_draft(0, trip_id)
        old = rt._draft_jobs[0]
        threads.append(old[1])
        assert entered[0].wait(10)
        rt._cancel_draft(0)
        # Install replacement reservation to exercise late callback ownership,
        # without invoking an external API or requiring simultaneous workers.
        replacement = (threading.Event(), threading.current_thread())
        rt._draft_jobs[0] = replacement
        release[0].set()
        old[1].join(10)
        callbacks = [cb for delay, cb in env.scheduler.later.values() if delay == 0]
        assert callbacks
        callbacks[-1]()
        assert rt._draft_jobs.get(0) is replacement
    finally:
        rt.stop()
        for event in release:
            event.set()
        for thread in threads:
            thread.join(10)
