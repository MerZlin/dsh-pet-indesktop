#!/usr/bin/env bash
# 构建 dsh-pet-standalone macOS .app（本地与 CI 共用的唯一构建入口）。
#
# CI（.github/workflows/build-macos.yml）与本脚本必须保持一致——构建逻辑
# 只有这一份，CI 通过调用本脚本复用，不在 workflow 内联 PyInstaller 命令，
# 避免两处漂移（曾因本地脚本漏 --collect-all PySide6.QtMultimedia 而可能
# 打出缺 QtMultimedia 的坏包）。
#
# 用法：
#   ./scripts/build_macos.sh                          # 本地默认输出 build/macos
#   ./scripts/build_macos.sh --dist dist              # CI：输出到 dist/
#   ./scripts/build_macos.sh --variants webm-chat,webm # 只构建指定变体（CI 只发两个）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# 默认用 PATH 上的 python3（源码环境）；可用 PYTHON_BIN 覆盖。
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo python3)}"
# 本机构建隔离依赖目录（scripts/ 下无安装脚本时用系统 python）；CI 走 pip
# install 的系统环境，该目录不存在时直接用系统环境，不设 PYTHONPATH。
BUILD_DEPS="$ROOT/build/.build-deps"
DIST_DIR="$ROOT/build/macos"
WORK_DIR="$ROOT/build/.pyinstaller/macos"
VARIANTS="webm-chat,webm,gif-chat,gif"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dist) DIST_DIR="$2"; shift 2 ;;
        --variants) VARIANTS="$2"; shift 2 ;;
        *) echo "未知参数: $1" >&2; exit 1 ;;
    esac
done

cd "$ROOT"
"$PYTHON_BIN" scripts/verify_bundle_tts.py --environment
if [[ -d "$BUILD_DEPS/PyInstaller" ]]; then
    export PYTHONPATH="$BUILD_DEPS${PYTHONPATH:+:$PYTHONPATH}"
    export PYINSTALLER_CONFIG_DIR="$ROOT/build/.pyinstaller/config"
fi

"$PYTHON_BIN" scripts/make_icon.py --icns

# 仅当要构建 gif 变体时才生成 GIF 素材（convert_to_gif 默认幂等：只转换
# 缺失/过期的，CI 只构建 webm 变体时不会触发）。
if [[ ",$VARIANTS," == *",gif-chat,"* || ",$VARIANTS," == *",gif,"* ]]; then
    "$PYTHON_BIN" scripts/convert_to_gif.py --clean
fi

mkdir -p "$DIST_DIR" "$WORK_DIR"

IFS=',' read -ra variant_list <<< "$VARIANTS"

# 素材硬门（2026-10-11，与 Windows 的 build_onedir.ps1 同口径）：帧序列产物
# assets/characters/<角色>/frameseq/ 是刻意不入库的派生产物（.gitignore），而
# --add-data 对非 GIF 变体整树拷贝 assets/characters——素材在就进包、缺了也不
# 报错，于是缺帧序列的包会被静默打出来（用户长期看到未转换素材）。这里在
# PyInstaller 起跑前验证每个 clip 都有当前世代的帧序列产物，非零即中止。
# GIF 变体跳过本门：它打包 assets/characters_gif（convert_to_gif.py 直出），
# 素材树里没有也没有 frameseq 这一层，本门不适用。
needs_frameseq=0
for requested in "${variant_list[@]}"; do
    case "$requested" in
        gif|gif-chat) ;;
        *) needs_frameseq=1 ;;
    esac
done
if [[ "$needs_frameseq" == "1" ]]; then
    if ! "$PYTHON_BIN" scripts/check_frameseq_bundle.py; then
        echo "[frameseq] 帧序列素材不完整，拒绝出包（补法见上面的 stderr）" >&2
        exit 1
    fi
fi

# 本地 OCR 模型硬门（2026-10-13，与 Windows 的 build_onedir.ps1 同口径）：
# 「截图提取文字」走随包的三个 ONNX 模型（resources/rapidocr_models/，30.3 MiB），
# 缺件或换版时产品不崩——只会让识别静默变差或直接报"请重新安装"。这里在
# PyInstaller 起跑前按"文件名 + sha256"挡住（判据来自 pet/screen_capture/ocr.py，
# 三端共用同一个脚本）。
if ! "$PYTHON_BIN" scripts/verify_rapidocr_models.py; then
    echo "[rapidocr] 本地 OCR 模型不完整，拒绝出包" >&2
    exit 1
fi

# rapidocr 自己的两份配置数据（config.yaml / default_models.yaml）也必须进包：
# 只带模型的包在冻结环境里连引擎都构造不出来（2026-10-13 实测，v1 变体）。为什么
# 不用 --collect-data rapidocr：那会把它 wheel 自带的同一批 30.3 MiB 模型再收一份
# （v2 变体实测），而模型我们只从 resources/ 拿一份；所以只显式补这两份 yaml。
RAPIDOCR_DIR="$("$PYTHON_BIN" -c "import os, rapidocr; print(os.path.dirname(rapidocr.__file__))")"
if [[ -z "$RAPIDOCR_DIR" ]]; then
    echo "[rapidocr] 解析不出 rapidocr 包目录" >&2
    exit 1
