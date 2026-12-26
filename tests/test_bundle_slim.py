# -*- coding: utf-8 -*-
"""onedir 瘦身脚本（scripts/slim_bundle.py）纯逻辑测试。

只覆盖「移除计划」与「依赖闭包 / 必需清单校验」的判定逻辑：用注入的假
import 读取器替代 pefile，不触碰真实 dist 产物，也不做任何真实删除（真实
bundle 由构建流程 scripts/build_onedir.ps1 调用脚本执行，并带自检）。

第二半（文件末尾「构建脚本的素材裁剪守卫」）走真 bash：把
``scripts/build_linux.sh`` / ``scripts/build_macos.sh`` 里那段函数**逐字抽出**，
在临时假产物目录里真跑，同样不调用整套构建、不碰真实 ``assets/``。
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def slim():
    spec = importlib.util.spec_from_file_location("slim_bundle", REPO / "scripts" / "slim_bundle.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["slim_bundle"] = module
    spec.loader.exec_module(module)
    return module


FULL_BUNDLE = [
    "dsh-pet-standalone-webm-chat.exe",
    "_internal/PySide6/Qt6Core.dll",
    "_internal/PySide6/Qt6Gui.dll",
    "_internal/PySide6/Qt6Widgets.dll",
    "_internal/PySide6/Qt6Network.dll",
    "_internal/PySide6/Qt6Multimedia.dll",
    "_internal/PySide6/Qt6Svg.dll",
    "_internal/PySide6/QtCore.pyd",
    "_internal/PySide6/QtGui.pyd",
    "_internal/PySide6/QtWidgets.pyd",
    "_internal/PySide6/QtMultimedia.pyd",
    "_internal/PySide6/pyside6.abi3.dll",
    "_internal/PySide6/avcodec-61.dll",
    "_internal/PySide6/plugins/platforms/qwindows.dll",
    "_internal/PySide6/plugins/multimedia/ffmpegmediaplugin.dll",
    "_internal/shiboken6/shiboken6.cp311-win_amd64.dll",
]

REDUNDANT = [
    "_internal/PySide6/Qt6Quick.dll",
    "_internal/PySide6/Qt6Qml.dll",
    "_internal/PySide6/Qt6OpenGL.dll",
    "_internal/PySide6/Qt6VirtualKeyboard.dll",
    "_internal/PySide6/opengl32sw.dll",
    "_internal/PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
    "_internal/PySide6/translations/qt_de.qm",
    "_internal/PySide6/translations/qtbase_ja.qm",
    "_internal/PIL/_avif.cp311-win_amd64.pyd",
]

#: QtPdf 自 K4C/F2 起是**随包必带的运行时依赖**：``pet/chat/pdf_document.py`` 用
#: ``from PySide6.QtPdf import QPdfDocument`` 读聊天附件里的 PDF，QtPdf.pyd 静态
#: import qt6pdf.dll。白名单曾把它们当"无 PDF 代码路径"要删，害得默认构建被自己的
#: 依赖闭包校验挡下（2026-10-31 exit=5）。这组路径必须既不进移除清单、也不进违禁清单。
QT_PDF_RUNTIME = [
    "_internal/PySide6/Qt6Pdf.dll",
    "_internal/PySide6/QtPdf.pyd",
    "_internal/PySide6/plugins/imageformats/qpdf.dll",
]

KEEP_ALWAYS = [
    "_internal/PySide6/Qt6Core.dll",
    "_internal/PySide6/plugins/imageformats/qjpeg.dll",
    "_internal/PySide6/plugins/imageformats/qwebp.dll",
    "_internal/PySide6/translations/qt_zh_CN.qm",
    "_internal/PySide6/translations/qtbase_zh_TW.qm",
    "_internal/PySide6/translations/qtmultimedia_en.qm",
    "_internal/PIL/_imaging.cp311-win_amd64.pyd",
]


def test_plan_removals_hits_whitelist_and_keeps_neighbours(slim):
    """命中白名单的冗余项被移除，同目录的必要/中文-英文资源必须保留。"""
    rels = FULL_BUNDLE + REDUNDANT + KEEP_ALWAYS
    removals, skipped = slim.plan_removals(rels)

    assert skipped == []
    assert set(removals) == set(REDUNDANT)
    for keep in FULL_BUNDLE + KEEP_ALWAYS:
        assert keep not in removals, keep


def test_plan_removals_keep_opengl_sw_switch(slim):
    """--keep-opengl-sw 时软件 OpenGL 后备 DLL 不进入移除集，只登记为跳过。"""
    rels = FULL_BUNDLE + REDUNDANT
    removals, skipped = slim.plan_removals(rels, keep_opengl_sw=True)

    assert "_internal/PySide6/opengl32sw.dll" in skipped
    assert "_internal/PySide6/opengl32sw.dll" not in removals
    # 其余白名单项不受开关影响
    assert "_internal/PySide6/Qt6Quick.dll" in removals


def test_plan_removals_handles_windows_separators(slim):
    """Windows 反斜杠路径同样命中（bundle 内路径可能带 \\ 分隔符）。"""
    removals, _ = slim.plan_removals([r"_internal\PySide6\Qt6Quick.dll"])
    assert removals == ["_internal/PySide6/Qt6Quick.dll"]


def test_verify_no_live_reference_allows_intra_removal_edges(slim):
    """待删项之间互相引用不算冲突（整条链路一起移除）。"""
    binaries = {
        "_internal/PySide6/Qt6Core.dll": Path("Qt6Core.dll"),
        "_internal/PySide6/Qt6Quick.dll": Path("Qt6Quick.dll"),
        "_internal/PySide6/Qt6VirtualKeyboard.dll": Path("Qt6VirtualKeyboard.dll"),
    }
    removals = ["_internal/PySide6/Qt6Quick.dll", "_internal/PySide6/Qt6VirtualKeyboard.dll"]
    deps = {
        "Qt6Core.dll": {"qt6core.dll", "kernel32.dll"},
        "Qt6Quick.dll": {"qt6qml.dll", "qt6core.dll"},
        "Qt6VirtualKeyboard.dll": {"qt6quick.dll"},
    }
    assert slim.verify_no_live_reference(binaries, removals, read_imports=lambda p: deps[p.name]) == []


def test_verify_no_live_reference_flags_surviving_importer(slim):
    """保留二进制仍静态引用待删文件 → 必须报告冲突（调用方据此中止）。"""
    binaries = {
        "_internal/PySide6/Qt6Core.dll": Path("Qt6Core.dll"),
        "_internal/PySide6/opengl32sw.dll": Path("opengl32sw.dll"),
    }
    deps = {"Qt6Core.dll": {"opengl32sw.dll"}, "opengl32sw.dll": set()}
    conflicts = slim.verify_no_live_reference(
        binaries, ["_internal/PySide6/opengl32sw.dll"], read_imports=lambda p: deps[p.name]
    )
    assert conflicts == [("_internal/PySide6/Qt6Core.dll", ["opengl32sw.dll"])]


def test_verify_required_reports_missing_core_files(slim):
    """必需清单齐全时通过；缺任一核心文件都要点名报出。"""
    assert slim.verify_required(FULL_BUNDLE + REDUNDANT) == []
    broken = [r for r in FULL_BUNDLE if not r.endswith("Qt6Widgets.dll")]
    missing = slim.verify_required(broken)
    assert "_internal/PySide6/Qt6Widgets.dll" in missing
    assert all("Qt6Core.dll" != m for m in missing)


def test_prune_empty_dirs_only_removes_empty_branches(slim, tmp_path):
    """只清理空目录分支，含文件的目录必须保留。"""
    (tmp_path / "keep" / "sub").mkdir(parents=True)
    (tmp_path / "keep" / "sub" / "file.txt").write_text("x", encoding="utf-8")
    (tmp_path / "gone" / "inner").mkdir(parents=True)

    removed = slim.prune_empty_dirs(tmp_path)

    assert removed == 2
    assert not (tmp_path / "gone").exists()
    assert (tmp_path / "keep" / "sub" / "file.txt").is_file()


def _make_fake_bundle(root: Path) -> Path:
    app_dir = root / "app"
    for rel in FULL_BUNDLE + REDUNDANT:
        target = app_dir / Path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"stub")
    (app_dir / "_internal" / "PySide6" / "translations" / "qt_zh_CN.qm").write_bytes(b"stub")
    return app_dir


def test_main_dry_run_keeps_files_and_reports_plan(slim, tmp_path, monkeypatch, capsys):
    """dry-run 只报告不落删（安全阀），且必需清单校验通过才返回 0。"""
    monkeypatch.setattr(slim, "_read_imports", lambda _path: set())
    app_dir = _make_fake_bundle(tmp_path)

    code = slim.main(["--app-dir", str(app_dir), "--dry-run"])

    assert code == 0
    out = capsys.readouterr().out
    assert '"mode": "dry-run"' in out
    for rel in REDUNDANT:
        assert (app_dir / Path(rel)).is_file(), rel


def test_main_applies_removals_and_keeps_required_files(slim, tmp_path, monkeypatch, capsys):
    """真实执行：冗余项被删、必需清单与 zh 翻译留存，摘要包含释放体积。"""
    monkeypatch.setattr(slim, "_read_imports", lambda _path: set())
    app_dir = _make_fake_bundle(tmp_path)

    code = slim.main(["--app-dir", str(app_dir)])

    assert code == 0
    out = capsys.readouterr().out
    assert '"mode": "applied"' in out
    assert '"removed_count": %d' % len(REDUNDANT) in out
    for rel in REDUNDANT:
        assert not (app_dir / Path(rel)).exists(), rel
    assert (app_dir / "_internal" / "PySide6" / "Qt6Core.dll").is_file()
    assert (app_dir / "_internal" / "PySide6" / "translations" / "qt_zh_CN.qm").is_file()


def test_main_refuses_when_dependency_check_fails(slim, tmp_path, monkeypatch, capsys):
    """依赖闭包校验不可用时必须中止（返回非 0），且不删除任何文件。"""
    monkeypatch.setattr(slim, "_read_imports", lambda _path: (_ for _ in ()).throw(RuntimeError("no pefile")))
    app_dir = _make_fake_bundle(tmp_path)

    code = slim.main(["--app-dir", str(app_dir)])

    assert code == 4
    assert (app_dir / "_internal" / "PySide6" / "Qt6Quick.dll").is_file()


POLLUTED = [
    "_internal/django/__init__.py",
    "_internal/django/conf/global_settings.py",
    "_internal/hypothesis/core.py",
]

#: numpy 自 2026-10-13 起是**随包必带的运行时依赖**（本地 OCR 直接 import 它），
#: 不再是构建机污染。这组路径必须既不进违禁清单、也不进移除清单。
NUMPY_RUNTIME = [
    "_internal/numpy/__init__.py",
    "_internal/numpy/_core/_multiarray_umath.cp311-win_amd64.pyd",
    "_internal/numpy.libs/libopenblas64__v0.3.30-gcc_10_3_0.dll",
]

#: OpenCV 的 FFMPEG 视频后端（文件名带 opencv 版本号，实测 27.3 MB）。OCR 只用
#: cv2 的图像算子，不碰视频 I/O；由 cv2.pyd 在首次 VideoCapture 时动态加载。
OPENCV_VIDEOIO = "_internal/cv2/opencv_videoio_ffmpeg4130_64.dll"


def test_find_forbidden_flags_build_env_pollution(slim):
    """django/hypothesis 任一出现在 bundle 即命中（构建机环境污染硬闸）。"""
    hits = slim.find_forbidden(FULL_BUNDLE + KEEP_ALWAYS + POLLUTED)
    assert set(hits) == set(POLLUTED)


def test_find_forbidden_lets_numpy_through(slim):
    """numpy 是产品依赖：硬闸不许再误杀它（留着＝每次构建都红在正常产物上）。"""
    assert slim.find_forbidden(FULL_BUNDLE + NUMPY_RUNTIME) == []


def test_numpy_is_not_removed_either(slim):
    """另一头也要守住：numpy 既不能禁也不能删（删了冻结包 OCR 直接 import 失败）。"""
    removals, _ = slim.plan_removals(FULL_BUNDLE + NUMPY_RUNTIME)
    for rel in NUMPY_RUNTIME:
        assert rel not in removals, rel


def test_qtpdf_runtime_is_not_removed(slim):
    """QtPdf 是聊天 PDF 附件的运行时依赖：带绑定的包里一个都不许删。"""
    removals, _ = slim.plan_removals(FULL_BUNDLE + QT_PDF_RUNTIME)
    for rel in QT_PDF_RUNTIME:
        assert rel not in removals, rel


def test_qtpdf_stack_is_removed_when_the_binding_is_absent(slim):
    """反过来也要守住：no-chat 变体不带 QtPdf.pyd，那 4.66 MB 的 Qt PDF 栈照旧删。

    这条把「撤回白名单」钉成「条件白名单」——不是无条件放行，否则 no-chat 包会白背
    一个它根本用不了的 Qt 库。
    """
    no_binding = [r for r in QT_PDF_RUNTIME if not r.endswith("QtPdf.pyd")]
    removals, _ = slim.plan_removals(FULL_BUNDLE + no_binding)

    for rel in no_binding:
        assert rel in removals, rel


def test_qtpdf_binding_alone_decides_the_rule(slim):
    """判据只看绑定在不在，与大小写/分隔符无关（Windows 产物路径形态不定）。"""
    upper = [r.replace("/", "\\").upper() for r in QT_PDF_RUNTIME]

    removals, _ = slim.plan_removals(FULL_BUNDLE + upper)

    assert not any(r.lower().endswith(("qt6pdf.dll", "qpdf.dll")) for r in removals)


def test_qtpdf_stays_but_its_neighbours_still_go(slim):
    """撤回 QtPdf 条目不等于关掉瘦身：Qt Quick 栈照删，别的包也不会被一起放过。"""
    removals, _ = slim.plan_removals(FULL_BUNDLE + REDUNDANT + QT_PDF_RUNTIME)

    assert set(removals) == set(REDUNDANT)


def test_main_keeps_qtpdf_on_a_real_shaped_bundle(slim, tmp_path, monkeypatch, capsys):
    """真实执行路径：Qt6Pdf.dll / QtPdf.pyd / qpdf.dll 一个都不能少。"""
    monkeypatch.setattr(slim, "_read_imports", lambda _path: set())
    app_dir = _make_fake_bundle(tmp_path)
    for rel in QT_PDF_RUNTIME:
        target = app_dir / Path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"stub")

    code = slim.main(["--app-dir", str(app_dir)])

    assert code == 0
    assert '"mode": "applied"' in capsys.readouterr().out
    for rel in QT_PDF_RUNTIME:
        assert (app_dir / Path(rel)).is_file(), rel


def test_qtpdf_closed_stack_still_passes_the_closure_check(slim):
    """no-chat 形态：Qt PDF 栈整体待删时，待删项之间互相引用不算冲突（整条链一起走）。"""
    no_binding = [r for r in QT_PDF_RUNTIME if not r.endswith("QtPdf.pyd")]
    binaries = {
        "_internal/PySide6/Qt6Core.dll": Path("Qt6Core.dll"),
        "_internal/PySide6/Qt6Pdf.dll": Path("Qt6Pdf.dll"),
        "_internal/PySide6/plugins/imageformats/qpdf.dll": Path("qpdf.dll"),
    }
    deps = {
        "Qt6Core.dll": {"kernel32.dll"},
        "Qt6Pdf.dll": {"qt6core.dll"},
        "qpdf.dll": {"qt6core.dll", "qt6pdf.dll"},
    }
    removals, _ = slim.plan_removals(FULL_BUNDLE + no_binding)

    assert slim.verify_no_live_reference(
        binaries, removals, read_imports=lambda p: deps[p.name]
    ) == []


def test_qtpdf_binding_without_its_dll_is_refused(slim):
    """第二道闸：QtPdf.pyd 在包里、Qt6Pdf*.dll 不在 → 必须报缺（真机上 import 会断）。"""
    rels = FULL_BUNDLE + ["_internal/PySide6/QtPdf.pyd"]

    assert slim.verify_binding_dll_pairing(rels) == [
        "_internal/PySide6/Qt6Pdf*.dll (required by QtPdf.pyd)"
    ]


def test_qtpdf_pairing_accepts_both_and_no_chat_shapes(slim):
    """成对存在、以及 no-chat 变体「两个都没有」都是正常形态，不许误报。"""
    both = FULL_BUNDLE + ["_internal/PySide6/QtPdf.pyd", "_internal/PySide6/Qt6Pdf.dll"]
    no_chat = FULL_BUNDLE + ["_internal/PySide6/Qt6Pdf.dll"]

    assert slim.verify_binding_dll_pairing(both) == []
    assert slim.verify_binding_dll_pairing(no_chat) == []


def test_opencv_videoio_backend_is_removed(slim):
    """视频后端进移除清单；同目录的 cv2.pyd 本身必须留着（OCR 全靠它）。"""
    rels = FULL_BUNDLE + [OPENCV_VIDEOIO, "_internal/cv2/cv2.pyd"]

    removals, _ = slim.plan_removals(rels)

    assert OPENCV_VIDEOIO in removals
    assert "_internal/cv2/cv2.pyd" not in removals


def test_opencv_videoio_glob_survives_a_version_bump(slim):
    """opencv 换版本会换 DLL 名：白名单必须按通配命中（否则瘦身悄悄失效）。"""
    newer = "_internal/cv2/opencv_videoio_ffmpeg4200_64.dll"

    removals, _ = slim.plan_removals(FULL_BUNDLE + [newer])

    assert newer in removals


def test_find_forbidden_clean_bundle_passes(slim):
    """干净 bundle（含必需/保留/冗余项）不命中违禁清单。"""
    assert slim.find_forbidden(FULL_BUNDLE + REDUNDANT + KEEP_ALWAYS) == []


def test_main_refuses_polluted_bundle_before_any_removal(slim, tmp_path, monkeypatch):
    """违禁模块存在即判构建失败（返回 6），且不进入任何删除阶段。"""
    monkeypatch.setattr(slim, "_read_imports", lambda _path: set())
    app_dir = _make_fake_bundle(tmp_path)
    for rel in POLLUTED:
        path = app_dir / Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    code = slim.main(["--app-dir", str(app_dir)])

    assert code == 6
    # 未进入删除阶段：冗余项与污染项都原样保留
    assert (app_dir / "_internal" / "PySide6" / "Qt6Quick.dll").is_file()
    assert (app_dir / "_internal" / "django" / "__init__.py").is_file()


# =====================================================================================
# 构建脚本的素材裁剪守卫（scripts/build_linux.sh / scripts/build_macos.sh）
# =====================================================================================
# 缺陷（本批修的）：两个脚本的 ``trim_character_payload`` 原先只看「产物里有没有
# ``assets/characters``」决定要不要验 core 闭包，找不到就打印一句 n/a 返回 0 —— 而那句
# n/a 只对 gif / gif-chat 成立（它们打的是 ``assets/characters_gif``，
# ``convert_to_gif.py`` 直出）。webm / webm-chat 的 ``--add-data`` 就是整棵
# ``assets/characters``，一旦这棵树没落在脚本找的那几个落点上（落点变了、变体表被改、
# 产物被别的手段搬过），守卫就把「webm 缺素材树」读成「这个变体本来就没有」，按发布
# 口径放行一个**一个内置角色都没有的包**：判据必须由变体自己给，不能由「我找不到」倒推。
# 窗口很窄但没关死：源目录根本不存在时 PyInstaller 自己会中止（6.22.3 的
# ``Unable to find ... when adding binary and data files``），所以这里挡的是它挡不到的
# 那一半 —— 树在源码里、却不在产物的可检索落点上。
#
# 判据全是行为级的：把标记内的函数逐字抽出（脚本里的
# ``# >>> character-payload-guard``），用真 bash 在临时假产物目录里跑一遍真实构建时序
# 里的那个调用形态。
GUARD_BEGIN = "# >>> character-payload-guard"
GUARD_END = "# <<< character-payload-guard"
SCRIPTS = {
    "linux": REPO / "scripts" / "build_linux.sh",
    "macos": REPO / "scripts" / "build_macos.sh",
}
#: 真实调用点长这样：``if ! trim_character_payload "$DIST_DIR/$name" "$name" "$variant" "$ASSET_MODE"``
_INVOCATION = re.compile(r"^\s*(?:if ! )?trim_character_payload\s+\"", re.MULTILINE)

#: 已知 CI 环境标志 → 该平台自己文档化的取值（脚本里的 ``CI_MARKERS`` 是同一份清单）。
#: 判据是「在不在场」，取值只用于报错时点名；发布环境会继承 shell 环境，一个残留的
#: DSH_PET_KEEP_DEV_ASSETS=1 就能让裁剪跳过 core 闭包验，所以这些名字一律 fail-closed。
CI_MARKERS = {
    "CI": "true",
    "GITHUB_ACTIONS": "true",
    "GITLAB_CI": "true",
    "TF_BUILD": "True",
    "BUILD_BUILDID": "4711",
    "CIRCLECI": "true",
    "TRAVIS": "true",
    "JENKINS_URL": "http://jenkins.example/job/dsh-pet/",
    "TEAMCITY_VERSION": "2024.03",
    "APPVEYOR": "True",
    "BUILDKITE": "true",
    "BITBUCKET_BUILD_NUMBER": "42",
    "DRONE": "true",
    "CIRRUS_CI": "true",
}
#: 素材模式用例必须自己造环境：GitHub Actions 的 runner 自带 CI=true/GITHUB_ACTIONS=true，
#: 直接继承 os.environ 会让「本地实验照旧放行」这条在 CI 上必红（反过来也测不出门禁）。
_BUILD_ENV_KEYS = {name.upper() for name in CI_MARKERS} | {"DSH_PET_KEEP_DEV_ASSETS"}


def _posix_bash():
    """本机可用的 POSIX bash，没有就返回 ``None``（用例照旧 skip）。

    Windows 上只认 Git for Windows / MSYS2 里的真 bash：``%SystemRoot%\\System32\\
    bash.exe`` 是 WSL 启动器，读不了 Windows 路径（与 tests/test_application_icon.py
    的脚本语法门同口径，issue #407）。
    """
    if os.name != "nt":
        return shutil.which("bash")
    bases = [Path(os.environ[var]) / "Git"
             for var in ("ProgramFiles", "ProgramW6432") if os.environ.get(var)]
    if os.environ.get("LOCALAPPDATA"):
        bases.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git")
    bases.append(Path("C:/msys64"))
    for base in bases:
        for sub in ("bin/bash.exe", "usr/bin/bash.exe"):
            candidate = base / sub
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


@pytest.fixture(scope="module")
def bash():
    found = _posix_bash()
    if found is None:
        pytest.skip("这台机器没有可用的 POSIX bash（守卫在 Linux/macOS 与 Git for Windows 上生效）")
    return found


@pytest.fixture(scope="module")
def asset_cats():
    """core 闭包 / 开发类目，取自与脚本同一个真源（``pet/frameseq_provision.py``）。"""
    source = (REPO / "pet" / "frameseq_provision.py").read_text(encoding="utf-8")
    found = {}
    for node in ast.parse(source).body:
        if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id in ("HOT_FOLDERS", "LOSSY_FOLDERS")):
            found[node.target.id] = list(ast.literal_eval(node.value))
    assert set(found) == {"HOT_FOLDERS", "LOSSY_FOLDERS"}, (
        "pet/frameseq_provision.py 里找不到 HOT_FOLDERS / LOSSY_FOLDERS"
    )
    return found["HOT_FOLDERS"], found["LOSSY_FOLDERS"]


def _guard_functions(script: Path) -> str:
    """逐字取出脚本里被标记包起来的那些函数（抽取靠标记，不靠行号）。"""
    text = script.read_text(encoding="utf-8")
    assert GUARD_BEGIN in text and GUARD_END in text, (
        f"{script.name} 丢了 `{GUARD_BEGIN}` / `{GUARD_END}` 标记：本文件靠这对标记"
        "逐字抽出素材裁剪函数，改动时请保留"
    )
    body = text.split(GUARD_BEGIN, 1)[1].split(GUARD_END, 1)[0]
    for name in ("character_payload_root", "variant_ships_character_tree",
                 "count_payload_files", "trim_character_payload", "resolve_asset_mode"):
        assert f"{name}() {{" in body, f"{script.name} 的守卫区里没有 {name}()"
    return body


def _build_env(**overrides):
    """一个只有本用例想要的那几个构建变量的环境。

    先摘掉 CI 标志与 DSH_PET_KEEP_DEV_ASSETS，再注入 overrides：门禁测的是脚本怎么读
    环境，不能把跑测试那台机器的环境（CI 上就有 CI=true）混进来。
    """
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in _BUILD_ENV_KEYS}
    env.update(overrides)
    return env


def _run_trim(bash, tmp_path, script, app_dir, variant, *, mode="release",
              core=(), dev=(), shadow_find=False, shadow_printenv=False, tag="probe",
              env=None, resolve_mode=False):
    """在假产物目录上真跑 ``trim_character_payload``，返回 CompletedProcess。

    调用形态与脚本里一致（``if ! trim_character_payload ...; then exit 1; fi``）：
    函数在 ``if`` 条件里被调用时 ``set -e`` 是关闭的，失败时机的边界必须一致，
    否则测出来的东西不是构建里跑的那条路。

    ``resolve_mode=True`` 走真构建的时序：素材模式由 ``resolve_asset_mode`` 从环境算出来
    （CI 门禁就在那儿），测试不直接塞 ``mode``。``shadow_printenv=True`` 注入"探针跑不起来"。
    """
    if resolve_mode:
        # 与脚本里的那一行逐字一致（脚本用 `|| exit 1`，不是 `if !` 包一层）
        mode_step = ['ASSET_MODE="$(resolve_asset_mode)" || exit 1']
        mode_arg = '"$ASSET_MODE"'
    else:
        mode_step = []
        mode_arg = shlex.quote(mode)
    program = "\n".join([
        "set -euo pipefail",
        f"CORE_ACTION_CATS=({' '.join(core)})",
        f"DEV_ACTION_CATS=({' '.join(dev)})",
        _guard_functions(script),
        "# 注入「find 出错」：shell 函数遮蔽同名外部命令，退出码非零且不产出任何行。",
        "find() { echo 'find: simulated failure' >&2; return 1; }" if shadow_find else "",
        "# 注入「CI 探针跑不起来」：遮蔽 printenv（退出码 127），素材模式解析之前生效。",
        "printenv() { return 127; }" if shadow_printenv else "",
        *mode_step,
        "if ! trim_character_payload "
        f"{shlex.quote(app_dir.as_posix())} {shlex.quote(tag)} "
        f"{shlex.quote(variant)} {mode_arg}; then",
        "    echo '[probe] refused' >&2",
        "    exit 1",
        "fi",
        "echo '[probe] accepted'",
        "",
    ])
    probe = tmp_path / f"probe-{tag}.sh"
    # newline="\n"：CRLF 会让 bash 把行尾的 \r 当成命令的一部分
    probe.write_text(program, encoding="utf-8", newline="\n")
    return subprocess.run([bash, probe.as_posix()], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=120, env=dict(os.environ) if env is None else env)


def _clips(chars: Path, kinds, cats, filename="clip.txt") -> None:
    for kind in kinds:
        for cat in cats:
            target = chars / kind / cat
            target.mkdir(parents=True, exist_ok=True)
            (target / filename).write_text("x", encoding="utf-8")


def _fake_payload(chars: Path, core, dev) -> Path:
    """core 闭包五类 + 开发两类（videos/frameseq 各一份）的最小角色树。"""
    _clips(chars, ("videos", "frameseq"), core)
    _clips(chars, ("videos", "frameseq"), dev, filename="dev.txt")
    # 真实布局：一层之上还有子目录（events/balance/*.webm），整目录删才算与 CI 同口径
    balance = chars / "videos" / "events" / "balance"
    balance.mkdir(parents=True)
    (balance / "x.webm").write_bytes(b"x")
    return chars


def _assert_dev_pruned(chars: Path, dev) -> None:
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert not (chars / kind / cat).exists(), f"{kind}/{cat} 是开发素材，必须整目录删掉"


def _assert_core_kept(chars: Path, core) -> None:
    for kind in ("videos", "frameseq"):
        for cat in core:
            assert (chars / kind / cat / "clip.txt").is_file(), f"{kind}/{cat} 是 core 闭包，不许删"


@pytest.mark.parametrize("name", sorted(SCRIPTS))
@pytest.mark.parametrize("variant", ["webm", "webm-chat"])
def test_a_webm_bundle_without_the_characters_tree_is_refused(name, variant, bash, tmp_path, asset_cats):
    """webm 变体必须带 assets/characters：整棵树不在 ⇒ 构建中止，不许留 n/a 放行。

    这是本批的缺陷本体：``--add-data`` 的源目录缺失时 PyInstaller 不中止，产物就是
    「一个内置角色都没有的包」，用户装完只会看到空空如也的桌宠。
    """
    core, dev = asset_cats
    app = tmp_path / f"dsh-pet-standalone-{variant}"
    (app / "_internal" / "assets").mkdir(parents=True)  # 产物在，但 characters 树不在

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, variant, core=core, dev=dev)

    assert result.returncode != 0, f"{name}/{variant} 缺 chars 树却放行了：{result.stdout}"
    combined = result.stdout + result.stderr
    assert "assets/characters" in combined, combined
    assert "n/a" not in result.stdout, combined


@pytest.mark.parametrize("name", sorted(SCRIPTS))
@pytest.mark.parametrize("variant", ["gif", "gif-chat"])
def test_a_gif_bundle_without_the_characters_tree_is_allowed(name, variant, bash, tmp_path, asset_cats):
    """GIF 变体打的是 assets/characters_gif，没有这一层是**正常形态**：只许跳过。"""
    core, dev = asset_cats
    app = tmp_path / f"dsh-pet-standalone-{variant}"
    (app / "_internal" / "assets").mkdir(parents=True)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, variant, core=core, dev=dev)

    assert result.returncode == 0, f"{name}/{variant} 没有 chars 树是正常的，不该被挡：{result.stderr}"
    assert "[probe] accepted" in result.stdout
    assert "n/a" in result.stdout, result.stdout
    assert variant in result.stdout, result.stdout


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_trimming_drops_dev_material_and_is_idempotent(name, bash, tmp_path, asset_cats):
    """裁剪：dev 两类（含 events/balance 子层）整目录删、core 五类一个不少、跑第二遍照样过。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    first = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", core=core, dev=dev,
                      tag="first")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "[probe] accepted" in first.stdout
    _assert_dev_pruned(chars, dev)
    _assert_core_kept(chars, core)
    assert "core 闭包" in first.stdout, first.stdout

    second = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", core=core, dev=dev,
                       tag="second")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "[probe] accepted" in second.stdout
    assert "无需裁剪" in second.stdout, second.stdout
    _assert_core_kept(chars, core)


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_missing_core_action_class_is_refused(name, bash, tmp_path, asset_cats):
    """少一整类 core 动作（这里删 frameseq/click）：产物不走，且必须点名那一类。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)
    shutil.rmtree(chars / "frameseq" / "click")

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm", core=core, dev=dev)

    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "shenshen/frameseq/click" in combined, combined
    assert "[probe] refused" in combined


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_an_empty_core_action_class_is_refused(name, bash, tmp_path, asset_cats):
    """目录在、里面一段都没有，播放侧同样是"点了没反应"：空目录也算缺。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)
    (chars / "frameseq" / "move" / "clip.txt").unlink()

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm", core=core, dev=dev)

    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "shenshen/frameseq/move" in combined, combined


