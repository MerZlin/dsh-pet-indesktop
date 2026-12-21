# petcore Windows 混合动画打包与本地功能合入

## 一、核心特性

同一份代码过去会因构建机缓存有无而生成不同的安装包。深深的 106 个 WebM 原片已入库，派生帧序列被 Git 忽略。直接复制素材目录时，干净检出只会得到原片。

Windows 的 petcore 构建现以 12 月 20 日 Setup 使用的 38 个动作作为固定清单。自动模式下，待机、拖动、转身、移动和点击合计 11 段，余额事件 6 段，随机动作 21 段使用 WebP。其余 68 段使用 WebM。原片全部随包保留。

## 二、修改文件说明

L220–L226 汇入 `f775f4ca`，相对 `7aa63377` 共 87 个文件，+3815/−513。逐文件说明和实机记录见 [L220–L226](PETCORE-LOG.md#l220--2026-12-17--dlc-列表淡雅状态徽标与未签名-setup-重建) 以及其中的报告。范围包括 DLC 状态和跨盘安装、状态动画与自语、旅行肥鱼、可选 Bongo Cat 和 14 项已有扩展的升级。`git diff --numstat 7aa63377 f775f4ca` 可复核合并后的净改动。

L229 的 `git diff --cached --numstat` 如下。

| 文件 | 增/删 | 用途 |
|---|---:|---|
| 新增 `packaging/petcore-webp.txt` | +38/−0 | 用相对路径标识原包选片，避免依赖目录返回顺序。 |
| 新增 `scripts/prepare_petcore_assets.py` | +80/−0 | 复用单片校验和转换器，在新目录准备所选帧和清单。 |
| `petcore/paths.py` | +1/−0 | 加载器与空闲转换器共用清单文件名。 |
| `petcore/content/legacy.py` | +9/−1 | 自动模式按相对路径过滤覆盖安装留下的其他缓存。 |
| `petcore/media/provision.py` | +3/−0 | 带清单的角色跳过空闲转换，保持原有选择。 |
| `tests/test_petcore_legacy.py` | +26/−0 | 校验同名不同目录、自动选择、显式开关和旧文件保留。 |
| `tests/test_petcore_provision_idle.py` | +9/−0 | 断言随包角色不会启动后台转换。 |
| `scripts/build_petcore.ps1` | +11/−2 | PyInstaller 读取暂存目录，成品自检拒绝错误的后端分配数量。 |
| `tests/test_petcore_candidate_packaging.py` | +43/−0 | 检查各类别数量、常用动作、复制范围与源目录保留。 |
| `docs/ONEDIR_PACKAGING.md` | +8/−0 | 区分 petcore 和原版全量转换的构建要求。 |
| `docs/PETCORE-LOG.md` | +7/−0 | 记录 L229 的行为和验证边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 增加可检索的批次入口。 |
| `docs/INDEX.md` | +1/−0 | 登记验收记录。 |
| 新增本报告 | +61/−0 | 汇总本次推送范围、实测和回滚办法。 |

## 三、实现要点

先确认 106 个源片中恰有 38 个不同的清单成员。复制素材时跳过深深的整棵旧帧目录。按原片 SHA-256 查找对应世代，检查编码档、反解标记、帧数和连续非空文件。命中时仅拷贝元数据和编号帧，缺失或失效时调用 `convert_clip` 在目标目录按 Q70、white-v5 生成。完成后逐段重新校验。构建末尾读取本次 exe 写出的报告，播放方式数量不符时中止。

## 四、性能分析

- Windows 11 26200 x64，AMD Ryzen 7 H 255，16 个逻辑处理器，Python 3.12.10，PySide6 6.12.0。与测试并行，在暂存目录执行一次 `python -m scripts.prepare_petcore_assets <新目录>` 对应入口，命中 38/38。以 `runpy.run_module` 调用，`time.perf_counter` 测得 19.662 秒，`psutil.Process().memory_info().peak_wset` 为 46.746 MiB。
- 在有无清单的两份相同素材上运行 `load_character("shenshen", root=目录)`。各预热 1 次，交替顺序各计时 10 次。无清单时中位数 141.82 ms（131.46–149.15），有清单时 68.85 ms（61.46–70.87）。两组都是 38+68。清单让其余 68 段跳过源摘要与缓存查找。该数字仅覆盖角色加载。
- 每次实际构建准备一次素材，读取源文件、遍历目录、计算摘要并复制文件。帧目录共 130,423,396 字节，每次构建会占用一份额外暂存空间。未命中的片段还会启动本地 ffmpeg 并逐帧编码。此步骤没有网络访问或新增常驻线程。
- 自动模式在角色载入时判断一次文件，清单存在时读取一次并构建临时集合，函数返回后释放。播放每帧新增文件读取为 0。后台供给启动时多查一次文件，带清单时省去一条等待线程和后续自动转换。
- 用独立的 `python -B` 进程创建离屏 QApplication，加载相同的 `idle` 原片，在 `ClipLibrary(mode).clip_for(spec)` 上调用 `start()`。模式顺序为 auto、off、off、auto、auto、off。首张可读图出现 1 秒后，Qt 定时器每 100 ms 采集一次 `psutil.Process.memory_info().private`，主进程和递归子进程相加，每轮 30 个采样取中位数。FrameSeqClip 三轮分别为 30.03、30.19、29.70 MiB，WebMClip 分别为 103.71、89.36、89.00 MiB。每轮收到 101–102 个有效帧回调。数据仅覆盖待机播放组件，未测完整桌宠的常驻内存。

## 五、实机运行记录

在本机将 `PETCORE_LEGACY_ASSETS` 指向暂存的 `characters`，使用隔离的 `APPDATA`，执行 `python -m petcore --check --strict --out final-warm.json`。退出码 0，默认模式下报告 `animations=106`、`backends={"frameseq":38,"webm":68}`、`strict.problems=[]`。调用 `start_background_provision` 输出 `provision started False`。

以 12 月 20 日 `artifacts/setup-sync/dsh-pet-core/_internal/assets` 为参照，按相对路径、大小和 SHA-256 比较深深帧目录。输出 `files 9196 9196 meta 38 frames 9158 bytes 130423396`、`hash mismatches 0`。原有动作及对应帧文件全部保留。

另在没有任何帧缓存的独立检出目录验证生成路径。执行 `python -m scripts.prepare_petcore_assets ../cold-assets`，验证时用 3 个额外工作线程调用同一 `stage_clip` 提前准备部分片段，实际预生成 21 段，其余由主进程生成。最终输出 `0 cached, 38 converted`。冷生成的 9,196 个文件与旧包比对同样为 0 处差异。此次辅助并行仅用于验证，未将其耗时当作默认串行构建时间。

## 六、测试与验证

- 新增两项回归先因缺失准备模块失败，实现后 `python -m pytest -q tests/test_petcore_candidate_packaging.py` 得到 12 passed。合入时的状态动画、扩展、配置和记忆等 15 个测试文件共 172 passed。
- 覆盖安装与空闲转换用例修改前均失败，实测多采用了 random 目录的片段且启动了后台线程。修复后 `python -m pytest -q tests/test_petcore_{legacy,provision_idle,platform,candidate_packaging,architecture}.py` 对应五个文件 67 passed。没有清单的角色沿用既有行为，显式 off 和 only 保持原语义。
- `python -m pytest -q --collect-only` 收集 647 个文件、12,279 项。按文件分 12 组运行 `python -m pytest -q --tb=short`，12,248 passed、24 skipped、7 failed。失败用例 ID 与基线逐条相同，涉及 bundle_slim 四项、历史文案、原版构建脚本 BOM、HTTP 重试各一项。按用户授权保留这些既有失败。
- 动画、拖动、帧序列、自语、旅行、DLC、设置搜索、扩展同步、空闲转换和角色载入共 12 个文件，16 个逻辑核满载下连续三轮各 160 passed。耗时 40.29、46.38、42.87 秒。`psutil.cpu_percent(interval=0.75)` 采样数为 55、63、59，三轮平均占用均为 100.0%。Ruff 通过。

## 七、限制与回滚

验证目标为 Windows 自动播放模式。用户手动禁用帧序列、另换角色或另装资源后，播放分配可能变化。未覆盖安装到用户当前目录。需要回退时可单独还原 L229，重新使用原先按本地目录打包的流程。L220–L226 和此前的记忆、配置导入各自保留独立提交记录。