fi
for cfg in config.yaml default_models.yaml; do
    if [[ ! -f "$RAPIDOCR_DIR/$cfg" ]]; then
        echo "[rapidocr] 包数据缺失：$RAPIDOCR_DIR/$cfg" >&2
        exit 1
    fi
done

# 两个模块都要显式 --hidden-import（2026-10-13 交叉审查 B1；切片 5 加了第二个）：
#
# 1. 宿主侧引擎 pet.screen_capture.ocr —— 截图动作走的是**动态** seam：
#    pet/screen_capture/actions.py 用 importlib 按字符串（OCR_MODULE = "ocr"）解析它，
#    全仓没有一处静态 import 指向这个模块。PyInstaller 从入口出发的静态分析摸不到它，
#    于是模型和配置都在包里、引擎模块却不在：冻结包里解析不出引擎，右键「截图 →
#    提取文字」永远置灰。它的依赖（rapidocr / cv2 / numpy / onnxruntime）随这条
#    hidden-import 被静态收集。
# 2. 识别子进程 pet.screen_capture.ocr_worker（切片 5）—— 模块名只出现在命令行
#    字符串里（<exe> --ocr-worker），静态分析同样摸不到。缺它不会崩，只是每次识屏
#    报"起不了工作进程"。
RAPIDOCR_HIDDEN=(--hidden-import pet.screen_capture.ocr --hidden-import pet.screen_capture.ocr_worker)

# 另一类「静态分析看不见的 import」（2026-11-01，Astra 发布阻塞）：**运行期按字符串
# 解析**。2026-10-30 的启动提速把两处 import 改成惰性解析，PyInstaller 因此收不到目标
# 模块，冻结包里第一次访问就直接 ModuleNotFoundError：
#   1. `pet/context_menus/__init__.py` 的 PEP 562 `__getattr__` +
#      `import_module(".modern")`：`pet/context_menu.py` 顶层
#      `from .context_menus import build_modern_menu` 一执行就走到它 ⇒ **主窗启动即崩**；
#   2. `pet/assistant/panel.py` 的 `heavy_imports.lazy_module("pet.assistant.X")`：这些
#      模块只在第一次用到对应界面时才 import ⇒ 打开助手不崩、点「任务记录」才崩。
# 清单**只有一份**（`scripts/dynamic_hidden_imports.py`），三端脚本都从它取参数；
#  之前只有 Windows 的 build_onedir.ps1 补了这份清单，Linux/macOS 一条没带 ⇒ 这两端
#  打出来的包一启动就 `ModuleNotFoundError: pet.context_menus.modern`（2026-11-01 实踩）。
#  `--check` 是 fail-closed 的那一半：源码里新增惰性目标却忘了登记，构建在这里中止。
#  守卫：tests/test_onedir_lazy_imports.py。
if ! "$PYTHON_BIN" scripts/dynamic_hidden_imports.py --check; then
    echo "[hidden] 动态导入目标清单与源码不一致，拒绝出包" >&2
    exit 1
fi

# Rust Harness（pet-harness，2026-11-11 R6）：助手的引擎是 Rust 的 pet-harness，
# pet/harness_client/locate.py 按「打包形态 → 开发树 → PATH」找它——开发机上
# target/release 永远在，没随包的包在本机也"能用"，到干净机器才暴露成"引擎不可用"。
# 这里把它变成构建期硬事实（与 build_onedir.ps1 / build_linux.sh 同一份实现）：
#   构建 release 二进制 → 门禁（自述版本 = 清单版本、动态依赖只允许系统库、
#   在剔掉 cargo/rustc 的 PATH 下跑 doctor）→ 写版本/哈希清单 + 第三方声明 + 许可
#   全文 → 落进 .app 的 Contents/Frameworks/bin/。
# macOS 上不套 +crt-static（该目标没有静态 CRT 这回事）；动态依赖门只允许
# /usr/lib/libSystem 一类的系统库，非系统 dylib 一律判失败。
HARNESS_STAGING="$ROOT/build/harness-bundle"
echo "[harness] 构建并校验 Rust pet-harness ..."
"$PYTHON_BIN" scripts/build_harness_bundle.py stage --staging "$HARNESS_STAGING"

