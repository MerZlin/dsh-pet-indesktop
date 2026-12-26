# PR 报告：4.5.0 默认 onedir 构建被 QtPdf 依赖闭包拒绝（2026-10-31）

> **基线**：`D:/dsh-pet-wt-pipe`（本工作树无 `.git`；改动前把四个文件 `cp` 到
> `.scratch/build45-slimfix/baseline/`，行数用 `diff -u` 统计，口径同 `git diff --numstat`：
> 只数 `+`/`-` 内容行，不含 `+++`/`---` 头）
> **环境**：Windows 11 10.0.26300 / Python 3.13.7 / PySide6 6.11.2 / PyInstaller 6.22.2 /
> 真实 GUI 会话（2560×1392，有显示设备）
> **范围**：构建与瘦身脚本 2 个、构建契约测试 1 个、打包文档 1 份；**`pet/` 一个字节没改**
> **派生产出**：`docs/INDEX.md` 登记一行；`.scratch/build45-slimfix/` 存日志与三个可复跑探针

## 一、根因

### 1.1 现象（主树原始日志，逐字）

`D:/dsh-pet-wt-main/.scratch/assistant-45-completion/c4-build-webm-chat.log` 尾部：

```
[1.5/3] Slimming bundle (unused Qt modules / redundant resources)...
[slim] REFUSED _internal/PySide6/QtPdf.pyd still imports: qt6pdf.dll
[slim] FAIL dependency closure check - nothing removed
Bundle slimming failed: 5
    + CategoryInfo          : OperationStopped: (Bundle slimming failed: 5:String) [], RuntimeException
exit=1
```

同一份日志 102 行还有一条关键证据：`Processing standard module hook 'hook-PySide6.QtPdf.py'`
——说明 **QtPdf 是被真实 import 拉进模块图的**，不是 `--collect-all` 顺手收来的。

### 1.2 原因链

1. `scripts/slim_bundle.py` 的移除白名单里躺着两条 QtPdf 条目：

   ```python
   f"{PYSIDE}/Qt6Pdf*.dll",
   f"{PYSIDE}/plugins/imageformats/qpdf.dll",
   ```

   文档里给的理由是「**无任何 PDF 代码路径**」。这句话在写它的时候（2026-09-16，
   `git log -S "Qt6Pdf" -- scripts/slim_bundle.py` → `eeb29bb0`）是真的。

2. 之后 K4C/F2 加了 PDF 附件读取：`pet/chat/pdf_document.py` 直接
   `from PySide6.QtPdf import QPdfDocument`（`read_pdf` 走 pdfium 取页数与逐页文字），
   并被 `pet/chat/agent_tools.py:1623`、`agent_write.py:1337`、`agent_patch.py:520`、
   `fs_structured.py:1633` 多处引用——它在聊天变体里是**活路径**。
   `pet/chat/pdf_document.py` 在当前主树里还是**未提交**状态（`git status` → `??`），
   所以这份白名单的假设从没被构建红灯纠正过。

3. 于是默认构建自相矛盾：`PySide6/QtPdf.pyd` 不在待删集合里（它不在白名单），
   但它静态 import 的 `qt6pdf.dll` 在白名单里。瘦身脚本开跑第一步就是依赖闭包校验，
   它如实报告「保留的二进制仍引用待删文件」并**拒绝删任何东西**（exit=5）。

**这不是"白名单少了两个文件"的误报，而是白名单本身过时**：闭包校验报的是一件真事。

### 1.3 为什么不能按"排除 PySide6.QtPdf"来修（任务书里的备选路径已被证伪）

任务书允许「若确认产品不依赖 QtPdf，则在 spec / 瘦身配置里明确排除」。源码检索与实测
都指向相反结论，因此**没有**走这条路：

| 证据 | 内容 |
|---|---|
| 源码 | `pet/chat/pdf_document.py:122`（可用性探测）与 `:130`（`_document_class`）各有一处 `from PySide6.QtPdf import QPdfDocument`；`grep -rn "QtPdf\|QtPdfWidgets\|qpdf" pet/` 无第二处使用者 |
| 调用链 | `agent_tools.py` / `agent_write.py` / `agent_patch.py` / `fs_structured.py` 都按 `.pdf` 后缀把文件路由到 `pdf_document` |
| 产物 | 未瘦身产物里三个文件都在：`Qt6Pdf.dll` 4,620,600 B、`QtPdf.pyd` 246,584 B、`plugins/imageformats/qpdf.dll` 42,296 B |
| 实测（本文 §4.4） | 用产物自己的字节读真 PDF：**带 `Qt6Pdf.dll` → 取出文字 `QtPdf probe OK`；把它拿掉 → `ImportError: DLL load failed while importing QtPdf`** |

