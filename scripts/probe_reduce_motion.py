"""只读探针：这台机器现在到底允不允许动效（不改系统设置、不建面板、不跑业务）。

用途：把"系统减少动画"这一档的**真实平台读数**取出来，贴进报告。它不写任何文件、
不改注册表、不启动 Harness、不碰用户数据。

跑法（两档各一次，**B 档必须在新进程里跑**）：

```
# A 档：Windows「设置 › 辅助功能 › 视觉效果 › 动画效果 = 开」
QT_QPA_PLATFORM=windows python scripts/probe_reduce_motion.py

# B 档：同一开关改成「关」，然后**新开一个进程**再跑同一条命令
```

也可以不带 `QT_QPA_PLATFORM`（默认就是 windows 平台）。`offscreen` 下三项 `UIEffect`
恒为 False，**那不是**真实 Windows 的证据，只说明离屏渲染器永远走"不动"这一支。

`--watch` 会在同一进程里隔 N 秒再读一次：若两次相同，说明这一档是**进程/窗口重建后
生效**，不要在测试里假装它是实时热更新的。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _read(qapp_class, theme_mod) -> dict:
    effects = {effect.name: bool(qapp_class.isEffectEnabled(effect))
               for effect in theme_mod.MOTION_EFFECTS}
    return {
        "effects": effects,
        "animations_enabled": theme_mod.system_animations_enabled(),
        "motion_ms": theme_mod.motion_ms(),
        "motion_ms_enter": theme_mod.motion_ms(theme_mod.MOTION_ENTER_MS),
    }


def _print(label: str, qapp_class, theme_mod) -> None:
    from PySide6 import __version__ as qt_version

    snapshot = _read(qapp_class, theme_mod)
    print(f"--- {label} ---")
    print(f"platformName      : {qapp_class.platformName()}")
    print(f"Qt version        : {qt_version}")
    for name, value in snapshot["effects"].items():
        print(f"UIEffect {name:<22}: {value}")
    print(f"animations_enabled: {snapshot['animations_enabled']}")
    print(f"motion_ms()       : {snapshot['motion_ms']}")
    print(f"motion_ms(ENTER)  : {snapshot['motion_ms_enter']}")
    print()


def main(argv: list[str]) -> int:
    from PySide6.QtWidgets import QApplication

    from pet.assistant import theme

    watch = 0.0
    if "--watch" in argv:
        index = argv.index("--watch")
        try:
            watch = float(argv[index + 1])
        except (IndexError, ValueError):
            watch = 3.0
    app = QApplication.instance() or QApplication([])
    _print("first read", QApplication, theme)
    if watch > 0:
        print(f"（{watch:.0f} 秒后再读一次：现在去改系统开关，看它是否实时生效）")
        time.sleep(watch)
        _print("second read", QApplication, theme)
        print("两次数值相同 = 这一档在进程/窗口重建后生效；不同 = 平台是实时读的。")
    # 只读：不建面板、不跑业务、不留线程
    app.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
