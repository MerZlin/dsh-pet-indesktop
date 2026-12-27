# -*- coding: utf-8 -*-
"""受控执行：授权档位（`confirm` / `always`）与免确认执行记录（2026-10-25）。

**这一层只跳过那张确认卡片，别的一道闸都不动。** 用户的原话是「应该给个完全授权
的模式，不然做一点自动化任务用户还要一直点授权」，产品裁决因此是两档、持久、可随时
关回：`confirm`（默认，逐条确认）与 `always`（免确认执行）。四件事必须分清：

1. **能力 ≠ 授权**：`chat_agent_exec` 决定"能不能执行"，`chat_agent_exec_trust_mode`
   只决定"执行前要不要问一句"。关掉执行开关，`always` 也一个配方都跑不了。
2. **授权 ≠ 无约束**：确认预算（用户回合 3 次 / 定时任务 1 次）、默认回合约 120 秒后
   不再受理新执行（长配方另按自身上限，当前最高 600 秒，耗时仍计入回合）、单槽、指纹账本、工作区围栏、
   身份重算、禁用 latch、审计链全部照旧。被 latch 时照样 `denied_exec_disabled` 且
   不弹卡；第 4 次执行照样 `denied_budget`。
3. **免确认记录必须 fail-closed**：`always` 下先写一条免确认记录并 `flush + fsync`，
   写成功才批准；写不出去就回落弹卡（fail-closed：证明不了"这次是免确认执行"，
   就不许免确认执行）。
4. **记录只放关联键**：`request_id` / `recipe_id` / 风险档 / 请求摘要 / 档位，**没有
   argv，也没有任何参数正文**——这份文件的用途是"事后能对上号"，不是命令历史。
5. **授权只认已经落盘的那一份（2026-10-25 复审 P0-1）**：`trust_active()` 读
   `Config.persisted_get`（最后一次成功保存/读取的基线），不读未保存的草稿。`set()` 只改
   共享内存，写盘要等目录锁、还可能失败；运行态若跟着内存走，那么「set 完成 → 还在等
   锁」这段窗口里 worker 已经能免确认执行了。于是发布顺序是**先落盘、后生效**，
   写盘失败/进行中时运行态**全程**仍是 `confirm`，不靠"失败回滚"假装事务。

`confirm` 档必须与今天**逐位相同**：未授权时 `ask()` 原样转发给内层 broker，不写任何
记录、不改任何返回值、不碰 `window`。`always` 档也不 `window.start()`：没有展示就没有
deadline，批准不能被误判成「迟到点击」。

**写文件的三档授权（2026-10-31，P7）**。执行有逐次确认，写文件此前**一个确认都没有**
（`chat_agent_write_enabled` 一开就全放行）。本模块因此多一层**写授权**（同样是"问不问
"，不是"能不能"）：

1. 三档封闭集合：``confirm``（逐条确认）/ ``workspace``（工作区内免确认）/ ``always``
   （完全免确认）。脏值一律落**最严**档，与 :func:`trust_mode` 同一条口径。
2. **破坏性写 ≠ 新增写**：覆盖已有文件、移动（源真的被删掉）比新建危险，``workspace``
   档只给新增开门（见 :data:`WRITE_TRUST_TABLE`）。
3. **无确认面 fail-closed**：要确认而没人能答 → 一次都不许写，理由可读（原因码复用
   ``no_surface`` / ``denied_by_user``，不新造）。
4. **免确认要有记录**：``always`` / ``workspace`` 下没问就写的那一次，先写一条
   :data:`WRITE_RECORD_FILENAME` 记录（flush + fsync）；写不出去就**回落确认**
   （证明不了"这次是授权过的写"，就不许免确认地写）。记录面**默认关**：今天没有任何
   读侧消费者，而默认档是 ``always``，打开它等于给每一次写白加一次 `fsync`
   （真实数字与本批的取舍见 `docs/PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md`）。
5. 这一层只决定问不问：工作区围栏、备份链、``fs_undo``、原子写、审计一个字都没动。
   ``fs_undo`` 是自己那次改动的回滚，**不进**授权层（任何档位都不问）。

**写授权有自己的落盘载体了**（2026-10-31 第二批）：`chat_agent_write_trust_mode`
（`pet/config.py` 出厂默认 ``always``）进了 ``_AUTHORIZATION_RULES``，所以
:func:`write_trust_persisted` 读的是 ``Config.persisted_get`` 那一份——**先落盘、后生效**，
与 :func:`trust_active` 同一条口径；未保存的草稿、写盘进行中、写盘失败时运行态都还是
上一档。缺键取**出厂默认**（``always`` = 引入本层之前的行为），脏值/读失败取**最严**
（``confirm``）：这两件事不一样，混成一个常量就会把每个升级用户的一次读失败变成
"功能关掉"。

本模块零 Qt（`tests/test_architecture.py` 守卫）：它被协调器线程直接调用，跑在没有窗口
的进程里也要能完整验证。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

from ..agent_exec.confirm import (
    DECISION_ALLOW,
    ConfirmBroker,
    ConfirmDeadline,
    ConfirmDecision,
    ConfirmPresentation,
)

log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_TRUST_MODE",
    "DEFAULT_WRITE_TRUST",
    "RECENT_TAIL_BYTES",
    "RECORD_FILENAME",
    "RECORD_ROTATE_BYTES",
    "STRICTEST_WRITE_TRUST",
    "TRUST_ALWAYS",
    "TRUST_CONFIRM",
    "TRUST_MODES",
    "TrustConfirmBroker",
    "WRITE_ALLOW",
    "WRITE_ASK",
    "WRITE_KINDS",
    "WRITE_KIND_CREATE",
    "WRITE_KIND_MOVE",
    "WRITE_KIND_OVERWRITE",
    "WRITE_RECORD_FILENAME",
    "WRITE_TRUST_ALWAYS",
    "WRITE_TRUST_CONFIRM",
    "WRITE_TRUST_KEY",
    "WRITE_TRUST_MODES",
    "WRITE_TRUST_TABLE",
    "WRITE_TRUST_WORKSPACE",
    "append_write_record",
    "read_recent",
    "trust_active",
    "trust_log_path",
    "trust_mode",
    "trust_mode_for",
    "trust_mode_persisted",
    "write_decision",
    "write_record_path",
    "write_tier_copy",
    "write_trust",
    "write_trust_persisted",
]

TRUST_CONFIRM = "confirm"
TRUST_ALWAYS = "always"
TRUST_MODES = frozenset({TRUST_CONFIRM, TRUST_ALWAYS})
DEFAULT_TRUST_MODE = TRUST_CONFIRM

# ---- 写文件的三档授权（P7，2026-10-31）------------------------------------
#: 逐条确认：每一次写（含新建）都要一次授权。
WRITE_TRUST_CONFIRM = "confirm"
#: 工作区内免确认：**新建**不问，覆盖已有文件/移动文件要一次授权。
WRITE_TRUST_WORKSPACE = "workspace"
#: 完全免确认：多危险都不问（等于引入写授权之前的行为）。
WRITE_TRUST_ALWAYS = "always"
WRITE_TRUST_MODES = frozenset({WRITE_TRUST_CONFIRM, WRITE_TRUST_WORKSPACE, WRITE_TRUST_ALWAYS})
#: 归一化兜底与"没有载体"时的缺省**不是同一个东西**：
#: - :data:`STRICTEST_WRITE_TRUST` 管"写进来的脏值"——不认识的形态一律按最严处理；
#: - :data:`DEFAULT_WRITE_TRUST` 管"根本没有这个键"——它必须等于**引入写授权之前**的
#:   逐调用行为（``always``）。把缺省改成 `confirm` 会让每一个升级上来的用户的所有
#:   `fs_edit` 被拒，那是把功能关掉，不是安全加固（见 `docs/SETTINGS-CHANGE-GATES.md`
#:   与本批报告）。两个常量在 `pet/config.py::_AUTHORIZATION_RULES` 里有同一份对应值，
#:   `tests/test_write_trust_end_to_end.py` 钉住它们相等。
STRICTEST_WRITE_TRUST = WRITE_TRUST_CONFIRM
DEFAULT_WRITE_TRUST = WRITE_TRUST_ALWAYS

#: 写授权档位的落盘键（唯一真值；`agent_tools.WRITE_TRUST_KEY` 是它的别名）。
WRITE_TRUST_KEY = "chat_agent_write_trust_mode"

#: 一次写的危险类：新建 < 覆盖已有文件 ≈ 移动（源真的被删掉）。
WRITE_KIND_CREATE = "create"
WRITE_KIND_OVERWRITE = "overwrite"
WRITE_KIND_MOVE = "move"
WRITE_KINDS = frozenset({WRITE_KIND_CREATE, WRITE_KIND_OVERWRITE, WRITE_KIND_MOVE})

#: 授权判定的两个取值（没有第三个：面在不在由调用方翻译成"拒绝"）。
WRITE_ALLOW = "allow"
WRITE_ASK = "ask"

#: 档位 × 危险类 → 判定。**只有这里一处真值**，`agent_write` 与设置页文案都读它。
WRITE_TRUST_TABLE = {
    WRITE_TRUST_CONFIRM: {
        WRITE_KIND_CREATE: WRITE_ASK,
        WRITE_KIND_OVERWRITE: WRITE_ASK,
        WRITE_KIND_MOVE: WRITE_ASK,
    },
    WRITE_TRUST_WORKSPACE: {
        WRITE_KIND_CREATE: WRITE_ALLOW,
        WRITE_KIND_OVERWRITE: WRITE_ASK,
        WRITE_KIND_MOVE: WRITE_ASK,
    },
    WRITE_TRUST_ALWAYS: {
        WRITE_KIND_CREATE: WRITE_ALLOW,
        WRITE_KIND_OVERWRITE: WRITE_ALLOW,
        WRITE_KIND_MOVE: WRITE_ALLOW,
    },
}

#: 每一档对写文件意味着什么（设置页与报告共用这一份措辞，不许两处各写一句）。
#: 写文件授权三档的一句话（设置页那颗分段按钮的 tooltip / 读屏说明读的就是这一份）。
#: 2026-11-23 统一词表：三档改成「每次写都问 / 覆盖、移动才问 / 都不问」——改前第一档叫
#: 「逐条确认」，与执行档的旧名字撞在同一个词上，用户没法从字面分出这两者在管什么。
WRITE_TIER_COPY = {
    WRITE_TRUST_CONFIRM: "每次写都问：新建、覆盖已有文件、移动文件之前都会先问你一次。",
    WRITE_TRUST_WORKSPACE: "覆盖、移动才问：新建不问，覆盖已有文件和移动文件之前会先问你一次。",
    WRITE_TRUST_ALWAYS: "都不问：新建、覆盖、移动都不问（工作区外的写入一律拒绝，改写有备份、能撤销）。",
}

#: 免确认记录文件名（在 `config.dir` 下；与执行审计共用同一个目录，不另开子目录）。
RECORD_FILENAME = "exec-trust.jsonl"
#: 写授权的免确认记录（**另一个文件**：执行与写是两件事，混在一份里读侧就分不开了）。
WRITE_RECORD_FILENAME = "write-trust.jsonl"
#: 超过这个大小就在追加前尽力轮转成 `.1`（记录是**旁证**而不是账本，轮转允许丢旧行）。
RECORD_ROTATE_BYTES = 512 * 1024
#: `read_recent` 只读文件尾这么多字节（状态对话框用，不需要全量）。
RECENT_TAIL_BYTES = 8 * 1024


def trust_mode(value) -> str:
    """档位归一化：**只有精确的 ``always`` 开门**，其余一切回落 ``confirm``。

    这一条是本层最重要的一行代码：任何"看起来像真值"的形态（``True`` / ``1`` /
    ``"true"`` / ``"on"`` / ``"yes"`` / ``["always"]`` / ``{...}`` / ``""`` / ``None``）
    都不构成授权——免确认执行只能来自用户显式拨那个开关。

    ``str()`` 在前（同配置层的 `_clean_exec_trust_mode`）：json 合法脏值可能是 list/dict，
    直接成员判断会抛 ``TypeError: unhashable type``。首尾空白与大小写由 ``strip().lower()``
    收敛（用户手写 `` Always `` 不该被当成脏值丢掉）。幂等。
    """
    text = str(value if value is not None else "").strip().lower()
    return text if text in TRUST_MODES else DEFAULT_TRUST_MODE


def trust_mode_for(config) -> str:
    """从配置读档位（读不到/读崩 → ``confirm``：读不出授权就不算授权）。"""
    if config is None:
        return DEFAULT_TRUST_MODE
    try:
        raw = config.get("chat_agent_exec_trust_mode", DEFAULT_TRUST_MODE)
    except Exception:  # noqa: BLE001 - 配置读崩只影响授权：按逐条确认处理
        log.warning("读取授权档位失败（按逐条确认处理）", exc_info=True)
        return DEFAULT_TRUST_MODE
    return trust_mode(raw)


def trust_mode_persisted(config) -> str:
    """从配置读**已经落盘**的档位（未保存的草稿不算；读不到 → ``confirm``）。

    这是运行态唯一该读的那一份（2026-10-25 复审 P0-1）：`set()` 改的是共享内存，
    写盘要等目录锁、还可能失败。若授权跟着内存走，那么「set 完成 → 还卡在写盘」这段
    窗口里 worker 已经能免确认执行，而这正是要堵的那一段。`Config.persisted_get`
    返回的是最后一次成功保存/读取的基线，所以：

    - 写盘**进行中** → 仍是改之前那一档；
    - 写盘**失败** → 仍是改之前那一档（不靠"失败回滚"来假装事务）；
    - 写盘**成功** → 基线已经换成新值，运行态随之生效（这才是"发布"）。

    没有这个读口的配置对象（测试替身 / 每宠快照视图）回落 ``trust_mode_for``：
    那些对象没有"草稿"概念，读到的就是它们唯一的那份真值。
    """
    if config is None:
        return DEFAULT_TRUST_MODE
    reader = getattr(config, "persisted_get", None)
    if callable(reader):
        try:
            raw = reader("chat_agent_exec_trust_mode", DEFAULT_TRUST_MODE)
        except Exception:  # noqa: BLE001 - 读崩只影响授权：按逐条确认处理
            log.warning("读取已落盘授权档位失败（按逐条确认处理）", exc_info=True)
            return DEFAULT_TRUST_MODE
        return trust_mode(raw)
    return trust_mode_for(config)


def trust_active(config) -> bool:
    """运行态此刻是否**免确认执行**（只回答这一件事，不含 `chat_agent_exec` 总开关）。

    读的是**已经落盘**的档位（见 :func:`trust_mode_persisted`）：写盘还没成功的档位
    不构成授权。
    """
    return trust_mode_persisted(config) == TRUST_ALWAYS


def write_trust(value) -> str:
    """写授权档位归一化：**只有精确的档位名才被认**，其余一切回落最严的 ``confirm``。

    与 :func:`trust_mode` 同一条口径（``str()`` 在前，免得 json 脏值 list/dict 抛
    ``TypeError``；首尾空白与大小写由 ``strip().lower()`` 收敛）。区别只在**兜底值**：
    执行的兜底是 ``confirm``（执行本来就是"逐条问"），写的兜底也是 ``confirm``
    （最严），而"没有这个键"的缺省是 :data:`DEFAULT_WRITE_TRUST`——两者是不同的东西，
    见 :func:`write_trust_persisted` 与模块文档。
    """
    text = str(value if value is not None else "").strip().lower()
    return text if text in WRITE_TRUST_MODES else STRICTEST_WRITE_TRUST


def write_trust_persisted(config) -> str:
    """从配置读**已经落盘**的写授权档位（未保存的草稿不算）。

    与 :func:`trust_mode_persisted` 是同一条"先落盘、后生效"口径，理由也一模一样
    （2026-10-25 复审 P0-1）：`set()` 改的是共享内存，写盘要等目录锁、还可能失败；
    运行态若跟着内存走，那么「用户点了逐条确认 → 还在等锁」这段窗口里 worker 已经能
    免确认地写盘了。`Config.persisted_get` 返回最后一次成功保存/读取的基线，所以：

    - 写盘**进行中/失败** → 仍是改之前那一档；
    - 写盘**成功** → 基线换成新值，下一次写立刻按新档位判（不需要重启、不需要重建注册表，
      因为档位提供者是**每次写现读**的可调用对象，见 `agent_write.WriteAuthorizer.tier`）。

    读不到/读崩 → ``confirm``（最严）；没有 ``persisted_get`` 的配置对象（测试替身 /
    每宠快照视图）回落 ``get``——那些对象没有"草稿"概念，读到的就是它们唯一那份真值。
    缺键的缺省值是 :data:`DEFAULT_WRITE_TRUST`（由配置层的 cleaner 给），所以升级上来的
    用户不需要先打开设置页确认一次才不会写不动。

    **三种"读不到"要分清**（2026-10-31 实测踩到的那一条）：

    1. ``config is None``，或这个对象**根本没有读口**（既没有 ``persisted_get`` 也没有
       ``get``）→ 它不携带策略，等价于"没有这个键" ⇒ 出厂默认。生产里真实发生的是
       身份不同：`pet/chat/providers.py` 的 ``stream()`` 拿的是 ``ProviderConfig``
       （provider 级形状，一个 ``chat_agent_*`` 键都没有），而策略在**本回合真实配置**上
       ——所以档位由运行环境交进来的 ``tier_provider`` 给（见
       `agent_tools.build_agent_runtime`），这条兜底只服务"没接线"的装配与测试替身，
       它的结果就是引入本层之前的行为。
    2. 有读口、**读崩了**（锁、IO、坏内容）→ 最严 ``confirm``：那是真的"读不到授权"，
       与 ``reload()`` 撞锁同一条 fail-closed 口径。
    3. 读到了、但值是脏的 → 由 :func:`write_trust` 收口成最严。
    """
    if config is None:
        return DEFAULT_WRITE_TRUST
    reader = getattr(config, "persisted_get", None)
    getter = getattr(config, "get", None)
    if not callable(reader) and not callable(getter):
        # 这个对象不携带策略（见文档第 1 条）：不是"读失败"，是"没有这一项"。
        return DEFAULT_WRITE_TRUST
    try:
        if callable(reader):
            raw = reader(WRITE_TRUST_KEY, None)
        else:
            raw = getter(WRITE_TRUST_KEY, None)
    except Exception:  # noqa: BLE001 - 读崩只影响授权：按最严处理
        log.warning("读取已落盘写授权档位失败（按逐条确认处理）", exc_info=True)
        return STRICTEST_WRITE_TRUST
    if raw is None:
        # 键不存在（或读口给不出值）：那是"用户从没选过"，不是"用户选了最严"。
        return DEFAULT_WRITE_TRUST
    return write_trust(raw)


def write_decision(tier, kind) -> str:
    """一次写要不要先问：``allow``（不问就写）或 ``ask``（先问）。

    **未知即确认**：不认识的档位按最严处理（:func:`write_trust` 已经收口），不认识的
    危险类也一律 ``ask``——没有"证明过安全"的理由就不许默认放行。纯内存查表。
    """
    table = WRITE_TRUST_TABLE.get(write_trust(tier))
    if not table:
        return WRITE_ASK
    return table.get(str(kind or "").strip().lower(), WRITE_ASK)


def write_tier_copy(tier) -> str:
    """这一档对**写文件**意味着什么（一句人话；设置页直接贴，别再手写一份）。"""
    return WRITE_TIER_COPY[write_trust(tier)]


def write_record_path(config_dir) -> Path:
    """写授权记录文件路径（`config.dir` 下；目录为空时只是一个相对名，不会被写）。"""
    text = str(config_dir or "").strip()
    return (Path(text) / WRITE_RECORD_FILENAME) if text else Path(WRITE_RECORD_FILENAME)


def append_write_record(config_dir, record: dict) -> bool:
    """追加一条**写授权**记录（flush + fsync），返回是否真的落盘。

    写不出去 → ``False``，调用方必须回落"问一句"（fail-closed：证明不了"这次是授权
    过的写"，就不许免确认地写）。空目录同样 ``False``——没有地方落证据，就没有授权。

    记录里**只放关联键**（工具/危险类/档位/目标路径的摘要），没有路径正文，也没有被写
    的内容：这份文件的用途是"事后能对上号"，不是文件历史。
    """
    text = str(config_dir or "").strip()
    if not text:
        log.warning("写授权记录没有可写目录（按未授权处理：回落确认）")
        return False
    return _write_json_line(write_record_path(text), record)


def trust_log_path(config_dir) -> Path:
    """免确认记录文件路径（`config.dir` 下；目录为空时只是一个相对名，不会被写）。"""
    text = str(config_dir or "").strip()
    return (Path(text) / RECORD_FILENAME) if text else Path(RECORD_FILENAME)


def read_recent(config_dir, limit: int = 5) -> list[dict]:
    """读**最近的免确认执行记录**（最新在前）。

    只读文件尾 ≤ :data:`RECENT_TAIL_BYTES`：这是一份旁证文件，不是账本，没必要为了
    显示 5 条去解析几十 KB。截断处可能留下半行（进程被杀、轮转竞态），坏行与半行
    一律跳过而不抛——读不出来由调用方如实显示"读不到"，不许假装没有记录。

    **边界（2026-10-25 复审 P2-1）**：

    - 长度与内容是**同一个句柄**（`fstat` + `read`）：先 `stat` 路径再另 `open` 会在轮转
      竞态下量到旧代、读到新代（或反之），于是"读空"或者读错一代；
    - 读取**有界**：只读 `fstat` 看到的那一段。无长度 `read()` 会把 stat 之后并发追加
      进来的记录一起读进来——那不是这次快照，"最近 N 条"会越界；
    - 只读**当前**文件、不回看 `.1`：轮转之后最近记录可能不足 5 条，这是设计取舍
      （旁证文件不做账本式回放），不是读取失败。
    """
    text = str(config_dir or "").strip()
    if not text:
        return []
    path = trust_log_path(text)
    try:
        handle = path.open("rb")
    except OSError:
        return []
    with handle:
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            log.warning("读取免确认记录失败：%s", path, exc_info=True)
            return []
        if size <= 0:
            return []
        start = max(0, size - RECENT_TAIL_BYTES)
        try:
            handle.seek(start)
            chunk = handle.read(size - start)
        except OSError:
            log.warning("读取免确认记录失败：%s", path, exc_info=True)
            return []
    lines = chunk.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 首行可能是被截断的半行
    try:
        bound = max(0, int(limit))
    except (TypeError, ValueError):
        bound = 5
    if bound == 0:
        return []
    records: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict) or item.get("kind") != "auto":
            continue
        records.append(item)
    return list(reversed(records[-bound:]))


class TrustConfirmBroker(ConfirmBroker):
    """按档位决定「弹卡还是直接放行」的确认面包装器。

    `inner` 是真正的确认面（产品里是 `pet/chat/exec_confirm.QtConfirmBroker`）。
    它在**每次 `ask()` 时**才被问到档位（`trust_provider` 是闭包，不是构造期快照），
    所以用户在设置里改档位之后下一次执行立刻生效，不需要重启。

    观测口（`surface_available` / `presented` / `dialog_for` / 测试用的
    `ask_count` / `answer` / `wait_until_asked` …）一律透传给内层：包装器不是第二个
    真值，诊断与测试读到的必须是真确认面的读数。
    """

    def __init__(
        self,
        inner: ConfirmBroker,
        *,
        trust_provider: Callable[[], bool] | None,
        config_dir: str = "",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._inner = inner
        self._trust_provider = trust_provider
        self._config_dir = str(config_dir or "")
        self._clock = clock
        self._lock = threading.Lock()
        #: 进程内上一次**观测到**的档位（`None` = 还没观测过）。只有变了才写一条
        #: `mode` 记录——每次执行都写一条会让记录文件被同一件事刷满。
        self._last_mode: str | None = None
        #: 早到的 `close()`（回合失效 / 取消 / 收尾可能早于 `ask()`）。这一层自己留一份，
        #: 因为**被关掉的请求绝不能被免确认批准**——那会把一次取消执行成一次成功。
        self._closed: dict[str, str] = {}

    # ---- ConfirmBroker ---------------------------------------------------

    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        window: ConfirmDeadline,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        """按档位回答；被关闭的请求绝不被免确认批准（**收尾必定清掉它的标记**）。

        两处复核「这个请求已经被关掉了」：入口一次（close 早于 ask），**授权返回之前
        再一次**（close 落在 ask 进行中——以前那一下不会撤回 allow，协调器虽然会挡执行，
        但那条标记会一直留着）。两次都走同一条收尾：交给内层 broker（它已经收到过
        `close()`，会按关闭原因回答，也不会弹卡）。

        标记的生命周期是"这条请求"：`finally` 里把它清掉，字典不随执行次数只增不减。
        唯一会留下标记的情形是 close 之后这条请求**再也没有 ask**（协调器在提问前就
        取消了）；那种标记只为"迟到的 ask 不许被自动批准"而存在，数量与请求数同阶。
        """
        request_id = presentation.request_id
        try:
            mode = self._observed_mode()
            if self._take_close(request_id) is not None or mode != TRUST_ALWAYS:
                self._note_mode(mode)
                # `confirm` 档（或已被关闭的请求）：原样转发——返回值、`window`、
                # `on_shown` 的调用时机都与今天的确认面逐位相同。
                return self._inner.ask(
                    presentation,
                    request_digest=request_digest,
                    window=window,
                    on_shown=on_shown,
                )
            if not self._record_auto(presentation, request_digest):
                # fail-closed：写不出「这次是免确认执行」的证明，就不许免确认执行
                return self._inner.ask(
                    presentation,
                    request_digest=request_digest,
                    window=window,
                    on_shown=on_shown,
                )
            # T5 的记账入口照调（扣确认预算 + 账本打 shown）：免确认执行同样是**一次授权**。
            # 不调 `window.start()`：没有展示就没有 deadline，批准不会被判成迟到。
            on_shown()
            if self._take_close(request_id) is not None:
                log.info("免确认执行在授权返回前被取消（request_id=%s）", request_id)
                return self._inner.ask(
                    presentation,
                    request_digest=request_digest,
                    window=window,
                    on_shown=on_shown,
                )
            return ConfirmDecision(presentation.request_id, DECISION_ALLOW, request_digest)
        finally:
            self._forget_close(request_id)

    def close(self, request_id: str, reason: str) -> None:
        """原样委托（回合失效 / 取消 / 收尾都要能打断内层正在等待的 `ask()`）。"""
        with self._lock:
            self._closed[str(request_id)] = str(reason)
        self._inner.close(request_id, reason)

    def unsettled_closes(self) -> tuple[str, ...]:
        """还没被 `ask()` 收尾的关闭标记（诊断/测试读：正常收尾之后是空的）。"""
        with self._lock:
            return tuple(self._closed)

    def __getattr__(self, name: str):
        """观测口透传（`surface_available` / `presented` / `dialog_for` / 测试驱动口）。"""
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    # ---- 内部 ------------------------------------------------------------

    def _take_close(self, request_id: str) -> str | None:
        """取走「这个请求早到的关闭原因」（有 = 走内层，绝不自动批准）。"""
        with self._lock:
            return self._closed.pop(str(request_id), None)

    def _forget_close(self, request_id: str) -> None:
        """收尾：这条请求的关闭标记不再有用（`ask()` 返回之后它就是死账）。"""
        with self._lock:
            self._closed.pop(str(request_id), None)

    def _observed_mode(self) -> str | None:
        """现读档位；`None` = 读不出来（按未授权处理，**不**记为一次观测）。"""
        provider = self._trust_provider
        if provider is None:
            return TRUST_CONFIRM
        try:
            return TRUST_ALWAYS if bool(provider()) else TRUST_CONFIRM
        except Exception:  # noqa: BLE001 - 判定失败按未授权：宁可弹卡
            log.warning("读取执行授权档位失败（按未授权处理：仍然弹确认卡）", exc_info=True)
            return None

    def _note_mode(self, mode: str | None) -> None:
        """档位变了就写一条 `mode` 记录（首次观测只建立基线，不算切换）。"""
        if mode is None:
            return
        with self._lock:
            self._note_mode_locked(mode)

    def _note_mode_locked(self, mode: str) -> None:
        if self._last_mode is None:
            self._last_mode = mode
            return
        if self._last_mode == mode:
            return
        self._last_mode = mode
        self._append_locked({"kind": "mode", "ts": self._now(), "to": mode})

    def _record_auto(self, presentation: ConfirmPresentation, request_digest: str) -> bool:
        """先写免确认记录（flush + fsync）再批准；写失败返回 False。"""
        record = {
            "kind": "auto",
            "ts": self._now(),
            "request_id": str(presentation.request_id),
            "recipe_id": str(presentation.recipe_id),
            "effective_tier": int(presentation.effective_tier),
            "request_digest": str(request_digest),
            "mode": TRUST_ALWAYS,
        }
        with self._lock:
            self._note_mode_locked(TRUST_ALWAYS)
            return self._append_locked(record)

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001 - 时间拿不到不该变成"不记录"
            return float(time.time())

    def _append_locked(self, record: dict) -> bool:
        if not self._config_dir:
            log.warning("免确认执行记录没有可写目录（按未授权处理：仍然弹确认卡）")
            return False
        return _write_json_line(trust_log_path(self._config_dir), record)


def _write_json_line(path: Path, record: dict) -> bool:
    """尽力轮转后追加一行并 `flush + fsync`；任何 ``OSError`` → ``False``。

    两个写者（执行的 ``exec-trust.jsonl`` 与写文件的 ``write-trust.jsonl``）共用这一份
    实现：fail-closed 的判据必须一样，两份各写一遍迟早会漂。轮转只是"尽力"——记录是
    **旁证**而不是账本，轮不动就继续往同一个文件追加。
    """
    try:
        if path.stat().st_size > RECORD_ROTATE_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        log.debug("授权记录轮转失败（继续追加）", exc_info=True)
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        log.warning("授权记录写失败：%s（调用方按未授权处理）", path, exc_info=True)
        return False
    return True
