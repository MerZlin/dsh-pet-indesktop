# PR 报告：PetCore 角色包扩展元数据契约与 `fun.self-talk` 按角色台词接入（2026-12-29）

## 1. 背景与目标

在 PetCore 5.0 中，`CharacterSpec` 已声明 `phrases_path` 并由 `legacy.py` 与 `modcontent.py` 填充，但全仓尚无读取与消费逻辑，`fun.self-talk` 仍只读单套全局内置台词；同时 `modcontent.build_character()` 校验 `body_box`/`head_box` 时未传入声明的 `canvas`（仍默认 `640×360`），且角色包契约尚缺 `stack_box`、`stack_mass`、`default_agent_source`、`interaction_phrases_path` 四项可选扩展字段以支撑角色包去硬编码与后续互动玩法。

本 PR 完成整条零 Qt 元数据与台词加载链路，并保持对无 `phrases_path` 角色与用户自定义配置的 100% 向后兼容。

---

## 2. 修改文件说明（`git diff --numstat`）

| 文件 | 变更规模 | 职责与要点 |
| :--- | :---: | :--- |
| `petcore/contracts/content.py` | `+9 / -0` | 为 `CharacterSpec` 追加 4 个带安全默认值的可选扩展字段：`stack_box`、`stack_mass`、`default_agent_source`、`interaction_phrases_path`（仅用标准库）。 |
| `petcore/content/legacy.py` | `+62 / -1` | 新增 `_valid_stack_mass`、`_valid_agent_source`、`_safe_subpath` 纯函数清洗器；`load_character()` 完整解析新字段，拦截绝对路径与 `..`/符号链接逃逸并支持 `videos/phrases.json` / `phrases.json` 安全回退。 |
| `petcore/content/modcontent.py` | `+22 / -4` | 修复 `body_box`/`head_box` 校验未传 `canvas` 的既有缺陷；同步加载 4 项扩展元数据与包内安全台词路径。 |
| `petcore/content/character_pack.py` | `+23 / -2` | `validate_character_source()` 同步校验 `stack_box`、`stack_mass`、`default_agent_source`；`build_character_pack()` 透传字段并自动打包 `interaction_phrases.json`。 |
| `petcore/mods/manifest.py` | `+2 / -0` | 将 `interaction_phrases` 与 `interaction_phrases_path` 注册进 `PATH_KEYS`，纳入 `petcore mods validate` 的路径逃逸扫描。 |
| `petcore/content/phrases.py` | `+156`（新增） | 零 Qt 角色台词与互动台词加载器：支持 dict/list 两种格式、单文件 512KB 上限、`allowed_root` 防符号链接逃逸、`lru_cache` 按 `(path, mtime_ns, size)` 缓存，坏文件静默回退空对象。 |
| `petcore/builtin/features/fun.self-talk/host/factory.py` | `+32 / -8` | 正式消费 `CharacterSpec.phrases_path`，确立优先级：**用户自定义配置 > 角色包自带台词 > 全局内置池**；多宠不同角色各自说自身台词，无台词角色平滑回退。 |
| `tests/test_petcore_character_meta_and_phrases.py` | `+299`（新增） | 离线回归测试覆盖 legacy/mod/pack 自定义画布校验、路径逃逸拦截、台词加载器边界以及 `fun.self-talk` 三级优先级。 |

---

## 3. 性能分析与实测数据

- **文件 IO 与缓存策略**：
  - `load_character_phrases` / `load_interaction_phrases` 按 `(resolved_path, mtime_ns, size)` 做 `lru_cache(maxsize=64)`，命中缓存后零 JSON 解析、零文件内容读取；
  - 每次调用保留 `Path.resolve()` 以保证运行时防符号链接逃逸安全；仅在自言自语定时触发（几十秒级间隔）时调用。
- **本机实测**（Python 3.13.14，Windows）：
  - 冷读取（含磁盘读 + JSON 解析）：**695.0 µs**
  - 热命中（含 `resolve()` + `stat()` 校验，10,000 次均值）：**315.46 µs / 次**（几十秒触发一次，稳态 CPU 占用 < 0.001%）

---

## 4. 门禁与实机/冒烟验证记录

1. **静态检查**：
   - `ruff check` 全量变更文件 → `All checks passed!`（退出码 `0`）
2. **单元测试与架构/内置特性/文档守卫**：
   - `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_character_meta_and_phrases.py tests/test_petcore_character_pack.py tests/test_petcore_manifest.py tests/test_petcore_self_talk.py tests/test_petcore_self_talk_daily.py tests/test_petcore_architecture.py tests/test_petcore_builtin_mods.py tests/test_petcore_docs.py -q` → **105 passed in 6.68s**（退出码 `0`）
3. **隔离数据目录严格自检冒烟**：
   - `python -m petcore --root <tmp> --check --strict` → 退出码 `0`，`strict.problems == []`