# ---------- 内置素材只带 core 闭包（与 build_onedir.ps1 / build_linux.sh 同一条发布形态） ----------
# 发布形态（2026-10-22 定）：内置素材只带 core 闭包五类（idle/move/turn/click/drag），
# events/random 由素材包按需安装。
#
# 为什么本脚本也要做（Astra 发布入口一致性，2026-11-23）：CI 在 PyInstaller **之前**
# 删源码树（.github/workflows/build-macos.yml 的 "Slim bundled assets to core closure"），
# 而**直接运行本脚本**时没有那一步，`--add-data` 对 assets/characters 又是整树拷贝
# ⇒ 开发机那份完整素材树（events/random）原样进 .app：包体多几百 MB、与发布形态不符，
# 严格口径的 scripts/verify_installer.ps1（"发行包不得夹带开发机素材"）也必然判红。
#
# 与 CI 不同的是这里裁的是**产物**、不是源码树（与 Windows 的 build_onedir.ps1 同一取舍）：
#   1. 产物才是发布物；裁源码树会把开发机要用的素材一起删掉（frameseq 重转冷缓存约 28 min）；
#   2. 幂等、只看产物：目录不在就是一次空跑（GIF 变体打的是 assets/characters_gif，没有这一层）。
#
# 类目名不在本脚本写第二份：core 闭包 = pet/frameseq_provision.py 的 HOT_FOLDERS，
# 要裁的开发素材 = 同一模块的 LOSSY_FOLDERS（运行时供给序用的就是这对常量；用 ast 读源
# 文件，构建期不 import PySide6）。
# 裁完立刻验 core 闭包（每个角色 × videos/frameseq）：少一类，内置角色就少一整类交互，
# 界面上没有任何报错（只表现为"点了没反应/动作变少"），所以必须在构建期中止。
# 要全量素材做本地实验：DSH_PET_KEEP_DEV_ASSETS=1 ./scripts/build_macos.sh（非发布形态）。
# 这个开关只在本地实验里有效：环境里带着已知 CI 标志（CI / GITHUB_ACTIONS / GITLAB_CI /
# TF_BUILD / BUILD_BUILDID …，清单见 resolve_asset_mode）时脚本在裁剪之前就拒绝出包——
# CI/发布环境不许靠继承来的变量跳过 core 闭包验。
#
# 缺树判据（2026-11-24 修 fail-open）：旧代码只按"产物里有没有 assets/characters"决定
# 要不要验 core 闭包，找不到就打印 n/a 返回 0 —— 而那句 n/a 只对 GIF 变体成立。
# webm/webm-chat 的 --add-data 就是整棵 assets/characters：树没落在下面那几个可检索
# 落点上时（落点变了、变体表被改、产物被别的手段搬过），守卫会把"webm 缺素材树"读成
# "这个变体本来就没有"，按发布口径放行一个**一个内置角色都没有的包**。
# 现在由**变体**自己判：webm/webm-chat 缺树 = 构建中止；只有 gif/gif-chat（打的是
# assets/characters_gif）才允许跳过。判不出变体一律中止，不猜。
# （源目录根本不存在时 PyInstaller 自己会中止——6.22.3 的 "Unable to find ... when
#  adding binary and data files"；这里挡的是它挡不到的那一半。）
# 守卫：tests/test_bundle_slim.py（把这段函数逐字抽出，在假产物目录里用真 bash 真跑）。
CORE_ACTION_CATS=()
DEV_ACTION_CATS=()
# 由 python 自己写文件并显式 newline=LF：走 stdout 时 Windows 的文本模式会把换行
# 写成 CRLF，`read` 之后最后一个类目就带上回车（"drag\r"），闭包比对会照着错名字
# 找目录、看起来"通过"。读回来之前再用 tr -d 去掉一次，两道都在。
asset_cats_file="$(mktemp "${TMPDIR:-/tmp}/dsh-pet-asset-cats.XXXXXX")"
if ! "$PYTHON_BIN" - "$asset_cats_file" <<'PY'
import ast
import pathlib
import sys

target = pathlib.Path(sys.argv[1])
source = pathlib.Path("pet/frameseq_provision.py").read_text(encoding="utf-8")
wanted = ("HOT_FOLDERS", "LOSSY_FOLDERS")
found = {}
for node in ast.parse(source).body:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        if node.target.id in wanted:
            found[node.target.id] = ast.literal_eval(node.value)
if set(found) != set(wanted):
    sys.exit("pet/frameseq_provision.py 里找不到 HOT_FOLDERS / LOSSY_FOLDERS")
with target.open("w", encoding="utf-8", newline="\n") as handle:
    for name in wanted:
        handle.write(" ".join(found[name]) + "\n")
PY
then
    rm -f "$asset_cats_file"
    echo "[assets] 解析不出 core/dev 素材类目（pet/frameseq_provision.py）" >&2
    exit 1
