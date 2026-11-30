# -*- coding: utf-8 -*-
"""CI 主套件分片执行器（Windows 专用，见 .github/workflows/pr-test.yml）。

为什么存在：Windows CI（hosted runner，Python 3.11.9 toolcache + PySide6 6.12.0）上
整套件单进程跑到 ~2/3 处会偶发 access violation（崩点漂移、堆腐蚀签名，mac/Linux
不复现，本机 6.11.2 不复现；取证见 .scratch/ci243/WIN-AV-HUNT-2026-10-13.md）。
按收集序切成 4 个独立 pytest 进程后崩溃不再发生（诊断分支两轮零崩）——每个分片
进程的堆状态从头开始，跨族腐蚀没有积累窗口。这不是掩盖失败：任何分片里的测试
失败照常红，只是崩溃归因更准（崩在哪个分片、哪个用例，日志直接点名）。

分片按收集序等分（pytest --collect-only 的真实顺序），新测试文件自动入片；
收集失败/零条目/重复条目会当场报错，不会静默缩水。

隔离族（`ISOLATED_FAMILIES`）是同一条思路的延伸，专门给"故意崩"的族用：族内每个用例
都在子进程里 `os._exit(7)/(9)` 收尾，并且要起真实面板与 QThread 全栈。留在分片里时，
2026-11-29 的 shard1 两轮都红在同一处——子进程返回 3221225477（`0xC0000005`），
而同一天单跑该族 3/3 绿（取证见 `.scratch/harness-audit-fix-20261127-171434/`）。
整族摘进"自己一个 pytest 进程"仍不够：同一天再跑该族那一个进程，5 轮里 2 轮出现
子进程 AV，且崩点在族内三条用例之间漂移。所以隔离粒度下移到**用例（test node）**：
每条用例一个 pytest 进程。进程内的 Qt 状态（conftest 的 autouse 夹具会 import
PySide6，族内子进程会起 QApplication）因此不跨用例共享，一条用例崩了也不影响
下一条的堆——"崩点漂移"在进程边界上被切断。

这不是豁免——用例一条不少地跑，任何节点返回非零就是门红，分片边界也不因此改动。
"""
from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter

#: 与主套件一致的忽略清单（webm 生命周期族在独立步骤跑，见 workflow 注释）。
#: 与 `ISOLATED_FAMILIES` 的区别是**责任方**：这里列的文件本脚本一概不跑，
#: 由 workflow 的独立步骤负责（Linux 主套件步骤同源忽略，守卫见 test_ci_workflows）。
IGNORES = [
    "tests/test_webm_reader_lifecycle.py",
    "tests/test_webm_clip_lifecycle.py",
    "tests/test_webm_first_frame_lock.py",
    "tests/test_low_priority_warm_interaction_yield.py",
]

#: 需要用例级独立进程的族。这里仍然由本脚本负责跑——只是换进程（每节点一个），
#: 所以"非零即门红"继续由本脚本兜住。
ISOLATED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("tests/test_assistant_k6b1_crash.py",),
)
SHARDS = 4


def _collect_nodes(child_env: dict[str, str]) -> list[str]:
    """主套件收集序的 test node 清单（``file::node``，去重保序）。

    node 粒度是隔离族的执行单位，也顺带给出分片要用的文件序：**只收集一次**，
    两处消费者读同一份清单，不会出现"分片边界按一份、隔离族按另一份"的双真源。

    三种发现失败都在这里当场炸（不是空跑）：收集命令返回非零、收集到 0 条、
    清单里有重复节点（同一条用例会被跑两次）。
    """
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "--collect-only", "-q",
         *[f"--ignore={p}" for p in IGNORES], "-p", "no:cacheprovider"],
        capture_output=True, text=True, env=child_env)
    if out.returncode != 0:
        raise SystemExit(f"收集失败（exit {out.returncode}）：\n{out.stdout[-2000:]}")
    nodes = [line.strip() for line in out.stdout.splitlines() if "::" in line]
    if not nodes:
        raise SystemExit("收集到 0 条用例——pytest 或目录结构出了问题")
    duplicated = sorted(node for node, count in Counter(nodes).items() if count > 1)
    if duplicated:
        raise SystemExit(f"收集清单里有重复节点（会被跑两次）：{duplicated[:5]}")
    return nodes


def _grouped(nodes: list[str]) -> dict[str, list[str]]:
    """node 清单 → ``{文件: [该文件的 node（收集序）]}``；键序即文件收集序。"""
    grouped: dict[str, list[str]] = {}
    for node in nodes:
        grouped.setdefault(node.split("::", 1)[0], []).append(node)
    return grouped


