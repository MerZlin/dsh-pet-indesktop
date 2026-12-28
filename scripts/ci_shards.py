# -*- coding: utf-8 -*-
"""CI 主套件分片执行器（三端统一顺序 4 分片，见 .github/workflows/pr-test.yml）。

为什么存在：Windows CI（hosted runner，Python 3.11.9 toolcache + PySide6 6.12.0）上
整套件单进程跑到 ~2/3 处会偶发 access violation（崩点漂移、堆腐蚀签名，mac/Linux
不复现；取证见 .scratch/ci243/WIN-AV-HUNT-2026-10-13.md）。**本机同样会崩**
（2026-12-10 全量门实测：本机 PySide6 正是 6.11.2，2 次尝试崩 1 次，退码
`0xC0000374`，崩点在 teardown `tests/conftest.py::_close_qt_top_level_widgets`，
崩溃时该次 JUnit 报告整份丢失）——此前"本机 6.11.2 不复现"的结论已作废，别拿
版本号当免疫证明。原地重跑之前先确认崩点不是产品缺陷（换机器或换分片仍复现即另案），
再把它当成平台噪声。
两种形态的观察要分开记（2026-12-13 校注）：**单进程**形态仍会偶发上面那种 AV（2026-12-10
本机 2 次尝试崩 1 次就是它）；**4 片**形态（按收集序切成 4 个独立 pytest 进程）下，诊断分支
的两轮执行里**没有观察到**该崩溃。
「每个分片进程的堆状态从头开始、跨族腐蚀没有积累窗口」是对那两轮观察的解释，不是已证的
根因——切片不改任何用例，也不说明单进程形态已经安全。这不是掩盖失败：任何分片里的测试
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

全量门的读数必须能对应到具体引擎：收集前用产品定位器解析候选并运行 `version`
与 `reason-codes`（产品侧码表守卫要问的就是这份导出；旧构建没有它就当场失败，而不是
让用例跳过）；解析到的绝对路径钉进子进程的 `PET_HARNESS_BIN`，分片、隔离族与用例
查询的都是同一份二进制。没有可用候选不启动 pytest，即使只跑单片。每片前后用同一份子进程环境解析身份，
记录覆盖变量、绝对路径、SHA-256 和 UTC 修改时间。片内身份变化或跨片 SHA-256 与候选
不一致均不放行；身份记录是定位器的快照，不是对每次 spawn 的跟踪。pytest 的 JUnit 账目由脚本临时读取，
主片与隔离族分开汇总；跳过含 xfail，未收到报告的进程不冒充零。`--shard N` 只跑
指定主片（不跑隔离族），用于本地诊断，不是全量放行结果。
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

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
# 当前为空：原旧助手面板崩溃族已随旧 `panel.py` 于 2026-12-28 一并退役。
# 用例级隔离机制本身保留，由 test_ci_workflows.py 用合成族测试隔离粒度与核账逻辑。
ISOLATED_FAMILIES: tuple[tuple[str, ...], ...] = ()
SHARDS = 4
SHARD_TIMEOUT_S = 30 * 60
TEST_FAULTHANDLER_TIMEOUT_S = 120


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


# 定位在无 Qt 的独立进程内完成，仍用 pytest 子进程的环境和 cwd；父进程不导入 pet。
_IDENTITY_PROBE = """
import hashlib
import os
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, sys.argv[1])
from pet.harness_client.locate import ENV_BIN, HarnessBinaryMissing, locate_pet_harness