@pytest.mark.parametrize("payload_dir", ["Contents/Frameworks", "Contents/Resources"])
def test_the_macos_app_payload_is_found_under_frameworks_and_resources(
        payload_dir, bash, tmp_path, asset_cats):
    """``.app`` 的落点：PyInstaller 6 在 Contents/Frameworks，旧版本在 Contents/Resources。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm.app"
    chars = _fake_payload(app / payload_dir / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS["macos"], app, "webm", core=core, dev=dev)

    assert result.returncode == 0, result.stdout + result.stderr
    _assert_dev_pruned(chars, dev)
    _assert_core_kept(chars, core)


def test_a_macos_app_without_the_characters_tree_is_refused(bash, tmp_path, asset_cats):
    """``.app`` 也走同一条判据：webm 变体缺 assets/characters 不许交付。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm.app"
    (app / "Contents" / "Frameworks").mkdir(parents=True)

    result = _run_trim(bash, tmp_path, SCRIPTS["macos"], app, "webm", core=core, dev=dev)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "assets/characters" in result.stdout + result.stderr


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_keep_dev_assets_still_keeps_the_full_tree(name, bash, tmp_path, asset_cats):
    """DSH_PET_KEEP_DEV_ASSETS=1 的语义保留：全量素材原样留着，且明说不是发布形态。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", mode="keep-dev",
                       core=core, dev=dev)

    assert result.returncode == 0, result.stdout + result.stderr
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert (chars / kind / cat / "dev.txt").is_file(), f"{kind}/{cat} 应原样保留"
    assert "DSH_PET_KEEP_DEV_ASSETS" in result.stdout, result.stdout
    assert "不是发布形态" in result.stdout, result.stdout


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_keep_dev_assets_stay_available_for_a_local_experiment(name, bash, tmp_path, asset_cats):
    """本地实验照旧：环境里没有任何 CI 标志时，DSH_PET_KEEP_DEV_ASSETS=1 仍然保留全量素材。

    这条和下面那条 CI 门禁是同一条真时序的两半：素材模式由 ``resolve_asset_mode`` 从环境
    算出来（测试不直接塞 mode），所以「放行」与「拒绝」走的是同一个判据。
    """
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", core=core, dev=dev,
                       resolve_mode=True, tag="local-keep-dev",
                       env=_build_env(DSH_PET_KEEP_DEV_ASSETS="1"))

    combined = result.stdout + result.stderr
    assert "command not found" not in combined, combined
    assert result.returncode == 0, combined
    assert "不是发布形态" in result.stdout, combined
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert (chars / kind / cat / "dev.txt").is_file(), f"{kind}/{cat} 应原样保留"
    _assert_core_kept(chars, core)


@pytest.mark.parametrize("marker", sorted(CI_MARKERS))
@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_ci_flag_refuses_keep_dev_and_leaves_the_assets_untouched(
    name, marker, bash, tmp_path, asset_cats
):
    """CI/发布环境里 DSH_PET_KEEP_DEV_ASSETS=1 必须 fail-closed：拒绝出包，且一个文件都不裁。

    发布环境会继承 shell 环境：只要某个残留的 =1 漏进来，旧的裁剪就会保留 events/random
    并**跳过 core 闭包验**，于是带全量素材的包被当成"验过"发出去。拒绝点必须在裁剪之前，
    所以这里既判退出码，也判开发素材原样还在、闭包验没跑过。
    """
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", core=core, dev=dev,
                       resolve_mode=True, tag=f"ci-{marker}",
                       env=_build_env(DSH_PET_KEEP_DEV_ASSETS="1",
                                      **{marker: CI_MARKERS[marker]}))

    combined = result.stdout + result.stderr
    assert "command not found" not in combined, f"没跑到判据就失败了：{combined}"
    assert result.returncode != 0, f"{name} 在 {marker}=1 下放行了开发态：{combined}"
    assert marker in combined, f"拒绝理由没点名 {marker}：{combined}"
    assert "拒绝出包" in combined, combined
    assert "不是发布形态" not in result.stdout, f"开发态还是被接受了：{combined}"
    assert "已只带 core 闭包" not in result.stdout, f"闭包验不该在这条路上跑：{combined}"
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert (chars / kind / cat / "dev.txt").is_file(), (
                f"拒绝之前不许动素材：{kind}/{cat} 被裁了"
            )
    _assert_core_kept(chars, core)


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_an_unreadable_ci_probe_refuses_keep_dev(name, bash, tmp_path, asset_cats):
    """判不了 CI 也不许猜：探针（printenv）跑不起来时按拒绝处理，素材一个都不动。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", core=core, dev=dev,
                       resolve_mode=True, shadow_printenv=True, tag="unknown-ci",
                       env=_build_env(DSH_PET_KEEP_DEV_ASSETS="1"))

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"{name} 判不了 CI 却放行了开发态：{combined}"
    assert "拒绝出包" in combined and "判不了" in combined, combined
    assert "不是发布形态" not in result.stdout, combined
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert (chars / kind / cat / "dev.txt").is_file(), (
                f"拒绝之前不许动素材：{kind}/{cat} 被裁了"
            )


