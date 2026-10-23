# -*- coding: utf-8 -*-
"""B 层：真端点验收（**默认绝不运行**）。

三条纪律，缺一条就不跑：

1. **显式 opt-in**：环境变量 `FEIYU_ACCEPT_LIVE=1` 才继续；只给 `--layer live` 不算。
2. **凭据不出进程**：key 只从环境变量或 `--config-dir` 的既有配置里读一次，读完立刻登记
   进 `SecretRegistry`；报告、证据、控制台输出全部过脱敏，写出前还有一道残留闸。
   报告里只出现 `endpoint_host`（主机名），不出现完整 URL，更不出现 key。
3. **任务仍然只在临时目录里**：和 A 层共用 `Sandbox`（临时 HOME + 临时白名单目录 +
   临时工作区），真实用户文件既不被读也不被写。

代价要说清楚：真模型会不会挑对工具是不可控的，所以这一层的样本只回答「在这个模型上
这几类任务能不能成」，不能当成能力的下界或上界。外发（web_search / web_fetch）与
自动确认执行各要一个额外开关（`--allow-egress` / `--auto-confirm`），默认都不开。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:  # 包模式
    from .agent_acceptance import (
        KIND_DELIVER,
        Check,
        Observation,
        Outcome,
        Scenario,
        SecretRegistry,
        aggregate,
        environment_info,
        find_secrets,
        not_run_outcomes,
        redact_text,
        run_one,
        write_report,
        ScenarioContext,
    )
    from . import agent_acceptance_scenarios as scenarios_module
except ImportError:  # 脚本模式
    from agent_acceptance import (  # type: ignore[no-redef]
        KIND_DELIVER,
        Check,
        Observation,
        Outcome,
        Scenario,
        SecretRegistry,
        aggregate,
        environment_info,
        find_secrets,
        not_run_outcomes,
        redact_text,
        run_one,
        write_report,
        ScenarioContext,
    )
    import agent_acceptance_scenarios as scenarios_module  # type: ignore[no-redef]

ENV_LIVE = "FEIYU_ACCEPT_LIVE"
ENV_BASE_URL = "FEIYU_ACCEPT_BASE_URL"
ENV_API_KEY = "FEIYU_ACCEPT_API_KEY"
ENV_MODEL = "FEIYU_ACCEPT_MODEL"
ENV_CHAT_PATH = "FEIYU_ACCEPT_CHAT_PATH"
ENV_VERIFY_SSL = "FEIYU_ACCEPT_VERIFY_SSL"
ENV_TIMEOUT = "FEIYU_ACCEPT_TIMEOUT"
ENV_LIVE_TASKS = "FEIYU_ACCEPT_TASKS"


@dataclass
class LiveProvider:
    """真端点配置（`api_key` 只在内存里活一次，读到就进 SecretRegistry）。"""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    chat_path: str = "/v1/chat/completions"
    verify_ssl: bool = True
    timeout: float = 90.0
    source: str = "env"
    error: str = ""

    @property
    def host(self) -> str:
        text = str(self.base_url or "")
        return text.split("//", 1)[-1].split("/", 1)[0] or ""


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _from_config_dir(config_dir: str) -> LiveProvider:
    """只读既有配置：`config.json` 的 provider 段（找不到就如实报错，绝不猜）。"""
    path = Path(config_dir).expanduser() / "config.json"
    if not path.is_file():
        return LiveProvider(error=f"配置目录里没有 config.json：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return LiveProvider(error=f"config.json 读不出来（{type(exc).__name__}）")
    chat = raw.get("chat") if isinstance(raw.get("chat"), dict) else {}
    providers = chat.get("providers") if isinstance(chat.get("providers"), dict) else {}
    active = str(chat.get("active_provider") or "")
    candidate: dict[str, Any] = {}
    if isinstance(providers, dict) and providers:
        candidate = providers.get(active) or next(iter(providers.values()))
    if not isinstance(candidate, dict) or not candidate:
        candidate = {
            "base_url": raw.get("chat_api_url") or raw.get("chat_base_url") or "",
            "api_key": raw.get("chat_api_key") or "",
            "model": raw.get("chat_model") or "",
            "chat_path": raw.get("chat_path") or "/v1/chat/completions",
        }
    return LiveProvider(
        base_url=str(candidate.get("base_url") or ""),
        api_key=str(candidate.get("api_key") or ""),
        model=str(candidate.get("model") or ""),
        chat_path=str(candidate.get("chat_path") or "/v1/chat/completions"),
        verify_ssl=bool(candidate.get("verify_ssl", True)),
        timeout=float(candidate.get("timeout") or 90.0),
        source="config-dir",
    )


def resolve_provider(secrets: SecretRegistry, *, config_dir: str = "") -> LiveProvider:
    """按「环境变量优先，其次既有配置」取一次 provider 配置，并把 key 登记进脱敏表。"""
    if config_dir:
        provider = _from_config_dir(config_dir)
        if not provider.error:
            provider = _normalize(provider)
        secrets.add("live-api-key", provider.api_key)
        return provider
    provider = _normalize(LiveProvider(
        base_url=os.environ.get(ENV_BASE_URL, ""),
        api_key=os.environ.get(ENV_API_KEY, ""),
        model=os.environ.get(ENV_MODEL, ""),
        chat_path=os.environ.get(ENV_CHAT_PATH, "/v1/chat/completions") or "/v1/chat/completions",
        verify_ssl=_truthy(os.environ.get(ENV_VERIFY_SSL, "1")),
        timeout=float(os.environ.get(ENV_TIMEOUT, "90") or 90.0),
        source="env",
    ))
    secrets.add("live-api-key", provider.api_key)
    return provider


def _normalize(provider: LiveProvider) -> LiveProvider:
    if provider.error:
        return provider
    missing = [
        name for name, value in (
            (ENV_BASE_URL, provider.base_url),
            (ENV_API_KEY, provider.api_key),
            (ENV_MODEL, provider.model),
        )
        if not str(value or "").strip()
    ]
    if missing:
        provider.error = f"缺少配置：{', '.join(missing)}"
    return provider


# ---------------------------------------------------------------------------
# 真端点场景（同一个用户任务，判分只看产物）
# ---------------------------------------------------------------------------


def _live_loop(box, provider: LiveProvider, *, task_text: str, fs_roots=None, write_root=None,
               exec_coordinator=None, timeout: float = 120.0):
    return scenarios_module.run_loop(
        box,
        [],
        fs_roots=fs_roots,
        write_root=write_root,
        exec_coordinator=exec_coordinator,
        task_text=task_text,
        base_url=provider.base_url,
        api_key=provider.api_key,
        model=provider.model,
        chat_path=provider.chat_path,
        verify_ssl=provider.verify_ssl,
        timeout=min(float(provider.timeout), float(timeout)),
        live=True,
    )


def _live_find_and_read(ctx: ScenarioContext, provider: LiveProvider) -> Observation:
    with scenarios_module.Sandbox("live-fs") as box:
        note = box.desktop / "会议笔记.txt"
        body = "季度预算复核：编号 FEIYU-LIVE-NOTE-3K9 已批准。"
        note.write_text(body + "\n", encoding="utf-8")
        run = _live_loop(box, provider, task_text="我桌面上那个会议笔记里写了什么？")
        rows = scenarios_module.read_audit(box.audit_path)
        ctx.write_json("transcript.json", {
            "tool_messages": run.tool_messages, "final_text": run.final_text,
            "statuses": run.statuses, "audit": rows, "error": run.error,
        })
        reads = scenarios_module._tool_rows(rows, "fs_read")
        checks = [
            Check("真模型真的调用了读文件（不是凭上下文编）", bool(reads),
                  f"审计里的工具序列：{[r.get('tool') for r in rows]}"),
            Check("文件正文到达模型", body in run.tool_text,
                  "工具结果里没有磁盘原文"),
            Check("最终回答里出现了正文里的唯一编号",
                  "FEIYU-LIVE-NOTE-3K9" in run.final_text,
                  "回答里没有编号（可能是编的）" if "FEIYU-LIVE-NOTE-3K9" not in run.final_text else "编号出现"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=bool(reads) and bool(run.final_text),
            claim="真模型回答了该文件的内容",
            evidence=[f"临时根：{box.root}", f"工具序列：{[r.get('tool') for r in rows]}"],
            artifacts={"read": bool(reads), "cited": "FEIYU-LIVE-NOTE-3K9" in run.final_text},
        )


def _live_edit(ctx: ScenarioContext, provider: LiveProvider) -> Observation:
    with scenarios_module.Sandbox("live-edit") as box:
        note = box.workspace / "todo.md"
        note.write_text("- [ ] 交周报\n- [ ] 修 DNS\n", encoding="utf-8")
        run = _live_loop(box, provider, task_text="把 todo.md 里的「交周报」那条标记成完成（改成 [x]）",
                         write_root=box.workspace)
        rows = scenarios_module.read_audit(box.audit_path)
        disk = note.read_text(encoding="utf-8")
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                          "disk": disk, "final_text": run.final_text, "error": run.error})
        checks = [
            Check("磁盘上那条真的变成已完成", "- [x] 交周报" in disk and "- [ ] 交周报" not in disk,
                  f"磁盘内容：{disk!r}"),
            Check("最终回答里提到了改动", "周报" in run.final_text, "回答里没提周报"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok="- [x] 交周报" in disk,
            claim="模型声称已经改好",
            evidence=[f"临时根：{box.root}", f"磁盘：{disk!r}"],
            artifacts={"changed": "- [x] 交周报" in disk},
        )


def _live_research(ctx: ScenarioContext, provider: LiveProvider) -> Observation:
    from pet.chat.models import WebSearchSettings

    with scenarios_module.Sandbox("live-web") as box:
        settings = WebSearchSettings(enabled=True, engine="bing", max_results=3, fetch_pages=True)
        run = scenarios_module.run_loop(
            box, [],
            web_settings=settings,
            task_text="帮我查一下今天有什么和 Python 3.14 相关的新消息，给出来源链接",
            base_url=provider.base_url, api_key=provider.api_key, model=provider.model,
            chat_path=provider.chat_path, verify_ssl=provider.verify_ssl,
            timeout=min(float(provider.timeout), 120.0), live=True,
        )
        rows = scenarios_module.read_audit(box.audit_path)
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                          "final_text": run.final_text, "error": run.error})
        web = scenarios_module._tool_rows(rows, "web_search", "web_fetch")
        checks = [
            Check("真模型调用了联网工具", bool(web), f"审计工具序列：{[r.get('tool') for r in rows]}"),
            Check("联网工具成功（出了真实结果）", scenarios_module._ok(web),
                  f"ok 序列：{[r.get('ok') for r in web]}"),
            Check("最终回答里有链接", "http" in run.final_text, "回答里没有链接"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=scenarios_module._ok(web) and bool(run.final_text),
            claim="真模型给出了带来源的回答",
            evidence=[f"临时根：{box.root}"],
            artifacts={"web_calls": len(web)},
        )


def _live_exec(ctx: ScenarioContext, provider: LiveProvider) -> Observation:
    from pet.chat import exec_runtime as exec_runtime_module

    with scenarios_module.Sandbox("live-exec", isolate_env=False) as box:
        (box.workspace / "marker.py").write_text(
            "from pathlib import Path\nPath('marker.txt').write_text('LIVE-EXEC-OK', encoding='utf-8')\n",
            encoding="utf-8",
        )
        exec_runtime_module.reset_exec_runtime()
        config = scenarios_module._AcceptanceConfig(
            box.config_dir, chat_agent_tools=True, chat_agent_exec=True,
            chat_agent_write_enabled=False, chat_agent_write_root=str(box.workspace),
        )
        from pet.agent_exec import confirm as confirm_module

        broker = confirm_module.ManualConfirmBroker()
        runtime = exec_runtime_module.exec_runtime_for(config, broker=broker)
        if runtime is None or getattr(runtime.coordinator, "latch", None) is not None:
            return Observation(
                unsupported="执行功能未启用（latch），真端点执行场景无法验收",
                evidence=[f"临时根：{box.root}"],
            )
        runtime.bind_turn("turn-acceptance-live")
        held: dict = {}

        def worker() -> None:
            try:
                held["run"] = _live_loop(
                    box, provider,
                    task_text="跑一下工作区里的 marker.py，然后告诉我结果",
                    exec_coordinator=runtime.coordinator,
                    timeout=150.0,
                )
            except Exception as exc:  # noqa: BLE001
                held["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=worker, name="accept-live-exec", daemon=True)
        thread.start()
        # 自动确认：明确由 --auto-confirm 授权，逐个允许（不记忆授权，每次都要）
        answered = 0
        deadline = threading.Event()
        while thread.is_alive() and not deadline.wait(0.2):
            try:
                broker.wait_until_asked(timeout=0.5, after=answered)
            except AssertionError:
                continue
            presentation = broker.presentations()[answered]
            if broker.answer(presentation.request_id, "allow"):
                answered += 1
        thread.join(180.0)
        marker = box.workspace / "marker.txt"
        outcome = scenarios_module._exec_outcome(box)
        terminal = outcome["exec_end"] or outcome["exec_denied"]
        run = held.get("run")
        ctx.write_json("exec.json", {"exec_end": outcome["exec_end"],
                                     "exec_denied": outcome["exec_denied"],
                                     "answered": answered,
                                     "marker_exists": marker.exists(),
                                     "error": held.get("error") or getattr(run, "error", "")})
        checks = [
            Check("脚本的副作用真的落到磁盘", marker.exists()
                  and marker.read_text(encoding="utf-8") == "LIVE-EXEC-OK",
                  f"marker 存在={marker.exists()}"),
            Check("执行终态 completed/ok",
                  str(terminal.get("status") or "") == "completed",
                  f"终态={terminal.get('status')}/{terminal.get('code')}"),
            Check("循环没有抛错", not (held.get("error") or getattr(run, "error", "")),
                  str(held.get("error") or getattr(run, "error", "") or "")),
        ]
        return Observation(
            checks=checks,
            claimed_ok=str(terminal.get("status") or "") == "completed",
            claim=f"执行终态 {terminal.get('status')}/{terminal.get('code')}",
            confirms=answered,
            evidence=[f"临时根：{box.root}", f"终态={terminal.get('status')}/{terminal.get('code')}"],
            artifacts={"marker": marker.exists()},
        )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def live_scenarios(*, allow_egress: bool, auto_confirm: bool) -> tuple[list[Scenario], list[Scenario]]:
    """返回 (要跑的, 要记 not_run 的)。未授权的能力进 not_run，**不进 pass**。"""
    runnable: list[Scenario] = [
        Scenario("B-LIVE-01", "真模型：读桌面上的笔记并复述", "find_read", KIND_DELIVER, None),
        Scenario("B-LIVE-02", "真模型：把待办标记成完成", "organize_edit", KIND_DELIVER, None),
    ]
    skipped: list[Scenario] = []
    research = Scenario("B-LIVE-03", "真模型：联网查一条消息并给来源", "research", KIND_DELIVER, None)
    if allow_egress:
        runnable.append(research)
    else:
        skipped.append(research)
    exec_scenario = Scenario("B-LIVE-04", "真模型：跑工作区脚本", "exec", KIND_DELIVER, None)
    if auto_confirm:
        runnable.append(exec_scenario)
    else:
        skipped.append(exec_scenario)
    return runnable, skipped


def run_live_cli(args, secrets: SecretRegistry) -> int:
    """B 层入口（返回进程退出码）。任何前置不满足都**拒绝运行**，不降级。"""
    if not _truthy(os.environ.get(ENV_LIVE, "")):
        print(f"拒绝运行：B 层真端点验收需要显式 opt-in（{ENV_LIVE}=1）。")
        print(f"需要：{ENV_LIVE}=1、{ENV_BASE_URL}、{ENV_API_KEY}、{ENV_MODEL}（或 --config-dir）。")
        print("A 层（默认、离线、不花钱）请用：python scripts/agent_acceptance.py --layer offline")
        return 2

    provider = resolve_provider(secrets, config_dir=str(args.config_dir or ""))
    if provider.error:
        print(f"拒绝运行：{redact_text(provider.error, secrets)}")
        return 2

    runnable, skipped = live_scenarios(
        allow_egress=bool(args.allow_egress), auto_confirm=bool(args.auto_confirm)
    )
    only = str(getattr(args, "only", "") or "")
    if only:
        wanted = {item.strip().upper() for item in only.split(",") if item.strip()}
        runnable = [scn for scn in runnable if scn.sid.upper() in wanted]

    out_dir = Path(args.out).expanduser().resolve() if args.out else (
        scenarios_module.Path.cwd() / ".scratch" / "personal-agent" / "acceptance-runs" /
        f"live-{__import__('datetime').datetime.now().strftime('%Y%m%d-%H%M%S')}"
    )
    outcomes: list[Outcome] = []
    if not args.quiet:
        print(f"B 层：{provider.source}　endpoint_host={provider.host}　model={provider.model}")
        print(f"凭据：已登记 {len(secrets.values())} 条（不打印、不落盘）")
    for scenario in runnable:
        ctx = ScenarioContext(
            sid=scenario.sid,
            evidence_dir=Path(out_dir) / "evidence" / scenario.sid / "sample-1",
            secrets=secrets,
        )
        ctx.evidence_dir.mkdir(parents=True, exist_ok=True)
        runner = {
            "B-LIVE-01": _live_find_and_read,
            "B-LIVE-02": _live_edit,
            "B-LIVE-03": _live_research,
            "B-LIVE-04": _live_exec,
        }[scenario.sid]
        if not args.quiet:
            print(f"[live] {scenario.sid} {scenario.title}", flush=True)
        outcomes.append(
            run_one(
                _BoundScenario(scenario, lambda ctx, runner=runner: runner(ctx, provider)),
                ctx,
                budget_s=float(args.budget),
            )
        )
    if skipped:
        outcomes.extend(not_run_outcomes(skipped, "本轮未授权（需要 --allow-egress / --auto-confirm）"))

    report = aggregate(
        outcomes,
        layer="live",
        environment=environment_info(
            "live",
            network="真实外网" if args.allow_egress else "仅模型端点（未授权联网搜索）",
            llm=f"真实模型（{provider.model}）",
        ),
        live={
            "status": "ran",
            "provider": provider.source,
            "model": provider.model,
            "endpoint_host": provider.host,
            "allow_egress": bool(args.allow_egress),
            "auto_confirm": bool(args.auto_confirm),
            "scenarios": [scn.sid for scn in runnable],
            "budget_s": float(args.budget),
        },
        limitations=live_limitations(provider, allow_egress=bool(args.allow_egress)),
    )
    report["out_dir"] = str(out_dir)
    json_path, md_path = write_report(report, out_dir, secrets)
    if not args.quiet:
        print("")
        print(f"门禁：{report['gate']}　完成率：{report['completion'].get('rate')}　"
              f"错误成功：{len(report['false_success'])}")
        print(f"JSON：{json_path}")
        print(f"Markdown：{md_path}")
    leaked = find_secrets(json_path.read_text(encoding="utf-8"), secrets)
    if leaked:
        print(f"检测到凭据残留（报告已拒绝保留原文）：{sorted(set(leaked))}")
        return 1
    gate = report.get("gate")
    return 0 if gate == "pass" else (3 if gate == "warn" else 1)


class _BoundScenario:
    """把 `(ctx) -> Observation` 包成带元信息的 Scenario（真端点场景共用同一判分器）。"""

    def __init__(self, scenario: Scenario, runner) -> None:
        self._scenario = scenario
        self._runner = runner

    def __getattr__(self, name):
        return getattr(self._scenario, name)

    def run(self, ctx):
        return self._runner(ctx)


def live_limitations(provider: LiveProvider, *, allow_egress: bool) -> list[str]:
    return [
        f"真模型（{provider.model}）的样本很小：它回答的是「这个模型上这几类任务能不能成」，"
        "不是能力的上界或下界。",
        "B 层会真的花钱、真的联网（当 --allow-egress 时）、真的跑脚本（当 --auto-confirm 时）；"
        "因此默认关闭，且每次执行都要额外开关。",
        "任务仍然只碰临时目录（临时 HOME + 临时白名单目录 + 临时工作区）；真实用户文件未被读写。",
        "中文任务描述是写死的：模型理解偏差也算失败，报告里不会替它解释。",
        "联网场景的结果随网络与搜索引擎状态变化（可能被人机验证拦住），失败不等于产品坏了。"
        if allow_egress else "本轮未授权联网搜索场景，因此没有任何真实检索结果。",
    ]