即：排除 QtPdf 会让「聊天里拖一份 PDF 让助手读」在冻结包里直接失效（产品代码会走
`pdf_qt_unavailable` 降级文案，功能等于砍掉）。**所以修的是白名单，不是白名单的对立面。**

## 二、修改文件说明

行数为与 `.scratch/build45-slimfix/baseline/` 的 `diff -u` 增/删内容行统计。

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `scripts/slim_bundle.py` | +58 / −4 | ① 把 `Qt6Pdf*.dll` / `plugins/imageformats/qpdf.dll` 两条从**无条件**白名单挪进 `QT_PDF_GLOBS`，由 `qtpdf_is_live()`（包内有没有 `PySide6/QtPdf.pyd`）决定用不用；② 模块 docstring 里「QtPdf：无任何 PDF 代码路径」那条依据改写为实情（含两个不能选的错误方向）；③ **新增 `verify_binding_dll_pairing()`**，并在 `main()` 的瘦身后校验里与 `verify_required` 并联 |
| `scripts/build_onedir.ps1` | +45 / −3 | ① 文件头 docstring 与瘦身段注释同步（QtPdf 的处置从"一律瘦掉"改为"看绑定"）；② **新增 `$lazySeamHidden`** 并接入 PyInstaller 命令；③ `Wait-SmokeWindow` 增加错误对话框否决（详见 §4.5 的第二个缺陷）；④ 恢复被编辑工具吃掉的 UTF-8 BOM |
| `tests/test_bundle_slim.py` | +66 / −4 | `REDUNDANT` 去掉两条 QtPdf 条目；新增 `QT_PDF_RUNTIME` 常量与 7 条用例：有绑定→不删（2 条）、无绑定→照删（2 条，含"整栈同删时闭包校验仍通过"）、配对闸 2 条、大小写/分隔符 1 条 |
| `docs/ONEDIR_PACKAGING.md` | +6 / −0 | 「移除白名单」不再无条件声称瘦掉 `Qt6Pdf` + `qpdf.dll`，写明它随绑定在不在而变并链到本报告 |

### 2.1 `slim_bundle.py` 的三个关键点

**（a）白名单从「无条件」改成「条件」，判定来自包内文件。**

```python
QT_PDF_GLOBS = (f"{PYSIDE}/Qt6Pdf*.dll", f"{PYSIDE}/plugins/imageformats/qpdf.dll")
QT_PDF_BINDING = f"{PYSIDE}/QtPdf.pyd"

def qtpdf_is_live(rel_paths) -> bool:
    """包里带 `PySide6/QtPdf.pyd` 吗？带 = 产品有活的 PDF 读取路径。"""
    return any(_norm(r).lower() == QT_PDF_BINDING.lower() for r in rel_paths)

# plan_removals 内：
globs = REMOVAL_GLOBS if qtpdf_is_live(rel_paths) else REMOVAL_GLOBS + QT_PDF_GLOBS
```

为什么不是简单"撤回两条"：那样 chat 变体安全了，但 no-chat 变体会白背
`Qt6Pdf.dll`+`qpdf.dll` 共 **4.66 MB**——它连 `QtPdf.pyd` 都没有，一个字都用不上
（实测：无绑定形态下这一整栈本来就能安全删掉，见 §3.1 的三行对比）。
条件规则把两件事同时钉住：**有绑定 ⇒ 一个都不删；没有绑定 ⇒ 整栈照旧删**。
判据只看包内文件，不认变体名，所以以后加减变体都不必回来改这里。

**（b）闭包校验一行没动。** 校验逻辑、退出码、`REQUIRED_GLOBS` 全部保留；本次只是
不再把活依赖列进待删集合。现场证据见 §4.6：同一个函数在真产物上对旧白名单仍然拒绝。

**（c）新增第二道闸 `verify_binding_dll_pairing()`**，只查一个方向：

```python
def verify_binding_dll_pairing(rel_paths) -> list[str]:
    """`PySide6/QtPdf.pyd` 在包内时，它静态依赖的 `Qt6Pdf*.dll` 也必须在。"""
    lows = [_norm(r).lower() for r in rel_paths]
    binding = f"{PYSIDE}/QtPdf.pyd".lower()
    if binding not in lows:
        return []
    if any(fnmatch.fnmatch(low, f"{PYSIDE}/Qt6Pdf*.dll".lower()) for low in lows):
        return []
    return [f"{PYSIDE}/Qt6Pdf*.dll (required by QtPdf.pyd)"]
```

