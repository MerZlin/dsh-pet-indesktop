# PetCore 状态气泡池与肥鱼轻量高清素材包 · 2026-12-20

[工程日志 L225](PETCORE-LOG.md) · [报告索引](INDEX.md) · [远端发行页](https://github.com/MerZlin/dsh-pet-mod/releases/tag/feiyu-hd-v1.0.0)

## 一、核心特性

自言自语开启后，手动状态和 AI 自动工作会选用对应的台词。11 种状态各 24 条，由大模型批量创作后随包离线提供。每只宠物可以分别选状态专属、自定义、使用主气泡池。自定义留空使用对应内置台词，切换来源保留已写内容。专属和自定义模式暂停每日一句、主池彩蛋及主池播放进度。点击回应的台词保持独立。原有自言自语开关默认关闭。

正式 Mod 仓新增 3 个独立角色包。每个包可单独使用，按主题保留部分原版动画，切换角色时保留原角色。三个包合计覆盖 11 种手动状态。素材沿用 640×360、24 fps 透明帧序列，每段 241 帧，核对了原视频 SHA-256 和 white-v5 标记。

## 二、修改文件说明

本次按 `git diff --numstat` 统计。已有未提交修改的文件用任务开始时快照与 `git diff --no-index --numstat` 计算增量。生成的 ZIP、安装包、截图和测试目录不入主仓。

| 主仓路径 | 增 / 删 | 内容与原因 |
| --- | --- | --- |
| `petcore/ui/pet_window.py` | +11 / −0 | 提供气泡使用的状态键，手动状态优先，自动工作要求真实工作动画。 |
| `petcore/config.py` | +19 / −0 | 增加按宠保存的稀疏配置，过滤未知状态及模式，按行去重。 |
| `petcore/settings_schema.py` | +2 / −0 | 描述状态池字段和取值，便于外部设置工具发现。 |
| `petcore/builtin/features/fun.self-talk/state_lines.json` | 新增 +288 / −0 | 内置 264 条去重短句，省去运行时生成开销。 |
| `petcore/builtin/features/fun.self-talk/host/factory.py` | +122 / −4 | 加载词库，按宠和状态洗牌，显示成功后再推进。加入状态、来源、编辑与复制控件，支持保存和撤销。 |
| `petcore/ui/external_links.py` | +1 / −0 | GitHub 主源失败时先试 Gcore，再试 Fastly，缓解本次旧清单命中。 |
| `tests/test_petcore_self_talk_daily.py` | +75 / −0 | 验证词库覆盖、显示失败重试、跨轮防连读、主池隔离、空自定义及保存撤销。 |
| `tests/test_petcore_work_animations.py` | +3 / −0 | 真实动画中验证 AI 工作、手动睡觉与恢复自动的优先级。 |
| `tests/test_petcore_dlc_download.py` | +7 / −0 | 检查官方索引两条 CDN 备用地址。 |
| `docs/INDEX.md` | +2 / −0 | 登记报告以便检索。 |
| `docs/PETCORE-LOG.md` | +6 / −0 | 记录 L225 的改变和验证边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1 / −0 | 增加 L225 检索行。 |
| 本报告 | 新增 +67 / −0 | 保存测量、实机和远端发布证据。 |

Mod 仓 `git diff --numstat de7e300 16d1536` 的结果如下。

| `MerZlin/dsh-pet-mod` 路径 | 增 / 删 | 内容与原因 |
| --- | --- | --- |
| `.github/workflows/feiyu-hd.yml` | 新增 +53 / −0 | 从固定的数据提交重组并校验三包，回下载 ZIP 和索引比对后打验证标签。 |
| `README.md` | +10 / −0 | 写明主题包内容及使用方法。 |
| `dlc-index.json` | +190 / −1 | 上架三个角色素材条目，提供完整包和校验分片。 |
| `packs-index.json` | +149 / −1 | 让旧版角色素材入口同步发现三个包。 |

独立数据分支 `feiyu-hd-data-v1` 的 `ca4a2ff` 新增九个二进制文件。`feiyu-hd-{work,play,food}-1.0.0.zip.part01` 和各自的 `.part02` 都为 16,777,216 字节，`.part03` 依次为 903,260、6,208,190、6,248,699 字节，供分片校验和续传。

## 三、性能分析

Windows 11、Python 3.12.10、PySide6 6.12.0，在仓库根以 `PYTHONPATH=.` 运行 `python .scratch/statepacks/live.py` 和 `python .scratch/statepacks/panel.py`。

- 工作状态取句与出队 10,000 次，含周期洗牌，中位数 3.1 µs，P95 5.9 µs。只在原有自言自语触发时取句，默认间隔 20–60 秒。未增加逐帧查询、定时器、后台线程或生成文本的网络调用。已有的语音及配图功能沿用原设置。
- `tracemalloc` 启用下首次加载 1 次实测 741.3 µs，Python 内存净增 28,587 字节。单宠遍历全部 11 个内置队列再增 6,465 字节。首次读取一个 JSON，之后进程内缓存。队列占用随访问的状态及用户台词量增长，移除宠物时释放。自定义编辑复用现有配置保存流程。未测长时间进程 RSS。
- 仅在刷新清单且主源失效时可能多发一次备用请求。单次网络探针 Fastly 0.47 秒返回旧 18 项，Gcore 1.26 秒返回 21 项。缓存的新鲜度取决于节点，仍有延迟风险。下载沿用原分片、SHA-256 和磁盘导入机制。

下表从点击到导入并切换结束，每种条件每包 1 次，三包联网测试并发执行。工作包复用了上次未完成的分片，不能把 51 秒当作全新下载速度。缓存复测使用独立的空 Mod 目录。

| 名称 | ZIP 字节 | 动画段数 | 联网下载并生效 | 已有完整缓存后导入 |
| --- | ---: | ---: | ---: | ---: |
| 专注工作 | 34,457,692 | 9 | 续传 51.0 秒 | 19.8 秒 |
| 午后游乐 | 39,762,622 | 10 | 首次 371.2 秒 | 20.2 秒 |
| 美食时光 | 39,803,131 | 10 | 首次 434.5 秒 | 20.3 秒 |

## 四、实机运行记录

1. 两项自言自语回归在实现前 `2 failed`，旧逻辑混入每日句并缺少状态编辑控件。实现后八个相关文件 `170 passed`。加测词库和切换边界后，`python -m pytest -q tests/test_petcore_self_talk_daily.py tests/test_petcore_work_animations.py tests/test_petcore_dlc_download.py` 返回 `59 passed in 7.86s`。`ruff check pet/ tests/ petcore/` 通过。
2. `python .scratch/statepacks/suite.py` 将全库 645 个文件分 12 组运行，结果为 12,221 passed、24 skipped、6 failed。与[上次基线](PR-REPORT-TRAVEL-BONGO-2026-12-20.md)一致的失败为旧 WebView 打包样本 4 项、旧构建脚本 BOM 1 项和历史文档品牌检查 1 项。新增的词库完整性用例及补充断言在分组运行后单独复跑。未做三轮 CPU 满载复跑。
3. `git -C ../dsh-pet-mod ls-remote --tags origin '*feiyu-hd*'` 显示 `feiyu-hd-v1.0.0` 和 `dlc-feiyu-hd-verified-v1` 都指向 `16d153656a05ed7b3caa72b9359de42029a6b7f9`。后者由 Actions 在回下载核对发行资产和 `packs-v1` 两份清单之后创建。本机 GitHub 直连受限，实际下载经过 CDN。
4. `python .scratch/statepacks/three.py` 使用隔离配置和 Qt 离屏窗口，真实点击资源与 DLC 页及确认按钮。清单返回 21 项，3 个目标都默认勾选立即切换，界面返回「已立即切换使用」，同进程角色 ID 随之改变。最初脚本误判角色来源 `mod` 为解码器类别，三次都在切换之后断言失败。修正探针后，`python .scratch/statepacks/live.py` 校验下载的 ZIP 与原包 SHA-256 相同，重新读取持久化角色，逐项确认动画带有帧目录且播放器实际为 `FrameSeqClip`。Windows 原生 Qt 控件抓图确认 11 个状态的可见气泡均来自对应词库，输出 `AI work`、`PASS 11`。
5. 一次离屏缓存复测在已抓到工作动画后进程异常退出，退出码 3221226505，未确定根因。测试脚本补上显式关闭窗口、等待线程池及处理 Qt 延迟删除后，`QT_QPA_PLATFORM=windows` 下 `python .scratch/statepacks/recheck.py` 在三个隔离进程重试，分别播放到第 32、33、31 帧，全部正常关闭，输出 `PASS cache + import + live frames x3`。未在其他操作系统复验。
6. `scripts/build_petcore.ps1 -Clean -Installer -OutputRoot artifacts/statepacks/setup` 使用本机开发证书，隔离应用数据。`check.json` 返回 `strict.enabled=true`、`problems=[]`。打包后的词库与源文件字节相同，11 组均有 24 句。`Get-AuthenticodeSignature` 返回 `Valid`，Setup 369,566,800 字节，SHA-256 为 `633c6e7fb288b110ead05aff59981b51fdee12c8dbd052685f576bf2f219615b`。未实际覆盖用户安装，开发证书在其他机器上的信任状态未验证。

本地 `artifacts/statepacks/` 保存预览、设置截图、下载页、三个 ZIP 和 Setup。`evidence/` 下含原始下载日志、修订后的验证脚本、统计和 `SHA256SUMS.txt`。