fi
tr -d '\r' < "$asset_cats_file" > "$asset_cats_file.lf"
{ read -r core_cats_line; read -r dev_cats_line; } < "$asset_cats_file.lf"
rm -f "$asset_cats_file" "$asset_cats_file.lf"
IFS=' ' read -ra CORE_ACTION_CATS <<< "$core_cats_line"
IFS=' ' read -ra DEV_ACTION_CATS <<< "$dev_cats_line"
if [[ ${#CORE_ACTION_CATS[@]} -eq 0 || ${#DEV_ACTION_CATS[@]} -eq 0 ]]; then
    echo "[assets] core/dev 素材类目是空的——闭包无从判起，拒绝出包" >&2
    exit 1
fi

# >>> character-payload-guard
# 以下函数被 tests/test_bundle_slim.py 逐字抽出、在临时假产物目录里用真 bash 跑
# （不调用整套构建）。起止标记必须保留：抽取靠它定位，改逻辑请改标记内的真身。
#
# 产物里 assets/characters 的落点按三端既有口径找（与 scripts/verify_rapidocr_models.py
# 的 find_payload 同一顺序）：onedir 产物在 _internal/，macOS .app 在
# Contents/Frameworks（PyInstaller 6）或 Contents/Resources（旧版本）。
character_payload_root() {
    local app_dir="$1"
    local candidate
    for candidate in \
        "$app_dir/_internal" \
        "$app_dir/Contents/Frameworks" \
        "$app_dir/Contents/Resources" \
        "$app_dir"; do
        if [[ -d "$candidate/assets/characters" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

# 这个变体该不该随包带 assets/characters 整树：gif/gif-chat 打的是
# assets/characters_gif（convert_to_gif.py 直出），本来就没有这一层；其余变体的
# --add-data 就是整棵 assets/characters。**判不出来也要说出来**（返回 2），
# 不许让"判不出"滑成"没有也正常"。
variant_ships_character_tree() {
    case "$1" in
        webm|webm-chat) return 0 ;;
        gif|gif-chat) return 1 ;;
        *) return 2 ;;
    esac
}

# 递归数文件。不用 `find -quit`：老 macOS 的 BSD find 不保证支持它，缺了会把每一类
# 都判成空、把正常产物挡在门外（宁可慢几千次 stat，也不要假红）。
# 计数失败必须**显式**失败（2026-11-24 修 fail-open）：`find | wc -l` 在 find 出错时
# 照样输出一行 "0"，而旧代码把那个 0 当成"这一类是空的"——裁剪阶段于是删掉开发素材、
# 还报"产物里没有开发素材（无需裁剪）"；闭包阶段则报"丢了 core 闭包素材"（错的原因）。
# 这里在计数失败处 return 1，由调用方中止构建：绝不把"数不清"折成任何结论。
# `set -o pipefail` 写在命令替换自己的子 shell 里，管道里 find 的失败才不会被 wc 吃掉
# （不依赖外层 shell 恰好开了 pipefail）。
count_payload_files() {
    local dir="$1"
    local count
    if ! count="$(set -o pipefail; find "$dir" -type f -print | wc -l)"; then
        echo "[assets] 统计文件数失败（find 出错）：$dir" >&2
        return 1
    fi
    # macOS/BSD 的 wc 会补前导空格：只留数字，别让算术表达式吃到空格。
    count="${count//[!0-9]/}"
    if [[ -z "$count" ]]; then
        echo "[assets] 统计文件数失败（没有拿到数目）：$dir" >&2
        return 1
    fi
    printf '%s\n' "$count"
    return 0
}

# 裁一个变体的产物，并立刻验 core 闭包。返回非零 = 这个产物不许发布。
#
# 四个参数缺一不可：$1 产物目录、$2 标签（变体名）、$3 **变体**、$4 **素材模式**。
# 变体与模式都必须是显式实参——本函数不读环境变量、也不猜：
#   - 变体决定"缺 assets/characters 能不能跳过"。旧代码只按"产物里有没有这棵树"判，
#     于是 webm 变体缺树时同样打印 n/a 放行，交付一个**一个内置角色都没有的包**
#     （fail-open，2026-11-24 修）。
#   - 模式决定"这次是发布态还是本地实验"（release / keep-dev）。由调用点算好再传进来，
#     函数里不再有 `${DSH_PET_KEEP_DEV_ASSETS:-0}` 这种回读：日志里这一行到底是发布态
#     还是实验态，一眼可辨。
trim_character_payload() {
    local app_dir="$1"
    local label="$2"
    local variant="$3"
    local mode="$4"
    local payload char_root char_dir char kind cat target character_count=0 count=""
    local trimmed_files=0 trimmed="" missing="" tree_status=0

    variant_ships_character_tree "$variant" || tree_status=$?
    if [[ $tree_status -eq 2 ]]; then
        echo "[assets] $label: 未知变体 '$variant'——判不出它该不该带 assets/characters，拒绝出包" >&2
        return 1
    fi
    case "$mode" in
        release|keep-dev) ;;
        *)
            echo "[assets] $label: 未知素材模式 '$mode'（只认 release / keep-dev），拒绝出包" >&2
            return 1
            ;;
    esac

    if [[ "$mode" == "keep-dev" ]]; then
        echo "[assets] $label: DSH_PET_KEEP_DEV_ASSETS=1 —— 保留 events/random 并跳过 core 闭包验（仅本地实验，不是发布形态）"
        return 0
    fi
    if ! payload="$(character_payload_root "$app_dir")"; then
        if [[ $tree_status -eq 1 ]]; then
            echo "[assets] $label: $variant 打的是 assets/characters_gif——产物里没有 assets/characters 是正常形态，core-closure 检查 n/a"
            return 0
        fi
        # 硬门（2026-11-24）：非 GIF 变体本该有这棵树，产物里找不到就不是可发布的包
        # （一个内置角色都没有）。webm 变体在这里必须失败，不许照旧打印 n/a 放行。
        echo "[assets] $label: $variant 必须随包带 assets/characters，但产物里没找到这棵树（_internal/、Contents/Frameworks、Contents/Resources 都没有）——拒绝出包" >&2
        return 1
    fi
    char_root="$payload/assets/characters"

    # 裁剪：只删开发素材（events/random）。幂等——目录已不在时什么都不动。
    for char_dir in "$char_root"/*/; do
        if [[ ! -d "$char_dir" ]]; then
            continue
        fi
        character_count=$(( character_count + 1 ))
        char="$(basename "$char_dir")"
        for kind in videos frameseq; do
            for cat in "${DEV_ACTION_CATS[@]}"; do
                target="$char_root/$char/$kind/$cat"
                if [[ -d "$target" ]]; then
                    # 先数、数清才删：数不清就一个都不动（否则删了多少没人知道）。
                    if ! count="$(count_payload_files "$target")"; then
                        echo "[assets] $label: 数不清开发素材就删不得：$char/$kind/$cat，拒绝出包" >&2
                        return 1
                    fi
                    trimmed_files=$(( trimmed_files + count ))
                    rm -rf "$target"
                    trimmed="$trimmed $char/$kind/$cat"
                fi
            done
        done
    done
    if [[ $trimmed_files -gt 0 ]]; then
        echo "[assets] $label: 裁掉 $trimmed_files 个开发素材文件:$trimmed"
    else
        echo "[assets] $label: 产物里没有开发素材（无需裁剪）"
    fi

    if [[ $character_count -eq 0 ]]; then
        echo "[assets] $label: assets/characters 在、但一个角色都没有——这不是可发布的包" >&2
        return 1
    fi

    # core 闭包：每个角色的 videos/ 与 frameseq/ 都必须五类俱全。空目录也算缺——
    # 目录在、里面一段都没有，播放侧同样是"点了没反应"。
    for char_dir in "$char_root"/*/; do
        if [[ ! -d "$char_dir" ]]; then
            continue
        fi
        char="$(basename "$char_dir")"
        for kind in videos frameseq; do
            for cat in "${CORE_ACTION_CATS[@]}"; do
                target="$char_root/$char/$kind/$cat"
                if [[ ! -d "$target" ]]; then
                    missing="$missing $char/$kind/$cat"
                    continue
                fi
                if ! count="$(count_payload_files "$target")"; then
                    echo "[assets] $label: 统计文件数失败（find 出错）：$char/$kind/$cat，判不了闭包，拒绝出包" >&2
                    return 1
                fi
                if [[ "$count" -eq 0 ]]; then
                    missing="$missing $char/$kind/$cat"
                fi
            done
        done
    done
    if [[ -n "$missing" ]]; then
        echo "[assets] $label: 产物丢了 core 闭包素材:$missing —— 内置角色会少一整类交互，拒绝出包（只有 events/random 该裁）" >&2
        return 1
    fi
    echo "[assets] $label: 已只带 core 闭包（${CORE_ACTION_CATS[*]}）"
    return 0
}

# 素材模式解析（2026-11-25）。**发布态与开发态由调用点显式传给 trim_character_payload**：
# 一条 "${DSH_PET_KEEP_DEV_ASSETS:-0}" 埋在裁剪函数里，读构建日志的人看不出这次到底是
# 哪种，出事只能猜。这里一次算好、再往下传。
#
# 开关本身只有显式 =1 才是开发态（保留 events/random、跳过 core 闭包验，仅本地实验）；
# 空值/拼错的值一律按发布态走（朝严格一侧收敛）。**但 CI/发布环境里它必须 fail-closed**：
# 发布环境继承的是 shell 环境，一个残留的 =1 就能让裁剪跳过 core 闭包验，把带全量素材的
# 包当成"验过"发出去——门在 CI 里被静默跳过，构建日志只剩一行"不是发布形态"。
#
# CI 标志取各平台自己文档化的变量名（与 ci-info 那份清单同源，不自己发明"本地"的含义）：
#   CI                      GitHub Actions / GitLab / CircleCI / Travis 等通用的"我在 CI 里"
#   GITHUB_ACTIONS          GitHub Actions（恒为 true）
#   GITLAB_CI               GitLab CI/CD
#   TF_BUILD                Azure Pipelines
#   BUILD_BUILDID           Azure Pipelines 的构建号
#   CIRCLECI TRAVIS APPVEYOR BUILDKITE DRONE CIRRUS_CI   各家自己的标志
#   JENKINS_URL             Jenkins
#   TEAMCITY_VERSION        TeamCity
#   BITBUCKET_BUILD_NUMBER  Bitbucket Pipelines
CI_MARKERS=(
    CI GITHUB_ACTIONS GITLAB_CI TF_BUILD BUILD_BUILDID
    CIRCLECI TRAVIS JENKINS_URL TEAMCITY_VERSION
    APPVEYOR BUILDKITE BITBUCKET_BUILD_NUMBER DRONE CIRRUS_CI
)

# 这个标志在不在场：**只看在不在，不看取值**。不做"CI=false 就算关"——那等于给流水线
# 留一条把开关写成 false 就绕过门禁的后门；要本地实验就 unset 掉那个标志。
# 用 printenv 而不是 ${!name}：macOS 自带 bash 3.2 的「间接展开 + 默认值」组合不可靠，
# 而 printenv 两端都是系统自带，还能分辨"设成空串"与"没设"。
# 退出码只有 1 是"明确没设"；0 是在场（值可能为空串）；别的（127 之类 = 探针自己跑不起来）
# 一律输出 unknown，由调用方按**在场**处理：判不了 CI 就不许开开发态。
_ci_marker_in_env() {
    local marker value status
    for marker in "$@"; do
        status=0
        value="$(printenv "$marker" 2>/dev/null)" || status=$?
        if [[ $status -eq 0 ]]; then
            printf '%s=%s\n' "$marker" "$value"
            return 0
        fi
        if [[ $status -ne 1 ]]; then
            printf 'unknown\n'
            return 0
        fi
    done
    return 1
}

# 输出 keep-dev / release 到 stdout（调用点用 command substitution 取），诊断一律走 stderr：
# stdout 被捕获，混进去会把模式字符串污染成半句话。返回非零 = 拒绝出包（调用点在裁剪之前）。
resolve_asset_mode() {
    local marker
    if [[ "${DSH_PET_KEEP_DEV_ASSETS:-0}" != "1" ]]; then
        printf 'release\n'
        return 0
    fi
    if marker="$(_ci_marker_in_env "${CI_MARKERS[@]}")"; then
        if [[ "$marker" == "unknown" ]]; then
            echo "[assets] 拒绝出包：判不了这是不是 CI 环境（printenv 跑不起来），而 DSH_PET_KEEP_DEV_ASSETS=1 会跳过 core 闭包验——判不了就不许开（要本地实验请在环境正常的机器上跑）" >&2
        else
            echo "[assets] 拒绝出包：DSH_PET_KEEP_DEV_ASSETS=1（保留 events/random 并跳过 core 闭包验）只允许在本地实验里开，但环境里带着 CI 标志 ${marker}——CI/发布环境不许跳过 core 闭包验（要本地实验，先 unset 掉那个标志）" >&2
        fi
        return 1
    fi
    printf 'keep-dev\n'
}
# <<< character-payload-guard

# 素材模式在裁剪之前一次算好：CI/发布环境里带着 DSH_PET_KEEP_DEV_ASSETS=1 就在这里中止，
# 一个素材都不动（拒绝点必须早于任何裁剪与闭包验，见 resolve_asset_mode 的注释）。
ASSET_MODE="$(resolve_asset_mode)" || exit 1

for variant in "${variant_list[@]}"; do
    case "$variant" in
        webm-chat)  entry="packaging/pet_entry.py";            assets="assets/characters";       excludes="" ;;
        webm)       entry="packaging/pet_entry_no_chat.py";    assets="assets/characters";       excludes="pet.chat,pet.assistant" ;;
        gif-chat)   entry="packaging/pet_entry.py";            assets="assets/characters_gif";   excludes="" ;;
        gif)        entry="packaging/pet_entry_no_chat.py";    assets="assets/characters_gif";   excludes="pet.chat,pet.assistant" ;;
        *) echo "未知变体: $variant" >&2; exit 1 ;;
    esac
    name="dsh-pet-standalone-$variant"
    printf "VARIANT = '%s'\n" "$variant" > packaging/build_variant.py

    # 该变体的动态导入目标（全部来自 scripts/dynamic_hidden_imports.py，脚本里不写
    # 第二份模块名）。清单为空是**致命**的：没有 --hidden-import 的冻结包会在
    # 「主窗构造」或「第一次打开助手某一页」时 ModuleNotFoundError，所以这里显式判空
    # （fail-closed，而不是让 PyInstaller 拿着空数组把坏包打出来）。
    DYNAMIC_HIDDEN=()
    dynamic_args_file="$(mktemp "${TMPDIR:-/tmp}/dsh-pet-dynamic-hidden.XXXXXX")"
    if ! "$PYTHON_BIN" scripts/dynamic_hidden_imports.py --variant "$variant" \
            > "$dynamic_args_file"; then
        rm -f "$dynamic_args_file"
        echo "[hidden] 解析不出 $variant 的动态导入目标" >&2
        exit 1
    fi
    while IFS= read -r dynamic_arg; do
        DYNAMIC_HIDDEN+=("$dynamic_arg")
    done < "$dynamic_args_file"
    rm -f "$dynamic_args_file"
    if [[ ${#DYNAMIC_HIDDEN[@]} -lt 2 ]]; then
        echo "[hidden] $variant 的动态导入清单是空的——产物会缺模块，拒绝出包" >&2
        exit 1
    fi
    # 声明型数据的 --add-data（module.toml / 包目录里的样式表与契约资产 /
    # pet/ 下的数据目录 / 声明认领的 bundled_data）同样只有一份实现：
    # scripts/packaging_datas.py。名册来自 module_manifest.discover（没有
    # 第二份目录名册），no-chat 的闸门来自 dynamic_hidden_imports 的
    # EXCLUDED_IN_NO_CHAT（与下面的 --exclude-module 同一个判据）。
    # 守卫：tests/test_module_manifest.py。
    DECLARATION_DATA=()
    declaration_args_file="$(mktemp "${TMPDIR:-/tmp}/dsh-pet-declaration-datas.XXXXXX")"
    if ! "$PYTHON_BIN" scripts/packaging_datas.py --variant "$variant" \
            --platform macos > "$declaration_args_file"; then
        rm -f "$declaration_args_file"
        echo "[datas] 解析不出 $variant 的声明型数据清单" >&2
        exit 1
    fi
    while IFS= read -r declaration_arg; do
        DECLARATION_DATA+=("$declaration_arg")
    done < "$declaration_args_file"
    rm -f "$declaration_args_file"
    # 空清单是致命的：等于产物里一份声明都没有（全部静默回退静态清单）。
    if [[ ${#DECLARATION_DATA[@]} -lt 2 ]]; then
        echo "[datas] $variant 的声明型数据清单是空的——产物会缺声明，拒绝出包" >&2
        exit 1
    fi
    # 运行期图标（窗口/标题栏）也要进包：上面的 --icon 只把图标写进 .app 的**文件
    # 图标**资源，窗口图标由 pet/application_icon.py 从 <_MEIPASS>/assets/icon.ico 读。
    # 漏掉这一行不会有任何报错（只有源文件不存在时 PyInstaller 才会挡下），因此由
    # tests/test_application_icon.py 的打包契约测试守着。
    #
    # keyring（2026-10-17）：四个变体都收集。no-chat 变体排掉了 pet.chat，静态分析因此
    # 摸不到 keyring（chat 的 SecretStore 是它原来的唯一入口），而语音报时的收费后端
    # （pet/tts/mimo、pet/tts/doubao）照旧收 API Key——少了它，凭据只能留在写它的进程
    # 内存里，设置页（独立进程）报「已保存」而主程序永远读不到。
    #
    # LICENSE / THIRD_PARTY_NOTICES.md：assets/sounds 下的内置点击音是 MeteorNOX 的
    # MIT 素材，许可正文写在仓根 THIRD_PARTY_NOTICES.md 第 1 节。只打素材不打声明，
    # 等于分发复制件却不带许可正文。
    args=(
        --noconfirm
        --clean
        --onedir
        --windowed
        --paths .
        --distpath "$DIST_DIR"
        --workpath "$WORK_DIR"
        # `.spec` 的归属：PyInstaller 生成的 `dsh-pet-standalone-<变体>.spec` 落在
        # 仓根，那是**产物**（`*.spec` 在 .gitignore 里），三端都不读它——去 .spec 里
        # 补 `--add-data` 不会进任何构建（2026-11-24 的 model_catalog 事故就是这么来的）。
        # 别用 `--specpath` 把它挪进构建目录：PyInstaller 6.x 把**相对的** `--add-data`
        # 源按 spec 所在目录解析（不是 cwd），实测 `--specpath out/spec` +
        # `--add-data "data:data"` 直接 `ERROR: Unable to find …/out/spec/data`。要挪
        # 就得把所有数据源改成绝对路径，那是必须真跑一次构建才敢动的改动。
        # 守卫：tests/test_module_manifest.py。
        --name "$name"
        --icon assets/icon.icns
        --collect-all imageio_ffmpeg
        --collect-all certifi
        --collect-all PySide6.QtMultimedia
        --collect-all edge_tts
        --collect-all psutil
        --collect-all keyring
        --add-data "$assets:$assets"
        --add-data "assets/big_blue_fat_fish:assets/big_blue_fat_fish"
        --add-data "assets/chat:assets/chat"
        --add-data "assets/icon.ico:assets"
        --add-data "assets/sounds:assets/sounds"
        "${DECLARATION_DATA[@]}"
        --add-data "integrations:integrations"
        --add-data "LICENSE:."
        --add-data "THIRD_PARTY_NOTICES.md:."
        --add-data "resources/rapidocr_models:resources/rapidocr_models"
        --add-data "$RAPIDOCR_DIR/config.yaml:rapidocr"
        --add-data "$RAPIDOCR_DIR/default_models.yaml:rapidocr"
        # Rust Harness：二进制 + 版本清单 + 第三方声明 + 许可全文 → Contents/Frameworks/bin/
        --add-data "$HARNESS_STAGING:bin"
        "${RAPIDOCR_HIDDEN[@]}"
        # 动态导入目标（三端单源，见上）
        "${DYNAMIC_HIDDEN[@]}"
    )
    # chat / 助手的声明、样式表与 assets/skills 不在这里另写一份：它们由上面那条单源按变体派生
    # （no-chat 变体排掉了 pet.chat / pet.assistant，那些条目就不随它走。否则产物里会出现只有
    # module.toml、没有 __init__.py 的 pet/chat/ 目录——PEP 420 命名空间包，load_declared 会把声明判死）。
    if [[ -n "$excludes" ]]; then
        IFS=',' read -ra exclude_modules <<< "$excludes"
        for module in "${exclude_modules[@]}"; do
            args+=(--exclude-module "$module")
        done
    fi

    echo "==> 构建 $name.app"
    "$PYTHON_BIN" -m PyInstaller "${args[@]}" "$entry"
    # 本地 OCR 随包校验（与 Windows 的 build_onedir.ps1 同口径）：上面那条门只证明
    # 源目录里的模型是对的，产物里还缺两件同样致命的东西——**引擎模块**
    # （pet.screen_capture.ocr，动态 seam 的目标，只有 --hidden-import 能把它拉进包）
    # 与 rapidocr 的两份配置数据。三者缺一「截图提取文字」都不可用，所以一并判。
    "$PYTHON_BIN" scripts/verify_rapidocr_models.py --app-dir "$DIST_DIR/$name.app"
    "$PYTHON_BIN" scripts/verify_bundle_tts.py --app-dir "$DIST_DIR/$name.app"
    # 中文编码自检（issue #26）：字节码/资源/文件名被编码污染即中止。
    "$PYTHON_BIN" scripts/check_bundle_encoding.py --dir "$DIST_DIR/$name.app"
    # Bridge 零依赖防线（2026-09 事故：缺 @deepseek-ai/dsh-llm 导致用户整个
    # dsh 插件树加载失败）：剥掉 --add-data 可能带入的 node_modules 残留，
    # 校验 dist 副本清单零依赖并跑 hermetic 冒烟（见 fix_bridge_bundle.py）。
    "$PYTHON_BIN" scripts/fix_bridge_bundle.py --app-dir "$DIST_DIR/$name.app"
    # Rust Harness 落点 + 产物侧校验（与 Windows/Linux 同口径）：--add-data 只覆盖
    # "这次真的跑了 PyInstaller"的路径，这步独立成产物阶段，幂等地把同一份已校验的
    # 二进制/清单/许可放进 .app 的 Contents/Frameworks/bin/，再验哈希、自述版本、
    # 动态依赖，并在剔掉 cargo/rustc 的 PATH 下跑一次 doctor。不通过就中止。
    # 位置必须在下面的 codesign 之前：签名之后改 .app 内容会让签名失效。
    "$PYTHON_BIN" scripts/build_harness_bundle.py stage --staging "$HARNESS_STAGING" \
        --no-build --app-dir "$DIST_DIR/$name.app"
    # 源清单（2026-11-29，B2 改判：以源清单追溯，不伪称 git）：这棵产品树没有 git 提交，
    # "这个包出自哪份源码"由逐文件 sha256 + 树摘要回答；清单不写 commit、不写 clean。
    # 落在 .app 的数据根（Contents/Frameworks，同 meipass），--verify 把刚落盘的那一份
    # 重读一遍确认无损；位置必须在下面的 codesign 之前（签名后再改 .app 内容会让签名失效）。
    "$PYTHON_BIN" scripts/source_manifest.py write --root "$ROOT" --name dsh-pet --verify \
        --out "$DIST_DIR/$name.app/Contents/Frameworks/dsh-pet.source-manifest.json"
    # 内置素材裁到 core 闭包 + 闭包验（与 Windows 的 build_onedir.ps1 / build_linux.sh
    # 同一条发布形态，判据与理由见上面的 trim_character_payload）。位置：PyInstaller
    # 之后（裁的是产物，不是源码树）且**必须在下面的 codesign 之前**——签名之后再改
    # .app 内容会让签名失效。变体与素材模式都显式传进去：webm 变体缺
    # assets/characters 在这里中止，只有 gif 变体允许跳过。
    if ! trim_character_payload "$DIST_DIR/$name.app" "$name" "$variant" "$ASSET_MODE"; then
        echo "[assets] $name: 拒绝交付缺 core 闭包的 .app" >&2
        exit 1
    fi
    # 设置子进程从启动起不登记 Dock；主进程再按 show_dock_icon 升为 Regular。
    "$PYTHON_BIN" - "$DIST_DIR/$name.app/Contents/Info.plist" <<'MACOS_PLIST'
import plistlib
import sys
from pathlib import Path

path = Path(sys.argv[1])
info = plistlib.loads(path.read_bytes())
info["LSUIElement"] = True
path.write_bytes(plistlib.dumps(info))
MACOS_PLIST
    codesign --force --deep --sign - "$DIST_DIR/$name.app"
done

echo "macOS 构建完成：$DIST_DIR"
