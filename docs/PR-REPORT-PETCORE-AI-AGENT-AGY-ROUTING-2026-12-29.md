# PR 报告：PetCore `ai.agent` Mod 支持 Antigravity (AGY) 原生监听与多宠独立联动路由（2026-12-29）

## 1. 背景与目标

`examples/petcore-mods/ai.agent`（v1.1.0）已支持 DSH 桥目录、统一 `agent-events/*.jsonl`、Claude Code hooks、Cursor、Codex 与 OpenCode，但在多宠场景与 Antigravity（AGY）协作场景下存在两项缺口：

1. 缺少 **Antigravity (AGY)** 原生只读事件源（无法直接消费 AGY `agy-events.jsonl` 与本地只读会话日志 `transcript.jsonl`）；
2. `AgentLinkRuntime` 所有事件与 `pet/command` 均推向默认单一 `ports.presentation` / `pets.primary()`，多宠同屏时无法实现「大肥鱼跟 DSH、另一只宠跟 AGY」的按来源独立联动，且共用单份 `LinkEngine` 状态会令不同宠物的 8 秒动画地板互相阻塞。

本 PR 完全收口在 `examples/petcore-mods/ai.agent/` 扩展包内，**零改动 `petcore/` 核心代码**，并保持单宠/未配置路由时 100% 向后兼容。

---

## 2. 修改文件说明（`git diff --numstat`）

| 文件 | 变更规模 | 职责与要点 |
| :--- | :---: | :--- |
| `examples/petcore-mods/ai.agent/host/native.py` | `+148 / -0` | 新增纯函数 `parse_agy_line(record)`（零 Qt、零 IO），兼容显式六态、AGY hook/事件 JSONL 及本地只读 `transcript.jsonl`（`role` + `tool_calls`/`tool_use`）；未知记录一律返回 `("", "")`。 |
| `examples/petcore-mods/ai.agent/host/native_sources.py` | `+129 / -0` | 新增 `ENV_AGY_EVENTS`、`default_agy_event_paths()`、`default_agy_brain_dir()` 与只读有界源 `AgyEventSource`（已有文件启动跳末尾不回放，新文件从头读，可选扫描 `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`）。 |
| `examples/petcore-mods/ai.agent/host/routing.py` | `+118`（新增） | 纯逻辑多宠路由模块（零 Qt、零 IO）：`RouteDecision`、`normalize_pet_routes()`（清洗槽位与多源绑定、全默认归一为 `{}`）、`resolve_target_slots()`（显式绑定优先 → 兜底 `all` 槽位 → 全部显式绑定他源/关闭时静默跳过）。 |
| `examples/petcore-mods/ai.agent/host/runtime.py` | `+196 / -62` | 新增 `ai_agent_agy_enabled`（默认关闭）与 `ai_agent_pet_routes`（默认 `{}`）；按槽位隔离 `LinkEngine` 与 `_slot_requested_loop`，通过 `PresentationPort.for_slot(slot)` 与对应 `PetHandle.animations()` 分发事件与 `pet/command`，并保留 `self.engine` 对旧单测的向后兼容。 |
| `examples/petcore-mods/ai.agent/host/settings_page.py` | `+131 / -1` | 在「内置 Agent」增加 Antigravity (AGY) 开关；新增「多宠路由」分组卡片为在线桌宠提供下拉来源绑定（修改时无损保留不在线槽位的历史路由）；完整接入 `_snapshot()` / `dirty()` / `confirm_save()` / `discard_changes()` 与诊断面板。 |
| `examples/petcore-mods/ai.agent/mod.json` | `+1 / -1` | 版本号升级 `1.1.0` → `1.2.0`。 |
| `examples/petcore-mods/README.md` | `+1 / -1` | 同步 `ai.agent` 版本号与 AGY/多宠路由简介。 |
| `tests/test_petcore_agent_mod.py` | `+1 / -0` | 同步 `test_page_builds_with_grouped_sections` 的子分区顺序断言（新增「多宠路由」）。 |
| `tests/test_petcore_ai_agent_agy_routing.py` | `+376`（新增） | 离线完整覆盖 AGY 解析器、增量源、环境变量覆盖、多宠路由矩阵、双宠 `for_slot` 独立动画地板不互阻、单宠回退兼容与设置页 UI 保存/取消回滚。 |

---

## 3. 性能分析与实测数据

- **轮询节拍与稳态开销**：
  - `ai_agent_agy_enabled` 默认 `False`，关闭时不创建 `AgyEventSource`，稳态零文件扫描、零额外内存；
  - 开启后复用现有单 worker 线程 1.5s 轮询与 `RecursiveJsonlSource` 30s 目录扫描间隔（`limit=20`、`max_age_s=86400`、`ByteTailer` 单次读上限 64KB）；
  - 多宠路由未配置时（`routes == {}`）直接命中空表快路径，不额外构造槽位 `LinkEngine`；关闭或离线的槽位在 `_prune_slot_engines` / `stop()` 中立即释放。
- **本机微基准实测**（Python 3.13.14，50,000 次循环均值）：
  - `parse_agy_line`：**1.03 µs / 次**
  - `resolve_target_slots`（4 宠路由表）：**9.12 µs / 次**

---

## 4. 门禁与实机/冒烟验证记录

1. **静态检查**：
   - `ruff check examples/petcore-mods/ai.agent tests/test_petcore_ai_agent_agy_routing.py tests/test_petcore_agent_mod.py tests/test_petcore_ai_agent_native.py` → `All checks passed!`（退出码 `0`）
2. **Mod 清单校验**：
   - `.venv-build\Scripts\python.exe -m petcore mods validate examples/petcore-mods/ai.agent` → `ok: examples\petcore-mods\ai.agent`（退出码 `0`）
3. **单元测试与架构/文档/示例 Mod 守卫**：
   - `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_agent_mod.py tests/test_petcore_ai_agent_agy_routing.py tests/test_petcore_ai_agent_native.py tests/test_petcore_architecture.py tests/test_petcore_docs.py tests/test_petcore_example_mods.py tests/test_petcore_installer.py tests/test_petcore_settings_search.py -q` → **151 passed in 6.73s**（退出码 `0`）
   - `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_agent_state_wiring.py -q` → **5 passed**（退出码 `0`）
4. **隔离数据目录真实安装与严格自检冒烟**：
   - `python -m petcore --root <tmp> mods install examples/petcore-mods/ai.agent` → `installed ai.agent 1.2.0`（退出码 `0`）
   - `python -m petcore --root <tmp> --allow-feature-mods --check --strict` → `ai.agent 1.2.0 enabled=True`，`strict.problems == []`（退出码 `0`）