为什么值得再加一道：闭包校验靠 PE 静态导入表，这类「Python 绑定留下、底层 Qt 库被删」
的形态**只要哪天 PySide6 改成运行期动态加载 `Qt6Pdf.dll`，静态表就看不见了**。配对闸不读
导入表，只问「绑定和它必需的库在不在同一个包里」，因此那条失败模式永远过不了。它只查
一个方向，no-chat 变体「有 DLL 无绑定」（或两个都没有）是正常形态，不会误报（有用例钉住）。

### 2.2 `build_onedir.ps1` 的 `$lazySeamHidden`（第二个缺陷的处置）

这不是 QtPdf 那条链上的改动，而是**同一个构建任务里挡在 smoke 前面的第二个缺陷**，
发现与证据见 §4.5。这里只记改动：

```powershell
$lazySeamHidden = @(
    '--hidden-import', 'pet.context_menus.modern'
)
if (-not $noChat) {
    $lazySeamHidden += @(
        '--hidden-import', 'pet.assistant.search_ui',
        '--hidden-import', 'pet.assistant.session_search',
        '--hidden-import', 'pet.assistant.plan_card',
        '--hidden-import', 'pet.assistant.plan_view',
        '--hidden-import', 'pet.assistant.ask_card'
    )
}
```

与 `pet.screen_capture.ocr` / `ocr_worker` 完全同一条既有处置范式（运行期按字符串
import ⇒ 静态分析摸不到 ⇒ 显式 `--hidden-import`），`pet.assistant.*` 只在 chat 变体
添加：no-chat 用 `--exclude-module pet.assistant` 整包排除，再加 hidden-import 自相矛盾。

## 三、性能分析

### 3.1 瘦身面：chat 保留 4.66 MB，no-chat 照旧省下它

同一份**未瘦身**产物（主树 2026-10-29 的 SkipSlim 包）上跑纯函数 `plan_removals`，
三种口径并列（都可复跑）：

| 口径 | 计划移除 | 其中 Qt PDF | 含义 |
|---|---|---|---|
| 旧白名单（无条件） | **125** | `Qt6Pdf.dll`、`qpdf.dll` | 就是本次红掉的配置 |
| 新规则 + 包内有 `QtPdf.pyd`（chat 变体） | **123** | 无 | QtPdf 保留，PDF 附件可读 |
| 新规则 + 包内无 `QtPdf.pyd`（no-chat 变体） | **125** | `Qt6Pdf.dll`、`qpdf.dll` | 用不上的栈照旧删掉 |

真产物上的实测值（本轮构建日志）：**chat 123 项 / 75.85 MB**；**no-chat 125 项 /
80.51 MB**（= 75.85 + 4.66，多出来的正是 `Qt6Pdf.dll` 4,620,600 B + `qpdf.dll` 42,296 B）。
所以本批对体重的净影响只有 chat 变体的 **+4.66 MB**——那是 PDF 附件读取能力的价钱，
不是白背。

瘦身本体仍然在工作，且**没有放宽**：被删项全部落在白名单口径内——10 个 DLL
（`Qt6OpenGL` / `Qt6Qml*` / `Qt6Quick` / `Qt6VirtualKeyboard` / `opengl32sw` 等）
+ 1 个 PYD（`PIL/_avif.cp313-win_amd64.pyd`）+ 112 个非中英 `.qm` 翻译；
**零个 `.py`、零个模块**（审计脚本见 §4.2）。

产物结构（chat 变体，瘦身后）：`_internal` 1914 MiB，其中 `assets` 1543 MiB（角色帧素材）、
`imageio_ffmpeg` 84 MiB、`PySide6` 73 MiB、`cv2` 72 MiB、`resources` 32 MiB（OCR 模型）。

### 3.2 构建耗时（本机实测，含打包）

| 轮次 | 用途 | 耗时 | 结果 |
|---|---|---|---|
| attempt 1 | 首次默认构建 | **90 s** | 红：`ERROR: Unable to find 'D:\dsh-pet-wt-pipe\LICENSE'`（工作树基线缺文件，见 §6） |
| attempt 2 | 修 QtPdf 白名单后 | **1274 s** | exit=0，但产物启动即弹错误框（§4.5） |
| attempt 3 | 再修运行期 import 缝后 | **1730 s** | exit=0，产物可用（本报告 §4） |