value = os.environ.get(ENV_BIN)
print(f'{ENV_BIN}={value!r}' if value is not None else f'{ENV_BIN}=<unset>', end=' ')
try:
    path = locate_pet_harness().resolve(strict=True)
    stamp = path.stat()
    with path.open('rb') as handle:
        sha = hashlib.file_digest(handle, 'sha256').hexdigest()
    if sys.argv[2] == 'version':
        for command in ('version', 'reason-codes'):
            out = subprocess.run([str(path), command], capture_output=True, timeout=60)
            if out.returncode:
                raise OSError(f'{path}: {command} exit={out.returncode} '
                              f'stderr={out.stderr.decode("utf-8", "replace").strip()!r}'
                              + ('（这个构建没有 reason-code 导出，重建 pet-harness）'
                                 if command == 'reason-codes' else ''))
            if command == 'reason-codes':
                digest = hashlib.sha256(out.stdout).hexdigest()
                print(f'{path}: reason-codes exit=0 sha256={digest}', file=sys.stderr)
            else:
                print(f'{path}: version exit=0', file=sys.stderr)
    after = path.stat()
    if (after.st_ino, after.st_size, after.st_mtime_ns) != (stamp.st_ino, stamp.st_size, stamp.st_mtime_ns):
        raise OSError('binary changed during the identity probe')
    mtime = datetime.fromtimestamp(stamp.st_mtime, timezone.utc).isoformat()
    print(f'path={path!s} sha256={sha} mtime={mtime}')
    print(sha)
except HarnessBinaryMissing as error:
    print(f'path=<unresolved> reason={str(error.args[0])!r}')
    sys.exit(1)
except (OSError, subprocess.TimeoutExpired) as error:
    print(f'path=<unverified> reason={error!r}')
    sys.exit(1)
