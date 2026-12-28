# -*- coding: utf-8 -*-
"""Phase 2 统一控制面（persona / todo / memory / meme / api-service / pets）端到端测试。"""

from __future__ import annotations

import json
from pathlib import Path

from petcore.api.spec import ApiService
from petcore.api.store import ApiStore
from petcore.cli import main as root_cli_main
from petcore.config import Config
from petcore.interop.memory import MemoryStore
from petcore.mods import meme_images
from petcore.settings_cli import main as settings_main
from petcore.settings_schema import spec_for
from petcore.storage.personas import discover_bundled_persona_dir
from petcore.storage.todos import TodoStore


def _run(capsys, *args: str) -> tuple[int, dict]:
    code = root_cli_main(list(args))
    text = capsys.readouterr().out.strip()
    return code, json.loads(text) if text else {}


def test_ai_surface_and_paths_expose_phase2_domains(capsys, tmp_path: Path) -> None:
    code, surface = _run(capsys, "ai", "surface", "--root", str(tmp_path))
    assert code == 0 and surface["ok"] is True
    domains = {item["domain"] for item in surface["domains"]}
    assert {
        "ai",
        "settings",
        "catalog",
        "anim-groups",
        "menu",
        "persona",
        "todo",
        "memory",
        "meme",
        "api-service",
        "pets",
        "mods",
        "autostart",
    } <= domains

    code, paths_res = _run(capsys, "ai", "paths", "--root", str(tmp_path))
    assert code == 0
    assert paths_res["paths"]["memory_dir"].replace("\\", "/").endswith("interop/memory")
    assert paths_res["paths"]["meme_overrides"].endswith("meme-overrides.json")

    code, status_res = _run(capsys, "ai", "status", "--root", str(tmp_path))
    assert code == 0 and status_res["ok"] is True
    assert "personas" in status_res
    assert "todos_slot0" in status_res
    assert "memory_active" in status_res
    assert "memes" in status_res
    assert "api_services" in status_res