PyInstaller 阶段本身（attempt 3）：分析起 0.4 s → 二分类 293 s → COLLECT 672 s 起 65 s；
其余时间在 Qt runtime 复制、各道门（presentmon / rapidocr / tts / 编码自检）、两次窗口
smoke 与 `Compress-Archive`（1.67 GB 目录）。attempt 3 比 attempt 2 多 456 s：**不做因果
归因**——6 个 hidden-import 只多 6 个模块（分析日志里各一行、合计 <1 s），而同一台机器上
杀软对 2.6 万个条目的首扫/重扫波动是分钟级的。要看真实差异，只能同机重复跑，本轮没做。

### 3.3 闸门的成本

- 依赖闭包校验要对包内每个 `.dll/.pyd/.exe` 调一次 pefile：本产物 26,775 个文件里的
  二进制全部过一遍，这一项是瘦身耗时的主体（秒级，远小于 PyInstaller 的十分钟）。
- 配对闸是纯字符串集合比较（`O(文件数)`，无 IO），代价可忽略；它只在瘦身后跑一次。
- 条件判定 `qtpdf_is_live()` 是一次列表扫描（同样的 `O(文件数)` 字符串比较），
  在 `plan_removals` 里跑一次，无 IO；相对 pefile 那一步完全淹没。
- QtPdf 留在包里对启动没有影响：`Qt6Pdf.dll` 只在第一次 `import PySide6.QtPdf`
  时才被 Windows 加载，聊天窗不碰 PDF 时零成本（主窗首帧实测见 §4.3）。

## 四、实机运行记录

### 4.1 构建：默认变体，**没有** `-SkipSlim`

```
$ powershell -ExecutionPolicy Bypass -File scripts/build_onedir.ps1      # 默认 -Variant webm-chat
=== cwd: /d/dsh-pet-wt-pipe ===
=== start: 2026-10-30T17:39:29+08:00 ===
...
[1.5/3] Slimming bundle (unused Qt modules / redundant resources)...
[slim] removed 123 files, freed 75.85 MB
[slim] bundle slimmed
...
[smoke] exe window appeared after 6.6s
[smoke] exe started OK
[smoke] --settings window appeared after 2.9s
[smoke] --settings started OK
[2/3] Packing portable zip...
      D:\dsh-pet-wt-pipe\dist-onedir\dsh-pet-standalone-webm-chat-portable.zip (1667.4 MB)
[3/3] Done. onedir dir: D:\dsh-pet-wt-pipe\dist-onedir\dsh-pet-standalone-webm-chat
=== end: 2026-10-30T18:08:18+08:00 ===
=== elapsed: 1730s ===
=== exit=0 ===
```

原始日志：`.scratch/build45-slimfix/build-webm-chat-attempt3.log`（324 行，含 PyInstaller
全量输出与 slim 的 JSON 摘要）。失败的两次也留着：`...attempt1-missing-license.log`、
`build-webm-chat.log`（attempt 2）。

### 4.2 产物

| 项 | 值 |
|---|---|
| onedir 目录 | `D:\dsh-pet-wt-pipe\dist-onedir\dsh-pet-standalone-webm-chat` — **1937 MiB / 26,775 文件** |
| exe | `dsh-pet-standalone-webm-chat.exe` — 24,024,191 B，sha256 `f10caa0abf15de5567886c2e24811b0e0905ca6dbfeac675580e753bb67255f7` |
| portable zip | `dist-onedir\dsh-pet-standalone-webm-chat-portable.zip` — 1,748,385,259 B（1667.4 MiB），sha256 `4dbbaf68da3818a2a315a0ee1dbae043c317783c32a95230738ca69169301f3e` |
| QtPdf 三件套 | `_internal/PySide6/Qt6Pdf.dll` 4,620,600 B、`QtPdf.pyd` 246,584 B、`plugins/imageformats/qpdf.dll` 42,296 B —— **都在** |
| 被瘦身项抽查 | `Qt6Quick/Qt6Qml*/Qt6VirtualKeyboard/opengl32sw.dll` 均不在包内（`ls _internal/PySide6 | grep -ci "quick\|qml\|virtualkeyboard\|opengl32sw"` → 0） |
| 模块图 | `PYZ-00.pyz` 收录 **3066** 个纯 Python 模块（改动前 3060，+6 即 §4.5 的 6 个缝） |

