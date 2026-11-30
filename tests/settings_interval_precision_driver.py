# -*- coding: utf-8 -*-
"""「自说自话间隔」精度用例的子进程驱动器（`test_settings_self_talk_interval_precision.py` 用）。

为什么走进程边界：设置窗 `_write_config` 会走到 `warm_click_sound_effects`，
在共享的套件进程里碰真实音频设备是既有崩溃源（`tests/conftest.py` 关于
`close()`/`_write_config` 的注释、`tests/settings_realmodal_driver.py` 的先例）；
而 Qt 对象树在套件进程里的拆除史也有原生段错误记录。所以按 AGENTS「Qt 回归用真实
事件循环和进程边界」：本驱动器自己建 `QApplication` 与真 `ModernSettingsDialog`，
做完一次真保存，把**磁盘上的结果**打成一行 `RESULT {json}`，然后 `os._exit(0)`。

用法：
    python tests/settings_interval_precision_driver.py <base_dir> <min> <max> [--edit-min V] [--edit-max V]
输出：一行 ``RESULT {json}``，字段见 `result`。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _emit(result) -> None:
    sys.stdout.write("RESULT " + json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    os._exit(0)


def main() -> None:
    argv = sys.argv[1:]
    if len(argv) < 3:
        _emit({"error": "usage: <base_dir> <min> <max> [--edit-min V] [--edit-max V]"})
        return
    base, minimum, maximum = argv[0], float(argv[1]), float(argv[2])
    edit_min = edit_max = None
    index = 3
    while index < len(argv):
        if argv[index] == "--edit-min":
            edit_min = float(argv[index + 1])
            index += 2
        elif argv[index] == "--edit-max":
            edit_max = float(argv[index + 1])
            index += 2
        else:
            index += 1

    from PySide6.QtWidgets import QApplication

    # 与 conftest 同规的音频桩：headless 环境不许碰真实音频设备（`_write_config`
    # 会预热点击音效）。
    try:
        from PySide6.QtMultimedia import QMediaPlayer, QSoundEffect

        QSoundEffect.play = lambda self: None
        QSoundEffect.setSource = lambda self, source: None
        QMediaPlayer.play = lambda self: None
    except Exception:  # noqa: BLE001 - 没有 QtMultimedia 时本用例不需要它
        pass

    from pet import modern_settings_dialog as settings_mod
    from pet import settings_pet_controls as pet_controls
    from pet.config import Config

    app = QApplication([])
    config = Config(base=base)
    config.set("self_talk_min_interval", minimum)
    config.set("self_talk_max_interval", maximum)
    saved_seed = config.save()

    settings_mod.autostart_mod.is_enabled = lambda: False
    pet_controls._is_overlay_topology = lambda: True
    dialog = settings_mod.ModernSettingsDialog(Config(base=base), include_ai=False)
    shown_at_open = {"min": dialog.min_spin.value(), "max": dialog.max_spin.value()}
    text_at_open = {"min": dialog.min_spin.text(), "max": dialog.max_spin.text()}
    if edit_min is not None:
        dialog.min_spin.setValue(edit_min)
    if edit_max is not None:
        dialog.max_spin.setValue(edit_max)
    wrote = bool(dialog._write_config())

    slot = Path(dialog.config.dir) / "config-slot-0.json"
    persisted = json.loads(slot.read_text(encoding="utf-8")) if slot.is_file() else {}
    _emit({
        "seeded": {"min": minimum, "max": maximum, "save": saved_seed},
        "shownAtOpen": shown_at_open,
        "textAtOpen": text_at_open,
        "edited": {"min": edit_min, "max": edit_max},
        "wrote": wrote,
        "persisted": {
            "min": persisted.get("self_talk_min_interval"),
            "max": persisted.get("self_talk_max_interval"),
        },
        "slotFile": str(slot),
    })


if __name__ == "__main__":
    main()