def test_persona_cli_lifecycle_and_bundled_protection(capsys, tmp_path: Path) -> None:
    bundled_dir = discover_bundled_persona_dir(tmp_path)
    assert bundled_dir is not None and bundled_dir.is_dir()
    bundled_gentle = bundled_dir / "gentle.json"
    gentle_before = bundled_gentle.read_bytes()

    code, listed = _run(capsys, "persona", "list", "--root", str(tmp_path))
    assert code == 0 and listed["count"] >= 6
    assert any(p["id"] == "gentle" and p["source"] == "builtin" for p in listed["personas"])

    # dry-run 不写盘
    prompt_file = tmp_path / "p.txt"
    prompt_file.write_text("你是{name}，一只专业代码审查猫猫。", encoding="utf-8")
    code, dry = _run(
        capsys,
        "persona",
        "create",
        "--id",
        "code_cat",
        "--name",
        "审代码猫猫",
        "--description",
        "测试卡",
        "--prompt-file",
        str(prompt_file),
        "--activate",
        "--dry-run",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and dry["dry_run"] is True and dry["written"] is False
    assert not (tmp_path / "feature-data" / "ai.chat" / "personas" / "code_cat.json").exists()

    # 正式新建并激活
    code, created = _run(
        capsys,
        "persona",
        "create",
        "--id",
        "code_cat",
        "--name",
        "审代码猫猫",
        "--description",
        "测试卡",
        "--prompt-file",
        str(prompt_file),
        "--activate",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and created["written"] is True
    assert created["persona"]["id"] == "code_cat"
    assert Config.load(tmp_path, persist=False).get("ai_persona") == "code_cat"

    # 禁止使用保留名 custom 创建卡，但允许 activate custom
    code, bad_custom = _run(
        capsys,
        "persona",
        "create",
        "--id",
        "custom",
        "--name",
        "非法",
        "--prompt",
        "hello",
        "--root",
        str(tmp_path),
    )
    assert code == 1 and bad_custom["ok"] is False

    # 覆盖内置预设 gentle 只写用户目录，绝不修改随包文件
    code, ov = _run(
        capsys,
        "persona",
        "update",
        "gentle",
        "--name",
        "超级温柔",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and ov["overrides_builtin"] is True
    assert bundled_gentle.read_bytes() == gentle_before
    assert (tmp_path / "feature-data" / "ai.chat" / "personas" / "gentle.json").is_file()

    # reset 还原内置预设
    code, rst = _run(capsys, "persona", "reset", "gentle", "--root", str(tmp_path))
    assert code == 0 and rst["reset"] is True
    assert not (tmp_path / "feature-data" / "ai.chat" / "personas" / "gentle.json").exists()

    # 纯内置预设不可直接 delete
    code, bad_del = _run(capsys, "persona", "delete", "gentle", "--root", str(tmp_path))
    assert code == 1 and "只读内置预设" in bad_del["error"]

    # 删除用户卡
    code, deleted = _run(capsys, "persona", "delete", "code_cat", "--root", str(tmp_path))
    assert code == 0 and deleted["deleted"] is True and deleted["was_active"] is True


def test_todo_cli_lifecycle_hot_reload_and_settings_guard(capsys, tmp_path: Path) -> None:
    # todo_items 已标记 managed_by=petcore todo
    assert spec_for("todo_items").managed_by == "petcore todo"
    s_code = settings_main(["set", "todo_items", '["x"]', "--root", str(tmp_path)])
    s_out = json.loads(capsys.readouterr().out)
    assert s_code == 1 and "petcore todo" in s_out["error"]

    # 只读 list 不应物化 v2 文件
    v2_path = tmp_path / "feature-data" / "reminder.todo" / "todo-slot-0-v2.json"
    code, empty = _run(capsys, "todo", "list", "--root", str(tmp_path))
    assert code == 0 and empty["v2_exists"] is False and not v2_path.exists()

    # dry-run 新增也不物化文件
    code, dry = _run(
        capsys,
        "todo",
        "add",
        "测试干跑待办",
        "--kind",
        "daily",
        "--time",
        "09:30",
        "--dry-run",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and dry["dry_run"] is True and not v2_path.exists()

    # 正式新增每日定时待办 + 校验非法时间拒绝
    code, bad_time = _run(
        capsys,
        "todo",
        "add",
        "坏时间",
        "--kind",
        "daily",
        "--time",
        "99:99",
        "--root",
        str(tmp_path),
    )
    assert code == 1 and bad_time["ok"] is False

    code, added = _run(
        capsys,
        "todo",
        "add",
        "喝水拉伸",
        "--kind",
        "daily",
        "--time",
        "10:00",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and added["written"] is True and v2_path.is_file()
    todo_id = added["item"]["id"]

    # 模拟运行期 TodoStore 持有内存缓存，经 CLI 更新后 reload_if_changed() 能热感知
    live_store = TodoStore(tmp_path / "feature-data" / "reminder.todo", 0, [], lock_root=tmp_path)
    assert len(live_store.state["items"]) == 1

    code, updated = _run(
        capsys,
        "todo",
        "update",
        todo_id,
        "--title",
        "喝水拉伸升级版",
        "--time",
        "10:30",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and updated["schedule_changed"] is True
    assert live_store.reload_if_changed() is True
    assert live_store.state["items"][0]["title"] == "喝水拉伸升级版"
    assert live_store.state["items"][0]["time"] == "10:30"

    # next / toggle / archive / delete + slot 隔离
    code, nxt = _run(capsys, "todo", "next", "--root", str(tmp_path))
    assert code == 0 and nxt["next_reminder"] is not None

    code, tog = _run(capsys, "todo", "toggle", todo_id, "--root", str(tmp_path))
    assert code == 0 and tog["item"]["enabled"] is False

    code, arch = _run(capsys, "todo", "archive", todo_id, "--root", str(tmp_path))
    assert code == 0 and arch["item"]["archived"] is True

    code, active_only = _run(capsys, "todo", "list", "--root", str(tmp_path))
    assert code == 0 and active_only["count"] == 0 and active_only["total"] == 1

    code, unarch = _run(
        capsys, "todo", "archive", todo_id, "--unarchive", "--root", str(tmp_path)
    )
    assert code == 0 and unarch["item"]["archived"] is False

    code, slot1 = _run(
        capsys, "todo", "add", "二号宠专属", "--slot", "1", "--root", str(tmp_path)
    )
    assert code == 0 and slot1["slot"] == 1
    assert (tmp_path / "feature-data" / "reminder.todo" / "todo-slot-1-v2.json").is_file()

    code, deleted = _run(capsys, "todo", "delete", todo_id, "--root", str(tmp_path))
    assert code == 0 and deleted["total"] == 0


def test_memory_cli_secret_guard_and_crud(capsys, tmp_path: Path) -> None:
    # 严禁写入密钥类内容
    for secret in ("我的 key 是 sk-1234567890abcdef", "Bearer abcdefgh12345678", "api_key=secret999"):
        code, blocked = _run(
            capsys, "memory", "add", secret, "--character", "shenshen", "--root", str(tmp_path)
        )
        assert code == 1 and "密钥" in blocked["error"]

    # dry-run 不落盘
    code, dry = _run(
        capsys,
        "memory",
        "add",
        "主人喜欢在周四晚上喝热拿铁",
        "--importance",
        "85",
        "--pinned",
        "true",
        "--character",
        "shenshen",
        "--dry-run",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and dry["dry_run"] is True
    card_path = tmp_path / "interop" / "memory" / "shenshen" / "card.json"
    assert not card_path.exists()

    # 正式写入到 interop/memory/<char>/card.json
    code, added = _run(
        capsys,
        "memory",
        "add",
        "主人喜欢在周四晚上喝热拿铁",
        "--importance",
        "85",
        "--pinned",
        "true",
        "--character",
        "shenshen",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and added["written"] is True and card_path.is_file()
    entry_id = added["entry"]["id"]
    assert added["entry"]["pinned"] is True

    # search 只读且不递增 recall_count
    code, found = _run(
        capsys, "memory", "search", "热拿铁", "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and found["count"] == 1 and found["entries"][0]["id"] == entry_id
    assert MemoryStore(tmp_path / "interop" / "memory", "shenshen").find_entry(entry_id).recall_count == 0

    # update / delete / restore / tidy / stats / export
    code, upd = _run(
        capsys,
        "memory",
        "update",
        entry_id,
        "--text",
        "主人喜欢周四晚上喝无糖热拿铁",
        "--importance",
        "90",
        "--character",
        "shenshen",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and upd["entry"]["importance"] == 90

    code, deleted = _run(
        capsys, "memory", "delete", entry_id, "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and deleted["restorable"] is True

    code, active_list = _run(
        capsys, "memory", "list", "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and active_list["count"] == 0

    code, restored = _run(
        capsys, "memory", "restore", entry_id, "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and restored["entry"]["superseded_by"] == ""

    # 外部镜像条目拒绝 update，delete 走静音
    store = MemoryStore(tmp_path / "interop" / "memory", "shenshen")
    store.apply_external(
        "dsh",
        [{"origin": "dsh:1", "text": "外部同步的一条测试记忆"}],
        label="DSH",
    )
    ext_entry = next(e for e in store.load_card().entries if e.origin == "dsh:1")
    code, bad_upd = _run(
        capsys,
        "memory",
        "update",
        ext_entry.id,
        "--text",
        "想改外部",
        "--character",
        "shenshen",
        "--root",
        str(tmp_path),
    )
    assert code == 1 and "外部只读镜像" in bad_upd["error"]

    code, muted = _run(
        capsys, "memory", "delete", ext_entry.id, "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and muted["action"] == "muted_external"

    code, tidy_res = _run(
        capsys, "memory", "tidy", "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and tidy_res["ok"] is True

    code, stats_res = _run(
        capsys, "memory", "stats", "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and stats_res["stats"]["active"] >= 1

    code, exp_res = _run(
        capsys, "memory", "export", "--character", "shenshen", "--root", str(tmp_path)
    )
    assert code == 0 and exp_res["card"]["character"] == "shenshen"


def test_meme_cli_user_dir_and_bundled_sidecar_override(
    capsys, tmp_path: Path, monkeypatch
) -> None:
    # 1) 用户自定义目录：直接写 meme-manifest.json，不改动原图字节
    user_dir = tmp_path / "my-memes"
    user_dir.mkdir()
    img_a = user_dir / "happy.png"
    img_b = user_dir / "sleepy.gif"
    img_a.write_bytes(b"PNG-BYTES-A")
    img_b.write_bytes(b"GIF-BYTES-B")

    code, res = _run(
        capsys,
        "meme",
        "set-meta",
        "happy.png",
        "--caption",
        "开心转圈",
        "--tags",
        "happy,daily",
        "--keywords",
        "好耶,太棒了",
        "--dir",
        str(user_dir),
        "--root",
        str(tmp_path),
    )
    assert code == 0 and res["uses_override_file"] is False
    assert (user_dir / "meme-manifest.json").is_file()
    assert img_a.read_bytes() == b"PNG-BYTES-A"

    # 路径穿越与不存在文件必须拒绝
    code, bad_trav = _run(
        capsys,
        "meme",
        "set-meta",
        "../evil.png",
        "--caption",
        "x",
        "--dir",
        str(user_dir),
        "--root",
        str(tmp_path),
    )
    assert code == 1 and "非法文件名" in bad_trav["error"]

    # batch-meta 批量更新
    batch_file = tmp_path / "memes.json"
    batch_file.write_text(
        json.dumps(
            {
                "items": [
                    {"file": "sleepy.gif", "caption": "困到模糊", "tags": ["sleepy"]},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, batch_res = _run(
        capsys,
        "meme",
        "batch-meta",
        "--file",
        str(batch_file),
        "--dir",
        str(user_dir),
        "--root",
        str(tmp_path),
    )
    assert code == 0 and batch_res["applied_count"] == 1 and batch_res["total_custom_entries"] == 2

    code, listed = _run(
        capsys, "meme", "list", "--dir", str(user_dir), "--root", str(tmp_path)
    )
    assert code == 0 and listed["tagged_images"] == 2

    # 2) 随包只读目录：只写 <data_root>/meme-overrides.json，绝不向随包目录写 manifest
    fake_assets = tmp_path / "bundled_assets"
    bundled_dir = fake_assets / meme_images.DEFAULT_DIR
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "fish.png").write_bytes(b"FISH")
    monkeypatch.setattr(meme_images.paths, "legacy_asset_root", lambda: fake_assets)

    code, b_res = _run(
        capsys,
        "meme",
        "set-meta",
        "fish.png",
        "--caption",
        "大蓝肥鱼来啦",
        "--tags",
        "fish,meme",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and b_res["uses_override_file"] is True
    assert not (bundled_dir / "meme-manifest.json").exists()
    override_file = tmp_path / "meme-overrides.json"
    assert override_file.is_file()

    cat = meme_images.catalog(bundled_dir, override_path=override_file)
    assert cat.items[0].caption == "大蓝肥鱼来啦"
    assert cat.items[0].tags == ("fish", "meme")

    code, rm_res = _run(
        capsys, "meme", "remove-meta", "fish.png", "--root", str(tmp_path)
    )
    assert code == 0 and rm_res["removed"] is True


def test_api_service_cli_secret_blocking_and_hot_reload(capsys, tmp_path: Path) -> None:
    # 预设列表
    code, presets = _run(capsys, "api-service", "presets", "--root", str(tmp_path))
    assert code == 0 and presets["count"] >= 5

    # 严禁经 CLI 传 api_key / Authorization / sk- header
    code, bad_key = _run(
        capsys,
        "api-service",
        "upsert",
        "my-llm",
        "--payload",
        json.dumps(
            {
                "name": "Bad",
                "base_url": "https://api.example.com",
                "api_key": "sk-secret-12345678",
            }
        ),
        "--root",
        str(tmp_path),
    )
    assert code == 1 and "严禁" in bad_key["error"]

    code, bad_hdr = _run(
        capsys,
        "api-service",
        "upsert",
        "my-llm",
        "--base-url",
        "https://api.example.com",
        "--extra-headers",
        '{"Authorization": "Bearer sk-12345678"}',
        "--root",
        str(tmp_path),
    )
    assert code == 1 and bad_hdr["code"] == "api_header_secret"

    # 不安全的远端 HTTP 被拒
    code, bad_http = _run(
        capsys,
        "api-service",
        "upsert",
        "my-llm",
        "--base-url",
        "http://api.example.com",
        "--root",
        str(tmp_path),
    )
    assert code == 1 and bad_http["code"] == "api_endpoint_insecure"

    # 运行期 ApiStore 订阅热重载
    live_store = ApiStore(tmp_path)
    live_store.upsert(
        ApiService(
            service_id="initial",
            name="Initial",
            base_url="https://api.example.com",
            model="m0",
        )
    )
    notified: list[int] = []
    live_store.subscribe(lambda: notified.append(live_store.version()))

    # 从预设创建本地 Ollama 服务并激活
    code, up = _run(
        capsys,
        "api-service",
        "upsert",
        "local-ollama",
        "--preset",
        "ollama",
        "--model",
        "qwen2.5:7b",
        "--activate",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and up["written"] is True and up["service"]["model"] == "qwen2.5:7b"
    assert isinstance(up["service"]["has_key"], bool)
    assert "api_key" not in up["service"]
    assert Config.load(tmp_path, persist=False).get("ai_service") == "local-ollama"

    # live_store 热重载感知 CLI 写入
    assert live_store.reload_if_changed() is True
    assert notified and live_store.get("local-ollama") is not None
    assert live_store.get("local-ollama").model == "qwen2.5:7b"

    # 坏 api.json 不破坏内存已有服务
    (tmp_path / "api.json").write_text("{broken", encoding="utf-8")
    assert live_store.reload_if_changed() is False
    assert live_store.get("local-ollama") is not None

    # 恢复合法写入后 delete
    live_store.upsert(live_store.get("local-ollama"))
    code, deleted = _run(
        capsys, "api-service", "delete", "local-ollama", "--root", str(tmp_path)
    )
    assert code == 0 and deleted["deleted"] is True and deleted["keyring_untouched"] is True


def test_pets_cli_and_first_positional_no_collision(capsys, tmp_path: Path) -> None:
    cfg = Config.load(tmp_path, persist=True)
    cfg.set("active_pets", [0, 1])
    cfg.save()
    pet1 = Config.load(tmp_path, filename="config-pet-1.json", persist=True)
    pet1.set("scale", 1.25)
    pet1.save()

    code, listed = _run(capsys, "pets", "list", "--root", str(tmp_path))
    assert code == 0 and listed["active_slots"] == [0, 1] and listed["count"] == 2

    code, info1 = _run(capsys, "pets", "info", "--slot", "1", "--root", str(tmp_path))
    assert code == 0 and info1["pet"]["slot"] == 1 and info1["pet"]["scale"] == 1.25

    # 防误路由：todo 标题含 memory/persona/menu 关键字仍准确进入 todo
    code, added = _run(
        capsys,
        "todo",
        "add",
        "整理 memory 和 persona 还有 menu",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and "memory" in added["item"]["title"]


def test_ai_chat_runtime_hot_reloads_persona_and_meme_overrides(
    capsys, tmp_path: Path, monkeypatch
) -> None:
    from petcore.ui.ports import StorageAdapter
    from tests import test_petcore_ai_mod as ai_mod

    fake_assets = tmp_path / "bundled_assets"
    bundled_dir = fake_assets / meme_images.DEFAULT_DIR
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "fish.png").write_bytes(b"FISH")
    monkeypatch.setattr(meme_images.paths, "legacy_asset_root", lambda: fake_assets)

    context = ai_mod._context(tmp_path)
    context.ports.storage = StorageAdapter(tmp_path)
    runtime = ai_mod._create_host(context).runtime_factory(context)
    context.host.config.set("ai_meme_reply_enabled", True)

    # 先触发一次冷缓存
    before_cat = runtime._meme_catalog()
    assert before_cat.items[0].caption == "fish"

    # 通过 CLI 写随包目录侧边覆盖，runtime 下次读即刻失效并命中新元数据
    code, _ = _run(
        capsys,
        "meme",
        "set-meta",
        "fish.png",
        "--caption",
        "热重载蓝鱼",
        "--tags",
        "reload_tag",
        "--root",
        str(tmp_path),
    )
    assert code == 0
    after_cat = runtime._meme_catalog()
    assert after_cat.items[0].caption == "热重载蓝鱼"
    assert "reload_tag" in after_cat.items[0].tags

    # 通过 CLI 新建并更新用户人格卡，runtime 立刻可见
    code, _ = _run(
        capsys,
        "persona",
        "create",
        "--id",
        "hot_card",
        "--name",
        "热更新卡",
        "--prompt",
        "你是{name}，第一版热更新测试。",
        "--root",
        str(tmp_path),
    )
    assert code == 0
    context.host.config.set("ai_persona", "hot_card")
    assert "第一版热更新测试" in runtime._prompt()

    code, _ = _run(
        capsys,
        "persona",
        "update",
        "hot_card",
        "--prompt",
        "你是{name}，第二版即时刷新测试。",
        "--root",
        str(tmp_path),
    )
    assert code == 0
    assert "第二版即时刷新测试" in runtime._prompt()