def _isolated_files() -> set[str]:
    """隔离族里的全部文件（它们不留在任何分片里）。"""
    return {path for family in ISOLATED_FAMILIES for path in family}


def partition(nodes: list[str]) -> tuple[list[list[str]], list[list[str]]]:
    """收集序 node 清单 → ``(主分片文件清单, 隔离族 node 清单)``，并核对账目。

    边界在**文件序**上算，与本脚本引入隔离族之前逐字相同：隔离族的文件只是从它
    所在的那一块里摘出来，改由用例级进程执行，其余每一块的文件区间与起点不动。保留
    原边界，是为了让"崩在收集序哪一段"这个归因坐标继续可读，重跑能与历史日志逐片
    对照。

    核对不是装饰：隔离族里写错文件名（拼错、文件被改名）时，`--ignore` 那套做法会
    静默少跑一族，而这里当场报错——门禁不允许"安静地缩小覆盖面"。
    """
    grouped = _grouped(nodes)
    files = list(grouped)
    isolated = _isolated_files()
    missing = sorted(isolated - set(files))
    if missing:
        raise SystemExit(f"隔离族文件没被收集到（拼错/改名？）：{missing}")
    bounds = [round(i * len(files) / SHARDS) for i in range(SHARDS + 1)]
    shards = [
        [path for path in files[bounds[i]:bounds[i + 1]] if path not in isolated]
        for i in range(SHARDS)
    ]
    families = [
        [node for path in family for node in grouped[path]]
        for family in ISOLATED_FAMILIES
    ]
    planned = [node for shard in shards for path in shard for node in grouped[path]]
    planned += [node for family in families for node in family]
    if sorted(planned) != sorted(nodes):
        raise SystemExit("分片计划与收集清单不一致（有重复或漏跑）——拒绝执行")
    return shards, families


def _run(paths: list[str], child_env: dict[str, str]) -> int:
    """一个 pytest 子进程跑一组目标；返回它的退出码（原样，不改写）。"""
    return subprocess.call([sys.executable, "-m", "pytest", "-q", *paths], env=child_env)


def _run_family(index: int, total: int, family: list[str],
                child_env: dict[str, str]) -> list[str]:
    """一个隔离族：**每条用例一个 pytest 进程**，返回失败清单（空 = 全绿）。

    一条红了继续跑下一条：计数完整性优先于尽早收工（"3 条用例 = 3 个进程"要在日志里
    一次看全），门的红绿不受影响——有任何一条红，本函数就返回非空。
    """
    failed: list[str] = []
    print(f"\n===== 隔离族 {index}/{total}"
          f"（{len(family)} 条用例，每条一个 pytest 进程）=====", flush=True)
    for offset, node in enumerate(family, start=1):
        print(f"--- 隔离用例 {index}.{offset}/{len(family)}：{node} ---", flush=True)
        code = _run([node], child_env)
        print(f"--- 隔离用例 {index}.{offset}/{len(family)} exit={code} ---", flush=True)
        if code != 0:
            failed.append(f"隔离族 {index} 用例 {node}（exit {code}）")
    return failed


def main() -> int:
    child_env = os.environ.copy()
    nodes = _collect_nodes(child_env)
    shards, families = partition(nodes)
    family_nodes = sum(len(family) for family in families)
    print(f"PET_HARNESS_BIN={child_env.get('PET_HARNESS_BIN', '<unset>')}", flush=True)
    print(f"收集 {len(nodes)} 条用例 = "
          f"{sum(len(shard) for shard in shards)} 个文件（{SHARDS} 个分片）+ "
          f"{family_nodes} 条用例（{len(families)} 个隔离族，每条用例一个进程）",
          flush=True)
    # 隔离族先跑：自己的进程从干净堆开始，且"故意崩"的族的结论不必等几十分钟的分片。
    failed: list[str] = []
    for index, family in enumerate(families, start=1):
        failed += _run_family(index, len(families), family, child_env)
    for index, shard in enumerate(shards, start=1):
        if not shard:   # 整块都被隔离族摘空：不跑（空参数会变成"跑全量"），但要说出来
            print(f"\n===== shard {index}/{SHARDS}：整块都是隔离族，本分片无文件 =====",
                  flush=True)
            continue
        print(f"\n===== shard {index}/{SHARDS}（{len(shard)} 个文件"
              f"：{shard[0]} … {shard[-1]}）=====", flush=True)
        if _run(shard, child_env) != 0:
            failed.append(f"shard {index}")
    if failed:
        print(f"\n分片/隔离族失败：{failed}", flush=True)
        return 1
    print(f"\n全部 {SHARDS} 个分片与 {len(families)} 个隔离族"
          f"（{family_nodes} 条用例，逐条独立进程）通过", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
