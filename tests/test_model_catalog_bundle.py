# -*- coding: utf-8 -*-
"""随包**已验证模型目录**的产物守卫：目录必须在包里，且四个构建脚本都带上它。

为什么单独一条守卫：PyInstaller 把 `.py` 打进 PYZ，`pet/model_catalog/catalog.json`
是**数据文件**，只能靠构建参数的 `--add-data` 带进去（今天由
`scripts/packaging_datas.py` 从 `pet/` 派生，不再手写在三个脚本里）。少一条的后果不是
"功能弱一点"——冻结产物里 `model_catalog.state()` 会变成 `missing`，界面退回"窗口未知"，
而且**没有任何报错**：正是 AGENTS 里记过的那类静默降级（`pet/chat/module.toml` 那次
构建阻塞同型）。
"""
from __future__ import annotations

import json
from pathlib import Path

from tests.test_module_manifest import handwritten_add_data, load_packaging_datas

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "pet" / "model_catalog" / "catalog.json"


def test_the_catalog_is_a_real_file_next_to_its_package():
    assert CATALOG.is_file(), "随包目录不见了：界面会退回「窗口未知」而不是报错"
    assert (ROOT / "pet" / "model_catalog" / "__init__.py").is_file(), (
        "目录所在目录必须是可以 importlib.resources 定位的包")
    payload = json.loads(CATALOG.read_text(encoding="utf-8"))
    assert payload["models"], "目录空着等于没做（常用模型要真的收进来）"


BUILD_SCRIPTS = (
    ROOT / "scripts" / "build_onedir.ps1",
    ROOT / "scripts" / "build_linux.sh",
    ROOT / "scripts" / "build_macos.sh",
)


def test_every_build_script_ships_the_catalog_directory():
    """**真正被使用的那份清单**要带它。

    2026-11-24 的教训：四个 `dsh-pet-standalone-*.spec` 里补过这一条、守卫也绿了，
    但打包走的是构建脚本里那份内联 `--add-data` 清单——spec 早就不被任何构建脚本引用，
    于是"测试绿、产物缺"两条同时成立。

    那份内联清单现在也只剩一份实现（`scripts/packaging_datas.py`，从 `pet/` 派生），
    所以判据改成「派生结果里有它 + 三端脚本里没有手写的第二份」：前者盯产物面，
    后者盯"又有人把清单抄回脚本"。
    """
    assert all(script.is_file() for script in BUILD_SCRIPTS), (
        [str(s) for s in BUILD_SCRIPTS if not s.is_file()])
    datas = load_packaging_datas()
    for variant in ("webm", "webm-chat"):
        sources = {entry.source for entry in datas.entries_for(variant)}
        assert any(source.startswith("pet/model_catalog/") for source in sources), (
            f"{variant} 没带 pet/model_catalog：冻结产物里目录会静默缺失")
    for script in BUILD_SCRIPTS:
        handwritten = handwritten_add_data(script, "model_catalog")
        assert not handwritten, (
            f"{script.name} 里又出现了手写的 model_catalog 数据行（{handwritten}）——"
            "只能从 scripts/packaging_datas.py 取")