"""


def _resolve_identity(child_env: dict[str, str], *, check_version: bool = False) -> tuple[str | None, str]:
    args = [sys.executable, "-B", "-X", "utf8", "-c", _IDENTITY_PROBE,
            str(Path(__file__).resolve().parents[1]), "version" if check_version else "identity"]
    override = repr(child_env["PET_HARNESS_BIN"]) if "PET_HARNESS_BIN" in child_env else "<unset>"
    fallback = f"PET_HARNESS_BIN={override} path=<unverified>"
    try:
        with subprocess.Popen(args, env=child_env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8",
                              errors="replace") as proc:
            stdout, stderr = proc.communicate()
    except OSError as error:
        return None, f"{fallback} reason={error!r}"
    details, _, sha = stdout.strip().partition("\n")
    identity = details or fallback
    if stderr.strip():
        identity += f" ({stderr.strip()})"
    if proc.returncode or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        return None, f"{identity} probe_exit={proc.returncode}"
    return sha, identity


def _identity_path(identity: str) -> str | None:
    """身份行里的 `path=...`：定位器解析到的那一份，子进程一律查询它。

    「可复现传参」落在这里：分片、隔离族与用例子进程都拿同一个绝对路径，而不是各自
    再调一次定位器（同槽比 mtime，正好能在两次 spawn 之间换成另一份二进制）。
    """
    match = re.search(r"\bpath=(.+?) sha256=", identity)
    return match.group(1) if match else None


def _shard_identity(index: int, phase: str, child_env: dict[str, str]) -> tuple[str | None, str]:
    sha, identity = _resolve_identity(child_env)
    print(f"[shard {index}/{SHARDS} {phase}] {identity}", flush=True)
    return sha, identity


def _report_counts(report: Path) -> Counter[str] | None:
    try:
        tree = ElementTree.parse(report)
    except (OSError, ElementTree.ParseError) as error:
        print(f"pytest 账目不可用：{error}", flush=True)
        return None
    outcomes: dict[tuple[str, str], str] = {}
    for case in tree.iter("testcase"):
        key = case.get("classname", ""), case.get("name", "")
        if case.find("failure") is not None or case.find("error") is not None:
            outcomes[key] = "failed"
        else:
            outcomes.setdefault(key, "skipped" if case.find("skipped") is not None else "passed")
    return Counter(outcomes.values())


def _call_pytest(argv: list[str], *, env: dict[str, str],
                 timeout: float = SHARD_TIMEOUT_S) -> int:
    """跑一个 pytest 子进程并在硬超时后整树终止（POSIX 进程组 / Windows taskkill）。"""
    popen_kw: dict[str, object] = {}
    if os.name == "posix":
        popen_kw["start_new_session"] = True
    elif os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(argv, env=env, **popen_kw)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        paths = argv[argv.index("-q") + 1:] if "-q" in argv else []
        span = f"{paths[0]} … {paths[-1]}（{len(paths)} 个路径）" if paths else repr(argv)
        print(f"\n[ci_shards] pytest 超过硬超时 {timeout:.0f}s，整树终止：{span}", flush=True)
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
        return 124


def _print_breadcrumb_tail(diag_dir: str, limit: int = 40) -> None:
    crumb = Path(diag_dir) / "pytest-breadcrumb.txt"
    try:
        if not crumb.is_file():
            return
        lines = crumb.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    print(f"[ci_shards] {crumb} tail ({min(len(lines), limit)}/{len(lines)}):", flush=True)
    for line in lines[-limit:]:
        print(line, flush=True)


def _run(paths: list[str], child_env: dict[str, str]) -> tuple[int, Counter[str] | None]:
    """同一 pytest 子进程写机器账目，原样保留退出码与控制台输出。

    Linux 用 `--capture=tee-sys`（放在 `-q` 之前），避免默认 fd 捕获吞掉 glibc/Qt/faulthandler
    直接写 fd 的原生崩溃文本；Windows/macOS 保持默认 fd 捕获。捕获参数位于 `-q` 之前，
    `-q` 之后只有纯测试路径（父进程核账与守卫测试按这一约定切分参数）。
    """
    run_env = dict(child_env)
    base_diag = run_env.get("DSPET_TEST_DIAG_DIR", "").strip()
    if not base_diag and run_env.get("GITHUB_ACTIONS") == "true":
        base_diag = os.path.join(run_env.get("RUNNER_TEMP") or tempfile.gettempdir(),
                                 "dspet-pytest-diag")
    diag_dir = os.path.join(base_diag, f"run-{os.getpid()}-{uuid.uuid4().hex[:8]}") if base_diag else ""
    if diag_dir:
        run_env["DSPET_TEST_DIAG_DIR"] = diag_dir
    with tempfile.TemporaryDirectory(prefix="ci-shards-") as directory:
        report = Path(directory) / "pytest.xml"
        capture = ["--capture=tee-sys"] if sys.platform.startswith("linux") else []
        argv = [sys.executable, "-u", "-m", "pytest", f"--junitxml={report}",
                *capture, "-o", f"faulthandler_timeout={TEST_FAULTHANDLER_TIMEOUT_S}",
                "-q", *paths]
        code = _call_pytest(argv, env=run_env)
        if code != 0 and diag_dir:
            _print_breadcrumb_tail(diag_dir)
        return code, _report_counts(report)


def _run_family(index: int, total: int, family: list[str],
                child_env: dict[str, str]) -> tuple[list[str], int, int]:
    """一个隔离族：**每条用例一个 pytest 进程**，返回失败清单、通过数与缺账数。

    一条红了继续跑下一条：计数完整性优先于尽早收工（"3 条用例 = 3 个进程"要在日志里
    一次看全），门的红绿不受影响——有任何一条红，本函数就返回非空。
    """
    failed: list[str] = []
    passed = missing = 0
    print(f"\n===== 隔离族 {index}/{total}"
          f"（{len(family)} 条用例，每条一个 pytest 进程）=====", flush=True)
    for offset, node in enumerate(family, start=1):
        print(f"--- 隔离用例 {index}.{offset}/{len(family)}：{node} ---", flush=True)
        code, counts = _run([node], child_env)
        print(f"--- 隔离用例 {index}.{offset}/{len(family)} exit={code} ---", flush=True)
        if counts is None:
            missing += 1
        else:
            passed += counts["passed"]
        if code != 0:
            failed.append(f"隔离族 {index} 用例 {node}（exit {code}）")
    return failed, passed, missing


def main(shard_index: int | None = None) -> int:
    child_env = os.environ.copy()
    candidate_sha, candidate = _resolve_identity(child_env, check_version=True)
    print(f"[candidate preflight] {candidate}", flush=True)
    if candidate_sha is None:
        print("没有可用的候选引擎，这次全量门不成立；未启动 pytest。", flush=True)
        return 1
    pinned = _identity_path(candidate)
    if pinned:
        child_env["PET_HARNESS_BIN"] = pinned
        print(f"[candidate] 子进程 PET_HARNESS_BIN={pinned}", flush=True)
    nodes = _collect_nodes(child_env)
    shards, families = partition(nodes)
    family_nodes = sum(len(family) for family in families)
    print(f"收集 {len(nodes)} 条用例 = "
          f"{sum(len(shard) for shard in shards)} 个文件（{SHARDS} 个分片）+ "
          f"{family_nodes} 条用例（{len(families)} 个隔离族，每条用例一个进程）",
          flush=True)
    # 隔离族先跑：自己的进程从干净堆开始，且"故意崩"的族的结论不必等几十分钟的分片。
    failed: list[str] = []
    isolated_passed = isolated_missing = 0
    if shard_index is None:
        for index, family in enumerate(families, start=1):
            family_failed, passed, missing = _run_family(index, len(families), family, child_env)
            failed += family_failed
            isolated_passed += passed
            isolated_missing += missing

    def _run_main_shard(item):
        index, shard = item
        before_sha, before = _shard_identity(index, "before", child_env)
        try:
            code, counts = _run(shard, child_env)
        finally:
            after_sha, after = _shard_identity(index, "after", child_env)
        return index, shard, code, counts, before_sha, after_sha, before, after

    selected: list[tuple[int, list[str]]] = []
    for index, shard in enumerate(shards, start=1):
        if shard_index is not None and index != shard_index:
            continue
        if not shard:   # 整块都被隔离族摘空：不跑（空参数会变成"跑全量"），但要说出来
            print(f"\n===== shard {index}/{SHARDS}：整块都是隔离族，本分片无文件 =====",
                  flush=True)
            if shard_index is not None:
                failed.append(f"shard {index} 无文件")
            continue
        selected.append((index, shard))

    # 主分片顺序执行：每片独立进程重置 Qt 堆状态，且避免并行 CPU 打满打挂微秒/毫秒
    # 性能预算用例（CI 并行轮实测 7us/5ms 预算与跨进程调度失败，顺序轮未出现）。
    results = []
    for item in selected:
        result = _run_main_shard(item)
        results.append(result)
        index, shard, code = result[0], result[1], result[2]
        print(f"\n===== shard {index}/{SHARDS} 完成（{len(shard)} 个文件 exit={code}："
              f"{shard[0] if shard else ''} … {shard[-1] if shard else ''}）=====", flush=True)

    totals: Counter[str] = Counter()
    missing_reports = 0
    shard_shas: dict[int, tuple[str | None, str | None]] = {}
    for index, _shard, code, counts, before_sha, after_sha, before, after in sorted(results, key=lambda r: r[0]):
        shard_shas[index] = before_sha, after_sha
        if before_sha is None or after_sha is None or before_sha != after_sha or before != after:
            failed.append(f"shard {index} 引擎身份读取失败或发生变化")
        if counts is None:
            missing_reports += 1
        else:
            totals.update(counts)
        if code != 0:
            failed.append(f"shard {index}（exit {code}）")
    if any(pair != (candidate_sha, candidate_sha) for pair in shard_shas.values()):
        failed.append("跨片引擎 SHA-256 不一致（含候选预检）")
        print(f"候选 SHA-256：{candidate_sha}", flush=True)
        for index, (before_sha, after_sha) in shard_shas.items():
            print(f"shard {index}/{SHARDS} SHA-256：before={before_sha or '<unverified>'} "
                  f"after={after_sha or '<unverified>'}", flush=True)
    scope = f"{SHARDS} 个主分片" if shard_index is None else f"单片诊断 shard {shard_index}/{SHARDS}"
    print(f"\n{scope}合计：passed={totals['passed']} failed={totals['failed']} "
          f"skipped={totals['skipped']} missing_reports={missing_reports}", flush=True)
    if shard_index is None:
        print(f"隔离族合计：passed={isolated_passed} missing_reports={isolated_missing}", flush=True)
    else:
        print("隔离族：未运行（单片诊断）", flush=True)
    if failed:
        print(f"\n分片/隔离族失败：{failed}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shard", type=int, choices=range(1, SHARDS + 1),
                        help="只执行指定主片，不运行隔离族")
    sys.exit(main(parser.parse_args().shard))