瘦身审计（对日志里的 JSON 摘要逐项归类）：123 项 = 10 DLL + 1 PYD + 112 `.qm`，
`any(r.endswith('.py') for r in removed)` → **False**。这条同时排除了「是不是瘦身把
Python 模块删了」这个怀疑（§4.5 的崩溃与瘦身无关）。

### 4.3 主窗与 `--settings` 冒烟（两套独立证据）

**(a) 构建脚本自带的门**（`Wait-SmokeWindow`，日志 §4.1）：主窗 6.6 s、设置窗 2.9 s 出现，
未触发早退、未超时。注意这两行本身**不足以证明产物健康**——它只看「有没有可见窗口」，
旧版本连 PyInstaller 的错误对话框都算过（§4.5 就是这么被漏掉的）；本轮已加标题否决。

**(b) 独立探针** `.scratch/build45-slimfix/smoke_probe.py`（EnumWindows 枚举该 pid 的可见
顶层窗口 → 校验标题不是错误框 → 截图统计亮度 → `taskkill /F /T` 收尾，全程隔离 `APPDATA`
到临时目录，不写用户配置）：

```
### MAIN ###   exit=0
{"window": {"title": "dsh-pet-standalone-webm-chat", "class": "Qt6112QWindowToolSaveBits",
            "rect": [0, 0, 2560, 1392]},
 "window_first_seen_s": 3.2, "alive_after_paint": true,
 "pixels": {"available": true, "non_black_ratio": 0.9255, "mean_luma": 190.69},
 "verdict": "ok"}
### SETTINGS ###   exit=0
{"args": ["--settings"], "window": {"title": "桌宠设置", "class": "Qt6112QWindowIcon",
            "rect": [862, 376, 816, 599]},
 "window_first_seen_s": 1.83, "alive_after_paint": true,
 "pixels": {"available": true, "non_black_ratio": 0.9997, "mean_luma": 243.17},
 "verdict": "ok"}
```

口径说明（不夸大）：主窗是**全屏透明 overlay**（`Qt6112QWindowToolSaveBits`，2560×1392），
桌宠画在右下角，所以「非黑像素占比 0.9255」量到的主要是透过透明窗看到的桌面——它证明的是
**没有黑窗/没有空帧**，不是「宠物像素级正确」。设置窗是实心窗口（816×599，标题「桌宠设置」），
0.9997 既是「不是黑窗」也是「整窗画满」。两次探针结束后 `tasklist` 均无残留守进程。

### 4.4 QtPdf 功能面：用产物自己的字节读一份真 PDF

探针 `.scratch/build45-slimfix/qtpdf_bundle_probe.py`：把产物 `PYZ-00.pyz` 的模块解到临时目录、
用**硬链接**把产物 `_internal/PySide6`、`shiboken6` 的原生二进制挂进同一根（不复制、不改产物），
再 `python -S` 在合成根上 `import PySide6.QtPdf`，读一份自造的 1 页 PDF：

```
# 正例（产物原样）
[probe] pyz modules=3058 linked binaries=32
{"pyside6": "6.11.2", "load_error": "none", "page_count": 1, "text": "QtPdf probe OK", "ok": true}
exit=0

# 阴性对照（同一套字节，仅不提供 Qt6Pdf.dll —— 等价于旧白名单删除后的产物）
NEGATIVE CONTROL exit: 2
{"pyside6": "6.11.2",
 "error": "ImportError: DLL load failed while importing QtPdf: 找不到指定的模块。"}
```

这就是本批修复的**必要性与充分性**证据：留着 `Qt6Pdf.dll` → pdfium 真能取出文字；
按旧白名单删掉 → 冻结包里 `import PySide6.QtPdf` 直接 DLL 加载失败（产品只会走到
`pdf_qt_unavailable` 的降级文案）。

**这条不覆盖什么**：它没跑冻结进程本身（exe 入口不可外部注入），所以「聊天窗拖入 PDF
→ 助手读出正文」的端到端交互**没有**像素级/真点击证据，见 §五。

### 4.5 第二个缺陷：产物启动即崩（与本批修复无关，但挡住 smoke）

attempt 2（QtPdf 白名单已修、构建 exit=0）的产物，独立探针第一次跑就抓到：

```
{"window": {"title": "Unhandled exception in script", "class": "#32770",
            "rect": [1072, 526, 416, 339]}, "window_first_seen_s": 0.82}
```

抓对话框子窗口文字（`.scratch/build45-slimfix/dialog_text.py`）：

