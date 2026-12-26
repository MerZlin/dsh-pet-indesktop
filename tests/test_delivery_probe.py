"""Targeted tests for the bundled isolated-delivery probe resource."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "crates" / "pet-harness" / "resources" / "delivery_probe.py"


def load_probe():
    spec = importlib.util.spec_from_file_location("delivery_probe_resource", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_site(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    (site / "app.js").write_text("console.log(1)", encoding="utf-8")
    return site


def independent_digest(root: Path, skip: set[str]) -> str:
    items = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in skip for part in rel.parts):
            continue
        items.append((rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
    items.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for rel, file_hash in items:
        digest.update((rel + "\0" + file_hash + "\n").encode("utf-8"))
    return digest.hexdigest()


def test_manifest_excludes_evidence_dir_and_node_modules(tmp_path: Path) -> None:
    mod = load_probe()
    site = make_site(tmp_path)
    (site / "node_modules" / "pkg").mkdir(parents=True)
    (site / "node_modules" / "pkg" / "index.js").write_text("dep", encoding="utf-8")
    (site / ".dsh-delivery-evidence" / "run1").mkdir(parents=True)
    (site / ".dsh-delivery-evidence" / "run1" / "00-default.png").write_bytes(b"fake-png")

    manifest = mod.build_manifest(site, skip_defaults=True)
    expected = independent_digest(site, mod.DEFAULT_EXCLUDES)
    assert manifest["treeSha256"] == expected
    assert [f["path"] for f in manifest["files"]] == ["app.js", "index.html"]

    copied = site.parent / "copied"
    mod.copy_deliverable(site, copied)
    dst_manifest = mod.build_manifest(copied)
    assert dst_manifest["treeSha256"] == manifest["treeSha256"]


def test_missing_explicit_browser_writes_unverified_result_and_exit_3(tmp_path: Path) -> None:
    mod = load_probe()
    site = make_site(tmp_path)
    out = tmp_path / "out"
    stale_dir = out / "case-x"
    stale_dir.mkdir(parents=True)
    stale_result = stale_dir / "result.json"
    stale_result.write_text(
        json.dumps({"verdict": "fail", "marker": "STALE-RESULT", "checks": []}),
        encoding="utf-8",
    )

    code = mod.main([
        "--deliverable", str(site),
        "--slug", "case-x",
        "--out", str(out),
        "--browser-executable", str(tmp_path / "no-such-chrome.exe"),
    ])
    assert code == mod.EXIT_UNAVAILABLE == 3
    result = json.loads(stale_result.read_text(encoding="utf-8"))
    assert "marker" not in result, "previous run's result.json must not survive a new run"
    assert result["verdict"] == "unverified"
    assert result["probeStatus"] == "unverified"
    assert result["browserEvidenceAvailable"] is False
    assert result["qualityVerdict"] == "unverified"
    assert result["probeUnavailable"]["reasonCode"] in {
        "chromium_missing",
        "pillow_missing",
        "playwright_missing",
    }
    assert isinstance(result["startedAtEpochMs"], int)
    assert result["finishedAtEpochMs"] >= result["startedAtEpochMs"]
    assert result["isolation"]["sourceManifest"]["treeSha256"] == independent_digest(
        site, mod.DEFAULT_EXCLUDES
    )


def test_error_path_replaces_stale_result_json(tmp_path: Path) -> None:
    mod = load_probe()
    empty = tmp_path / "empty"
    empty.mkdir()
    out = tmp_path / "out"
    case_dir = out / "case-empty"
    case_dir.mkdir(parents=True)
    result_path = case_dir / "result.json"
    result_path.write_text(json.dumps({"marker": "STALE"}), encoding="utf-8")

    code = mod.main([
        "--deliverable", str(empty),
        "--slug", "case-empty",
        "--out", str(out),
    ])
    assert code == 1
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert "marker" not in result
    assert result["verdict"] == "unverified"
    assert result["browserEvidenceAvailable"] is False
    assert result.get("probeError") or result.get("probeUnavailable")


def test_symlink_or_junction_to_outside_dir_is_neither_copied_nor_hashed(tmp_path: Path) -> None:
    import subprocess

    mod = load_probe()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("EXTERNAL-SECRET", encoding="utf-8")
    site = make_site(tmp_path)
    link = site / "linked-external"

    created_kind = None
    if subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        check=False,
    ).returncode == 0 and link.exists():
        created_kind = "junction"
    else:
        try:
            link.symlink_to(outside, target_is_directory=True)
            created_kind = "symlink"
        except OSError:
            link.mkdir()
            created_kind = "plain-dir-fallback"

    manifest = mod.build_manifest(site, skip_defaults=True)
    assert not any("secret.txt" in f["path"] for f in manifest["files"])
    local_files = sorted([
        ("app.js", hashlib.sha256((site / "app.js").read_bytes()).hexdigest()),
        ("index.html", hashlib.sha256((site / "index.html").read_bytes()).hexdigest()),
    ])
    digest = hashlib.sha256()
    for rel, file_hash in local_files:
        digest.update((rel + "\0" + file_hash + "\n").encode("utf-8"))
    before = digest.hexdigest()
    assert manifest["treeSha256"] == before

    copied = tmp_path / "copied"
    excluded = mod.copy_deliverable(site, copied)
    assert not (copied / "linked-external").exists()
    assert manifest["treeSha256"] == mod.build_manifest(copied)["treeSha256"]
    if created_kind in ("junction", "symlink"):
        assert "linked-external" in excluded


def make_base_result(snapshot: dict | None = None, end_snapshot: dict | None = None) -> dict:
    snap = snapshot if snapshot is not None else {
        "canvases": [],
        "images": [],
        "hud": [],
        "bodyTextChars": 80,
        "scroll": {"horizontalOverflow": False},
        "loading": {"active": False, "overlayVisible": False, "indicatorCount": 0, "progressPercent": None, "text": ""},
        "errorUi": {"visible": False, "messages": []},
    }
    esnap = end_snapshot if end_snapshot is not None else snap
    return {
        "packageRefs": {"missing": [], "counts": {"missing": 0, "total": 1}},
        "runtime": {"pageErrors": [], "consoleErrors": []},
        "defaultState": {"snapshot": snap, "screenshotAnalysis": {"stdLuma": 0.2}},
        "endState": {"snapshot": esnap, "screenshotAnalysis": {"stdLuma": 0.2}},
        "service": {"entryUrl": "http://127.0.0.1:1/index.html"},
        "http": {
            "responses": [{"url": "http://127.0.0.1:1/index.html", "status": 200}],
            "badResponses": [],
            "requestFailures": [],
        },
        "coldStart": {
            "navError": None,
            "gotoWallMs": 40,
            "loadEventMs": 60,
            "fcpMs": 80,
            "firstCanvasPaintMs": 120,
            "stableCanvasPaintMs": 240,
            "timeoutMs": 6000,
            "canvasPaint": {
                "detected": True,
                "elapsedMs": 240,
                "timeoutMs": 6000,
                "loaderSkips": 0,
                "centerStdDev": 25.0,
            },
        },
        "interactions": {"clicks": [{"clickOk": True, "changed": True}], "pointer": {}},
        "phases": [
            {"name": "phase-initial", "maxPixelDiff": 0.05, "raf": {"intervals": 20, "meanMs": 16.0, "p50Ms": 16.0}},
            {"name": "phase-steady", "maxPixelDiff": 0.05, "raf": {"intervals": 20, "meanMs": 16.0, "p50Ms": 16.0}},
        ],
        "pauseResume": {"status": "unverified", "reason": "no pause control"},
        "deployment": {
            "subpath": {
                "url": "http://127.0.0.1:1/deploy/x/index.html",
                "navError": None,
                "runtime": {"badResponses": [], "requestFailures": []},
                "brokenImages": [],
            },
            "mobile": {
                "navError": None,
                "snapshot": {
                    "scroll": {"horizontalOverflow": False},
                    "overflow": {"count": 0, "top": []},
                },
            },
        },
        "measurementSamples": [],
    }


def checks_by_id(result: dict) -> dict:
    mod = load_probe()
    return {c["id"]: c for c in mod.build_checks(result)}


def test_hud_vs_raf_fails_obvious_mismatch_using_mean_not_p50() -> None:
    result = make_base_result()
    # p50 says 16.7ms (~60fps), but mean interval is 80ms (12.5fps): p50 must not mask slow average.
    result["measurementSamples"] = [
        {
            "label": "phase-initial",
            "raf": {"samples": 25, "intervals": 24, "meanMs": 80.0, "p50Ms": 16.7, "fpsFromMean": 12.5},
            "hudTexts": ["60 FPS"],
        },
        {
            "label": "phase-steady",
            "raf": {"samples": 25, "intervals": 24, "meanMs": 82.0, "p50Ms": 16.6, "fpsFromMean": 12.2},
            "hudTexts": ["60 FPS"],
        },
    ]
    check = checks_by_id(result)["hud_vs_raf"]
    assert check["status"] == "fail", check
    assert check["severity"] in ("blocker", "major"), "mismatch fail must be eligible to support substantive rework findings"
    assert "60" in check["summary"] and "12.5" in check["summary"], check["summary"]

    agreeing = make_base_result()
    agreeing["measurementSamples"] = [
        {
            "label": "phase-initial",
            "raf": {"samples": 30, "intervals": 29, "meanMs": 16.5, "p50Ms": 16.4, "fpsFromMean": 60.6},
            "hudTexts": ["60 FPS"],
        }
    ]
    ok_check = checks_by_id(agreeing)["hud_vs_raf"]
    assert ok_check["status"] == "pass", ok_check
    assert "60" in ok_check["summary"]


def test_cold_start_loading_stalled_and_loader_cannot_fake_visible_content() -> None:
    loader_snap = {
        "canvases": [{"visible": True}],
        "images": [],
        "hud": [],
        "bodyTextChars": 40,
        "scroll": {"horizontalOverflow": False},
        "capturedAtMs": 1000,
        "loading": {
            "active": True,
            "overlayVisible": True,
            "indicatorCount": 1,
            "progressPercent": 0,
            "text": "Loading 0%",
        },
        "errorUi": {"visible": False, "messages": []},
    }
    end_loader_snap = {
        **loader_snap,
        "capturedAtMs": 18000,
        "loading": {**loader_snap["loading"], "text": "Loading 0%", "progressPercent": 0},
    }
    result = make_base_result(loader_snap, end_loader_snap)
    result["coldStart"]["firstCanvasPaintMs"] = None
    result["coldStart"]["stableCanvasPaintMs"] = None
    result["coldStart"]["canvasPaint"] = {
        "detected": False,
        "elapsedMs": 6120,
        "timeoutMs": 6000,
        "loaderSkips": 18,
        "centerStdDev": 0.4,
    }
    result["phases"] = [
        {"name": "phase-initial", "maxPixelDiff": 0.0, "loading": loader_snap["loading"], "raf": {}},
        {"name": "phase-steady", "maxPixelDiff": 0.0, "loading": loader_snap["loading"], "raf": {}},
    ]
    checks = checks_by_id(result)
    assert checks["loading_stalled"]["status"] == "fail"
    assert checks["loading_stalled"]["severity"] in ("blocker", "major")
    assert "0" in checks["loading_stalled"]["summary"] and "ms" in checks["loading_stalled"]["summary"]
    assert checks["cold_start"]["status"] == "fail"
    assert "6000" in checks["cold_start"]["summary"] or "6120" in checks["cold_start"]["summary"]
    assert checks["visible_content"]["status"] != "pass", "loader overlay must not impersonate visible content"

    # Explicit visible degradation error UI (external dependency blocked, app shows error banner).
    err_snap = {
        **loader_snap,
        "loading": {"active": True, "overlayVisible": True, "indicatorCount": 1, "progressPercent": 0, "text": "Loading"},
        "errorUi": {"visible": True, "messages": ["External engine failed to load; showing degraded offline view"]},
    }
    err_result = make_base_result(loader_snap, err_snap)
    err_result["coldStart"]["canvasPaint"] = {
        "detected": False,
        "elapsedMs": 6100,
        "timeoutMs": 6000,
        "loaderSkips": 20,
        "centerStdDev": 0.2,
    }
    err_checks = checks_by_id(err_result)
    assert err_checks["loading_stalled"]["status"] != "fail", err_checks["loading_stalled"]
    assert err_checks["cold_start"]["status"] != "fail", err_checks["cold_start"]


def test_cold_start_rejects_content_that_only_appears_after_the_budget() -> None:
    result = make_base_result()
    snapshot = result["defaultState"]["snapshot"]
    snapshot.update({
        "canvases": [{"visible": True}],
        "bodyTextChars": 0,
        "loading": {
            "active": False,
            "overlayVisible": False,
            "indicatorCount": 0,
            "progressPercent": None,
            "text": "",
        },
    })
    result["defaultState"]["screenshotAnalysis"]["stdLuma"] = 0.0
    result["coldStart"]["firstCanvasPaintMs"] = None
    result["coldStart"]["stableCanvasPaintMs"] = None
    result["coldStart"]["fcpMs"] = None
    result["coldStart"]["canvasPaint"] = {
        "detected": False,
        "elapsedMs": 9120,
        "timeoutMs": 6000,
        "loaderSkips": 0,
        "centerStdDev": 0.0,
    }

    check = checks_by_id(result)["cold_start"]
    assert check["status"] == "fail", check
    assert check["evidence"]["withinFirstFrameBudget"] is False


def test_cold_start_uses_fcp_when_the_center_canvas_detector_times_out() -> None:
    result = make_base_result()
    result["coldStart"]["fcpMs"] = 496
    result["coldStart"]["firstCanvasPaintMs"] = None
    result["coldStart"]["stableCanvasPaintMs"] = None
    result["coldStart"]["canvasPaint"] = {
        "detected": False,
        "elapsedMs": 20136,
        "timeoutMs": 20000,
        "loaderSkips": 0,
        "centerStdDev": 0.0,
    }

    check = checks_by_id(result)["cold_start"]
    assert check["status"] == "pass", check
    assert check["evidence"]["withinFirstFrameBudget"] is True


def test_mobile_layout_fails_on_element_overflow_offenders_even_without_doc_overflow() -> None:
    result = make_base_result()
    result["deployment"]["mobile"]["snapshot"] = {
        "scroll": {"horizontalOverflow": False},
        "overflow": {
            "count": 2,
            "top": [
                {"tag": "div", "id": "wide-card", "className": "", "overflowRight": 138, "overflowLeft": 0, "rect": {"right": 528, "w": 528}},
                {"tag": "span", "id": "tag", "className": "", "overflowRight": 24, "overflowLeft": 0, "rect": {"right": 414, "w": 24}},
            ],
        },
    }
    check = checks_by_id(result)["mobile_layout"]
    assert check["status"] == "fail"
    assert "138" in check["summary"] or "wide-card" in check["summary"], check["summary"]
    assert "2" in check["summary"]


def _fake_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-browser")
    os.chmod(path, 0o755)
    return path


def _windows_probe_env(tmp_path: Path, **roots: str) -> dict[str, str]:
    env = {
        "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "isolated-playwright"),
        "ProgramFiles": str(tmp_path / "pf"),
        "ProgramFiles(x86)": str(tmp_path / "pf86"),
        "LOCALAPPDATA": str(tmp_path / "local"),
        "PATH": str(tmp_path / "empty-path"),
    }
    env.update(roots)
    return env


@pytest.mark.parametrize(
    ("root_key", "relative_browser"),
    [
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles(x86)", "Google/Chrome/Application/chrome.exe"),
        ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"),
    ],
)
def test_find_chromium_falls_back_to_system_browser_when_bundled_missing(
    tmp_path: Path, root_key: str, relative_browser: str
) -> None:
    mod = load_probe()
    root = tmp_path / root_key.replace("(", "_").replace(")", "")
    system_browser = _fake_executable(root / relative_browser)
    env = _windows_probe_env(tmp_path, **{root_key: str(root)})
    home = tmp_path / "home"
    home.mkdir()

    found = mod.find_chromium(system_name="Windows", env=env, home=home)

    assert found == system_browser, "bundled browser is absent; real system browser must be returned"
    assert found is not None and found.is_file()


def test_find_chromium_prefers_playwright_bundled_browser_before_system_chrome(tmp_path: Path) -> None:
    mod = load_probe()
    browsers = tmp_path / "browsers"
    bundled = _fake_executable(browsers / "chromium-1234" / "chrome-win64" / "chrome.exe")
    system_root = tmp_path / "pf"
    _fake_executable(system_root / "Google/Chrome/Application/chrome.exe")
    env = _windows_probe_env(tmp_path, PLAYWRIGHT_BROWSERS_PATH=str(browsers), ProgramFiles=str(system_root))

    found = mod.find_chromium(system_name="Windows", env=env, home=tmp_path / "home")

    assert found == bundled


def test_find_chromium_isolated_browsers_path_ignores_default_home_cache(tmp_path: Path) -> None:
    mod = load_probe()
    home = tmp_path / "home"
    _fake_executable(home / "AppData/Local/ms-playwright/chromium-1255/chrome-win64/chrome.exe")
    local = tmp_path / "local"
    system_chrome = _fake_executable(local / "Google/Chrome/Application/chrome.exe")
    env = _windows_probe_env(tmp_path, LOCALAPPDATA=str(local))

    found = mod.find_chromium(system_name="Windows", env=env, home=home)

    assert found == system_chrome, "explicit PLAYWRIGHT_BROWSERS_PATH must isolate bundled search from home caches"


def test_missing_explicit_browser_remains_fail_closed_over_system_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_probe()
    missing = tmp_path / "missing-explicit-chrome.exe"

    def fail_if_called(*args, **kwargs):
        raise AssertionError("find_chromium fallback must not run for an invalid explicit browser path")

    monkeypatch.setattr(mod, "find_chromium", fail_if_called)
    assert mod.configured_browser_executable({"browserExecutable": str(missing)}) == missing

    out = tmp_path / "out"
    code = mod.main([
        "--deliverable", str(make_site(tmp_path)),
        "--slug", "explicit-missing",
        "--out", str(out),
        "--browser-executable", str(missing),
    ])

    assert code == mod.EXIT_UNAVAILABLE == 3
    result = json.loads((out / "explicit-missing" / "result.json").read_text(encoding="utf-8"))
    assert result["probeUnavailable"]["reasonCode"] == "chromium_missing"
    assert str(missing) in result["probeUnavailable"]["detail"]


def test_missing_env_browser_remains_fail_closed_and_option_takes_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_probe()
    explicit = tmp_path / "explicit.exe"
    env_missing = tmp_path / "env-missing-chrome.exe"
    monkeypatch.setenv("DELIVERY_PROBE_CHROMIUM", str(env_missing))
    assert mod.configured_browser_executable({"browserExecutable": str(explicit)}) == explicit
    assert mod.configured_browser_executable({}) == env_missing

    monkeypatch.setattr(mod, "find_chromium", lambda *a, **k: explicit)
    out = tmp_path / "out"
    code = mod.main([
        "--deliverable", str(make_site(tmp_path)),
        "--slug", "env-missing",
        "--out", str(out),
    ])

    assert code == mod.EXIT_UNAVAILABLE == 3
    result = json.loads((out / "env-missing" / "result.json").read_text(encoding="utf-8"))
    assert result["probeUnavailable"]["reasonCode"] == "chromium_missing"
    assert str(env_missing) in result["probeUnavailable"]["detail"]


def test_find_chromium_posix_branch_is_independent_of_host_and_trusts_actual_file_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_probe()
    env = {"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "isolated"), "PATH": "/opt/fake/bin"}
    home = tmp_path / "home"
    expected = Path("/opt/fake/bin/google-chrome")
    checked: list[Path] = []

    def only_expected(path: Path) -> bool:
        checked.append(path)
        return path == expected

    monkeypatch.setattr(mod, "_is_executable_file", only_expected)
    assert mod.find_chromium(system_name="Linux", env=env, home=home) == expected
    assert expected in checked

    monkeypatch.setattr(mod, "_is_executable_file", lambda path: False)
    assert mod.find_chromium(system_name="Linux", env=env, home=home) is None, (
        "PATH entries must not be treated as existing executables without a real file check"
    )


def test_find_chromium_posix_standard_and_macos_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_probe()
    env = {"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "isolated"), "PATH": str(tmp_path / "empty-path")}

    standard = Path("/usr/bin/google-chrome")
    monkeypatch.setattr(mod, "_is_executable_file", lambda path: path == standard)
    assert mod.find_chromium(system_name="Linux", env=env, home=tmp_path / "home") == standard

    mac_app = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    monkeypatch.setattr(mod, "_is_executable_file", lambda path: path == mac_app)
    assert mod.find_chromium(system_name="Darwin", env=env, home=tmp_path / "home") == mac_app


def test_serve_avoids_chromium_restricted_ports_and_closes_rejected_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = load_probe()
    assigned = iter([6566, 10080, 18765])
    instances = []

    class FakeServer:
        def __init__(self, addr, handler):
            self.server_address = (addr[0], next(assigned))
            self.daemon_threads = False
            self.closed = False
            instances.append(self)

        def server_close(self):
            self.closed = True

        def serve_forever(self):
            return None

        def shutdown(self):
            return None

    monkeypatch.setattr("http.server.ThreadingHTTPServer", FakeServer)
    site = make_site(tmp_path)
    with mod.serve(site, "/") as srv:
        assert srv["port"] == 18765, (
            f"serve must reject Chromium-restricted binds and rebind, got port {srv['port']}"
        )
        assert len(instances) == 3
        assert instances[0].closed and instances[1].closed, (
            "each rejected restricted-port server must be closed before rebinding"
        )
        assert not instances[2].closed
    assert instances[2].closed, "context exit must close the final safe server"


def test_image_decode_not_pass_when_entry_navigation_fails_on_browser_error_page() -> None:
    mod = load_probe()
    result = make_base_result()
    # Chromium's chrome-error://chromewebdata/ page embeds two valid data-URI images;
    # reporting those as healthy deliverable images made image_decode read "pass".
    result["defaultState"]["snapshot"]["images"] = [
        {
            "index": 0,
            "srcAttr": "data:image/png;base64,AAAA",
            "complete": True,
            "naturalWidth": 1233,
            "naturalHeight": 100,
        },
        {
            "index": 1,
            "srcAttr": "data:image/png;base64,BBBB",
            "complete": True,
            "naturalWidth": 2446,
            "naturalHeight": 200,
        },
    ]
    result["coldStart"]["navError"] = (
        "Page.goto: net::ERR_UNSAFE_PORT at http://127.0.0.1:6566/index.html"
    )
    result["http"]["responses"] = []
    checks = {c["id"]: c for c in mod.build_checks(result)}
    assert checks["entry_navigated"]["status"] == "fail"
    assert checks["image_decode"]["status"] == "unverified", (
        f"navigation failed on browser error page must not pass image_decode: {checks['image_decode']}"
    )

    # Healthy navigation with a genuinely broken image still reports fail (expectation unchanged).
    broken = make_base_result()
    broken["defaultState"]["snapshot"]["images"] = [
        {"index": 0, "srcAttr": "missing-ref.png", "complete": True, "naturalWidth": 0}
    ]
    broken_checks = {c["id"]: c for c in mod.build_checks(broken)}
    assert broken_checks["image_decode"]["status"] == "fail"