@pytest.mark.parametrize("value", [None, "0", "", "yes", "keep-dev", "1 "])
@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_non_one_keep_dev_value_still_builds_the_release_shape(
    name, value, bash, tmp_path, asset_cats
):
    """开关不是显式 =1（含没设、空值、拼错）时普通构建不受影响：照旧裁开发素材、验闭包。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)
    overrides = {} if value is None else {"DSH_PET_KEEP_DEV_ASSETS": value}

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm", core=core, dev=dev,
                       resolve_mode=True, tag="release-shape", env=_build_env(**overrides))

    combined = result.stdout + result.stderr
    assert "command not found" not in combined, combined
    assert result.returncode == 0, combined
    _assert_dev_pruned(chars, dev)
    _assert_core_kept(chars, core)
    assert "已只带 core 闭包" in result.stdout, combined


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_the_asset_mode_is_resolved_through_the_ci_gated_function(name):
    """素材模式只能从 ``resolve_asset_mode`` 出来，两个平台认同一份 CI 标志清单。"""
    text = SCRIPTS[name].read_text(encoding="utf-8")
    guard = _guard_functions(SCRIPTS[name])

    assert 'ASSET_MODE="$(resolve_asset_mode)"' in text, (
        f"{name} 没有走带 CI 门禁的素材模式解析：调用点必须取 resolve_asset_mode 的结果"
    )
    assert "resolve_asset_mode" in text.split(GUARD_END, 1)[1], (
        f"{name} 里 resolve_asset_mode 只在守卫区定义、调用点没用它"
    )
    for marker in CI_MARKERS:
        assert marker in guard, f"{name} 的 CI 标志清单里没有 {marker}"


@pytest.mark.parametrize(
    "workflow", sorted((REPO / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name
)
def test_no_workflow_hands_the_keep_dev_switch_to_the_build(workflow):
    """发布流程本身不许把开发素材开关递给构建：本仓没有一处设置它，门禁只做兜底。"""
    for line in workflow.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert "DSH_PET_KEEP_DEV_ASSETS" not in stripped, (
            f"{workflow.name} 给构建设了开发素材开关：{stripped}——发布产物不许靠跳过"
            " core 闭包验通过"
        )


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_characters_tree_without_a_single_character_is_refused(name, bash, tmp_path, asset_cats):
    """树在、角色一个都没有：那不是可发布的包（旧代码也拦，这里钉住不许回退）。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm"
    (app / "_internal" / "assets" / "characters").mkdir(parents=True)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm", core=core, dev=dev)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "一个角色都没有" in result.stdout + result.stderr


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_an_unrecognised_variant_or_mode_is_refused(name, bash, tmp_path, asset_cats):
    """判不出「这个变体该不该有素材树」时不许猜：未知变体 / 未知模式都直接拒绝。"""
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm-chat"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    unknown_variant = _run_trim(bash, tmp_path, SCRIPTS[name], app, "zip", core=core, dev=dev,
                               tag="unknown-variant")
    assert unknown_variant.returncode != 0, unknown_variant.stdout + unknown_variant.stderr
    assert "zip" in unknown_variant.stdout + unknown_variant.stderr

    unknown_mode = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm-chat", mode="yes",
                             core=core, dev=dev, tag="unknown-mode")
    assert unknown_mode.returncode != 0, unknown_mode.stdout + unknown_mode.stderr
    assert "yes" in unknown_mode.stdout + unknown_mode.stderr


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_failing_find_is_reported_as_a_counting_failure(name, bash, tmp_path, asset_cats):
    """``find`` 出错时不许静默当 0：必须点名「统计文件数失败」，且一个文件都不删。

    旧行为有两条都错的出路：裁剪阶段把失败当 0（删掉开发素材、还报「无需裁剪」），
    闭包阶段把失败当空目录（报「丢了 core 闭包素材」——错的原因）。两条都让
    「构建为什么红/为什么绿」无从判断。
    """
    core, dev = asset_cats
    app = tmp_path / "dsh-pet-standalone-webm"
    chars = _fake_payload(app / "_internal" / "assets" / "characters" / "shenshen", core, dev)

    result = _run_trim(bash, tmp_path, SCRIPTS[name], app, "webm", core=core, dev=dev,
                       shadow_find=True)

    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "统计文件数失败" in combined, combined
    assert "丢了 core 闭包素材" not in combined, f"find 出错被当成了素材缺失：{combined}"
    for kind in ("videos", "frameseq"):
        for cat in dev:
            assert (chars / kind / cat / "dev.txt").is_file(), (
                f"数不清就别删：{kind}/{cat} 在计数失败时被删了"
            )


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_call_site_passes_the_variant_and_the_asset_mode(name):
    """调用点必须显式把「变体」与「素材模式」传进去，函数里不许回读环境变量。"""
    text = SCRIPTS[name].read_text(encoding="utf-8")
    calls = _INVOCATION.findall(text)
    assert calls, f"{name} 里找不到 trim_character_payload 的调用点"

    for line in text.splitlines():
        if not _INVOCATION.match(line):
            continue
        assert '"$variant"' in line, f"调用点没传变体：{line.strip()}"
        assert '"$ASSET_MODE"' in line, f"调用点没传素材模式：{line.strip()}"
        assert "DSH_PET_KEEP_DEV_ASSETS" not in line, (
            f"素材模式必须在调用点之前一次算好（发布态/开发态在调用里可辨）：{line.strip()}"
        )