```
WINDOW 'Unhandled exception in script'
  CHILD "Failed to execute script 'pet_entry' due to unhandled exception:
         No module named 'pet.context_menus.modern'"
```

**与瘦身无关的三条硬证据**：

1. 崩溃是 `No module named`（模块图缺项），瘦身只删二进制与 `.qm`：123 项 = 10 DLL + 1 PYD
   + 112 翻译，**零 `.py`**（§4.2 审计）；
2. `pet/context_menus/modern.py` 在源码里**存在**（692 B 的正常模块），是收集阶段没进图；
3. 构建目录里的模块表直接证明（测量于 attempt 2 构建目录，该目录随后被第 3 轮重建覆盖；
   命令可复跑：`grep -o "pet\.context_menus[a-z_.]*" build-onedir/<name>/Analysis-00.toc | sort -u`）
   → 当时有 `pet.context_menus` / `.fun_entry` / `.icons` / `.menu_styles` /
   `.menu_styles.common` / `.menu_styles.modern` / `.quick_launch` / `.registry` / `.shared`，
   **没有 `.modern`**；第 3 轮同一命令下 `.modern` 已在列（`--hidden-import` 生效）。

根因：2026-10-30 的「启动提速」把两处 import 改成了运行期解析，PyInstaller 静态分析看不见：

- `pet/context_menus/__init__.py:24-36`：PEP 562 `__getattr__` + `importlib.import_module(".modern", __name__)`。
  `pet/context_menu.py:7` 顶层 `from .context_menus import build_modern_menu` 一执行就走到它
  ⇒ **主窗启动即崩**。
- `pet/assistant/panel.py:107-131`：`heavy_imports.lazy_module("pet.assistant.X")` 把 import
  推迟到第一次属性访问，其中 5 个模块除这条字符串外没有任何静态 import
  （`search_ui` / `session_search` / `plan_card` / `plan_view` / `ask_card`）⇒ 打开助手
  不崩，第一次用搜索/计划/提问才崩，肉眼更难发现。

两处都是**主树未提交的 WIP**（`git status`：` M pet/context_menus/__init__.py`、
` M pet/assistant/panel.py`、`?? pet/assistant/search_ui.py`），所以它既不在任何已发布产物里，
也解释了「2026-10-29 的 SkipSlim 包还能跑」——那份包比这两个改动早。

处置：按既有范式在构建脚本里补 6 条 `--hidden-import`（§2.2），**没有动 `pet/`**。
复跑判据 `.scratch/build45-slimfix/scan_dynamic_imports.py`（把 `pet/**.py` 的动态 import
目标与产物 `PYZ-00.pyz` 的模块表对账）：

```
# attempt 2 产物（改前；该 PYZ 已被第 3 轮重建覆盖，下面是当时的实测记录）
MISSING: pet.context_menus.modern, pet.assistant.search_ui, pet.assistant.session_search,
         pet.assistant.plan_card, pet.assistant.plan_view, pet.assistant.ask_card   （6 项）
模块表规模：collected modules 3060
# attempt 3 产物（改后，现场可复跑）
MISSING: ['sys']        # 内置模块，天然不在 PYZ 的 toc 里，是扫描器的已知假阳性
11/11 目标全部 OK：context_menus.modern、assistant 5 件套、screen_capture.ocr/ocr_worker/translate、chat.models/service
模块表规模：collected modules 3066（+6）
```

同时加固了 `Wait-SmokeWindow`：出现 `Unhandled exception|Fatal error|Failed to execute
script|Traceback` 标题即 `throw`，不再把错误框当"窗口出现了"（这条正是 attempt 2 蒙过去的原因）。

### 4.6 闭包检查仍然活着（现场演示，不是断言）

用**模块自己的函数**在真产物（1.9 GB、26,775 文件的 attempt 2 包）上跑三组判定：

```
A. 旧白名单（含 Qt6Pdf*.dll）→ [('_internal/PySide6/QtPdf.pyd', ['qt6pdf.dll']),
                                ('_internal/PySide6/plugins/imageformats/qpdf.dll', ['qt6pdf.dll'])]
B. 新规则（包内有 QtPdf.pyd）→ []
C. 拿走 Qt6Pdf.dll 后配对闸 → ['_internal/PySide6/Qt6Pdf*.dll (required by QtPdf.pyd)']
```

