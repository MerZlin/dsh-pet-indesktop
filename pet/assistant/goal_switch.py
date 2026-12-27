# -*- coding: utf-8 -*-
"""自动续作开关（**零 Qt**）。

为什么单独一格：这一条配置在 headless 里也要读——`harness_session.with_budget_args` 按它
决定要不要给回合加预算参数。它原来和 `goal_autocontinue` 的 QObject 住在同一个模块，
于是一次纯配置读取就把整条 PySide6 拉进了 `python -m pet --agent ...`（headless 契约是
"连 PySide6 都不导入"，缺 Qt 的机器上这就是启动失败点）。

这里只有两个事实：键名、它现在算什么。谁要读它都从这里读；面板那个类仍住在
`goal_autocontinue`，两边不各留一份默认值。
"""

KEY = "assistant_goal_autocontinue"


def enabled(config):
    # 没有配置对象（headless / stdio 宿主、测试替身）时按默认值走：一条终态钩子
    # 不该因为"这个宿主没有面板配置"就抛 AttributeError，把整条收尾路径打断。
    if config is None:
        return True
    getter = getattr(config, "get", None)
    if getter is None:
        return True
    return bool(getter(KEY, True))
