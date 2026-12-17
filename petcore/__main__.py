"""模块入口（`python -m petcore`）。

执行顺序：Python 先加载 `petcore/__init__.py`（记下启动时间戳 `BOOT_T0`），
再进入本文件，把进程控制权直接交给 `petcore.cli.main()`（类似 C++ 里只负责
转发 argc/argv 的薄壳 `main()` 函数）。
"""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