A 是「原故障的现场复现」：只要谁把 `Qt6Pdf*.dll` 加回待删集合，这个检查立刻拒绝、exit=5，
**没有**被改成警告、**没有**被跳过。C 是新增的第二道闸在同一个真产物上生效。
单测侧 `tests/test_bundle_slim.py` **25 passed**（含 7 条新增：有绑定→不删 2 条、无绑定→照删 2 条、配对闸 2 条、大小写 1 条）。

### 4.7 其余验证

| 项 | 命令 | 结果 |
|---|---|---|
| 瘦身单测 | `python -m pytest tests/test_bundle_slim.py -q` | **25 passed** |
| 构建契约测试（会读 build 脚本的那批） | `python -m pytest tests/test_module_manifest.py tests/test_application_icon.py tests/test_packaging_keyring_notices.py tests/test_presentmon_packaging.py -q` | 140 passed / 6 failed，6 条全部是**工作树快照缺路径**：`android/NOTICE.txt`、`android/app/build.gradle.kts`、`.github/workflows/build-windows.yml`、`.gitignore` 不存在（本树无 `.git`、未带 android/CI 目录），与本次改动无关；其中 `test_windows_build_script_keeps_its_utf8_bom` 曾因我的编辑掉 BOM 而红，**已修复**（BOM 已还原，该用例现在绿） |
| ruff | `python -m ruff check scripts/slim_bundle.py tests/test_bundle_slim.py` | All checks passed |
| PowerShell 语法 | `[Parser]::ParseFile('scripts\build_onedir.ps1', [ref]$t, [ref]$e)` | `PS SYNTAX OK`（0 error） |
| setup.exe | `ISCC.exe`（Inno Setup 6）在 `C:\Program Files (x86)`、`C:\Program Files`、`D:\...`、注册表 Uninstall 项里**均不存在** | **未编译**：本机没装 Inno Setup。构建脚本只打印 `Installer: compile packaging\dsh-pet-webm-chat.iss with ISCC.exe`，`packaging/` 下也只有 `dsh-pet.iss` 一份（无按变体拆分的 `.iss`） |

## 五、没做到 / 不能验证的点

1. **冻结进程内的 PDF 端到端**：§4.4 证明「产物字节能读 PDF」，但没有在冻结进程里点开聊天窗
   拖入 PDF 走一遍（exe 入口无法外部注入代码）。真正的端到端要人工点一次，或等工程上给
   `--selftest` 之类的分流入口。
2. **真人交互冒烟**：主窗/设置窗的"出现、非黑、存活"都是程序判据，没有人工观感确认；
   主窗又是全屏透明 overlay，像素统计量到的是桌面（§4.3 已说明口径）。
3. **主树的最终指纹**：主树在断线期间又合入了产品改动，本报告的 sha256 只对
   `D:/dsh-pet-wt-pipe` 这一份快照成立；最终全量构建会在主树重跑，届时数字需重测。
4. **setup.exe / 安装态**：ISCC 不可用（§4.7），所以安装器路径、安装后自启动、
   卸载清理都没验证。
5. **体积回归口径**：`docs/ONEDIR_PACKAGING.md` 里 309 MB → 256 MB 那组数字是 2026-09 的
   实测，本产物 1937 MiB 的大头是 `_internal/assets`（1543 MiB 角色帧素材），与那组数字
   不同代，**不能相减**；本报告只给本轮实测值，没有改写历史数字。
6. **`characters/` 目录为空**：产物根下的 `characters/` 有目录、0 文件（素材实际在
   `_internal/assets/characters`）。这是既有打包形态，不是本批引入，也没有在本批处理。
7. **no-chat 变体**：本轮另起一次 `-Variant webm` 构建做对照，结果见下方 §4.8（若该节缺失，
   说明这次构建未在本次会话内完成，按 §五 口径视为未验证）。

## 六、冲突点（别的批次可能踩到）

1. **编辑工具会吃掉 `.ps1` 的 UTF-8 BOM**：`scripts/build_onedir.ps1` 首字节本应是
   `EF BB BF`（PowerShell 5.1 无 BOM 时按 ANSI/GBK 解码，中文注释与字符串会破坏引号配对）。
   我改这个文件时 BOM 被去掉，`tests/test_packaging_keyring_notices.py::test_windows_build_script_keeps_its_utf8_bom`
   当场变红——**改 `*.ps1` 之后务必检查首字节**，已还原。
2. **`packaging/build_variant.py` 是构建期生成物**，值随最后一次构建变（现在是 `webm`）；
   `dsh-pet-standalone-webm-chat.spec` 同理（PyInstaller 每次 `--noconfirm` 重写，
   日志里有 `INFO: wrote ...spec`）。**所以"在 spec 里排除模块"这条路对默认构建无效**，
   瘦身白名单与 CLI 参数才是真正的单一真相源。
3. **`-SkipSlim` 的绿色不能当成默认构建的绿色**：attempt 2 证明 exit=0 + 脚本自带 smoke
   两个绿，产物仍然启动即崩。判据要落在「窗口标题不是错误框」+「模块图对账」上。
4. **主树两份 PDF/懒加载改动尚未提交**：`pet/chat/pdf_document.py`（`??`）、
   `pet/context_menus/__init__.py` 与 `pet/assistant/panel.py`（`M`）。提交时若又调整了
   懒加载清单，`$lazySeamHidden` 需要同步（判据：重跑 `scan_dynamic_imports.py` 让 MISSING 归零）。

## 七、主线收口补记（2026-10-31）

构建代理断线后，主线把该分支的构建修复合入主树，并补上两处**它没覆盖到的真实风险**：

1. **惰性导入清单补齐到 15 个**。构建代理当时的清单只有 `context_menus.modern` +
   `search_ui / session_search / plan_card / plan_view / ask_card`；但主树
   `pet/assistant/panel.py` 的 `heavy_imports.lazy_module` 目标共有 15 个，其中
   **`jobs` 与 `jobs_ui` 是打开「任务记录」页才会用到的**，缺它们会让冻结包在那一页
   `ModuleNotFoundError`（源码测试、启动 smoke 都看不到）。现清单逐字覆盖
   context_spill / turn_journal / plan / plan_card / plan_mode / plan_view / jobs /
   jobs_ui / session_search / search_ui / ask_card / terminal_report / turn / usage /
   work_record。
2. **机器守卫**：新增 `tests/test_onedir_lazy_imports.py`，把 `pet/**.py` 里所有
   `lazy_module("字面量")` 目标与 `scripts/build_onedir.ps1` 的 hidden-import 清单对账；
   先红（15 个全缺）→ 补清单后 42 passed（含 `test_bundle_slim` 与 BOM 守卫）。
3. 因此本报告 §四/§五 的 **sha256 与模块数仍只对应 `D:/dsh-pet-wt-pipe` 快照**；
   主树在加入写授权、检索/任务中心、#367 等批次后必须重跑一次默认 chat/nochat 构建，
   届时以那次日志与数为最终发布证据。

## 八、主线最终双变体重建（当前主树）

构建树同步了当前主树（`diff -rq pet/` 为空），默认构建（**没有 `-SkipSlim`**）两条都 exit=0：

| 项 | webm-chat | webm（no-chat） |
|---|---|---|
| 耗时 | 34m45s（21:34:36→22:09:21） | 31m52s（22:09:23→22:41:15） |
| onedir | 1937 MiB | 1931 MiB |
| portable zip | 1,748,418,031 B / `ead2af84d4c063fc3ad8870774fbb67a86e98d2404b14c9e8e10e2c9eaa238ae` | 1,743,700,081 B / `54800b0009f13f3cf2f49e97e6eb124f6b1ee61fd0fa1e688e33a8d928870ad4` |
| exe | `c1800be6d5054f9186f80dbe93ed4bdabcc90cb74f765b7db25b29f2f2f07e36` | `cd800fb9838ea94f82d794489d6d5ce0d5e932d2ec2b9629f4f5b37016306f9b` |
| 冻结模块 | 3172 | 3066 |
| slim | 123 文件 / 75.85 MB | 125 文件 / 80.29 MB |
| smoke 主窗 / 设置窗 | 8.4 s / 3.3 s | 5.8 s / 2.7 s |

模块核对（`pyi-archive_viewer -r -b` 对 PYZ）：

- Chat：15 个 `pet.assistant.*` 惰性目标全部在包内，`pet.context_menus.modern` 也在；
- No-Chat：`pet.assistant` 零命中，`pet.context_menus.modern` 仍在；
- QtPdf 三件套（`QtPdf.pyd` / `Qt6Pdf.dll` / `plugins/imageformats/qpdf.dll`）：Chat 三件都在，No-Chat 三件都不在。

日志：`.scratch/build45-slimfix/final-build-chat.log` / `final-build-nochat.log`。
**仍未做**：setup.exe（本机没装 Inno Setup，ISCC 不存在）、安装/升级/卸载、macOS/Linux 构建与真 GUI；
`dist` 只落在这棵构建树，没有复制到部署目录。

