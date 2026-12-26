#!/usr/bin/env python3
"""Generic isolated-delivery acceptance probe.

Given a deliverable directory, this tool:
  1. copies it into a fresh isolation root and serves only that copy over local HTTP;
  2. opens the entry in real Chromium (hardware GPU by default, bounded SwiftShader
     fallback only when hardware launch fails or when explicitly requested);
  3. records page errors, failed requests, console errors, image decode status,
     canvas backing/drawingBuffer vs CSS size and aspect ratio, visible element
     overflow (offscreen drawers excluded), rAF frame intervals, cold-start
     timings on one navigation-start clock, HUD text including split number/unit
     nodes, and multi-phase screenshots;
  4. performs real clicks / drag / wheel and pause/resume via a pause-labelled
     control or a documented Space shortcut, comparing full-resolution motion;
  5. records additional general deployment evidence: same-page narrow-viewport
     recovery, strict-offline file:// loading, subpath deployment, DPR=2 mobile
     layout with bounded paint readiness, and an optional evidence-state URL;
  6. bounds stages by their own explicit per-operation/readiness timeouts (never by a
     total wall budget), writes real progress heartbeats to _probe_progress.jsonl so
     the host supervisor can distinguish active work from a wedged process, and lets
     parent cancellation or idle backstops stop it rather than a low total limit.

It never calls a model, never modifies the deliverable, and never treats
"the page opened" as a quality verdict.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.server
import importlib.metadata as importlib_metadata
import json
import importlib.util
import math
import os
import platform
import posixpath
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    from PIL import Image, ImageChops, ImageStat
except ImportError:  # environment without Pillow degrades via preflight, not an import crash
    Image = ImageChops = ImageStat = None

PROBE_VERSION = "0.1.4"
SCHEMA = "delivery-probe/1"
EXIT_UNAVAILABLE = 3


class ProbeUnavailable(Exception):
    def __init__(self, reason_code: str, detail: str):
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail
        self.source_manifest: dict | None = None


DEFAULT_EXCLUDES = {
    ".git", ".hg", ".svn",
    "node_modules", ".dsh-attachments", ".dsh-delivery-evidence",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".venv", "venv", ".idea", ".vscode",
}

CRITICAL_RESOURCE_TYPES = {"script", "stylesheet", "font"}
IMAGE_EXT = re.compile(r"\.(png|jpe?g|webp|gif|svg|avif|bmp|ico)$", re.I)
FONT_EXT = re.compile(r"\.(woff2?|ttf|otf|eot)$", re.I)
SCRIPT_EXT = re.compile(r"\.(m?js)$", re.I)

SKIP_CLICK = re.compile(
    r"删除|清空|重置|退出|关闭|购买|支付|下载|提交|注销|登出|"
    r"delete|remove|reset|clear|close|quit|exit|download|submit|buy|pay|logout|sign\s*out",
    re.I,
)
PAUSE_NAME = re.compile(
    r"暂停|定格|冻结|恢复|继续|播放|\bpause(?:d)?\b|\bfreeze\b|\bresume\b|\bplay\b",
    re.I,
)
PAUSE_TRIGGER_NAME = re.compile(r"暂停|定格|冻结|\bpause(?:d)?\b|\bfreeze\b", re.I)
RESUME_NAME = re.compile(r"继续|恢复|播放|\bresume\b|\bplay\b", re.I)
PAUSED_BADGE = re.compile(r"已暂停|已冻结|^\s*paused\s*$|\bpaused\b", re.I)
HUD_TEXT = re.compile(
    r"(\bfps\b|frames?\s*/\s*s|ms\s*/\s*(frame|帧)|帧率|render\s*buffer|分辨率|resolution|"
    r"draw\s*calls?|triangles?|4k|texture\s*\d+|drawingbuffer)",
    re.I,
)
HUD_UNIT_JS = r"(\bfps\b|frames?\s*\/\s*s|ms\s*\/\s*(frame|帧)|帧率|render\s*buffer|drawingbuffer|分辨率|resolution|draw\s*calls?|triangles?)"
RESOURCE_LOAD_CONSOLE = re.compile(r"Failed to load resource|net::ERR_|status of (?:4|5)\d\d", re.I)

RAF_INIT = r"""
(() => {
  if (window.__deliveryProbe) return;
  const P = { raf: [], longtasks: [], start: performance.now(), errors: [] };
  Object.defineProperty(window, '__deliveryProbe', { value: P, configurable: true });
  const raf = window.requestAnimationFrame.bind(window);
  const tick = (t) => {
    P.raf.push(t);
    if (P.raf.length > 8000) P.raf.splice(0, 4000);
    raf(tick);
  };
  raf(tick);
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) P.longtasks.push({ start: e.startTime, duration: e.duration });
      if (P.longtasks.length > 200) P.longtasks.splice(0, 100);
    }).observe({ entryTypes: ['longtask'] });
  } catch (e) {}
  window.addEventListener('error', (e) => P.errors.push(String(e.message || e.error || '').slice(0, 500)));
  window.addEventListener('unhandledrejection', (e) => P.errors.push('unhandledrejection: ' + String(e.reason).slice(0, 500)));
})();
"""

SNAPSHOT_JS = r"""
() => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const round = (n) => Math.round(n * 10) / 10;
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return { x: round(r.x), y: round(r.y), w: round(r.width), h: round(r.height), right: round(r.right), bottom: round(r.bottom) };
  };
  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05;
  };
  const ownText = (el) => [...el.childNodes]
    .filter((n) => n.nodeType === 3).map((n) => n.textContent).join(' ')
    .replace(/\s+/g, ' ').trim();
  const cls = (el) => (typeof el.className === 'string' ? el.className : (el.getAttribute && el.getAttribute('class')) || '');
  const trim = (s, n) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);

  const canvases = [...document.querySelectorAll('canvas')].map((c, i) => {
    let gl = null, glError = null;
    try { gl = c.getContext('webgl2') || c.getContext('webgl') || c.getContext('experimental-webgl'); }
    catch (e) { glError = trim(String(e), 200); }
    let glInfo = null;
    if (gl) {
      try {
        const dbg = gl.getExtension('WEBGL_debug_renderer_info');
        glInfo = {
          drawingBufferWidth: gl.drawingBufferWidth,
          drawingBufferHeight: gl.drawingBufferHeight,
          maxTextureSize: gl.getParameter(gl.MAX_TEXTURE_SIZE),
          vendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR),
          renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
          contextLost: gl.isContextLost ? gl.isContextLost() : null,
        };
      } catch (e) { glError = trim(String(e), 200); }
    }
    const cs = getComputedStyle(c);
    return {
      index: i, id: c.id || '', className: trim(cls(c), 80),
      attrWidth: c.width, attrHeight: c.height,
      cssWidth: round(parseFloat(cs.width) || 0), cssHeight: round(parseFloat(cs.height) || 0),
      rect: rectOf(c), visible: visible(c), devicePixelRatio: window.devicePixelRatio,
      gl: glInfo, glError,
    };
  });

  const images = [...document.querySelectorAll('img')].map((img, i) => ({
    index: i, srcAttr: img.getAttribute('src') || '', currentSrc: img.currentSrc || '',
    alt: trim(img.alt, 100), complete: img.complete,
    naturalWidth: img.naturalWidth, naturalHeight: img.naturalHeight,
    rect: rectOf(img), visible: visible(img), loading: img.loading || '',
  }));

  const buttonEls = [...document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"], a[href]')].filter(visible);
  const buttons = buttonEls.map((el, i) => {
    el.setAttribute('data-delivery-probe-idx', String(i));
    const text = trim(el.innerText || '', 80);
    const ariaLabel = trim(el.getAttribute('aria-label') || '', 80);
    const title = trim(el.getAttribute('title') || '', 80);
    const name = trim(ariaLabel || text || el.value || title, 80);
    return {
      index: i, tag: el.tagName.toLowerCase(), name, text, ariaLabel, title,
      keyShortcuts: el.getAttribute('aria-keyshortcuts') || '',
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('disabled') !== null),
      pressed: el.getAttribute('aria-pressed'), rect: rectOf(el),
      href: el.tagName.toLowerCase() === 'a' ? (el.getAttribute('href') || '') : '',
      type: el.getAttribute('type') || '',
    };
  });

  const textBlocks = [];
  for (const el of document.querySelectorAll('h1,h2,h3,h4,p,li,button,a,span,div')) {
    if (textBlocks.length >= 40) break;
    const t = ownText(el);
    if (t.length < 2 || t.length > 120) continue;
    if (!visible(el)) continue;
    const cs = getComputedStyle(el);
    const fs = parseFloat(cs.fontSize) || 0;
    if (fs < 12) continue;
    const r = el.getBoundingClientRect();
    const area = r.width * r.height;
    if (area < 400 || area > vw * vh * 0.6) continue;
    textBlocks.push({
      tag: el.tagName.toLowerCase(), id: el.id || '', className: trim(cls(el), 60),
      text: t, color: cs.color, fontSize: fs, rect: rectOf(el),
    });
  }
  textBlocks.sort((a, b) => (b.rect.w * b.rect.h) - (a.rect.w * a.rect.h));

  const hudRe = /(\bfps\b|frames?\s*\/\s*s|ms\s*\/\s*(frame|帧)|帧率|render\s*buffer|drawingbuffer|分辨率|resolution|draw\s*calls?|triangles?)/i;
  const hudRaw = [];
  for (const el of document.querySelectorAll('body *')) {
    if (hudRaw.length >= 60) break;
    const tag = el.tagName.toUpperCase();
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT') continue;
    const own = ownText(el);
    const tc = trim(el.textContent || '', 160);
    if (!hudRe.test(own) && !hudRe.test(tc)) continue;
    if (!visible(el)) continue;
    const full = trim(el.innerText || own, 160);
    let text = own || full;
    if (full && full.length <= 120 && (!own || (/\d/.test(full) && !/\d/.test(own)))) text = full;
    if (!text || text.length > 120 || !hudRe.test(text)) continue;
    hudRaw.push({ el, tag: el.tagName.toLowerCase(), id: el.id || '', className: trim(cls(el), 60), text, rect: rectOf(el) });
  }
  const hudInner = hudRaw.filter((item) =>
    !hudRaw.some((other) => other.el !== item.el && item.el.contains(other.el) && /\d/.test(other.text)));
  const hud = [];
  for (const item of hudInner) {
    if (!/\d/.test(item.text) && hudInner.some((other) => /\d/.test(other.text) && other.text.toLowerCase().includes(item.text.toLowerCase()))) continue;
    if (hud.some((h) => h.text === item.text)) continue;
    hud.push({ tag: item.tag, id: item.id, className: item.className, text: item.text, rect: item.rect });
    if (hud.length >= 16) break;
  }

  const overflowClippedByAncestor = (el) => {
    let p = el.parentElement;
    let hops = 0;
    while (p && p !== document.body && p !== document.documentElement && hops < 10) {
      const cs = getComputedStyle(p);
      if (cs.overflowX === 'hidden' || cs.overflowX === 'clip' || cs.overflowX === 'auto' || cs.overflowX === 'scroll') {
        const pr = p.getBoundingClientRect();
        if (pr.left >= -1 && pr.right <= vw + 1 && pr.width > 0) return true;
      }
      p = p.parentElement;
      hops += 1;
    }
    return false;
  };
  const offenders = [];
  for (const el of document.querySelectorAll('body *')) {
    if (offenders.length >= 300) break;
    if (!visible(el)) continue;
    if (el.getAttribute('aria-hidden') === 'true' || (el.closest && el.closest('[aria-hidden="true"]'))) continue;
    const r = el.getBoundingClientRect();
    if (r.right > vw + 1 || r.left < -1) {
      const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
      const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
      if (ix <= 1 || iy <= 1) continue;
      if (ix < Math.min(24, r.width * 0.2)) continue;
      if (overflowClippedByAncestor(el)) continue;
      offenders.push({
        tag: el.tagName.toLowerCase(), id: el.id || '', className: trim(cls(el), 60),
        rect: rectOf(el), overflowRight: round(r.right - vw), overflowLeft: round(-r.left),
      });
    }
  }
  offenders.sort((a, b) => Math.max(b.overflowRight, b.overflowLeft) - Math.max(a.overflowRight, a.overflowLeft));

  const dialogs = [...document.querySelectorAll('[role="dialog"], dialog[open], [class*="modal"], [class*="popup"], [class*="dialog"]')]
    .filter(visible)
    .map((el) => ({ tag: el.tagName.toLowerCase(), className: trim(cls(el), 60), text: trim(el.innerText, 160), rect: rectOf(el) }));

  const loaderSelector = '[class*="loading" i], [class*="loader" i], [id*="loading" i], [id*="loader" i], [class*="spinner" i], [role="progressbar"], progress, [aria-busy="true"]';
  const loaderCands = [...document.querySelectorAll(loaderSelector)].slice(0, 60);
  const indicators = [];
  let overlayVisible = false;
  let progressPercent = null;
  let overlayText = '';
  for (const el of loaderCands) {
    if (!visible(el)) continue;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const area = r.width * r.height;
    const tag = el.tagName.toLowerCase();
    const allText = trim(el.innerText || ownText(el), 120);
    if (area >= vw * vh * 0.2 && (cs.position === 'fixed' || cs.position === 'absolute' || allText.length < 200)) {
      overlayVisible = true;
      if (!overlayText && allText) overlayText = allText;
    }
    if (indicators.length < 5) {
      indicators.push({ tag, id: el.id || '', className: trim(cls(el), 60), text: allText });
    }
    let pv = null;
    if (tag === 'progress' && Number(el.max) > 0) pv = (Number(el.value) / Number(el.max)) * 100;
    if (pv === null && el.hasAttribute('aria-valuenow')) {
      const n = parseFloat(el.getAttribute('aria-valuenow'));
      const maxAttr = parseFloat(el.getAttribute('aria-valuemax') || '100');
      if (!isNaN(n) && maxAttr > 0) pv = (n / maxAttr) * 100;
    }
    if (pv === null) {
      const m = allText.match(/(\d{1,3}(?:\.\d+)?)\s*%/);
      if (m) pv = parseFloat(m[1]);
    }
    if (pv !== null && !isNaN(pv)) progressPercent = Math.max(0, Math.min(100, pv));
  }
  if (!overlayText && indicators.length) overlayText = indicators[0].text;
  const loading = {
    active: overlayVisible || indicators.length > 0,
    overlayVisible,
    indicatorCount: indicators.length,
    progressPercent: progressPercent === null ? null : Math.round(progressPercent * 10) / 10,
    text: trim(overlayText, 120),
  };

  const errorCands = [...document.querySelectorAll('[role="alert"], [class*="error" i], [id*="error" i], [class*="fallback" i], [class*="offline" i]')].slice(0, 60);
  const errorMessages = [];
  for (const el of errorCands) {
    if (!visible(el)) continue;
    const t = trim(el.innerText || '', 160);
    if (t.length < 4) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 12) continue;
    errorMessages.push({ tag: el.tagName.toLowerCase(), id: el.id || '', text: t });
    if (errorMessages.length >= 4) break;
  }
  const errorUi = { visible: errorMessages.length > 0, messages: errorMessages };

  const nav = performance.getEntriesByType('navigation')[0];
  const fcp = performance.getEntriesByName('first-contentful-paint')[0];
  const probe = window.__deliveryProbe || null;
  return {
    capturedAtMs: round(performance.now(), 1),
    url: location.href, title: document.title, readyState: document.readyState,
    viewport: {
      width: vw, height: vh, dpr: window.devicePixelRatio,
      visualViewportScale: window.visualViewport ? window.visualViewport.scale : null,
    },
    scroll: {
      documentScrollWidth: document.documentElement.scrollWidth,
      documentClientWidth: document.documentElement.clientWidth,
      bodyScrollWidth: document.body ? document.body.scrollWidth : null,
      horizontalOverflow: document.documentElement.scrollWidth > vw + 1,
    },
    navTiming: nav ? {
      domContentLoadedMs: Math.round(nav.domContentLoadedEventEnd),
      loadEventMs: Math.round(nav.loadEventEnd),
      responseEndMs: Math.round(nav.responseEnd),
      transferSize: nav.transferSize,
    } : null,
    fcpMs: fcp ? Math.round(fcp.startTime) : null,
    fontsStatus: document.fonts ? document.fonts.status : null,
    bodyTextChars: document.body ? document.body.innerText.trim().length : 0,
    loading, errorUi,
    canvases, images, buttons,
    textBlocks: textBlocks.slice(0, 16),
    hud,
    overflow: { count: offenders.length, top: offenders.slice(0, 10) },
    dialogs,
    probe: probe ? {
      rafCount: probe.raf.length,
      firstRafMs: probe.raf.length ? Math.round(probe.raf[0]) : null,
      longTasks: probe.longtasks.slice(-20),
      errors: probe.errors.slice(-10),
    } : null,
  };
}
"""


LOADING_OVERLAY_JS = r"""
() => {
  const vw = innerWidth, vh = innerHeight;
  const els = [...document.querySelectorAll('[class*="loader"], [class*="loading"], [aria-busy="true"]')];
  return els.some((el) => {
    const r = el.getBoundingClientRect();
    if (r.width * r.height < vw * vh * 0.2) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.1;
  });
}
"""


# ---------------------------------------------------------------- utilities

_PROGRESS_PATH: Path | None = None
_PROGRESS_T0 = time.monotonic()


def note_progress(stage: str) -> None:
    """Append a real progress heartbeat for the host idle supervisor (never raises)."""
    path = _PROGRESS_PATH
    if path is None:
        return
    try:
        line = json.dumps(
            {"ms": round((time.monotonic() - _PROGRESS_T0) * 1000), "stage": stage[:120]},
            ensure_ascii=True,
        )
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def build_manifest(root: Path, skip_defaults: bool = False) -> dict:
    note_progress("manifest:start")
    files = []
    # Top-down walk that never descends into symlink or junction directories, so no
    # external directory's contents are read, hashed, or copied into the isolation root.
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        kept_dirs = []
        for d in dirnames:
            candidate = base / d
            if is_link_or_junction(candidate):
                continue
            if skip_defaults and d in DEFAULT_EXCLUDES:
                continue
            kept_dirs.append(d)
        dirnames[:] = sorted(kept_dirs)
        for name in filenames:
            if skip_defaults and name in DEFAULT_EXCLUDES:
                continue
            p = base / name
            if is_link_or_junction(p) or not p.is_file():
                continue
            rel = p.relative_to(root)
            file_sha = sha256_file(p)
            note_progress(f"manifest:hash:{rel.as_posix()}")
            files.append({
                "path": rel.as_posix(),
                "bytes": p.stat().st_size,
                "sha256": file_sha,
            })
    files.sort(key=lambda item: item["path"])
    digest = hashlib.sha256()
    for f in files:
        digest.update((f["path"] + "\0" + f["sha256"] + "\n").encode("utf-8"))
    note_progress("manifest:done")
    return {
        "root": str(root),
        "fileCount": len(files),
        "totalBytes": sum(f["bytes"] for f in files),
        "treeSha256": digest.hexdigest(),
        "files": files,
    }


def write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def package_version(name: str) -> str | None:
    try:
        return importlib_metadata.version(name)
    except importlib_metadata.PackageNotFoundError:
        return None


def copy_deliverable(src: Path, dst: Path) -> list[str]:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    excluded: list[str] = []

    def ignore(directory: str, names: list[str]) -> set[str]:
        base = Path(directory)
        excluded_names = {n for n in names if n in DEFAULT_EXCLUDES or is_link_or_junction(base / n)}
        for n in excluded_names:
            excluded.append((base / n).relative_to(src).as_posix())
        note_progress(f"copy:walk:{base.relative_to(src).as_posix()}")
        return excluded_names

    def copy_one(from_path: str, to_path: str) -> str:
        copied = shutil.copy2(from_path, to_path)
        note_progress(f"copy:file:{Path(from_path).relative_to(src).as_posix()}")
        return copied

    note_progress("copy:start")
    shutil.copytree(src, dst, ignore=ignore, copy_function=copy_one)
    note_progress("copy:done")
    return sorted(excluded)


def discover_entry(root: Path) -> str | None:
    index = root / "index.html"
    if index.is_file():
        return "index.html"
    htmls = [p for p in root.rglob("*.htm*") if p.is_file()]
    if not htmls:
        return None
    htmls.sort(key=lambda p: (len(p.relative_to(root).parts), p.name.lower()))
    return htmls[0].relative_to(root).as_posix()


def _clean_ref(raw: str) -> str | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    decoded = unquote(raw).strip()
    if decoded.lower().startswith(("data:", "http:", "https:", "//", "#", "mailto:", "javascript:", "blob:", "tel:")):
        return None
    return raw


def _ref_kind(attr: str, raw: str) -> str:
    path = urlsplit(raw).path.lower()
    if SCRIPT_EXT.search(path):
        return "script"
    if path.endswith(".css"):
        return "stylesheet"
    if FONT_EXT.search(path):
        return "font"
    if IMAGE_EXT.search(path):
        return "icon" if ("favicon" in path or path.endswith(".ico")) else "image"
    if attr == "href" and path.endswith((".html", ".htm", "/")):
        return "page"
    if attr in ("src", "srcset", "poster", "css-url"):
        return "other"
    return "other"


def _css_urls(text: str) -> list[str]:
    found = []
    for m in re.finditer(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", text, re.I):
        found.append(m.group(1))
    for m in re.finditer(r"@import\s+(?:url\()?['\"]([^'\"]+)['\"]", text, re.I):
        found.append(m.group(1))
    return found


def _refs_in_markup(html: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    script_src = re.compile(r"<script\b[^>]*\bsrc\s*=\s*[\"\']([^\"\']+)[\"\']", re.I)
    for m in script_src.finditer(html):
        found.append(("src", m.group(1)))
    markup = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    markup = re.sub(r"<style\b[^>]*>.*?</style>", " ", markup, flags=re.I | re.S)
    attributes = re.compile(r"\b(src|href|poster|data-src)\s*=\s*[\"\']([^\"\']+)[\"\']", re.I)
    for m in attributes.finditer(markup):
        found.append((m.group(1).lower(), m.group(2)))
    srcsets = re.compile(r"\b(srcset|data-srcset)\s*=\s*[\"\']([^\"\']+)[\"\']", re.I)
    for m in srcsets.finditer(markup):
        for part in m.group(2).split(","):
            found.append(("srcset", part.strip().split(" ")[0]))
    inline_style = re.compile(r"\bstyle\s*=\s*[\"\']([^\"\']+)[\"\']", re.I)
    for m in inline_style.finditer(markup):
        for url in _css_urls(m.group(1)):
            found.append(("css-url", url))
    return found

def collect_refs(entry_path: Path, root: Path) -> dict:
    refs: list[dict] = []
    remote: list[dict] = []
    entry_rel = entry_path.relative_to(root).as_posix()
    html = entry_path.read_text(encoding="utf-8", errors="replace")

    for attr, raw in _refs_in_markup(html):
        refs.append({"attr": attr, "raw": raw, "from": entry_rel})
    for block in re.finditer(r"<style[^>]*>(.*?)</style>", html, re.I | re.S):
        for url in _css_urls(block.group(1)):
            refs.append({"attr": "css-url", "raw": url, "from": entry_rel})

    for css in root.rglob("*.css"):
        try:
            text = css.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        from_rel = css.relative_to(root).as_posix()
        for url in _css_urls(text):
            refs.append({"attr": "css-url", "raw": url, "from": from_rel})

    seen: set[tuple[str, str]] = set()
    resolved: list[dict] = []
    for ref in refs:
        raw = _clean_ref(ref["raw"])
        if raw is None:
            if (ref["raw"] or "").lower().startswith(("http:", "https:")):
                remote.append({"raw": ref["raw"], "from": ref["from"]})
            continue
        path_part = unquote(urlsplit(raw).path)
        if not path_part:
            continue
        if path_part.startswith("/"):
            rel = posixpath.normpath(path_part.lstrip("/"))
        else:
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(ref["from"]), path_part))
        escapes = rel.startswith("..") or rel in (".", "")
        kind = _ref_kind(ref["attr"], raw)
        key = (kind, rel)
        if key in seen:
            continue
        seen.add(key)
        exists = (not escapes) and (root / rel).is_file()
        resolved.append({
            "kind": kind,
            "attr": ref["attr"],
            "raw": raw,
            "resolved": rel,
            "from": ref["from"],
            "exists": exists,
            "escapesPackage": escapes,
        })

    missing = [r for r in resolved if not r["exists"]]
    return {
        "resolved": resolved,
        "missing": missing,
        "remote": remote,
        "counts": {
            "total": len(resolved),
            "missing": len(missing),
            "remote": len(remote),
        },
    }


def ref_severity(kind: str) -> str:
    if kind in ("script", "stylesheet"):
        return "blocker"
    if kind in ("image", "font"):
        return "major"
    return "risk"


def classify_request_path(path: str) -> str:
    p = urlsplit(path).path.lower()
    if SCRIPT_EXT.search(p):
        return "script"
    if p.endswith(".css"):
        return "stylesheet"
    if FONT_EXT.search(p):
        return "font"
    if IMAGE_EXT.search(p):
        return "image"
    return "other"


def merge_server_bad(bad_responses: list[dict], request_log: list[dict]) -> list[dict]:
    merged = list(bad_responses)
    seen = {(urlsplit(r.get("url", "")).path, r.get("status")) for r in merged}
    for entry in request_log:
        status = entry.get("status")
        if not isinstance(status, int) or status < 400:
            continue
        path = unquote(urlsplit(entry.get("path", "")).path)
        if (path, status) in seen:
            continue
        seen.add((path, status))
        resource_type = classify_request_path(path)
        merged.append({
            "url": path,
            "status": status,
            "resourceType": resource_type,
            "source": "server-log",
            "isFavicon": "favicon" in path.lower(),
        })
    return merged


# ---------------------------------------------------------------- HTTP

# Chromium net/base/port_util.cc kRestrictedPorts: navigation to these ports fails
# before any request is sent with net::ERR_UNSAFE_PORT. Windows can assign any of
# them from a wide dynamic range when binding port 0, so bind again on a non-zero
# loopback port outside this set instead of serving the page on an unsafe port.
CHROMIUM_RESTRICTED_PORTS = frozenset({
    0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79,
    87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137,
    139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532, 540,
    548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049,
    3659, 4045, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
})


@contextlib.contextmanager
def serve(root: Path, prefix: str = "/"):
    requests_log: list[dict] = []
    root_str = str(root)

    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {
            **http.server.SimpleHTTPRequestHandler.extensions_map,
            ".js": "text/javascript",
            ".mjs": "text/javascript",
            ".css": "text/css",
            ".json": "application/json",
            ".svg": "image/svg+xml",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".wasm": "application/wasm",
        }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=root_str, **kwargs)

        def log_message(self, fmt, *args):
            return

        def log_request(self, code="-", size="-"):
            try:
                status = int(code)
            except (TypeError, ValueError):
                status = code
            requests_log.append({"path": self.path, "status": status})

        def end_headers(self):
            self.send_header("Cache-Control", "no-store, max-age=0")
            super().end_headers()

        def translate_path(self, path):
            if prefix != "/":
                split = urlsplit(path)
                p = unquote(split.path)
                if not p.startswith(prefix):
                    return str(root / "__probe_path_outside_prefix__")
                path = "/" + p[len(prefix):]
                if split.query:
                    path += "?" + split.query
            return super().translate_path(path)

    httpd = None
    for _attempt in range(64):
        candidate = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if candidate.server_address[1] not in CHROMIUM_RESTRICTED_PORTS:
            httpd = candidate
            break
        candidate.server_close()
    if httpd is None:
        raise RuntimeError("could not bind a loopback HTTP port outside Chromium restricted ports")
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "host": "127.0.0.1",
            "port": port,
            "base": f"http://127.0.0.1:{port}",
            "prefix": prefix,
            "requests": requests_log,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------- browser

def _env_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is not None:
        return value
    folded = name.casefold()
    for key, candidate in env.items():
        if str(key).casefold() == folded:
            return candidate
    return None


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _find_bundled_chromium(env: Mapping[str, str], home: Path) -> Path | None:
    env_base = _env_value(env, "PLAYWRIGHT_BROWSERS_PATH")
    if env_base and env_base != "0":
        bases = [Path(env_base)]
    else:
        bases = [
            home / "AppData/Local/ms-playwright",
            home / "Library/Caches/ms-playwright",
            home / ".cache/ms-playwright",
        ]
    patterns = (
        "chromium-*/chrome-win64/chrome.exe",
        "chromium-*/chrome-win/chrome.exe",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
        "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    )
    for base in bases:
        for pattern in patterns:
            for candidate in reversed(sorted(base.glob(pattern))):
                if _is_executable_file(candidate):
                    return candidate
    return None


def _system_browser_candidates(system_name: str, env: Mapping[str, str], home: Path) -> Iterator[Path]:
    lowered = system_name.lower()
    if lowered.startswith("win"):
        roots = []
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            value = _env_value(env, key)
            if value:
                roots.append(Path(value))
        local = _env_value(env, "LOCALAPPDATA")
        roots.append(Path(local) if local else home / "AppData/Local")
        for relative in (
            "Google/Chrome/Application/chrome.exe",
            "Chromium/Application/chrome.exe",
            "Microsoft/Edge/Application/msedge.exe",
        ):
            for root in roots:
                yield root / relative
        path_value = _env_value(env, "PATH") or ""
        for directory in path_value.split(os.pathsep):
            if not directory:
                continue
            for name in ("chrome.exe", "msedge.exe"):
                yield Path(directory) / name
        return
    if lowered == "darwin":
        yield Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        yield home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        yield Path("/Applications/Chromium.app/Contents/MacOS/Chromium")
        yield Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    path_value = _env_value(env, "PATH") or ""
    for directory in path_value.split(os.pathsep):
        if not directory:
            continue
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "chrome",
        ):
            yield Path(directory) / name
    for candidate in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/opt/google/chrome/google-chrome",
        "/opt/google/chrome/chrome",
        "/usr/lib/chromium/chromium",
        "/usr/lib/chromium-browser/chromium-browser",
    ):
        yield Path(candidate)


def find_chromium(
    *,
    system_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path | None:
    system_name = platform.system() if system_name is None else system_name
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    bundled = _find_bundled_chromium(env, home)
    if bundled is not None:
        return bundled
    for candidate in _system_browser_candidates(system_name, env, home):
        if _is_executable_file(candidate):
            return candidate
    return None


def configured_browser_executable(opts: dict | None = None) -> Path | None:
    explicit = (opts or {}).get("browserExecutable") or os.environ.get("DELIVERY_PROBE_CHROMIUM")
    return Path(explicit) if explicit else None


def launch_args(gpu_mode: str | None = None) -> list[str]:
    mode = (gpu_mode or os.environ.get("DELIVERY_PROBE_GPU_MODE") or "hardware").strip().lower()
    base = [
        "--ignore-gpu-blocklist",
        "--enable-webgl",
        "--no-proxy-server",
        "--disable-features=Translate",
    ]
    if mode in ("swiftshader", "software"):
        return [
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            *base,
        ]
    if platform.system().lower() == "windows":
        return ["--use-gl=angle", "--use-angle=d3d11", *base]
    return ["--use-gl=angle", *base]


def is_software_renderer(renderer: str | None) -> bool:
    return bool(re.search(r"swiftshader|llvmpipe|software rasterizer|basic render", str(renderer or ""), re.I))


def _browser_launch_env() -> dict | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0 and buf.value:
            env = dict(os.environ)
            env["USERPROFILE"] = buf.value
            return env
    except Exception:
        pass
    return None


def _launch_error_summary(exc: Exception, limit: int = 450) -> str:
    text = str(exc or "")
    err_lines = [
        ln.strip() for ln in text.splitlines()
        if ("[err]" in ln or "DevTools" in ln or "Timeout" in ln) and "<launching>" not in ln
    ]
    if err_lines:
        return " | ".join(err_lines[:4])[:limit]
    return (text[-limit:] if len(text) > limit else text)


def attach_listeners(page, buffers: dict) -> None:
    def on_console(msg):
        if len(buffers["console"]) > 300:
            return
        buffers["console"].append({"type": msg.type, "text": (msg.text or "")[:1200]})

    def on_pageerror(err):
        if len(buffers["pageErrors"]) > 60:
            return
        buffers["pageErrors"].append(str(err)[:1200])

    def on_requestfailed(req):
        if len(buffers["requestFailed"]) > 300:
            return
        try:
            failure = req.failure or ""
        except Exception:
            failure = ""
        buffers["requestFailed"].append({
            "url": req.url,
            "resourceType": req.resource_type,
            "failure": failure,
        })

    def on_response(resp):
        if len(buffers["responses"]) > 500:
            return
        url = resp.url
        if url.startswith(("data:", "blob:")):
            return
        try:
            status = resp.status
            rtype = resp.request.resource_type
            ctype = (resp.headers or {}).get("content-type", "")
        except Exception:
            return
        buffers["responses"].append({
            "url": url,
            "status": status,
            "resourceType": rtype,
            "contentType": ctype,
        })

    def on_dialog(dialog):
        buffers["dialogs"].append({"type": dialog.type, "message": (dialog.message or "")[:500]})
        try:
            dialog.dismiss()
        except Exception:
            pass

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)
    page.on("dialog", on_dialog)


def new_buffers() -> dict:
    return {
        "console": [],
        "pageErrors": [],
        "requestFailed": [],
        "responses": [],
        "dialogs": [],
    }


def load_page(browser, url: str, viewport: tuple[int, int], dpr: float = 1.0, timeout_ms: int = 60000,
              block_external: bool = False):
    context = browser.new_context(
        viewport={"width": viewport[0], "height": viewport[1]},
        device_scale_factor=dpr,
        ignore_https_errors=True,
    )
    if block_external:
        def _block_non_local(route):
            req_url = route.request.url or ""
            host = (urlsplit(req_url).hostname or "").lower()
            if host in ("127.0.0.1", "localhost", "::1") or req_url.startswith(("data:", "blob:", "about:")):
                route.continue_()
            else:
                route.abort("internetdisconnected")
        context.route("**/*", _block_non_local)
    context.add_init_script(RAF_INIT)
    page = context.new_page()
    page.set_default_timeout(15000)
    buffers = new_buffers()
    attach_listeners(page, buffers)
    started = time.monotonic()
    nav_error = None
    note_progress("load_page:goto_start")
    try:
        page.goto(url, wait_until="load", timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001
        nav_error = str(exc)[:600]
    note_progress("load_page:goto_done")
    return context, page, buffers, {
        "gotoWallMs": round((time.monotonic() - started) * 1000),
        "navError": nav_error,
        "navStartedMono": started,
    }


def raf_stats(samples: list) -> dict:
    values = [float(v) for v in samples if isinstance(v, (int, float))]
    deltas = [b - a for a, b in zip(values, values[1:]) if 0 <= b - a < 5000]
    if not deltas:
        return {"samples": len(values), "intervals": 0}
    ordered = sorted(deltas)
    n = len(ordered)

    def pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return ordered[idx]

    mean = sum(deltas) / n
    return {
        "samples": len(values),
        "intervals": n,
        "meanMs": round(mean, 2),
        "p50Ms": round(pct(50), 2),
        "p90Ms": round(pct(90), 2),
        "p95Ms": round(pct(95), 2),
        "maxMs": round(ordered[-1], 2),
        "fpsFromMean": round(1000.0 / mean, 1) if mean > 0 else None,
        "derived": True,
    }


def _load_rgb_pair(path_a: Path, path_b: Path) -> tuple[Image.Image, Image.Image] | None:
    try:
        with Image.open(path_a) as ia, Image.open(path_b) as ib:
            a = ia.convert("RGB")
            b = ib.convert("RGB")
        if a.size != b.size and a.width and a.height:
            b = b.resize(a.size)
        return a, b
    except Exception:
        return None


def diff_ratio(path_a: Path, path_b: Path) -> float:
    pair = _load_rgb_pair(path_a, path_b)
    if pair is None:
        return 0.0
    a, b = pair
    delta = ImageChops.difference(a, b)
    stat = ImageStat.Stat(delta)
    return round(sum(stat.mean) / (3 * 255), 6)


def pixel_motion(path_a: Path, path_b: Path) -> dict:
    pair = _load_rgb_pair(path_a, path_b)
    if pair is None:
        return {"changedFractionGt0": 0.0, "changedFractionGt8": 0.0, "meanAbsMaxChannel": 0.0}
    a, b = pair
    delta = ImageChops.difference(a, b)
    r, g, bl = delta.split()
    max_ch = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    hist = max_ch.histogram()
    total = max(1, a.width * a.height)
    nonzero_bins = [i for i, count in enumerate(hist) if count]
    return {
        "changedFractionGt0": round(sum(hist[1:]) / total, 8),
        "changedFractionGt8": round(sum(hist[9:]) / total, 8),
        "meanAbsMaxChannel": round(ImageStat.Stat(max_ch).mean[0], 4),
        "maxChannelDiff": max(nonzero_bins) if nonzero_bins else 0,
        "size": [a.width, a.height],
    }


def _center_box(rect: dict, width: int, height: int, fraction: float = 0.5) -> tuple[int, int, int, int] | None:
    x = max(0.0, float(rect.get("x", 0)))
    y = max(0.0, float(rect.get("y", 0)))
    w = min(float(rect.get("w", 0)), width - x)
    h = min(float(rect.get("h", 0)), height - y)
    if w < 40 or h < 40:
        return None
    cw, ch = w * fraction, h * fraction
    return (int(x + (w - cw) / 2), int(y + (h - ch) / 2), int(x + (w + cw) / 2), int(y + (h + ch) / 2))


def _clamp_box(rect: dict, width: int, height: int) -> tuple[int, int, int, int] | None:
    x = max(0, int(math.floor(float(rect.get("x", 0)))))
    y = max(0, int(math.floor(float(rect.get("y", 0)))))
    x2 = min(width, int(math.ceil(float(rect.get("x", 0)) + float(rect.get("w", 0)))))
    y2 = min(height, int(math.ceil(float(rect.get("y", 0)) + float(rect.get("h", 0)))))
    if x2 - x < 4 or y2 - y < 4:
        return None
    return (x, y, x2, y2)


def _pixels(image: Image.Image) -> list[tuple[int, int, int]]:
    flat = getattr(image, "get_flattened_data", None)
    if callable(flat):
        return list(flat())
    return list(image.getdata())


def _dominant_rgb(image: Image.Image) -> tuple[int, int, int]:
    small = image.convert("RGB")
    small.thumbnail((64, 64))
    buckets: dict[tuple[int, int, int], list[int]] = {}
    for r, g, b in _pixels(small):
        key = (r // 32, g // 32, b // 32)
        slot = buckets.setdefault(key, [0, 0, 0, 0])
        slot[0] += r
        slot[1] += g
        slot[2] += b
        slot[3] += 1
    best = max(buckets.values(), key=lambda v: v[3])
    count = best[3] or 1
    return (best[0] // count, best[1] // count, best[2] // count)


def _rel_lum(rgb: tuple[int, int, int]) -> float:
    def linear(v: float) -> float:
        v = v / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(float(x)) for x in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _parse_color(value: str) -> tuple[tuple[int, int, int], float] | None:
    match = re.search(r"rgba?\(([^)]+)\)", value or "")
    if not match:
        return None
    parts = [p.strip() for p in re.split(r"[,/ ]+", match.group(1)) if p.strip()]
    try:
        r, g, b = (float(parts[i]) for i in range(3))
        alpha = float(parts[3]) if len(parts) > 3 else 1.0
    except (ValueError, IndexError):
        return None
    return (int(r), int(g), int(b)), max(0.0, min(1.0, alpha))


def _contrast(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1, l2 = _rel_lum(fg), _rel_lum(bg)
    high, low = max(l1, l2), min(l1, l2)
    return (high + 0.05) / (low + 0.05)


def analyze_screenshot(path: Path, snapshot: dict) -> dict:
    image = Image.open(path).convert("RGB")
    width, height = image.size
    gray = image.convert("L")
    stat = ImageStat.Stat(gray)
    histogram = gray.histogram()
    total = max(1, width * height)
    analysis = {
        "imageSize": [width, height],
        "meanLuma": round(stat.mean[0] / 255, 4),
        "stdLuma": round(stat.stddev[0] / 255, 4),
        "darkFraction": round(sum(histogram[:40]) / total, 4),
        "brightFraction": round(sum(histogram[215:]) / total, 4),
        "canvases": [],
        "textContrast": [],
        "flags": [],
    }

    for canvas in snapshot.get("canvases", []):
        if not canvas.get("visible"):
            continue
        box = _center_box(canvas.get("rect", {}), width, height, 0.5)
        if not box:
            continue
        crop = gray.crop(box)
        cstat = ImageStat.Stat(crop)
        analysis["canvases"].append({
            "index": canvas.get("index"),
            "box": list(box),
            "meanLuma": round(cstat.mean[0] / 255, 4),
            "stdLuma": round(cstat.stddev[0] / 255, 4),
        })

    for block in snapshot.get("textBlocks", []):
        box = _clamp_box(block.get("rect", {}), width, height)
        if not box:
            continue
        crop = image.crop(box)
        if crop.width > 200 or crop.height > 120:
            crop = crop.resize((min(crop.width, 200), min(crop.height, 120)))
        bg = _dominant_rgb(crop)
        bg_std = ImageStat.Stat(crop.convert("L")).stddev[0]
        parsed = _parse_color(block.get("color", ""))
        if not parsed:
            continue
        fg, alpha = parsed
        if alpha < 1.0:
            fg = tuple(int(alpha * fg[i] + (1 - alpha) * bg[i]) for i in range(3))  # type: ignore[assignment]
        contrast = _contrast(fg, bg)
        area = float(block.get("rect", {}).get("w", 0)) * float(block.get("rect", {}).get("h", 0))
        item = {
            "text": block.get("text", "")[:60],
            "tag": block.get("tag"),
            "color": block.get("color"),
            "bgDominant": list(bg),
            "bgStdDev": round(bg_std, 1),
            "contrast": round(contrast, 2),
            "rect": block.get("rect"),
        }
        busy = bg_std > 45
        if busy:
            item["backgroundBusy"] = True
        if contrast < 2.0 and not busy and area >= 1200:
            item["flag"] = "low_contrast"
        if contrast < 2.0 and bg_std < 50 and _rel_lum(bg) < 0.2:
            item["flag"] = "dark_on_dark"
        if contrast < 1.3 and bg_std < 30:
            item["backgroundLikelyText"] = True
            item.pop("flag", None)
        analysis["textContrast"].append(item)

    low = [t for t in analysis["textContrast"] if t.get("flag")]
    if low:
        analysis["flags"].append({
            "id": "low_contrast_text",
            "count": len(low),
            "examples": [t["text"] for t in low[:5]],
        })
    dark = [c for c in analysis["canvases"] if c["meanLuma"] < 0.12]
    if dark:
        analysis["flags"].append({
            "id": "dark_canvas_region",
            "canvases": [{"index": c["index"], "meanLuma": c["meanLuma"]} for c in dark],
        })
    return analysis


def _page_nav_now_ms(page, fallback_started_mono: float) -> float:
    try:
        value = page.evaluate("() => performance.now()")
        if isinstance(value, (int, float)):
            return round(float(value), 1)
    except Exception:
        pass
    return round((time.monotonic() - fallback_started_mono) * 1000, 1)


def wait_for_canvas_paint(page, canvas_rect: dict | None, timeout_ms: int, tmp_path: Path,
                          viewport: tuple[int, int], nav_started_mono: float | None = None) -> dict:
    width, height = viewport
    box = _center_box(canvas_rect or {"x": 0, "y": 0, "w": width, "h": height}, width, height, 0.5)
    if not box:
        box = (int(width * 0.25), int(height * 0.25), int(width * 0.75), int(height * 0.75))
    started = nav_started_mono if nav_started_mono is not None else time.monotonic()
    attempts = 0
    loader_skips = 0
    first_ms = None
    stable_ms = None
    last_std = None
    consecutive = 0
    while (time.monotonic() - started) * 1000 < timeout_ms:
        note_progress("paint_poll")
        try:
            if page.evaluate(LOADING_OVERLAY_JS):
                loader_skips += 1
                consecutive = 0
                time.sleep(0.25)
                continue
        except Exception:
            pass
        budget_left_ms = int(timeout_ms - (time.monotonic() - started) * 1000)
        if budget_left_ms <= 0:
            break
        attempts += 1
        try:
            page.screenshot(path=str(tmp_path), clip={
                "x": box[0], "y": box[1], "width": box[2] - box[0], "height": box[3] - box[1],
            }, timeout=max(1000, min(15000, budget_left_ms)))
            with Image.open(tmp_path) as im:
                std = ImageStat.Stat(im.convert("L")).stddev[0]
            last_std = round(std, 3)
            if std > 2.5:
                now_ms = _page_nav_now_ms(page, started)
                if first_ms is None:
                    first_ms = now_ms
                consecutive += 1
                if consecutive >= 2:
                    stable_ms = now_ms
                    break
            else:
                consecutive = 0
        except Exception:
            consecutive = 0
        time.sleep(0.25)
    return {
        "detected": stable_ms is not None,
        "timeOrigin": "navigation",
        "firstCanvasPaintMs": first_ms,
        "stableCanvasPaintMs": stable_ms,
        "waitBudgetMs": timeout_ms,
        "attempts": attempts,
        "loaderSkips": loader_skips,
        "centerStdDev": last_std,
        "box": list(box),
        "elapsedMs": round((time.monotonic() - started) * 1000),
        "method": "navigation-start clock (performance.now), center-crop stddev > 2.5 on two consecutive polls, skipping loading overlays",
    }


def capture_phase(page, name: str, shots_dir: Path, frames: int, gap_ms: int,
                  measure_ms: int = 1500) -> dict:
    try:
        page.evaluate("() => { if (window.__deliveryProbe) window.__deliveryProbe.raf.length = 0; }")
    except Exception:
        pass
    page.wait_for_timeout(measure_ms)
    note_progress(f"phase:{name}:measure_done")
    raf = []
    hud_texts: list[str] = []
    canvas_state: list[dict] = []
    loading_info: dict = {}
    try:
        raf = page.evaluate("() => (window.__deliveryProbe ? window.__deliveryProbe.raf.slice() : [])")
        snapshot = page.evaluate(SNAPSHOT_JS)
        hud_texts = [h.get("text", "") for h in snapshot.get("hud", [])]
        loading_info = snapshot.get("loading") or {}
        canvas_state = [
            {
                "id": c.get("id"),
                "attr": [c.get("attrWidth"), c.get("attrHeight")],
                "css": [c.get("cssWidth"), c.get("cssHeight")],
                "drawingBuffer": [(c.get("gl") or {}).get("drawingBufferWidth"), (c.get("gl") or {}).get("drawingBufferHeight")],
                "dpr": c.get("devicePixelRatio"),
            }
            for c in snapshot.get("canvases", []) if c.get("visible")
        ]
    except Exception:
        pass
    note_progress(f"phase:{name}:snapshot_done")
    shots = []
    for i in range(max(1, frames)):
        path = shots_dir / f"{name}-{i}.png"
        try:
            page.screenshot(path=str(path), timeout=20000)
            note_progress(f"phase:{name}:shot:{i}")
        except Exception:
            continue
        shots.append(path)
        if i < frames - 1:
            page.wait_for_timeout(gap_ms)
            note_progress(f"phase:{name}:gap_done:{i}")
    diffs = [diff_ratio(a, b) for a, b in zip(shots, shots[1:])]
    note_progress(f"phase:{name}:diff_done")
    return {
        "name": name,
        "gapMs": gap_ms,
        "measureMs": measure_ms,
        "frames": [p.name for p in shots],
        "pixelDiff": diffs,
        "maxPixelDiff": max(diffs) if diffs else 0.0,
        "raf": raf_stats(raf),
        "hudTexts": hud_texts,
        "loading": loading_info,
        "canvasState": canvas_state,
    }


def robust_click(page, index: int, name: str) -> str:
    locator = page.locator(f'[data-delivery-probe-idx="{index}"]').first
    try:
        locator.scroll_into_view_if_needed(timeout=3000)
        locator.click(timeout=5000)
        return "playwright-click"
    except Exception as exc:  # noqa: BLE001
        try:
            clicked = page.evaluate(
                """({idx, name}) => {
                  let el = document.querySelector(`[data-delivery-probe-idx="${idx}"]`);
                  if (!el) {
                    el = [...document.querySelectorAll('button, [role="button"], a[href], input[type="button"], input[type="submit"]')]
                      .find((e) => ((e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || e.value || '')
                        .replace(/\\s+/g, ' ').trim()) === name);
                  }
                  if (!el) return false;
                  el.click();
                  return true;
                }""",
                {"idx": index, "name": name},
            )
            return "js-click" if clicked else "failed: " + str(exc)[:200]
        except Exception as exc2:  # noqa: BLE001
            return "failed: " + str(exc2)[:200]


def run_interactions(page, context, shots_dir: Path, limit: int) -> dict:
    results: list[dict] = []
    clicked_names: set[str] = set()
    shot_no = 0
    for _ in range(limit + 3):
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception as exc:  # noqa: BLE001
            results.append({"action": "snapshot", "error": str(exc)[:300]})
            break
        candidate = None
        for button in snapshot.get("buttons", []):
            name = button.get("name") or ""
            if not name or button.get("disabled"):
                continue
            if name in clicked_names:
                continue
            if PAUSE_NAME.search(name) or SKIP_CLICK.search(name):
                continue
            candidate = button
            break
        if candidate is None or len(results) >= limit:
            break
        name = candidate["name"]
        clicked_names.add(name)
        note_progress(f"interaction:click:{name[:40]}")
        before_path = shots_dir / f"interaction-{shot_no:02d}-before.jpg"
        after_path = shots_dir / f"interaction-{shot_no:02d}-after.jpg"
        try:
            page.screenshot(path=str(before_path), type="jpeg", quality=92, timeout=15000)
        except Exception:
            pass
        note_progress("interaction:before_shot_done")
        before_url = page.url
        before_dialogs = len(snapshot.get("dialogs", []))
        method = robust_click(page, candidate["index"], name)
        note_progress("interaction:clicked")
        page.wait_for_timeout(500)
        note_progress("interaction:click_wait_done")
        after = {}
        try:
            after = page.evaluate(SNAPSHOT_JS)
        except Exception:
            pass
        note_progress("interaction:snapshot_done")
        try:
            page.screenshot(path=str(after_path), type="jpeg", quality=92, timeout=15000)
        except Exception:
            pass
        note_progress("interaction:after_shot_done")
        popups = []
        for extra in list(context.pages)[1:]:
            popups.append(extra.url)
            try:
                extra.close()
            except Exception:
                pass
        diff = diff_ratio(before_path, after_path) if before_path.exists() and after_path.exists() else None
        after_dialogs = len(after.get("dialogs", [])) if after else None
        changed = bool(
            (diff is not None and diff > 0.002)
            or (after and after.get("url") != before_url)
            or (after_dialogs is not None and after_dialogs != before_dialogs)
            or popups
        )
        results.append({
            "index": candidate["index"],
            "name": name,
            "tag": candidate.get("tag"),
            "method": method,
            "clickOk": method in ("playwright-click", "js-click"),
            "pixelDiff": diff,
            "changed": changed,
            "urlChanged": bool(after and after.get("url") != before_url),
            "dialogsBefore": before_dialogs,
            "dialogsAfter": after_dialogs,
            "dialogTexts": [d.get("text") for d in after.get("dialogs", [])] if after else [],
            "popups": popups,
            "screenshots": [before_path.name, after_path.name],
        })
        note_progress(f"interaction:recorded:{shot_no}")
        shot_no += 1
        if before_dialogs != after_dialogs and after_dialogs:
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
            except Exception:
                pass

    pointer = {"drag": None, "wheel": None}
    try:
        snapshot = page.evaluate(SNAPSHOT_JS)
        canvas = next((c for c in snapshot.get("canvases", []) if c.get("visible")), None)
        if canvas:
            rect = canvas["rect"]
            cx = rect["x"] + rect["w"] / 2
            cy = rect["y"] + rect["h"] / 2
            before = shots_dir / "pointer-drag-before.jpg"
            after = shots_dir / "pointer-drag-after.jpg"
            page.screenshot(path=str(before), type="jpeg", quality=92, timeout=15000)
            page.mouse.move(cx, cy)
            page.mouse.down()
            for step in range(1, 7):
                page.mouse.move(cx - 20 * step, cy + 4 * step)
                page.wait_for_timeout(40)
            page.mouse.up()
            page.wait_for_timeout(450)
            page.screenshot(path=str(after), type="jpeg", quality=92, timeout=15000)
            pointer["drag"] = {
                "pixelDiff": diff_ratio(before, after),
                "screenshots": [before.name, after.name],
            }

            note_progress("pointer:drag_done")
            before_w = shots_dir / "pointer-wheel-before.jpg"
            after_w = shots_dir / "pointer-wheel-after.jpg"
            page.screenshot(path=str(before_w), type="jpeg", quality=92, timeout=15000)
            page.mouse.move(cx, cy)
            page.mouse.wheel(0, -420)
            page.wait_for_timeout(450)
            page.screenshot(path=str(after_w), type="jpeg", quality=92, timeout=15000)
            note_progress("pointer:wheel_done")
            pointer["wheel"] = {
                "pixelDiff": diff_ratio(before_w, after_w),
                "screenshots": [before_w.name, after_w.name],
            }
    except Exception as exc:  # noqa: BLE001
        pointer["error"] = str(exc)[:300]

    return {"clicks": results, "pointer": pointer}


def _pause_button_in(snapshot: dict) -> dict | None:
    buttons = [b for b in snapshot.get("buttons", []) if not b.get("disabled")]
    for pattern in (PAUSE_TRIGGER_NAME, PAUSE_NAME):
        found = next(
            (
                b for b in buttons
                if any(pattern.search(str(b.get(k) or "")) for k in ("name", "text", "ariaLabel", "title"))
            ),
            None,
        )
        if found is not None:
            return found
    return None


def _pause_label(page) -> str | None:
    try:
        candidate = _pause_button_in(page.evaluate(SNAPSHOT_JS))
    except Exception:
        return None
    return candidate["name"] if candidate else None


def _space_pause_hints(page) -> list[str]:
    try:
        return page.evaluate(
            r"""() => {
              const hints = [];
              const shortRe = /((?:space|空格).{0,16}(?:暂停|定格|pause|freeze)|(暂停|定格|pause|freeze).{0,16}(?:space|空格))/i;
              const tightRe = /(?:space|空格)\s*(?:键|key)?\s*(?:暂停|定格|pause|freeze)/i;
              const vis = (el) => {
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05;
              };
              for (const el of document.querySelectorAll('[aria-keyshortcuts]')) {
                if (!vis(el)) continue;
                const ks = el.getAttribute('aria-keyshortcuts') || '';
                if (/(^|\s)(space)(?=\s|$)/i.test(ks) || ks.includes(' ')) {
                  const label = (el.getAttribute('aria-label') || el.innerText || ks).replace(/\s+/g, ' ').trim();
                  hints.push(label.slice(0, 120));
                }
              }
              for (const el of document.querySelectorAll('kbd')) {
                if (!vis(el)) continue;
                const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
                if (!/^(space|空格)$/i.test(t)) continue;
                const p = el.parentElement;
                const txt = p ? (p.innerText || '').replace(/\s+/g, ' ').trim() : t;
                if (txt.length <= 180 && (shortRe.test(txt) || tightRe.test(txt))) hints.push(txt.slice(0, 140));
              }
              if (!hints.length) {
                for (const el of document.querySelectorAll('b, strong, span, div')) {
                  if (!vis(el)) continue;
                  const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
                  if (t.length >= 4 && t.length <= 120 && (tightRe.test(t) || shortRe.test(t))) {
                    if (el.children.length === 0 || tightRe.test(t)) hints.push(t.slice(0, 120));
                  }
                  if (hints.length >= 8) break;
                }
              }
              return [...new Set(hints)].slice(0, 6);
            }"""
        ) or []
    except Exception:
        return []


def _tag_pause_control(page, index: int) -> bool:
    try:
        return bool(page.evaluate(
            """(idx) => {
              const el = document.querySelector(`[data-delivery-probe-idx="${idx}"]`);
              if (!el) return false;
              el.setAttribute('data-delivery-probe-pause-control', '1');
              return true;
            }""",
            index,
        ))
    except Exception:
        return False


def _tagged_pause_state(page, use_control_tag: bool = True) -> dict:
    try:
        return page.evaluate(
            r"""(useTag) => {
              const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
              const el = useTag ? document.querySelector('[data-delivery-probe-pause-control="1"]') : null;
              const label = el ? norm(el.innerText || el.value || '') : '';
              let pausedBadge = false;
              for (const b of document.querySelectorAll('[role="status"], [class*="status" i], [class*="badge" i]')) {
                const r = b.getBoundingClientRect();
                if (r.width < 8 || r.height < 6) continue;
                const cs = getComputedStyle(b);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.1) continue;
                const t = norm(b.textContent || '');
                if (t.length <= 40 && /(已暂停|已冻结|^\s*pause[sd]?\s*$)/i.test(t)) { pausedBadge = true; break; }
              }
              return {
                label,
                name: el ? (el.getAttribute('aria-label') || label || el.getAttribute('title') || '') : '',
                pressed: el ? el.getAttribute('aria-pressed') : null,
                pausedBadge,
              };
            }""",
            use_control_tag,
        )
    except Exception:
        return {"label": "", "name": "", "pressed": None, "pausedBadge": False}


def _click_tagged_pause_control(page, fallback_index: int, fallback_name: str) -> str:
    try:
        loc = page.locator('[data-delivery-probe-pause-control="1"]').first
        if loc.count() > 0:
            loc.click(timeout=5000)
            return "playwright-click"
    except Exception:
        pass
    return robust_click(page, fallback_index, fallback_name)


def _press_space_for_pause(page) -> str:
    try:
        page.evaluate(
            "() => { const a = document.activeElement; if (a && a !== document.body && typeof a.blur === 'function') a.blur(); }"
        )
        page.keyboard.press("Space")
        return "keyboard-Space"
    except Exception as exc:  # noqa: BLE001
        return "failed: " + str(exc)[:200]


def _motion_sample(page, shots_dir: Path, prefix: str, gap_ms: int = 750) -> dict:
    # Full-resolution JPEG for internal motion pairs only: measured ~0.21-0.25s per 4K
    # frame vs ~2.5-2.8s for lossless PNG, with the same >8 channel-delta separation.
    # Reviewer evidence screenshots stay lossless PNG.
    a = shots_dir / f"{prefix}-1.jpg"
    b = shots_dir / f"{prefix}-2.jpg"
    try:
        page.screenshot(path=str(a), type="jpeg", quality=92, timeout=15000)
        page.wait_for_timeout(gap_ms)
        page.screenshot(path=str(b), type="jpeg", quality=92, timeout=15000)
        note_progress(f"pause_motion:{prefix}")
        return {
            "pixelDiff": diff_ratio(a, b),
            "motion": pixel_motion(a, b),
            "screenshots": [a.name, b.name],
        }
    except Exception as exc:  # noqa: BLE001
        return {"pixelDiff": None, "motion": None, "screenshots": [], "error": str(exc)[:200]}


def _median(values: list[float]) -> float | None:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def _run_pause_sequence(page, shots_dir: Path, trigger: str, candidate: dict | None,
                        shortcut_hints: list[str]) -> dict:
    root_name = "pause-keyboard" if trigger == "keyboard:Space" else "pause-control"
    fallback_index = candidate.get("index", 0) if candidate else 0
    fallback_name = candidate.get("name", "") if candidate else ""
    use_tag = candidate is not None
    if not use_tag:
        try:
            page.evaluate("() => document.querySelectorAll('[data-delivery-probe-pause-control]').forEach((el) => el.removeAttribute('data-delivery-probe-pause-control'))")
        except Exception:
            pass
    before_tag_state = _tagged_pause_state(page, use_tag)

    before_samples = [
        _motion_sample(page, shots_dir, f"{root_name}-before-0"),
        _motion_sample(page, shots_dir, f"{root_name}-before-2"),
    ]

    methods = []
    if candidate is not None:
        m = robust_click(page, candidate["index"], candidate["name"])
        methods.append(m)
    else:
        methods.append(_press_space_for_pause(page))
    note_progress("pause:first_triggered")
    page.wait_for_timeout(2200)
    note_progress("pause:first_wait_done")
    mid_state = _tagged_pause_state(page, use_tag)
    note_progress("pause:mid_state_read")

    during_samples = [
        _motion_sample(page, shots_dir, f"{root_name}-during-0"),
        _motion_sample(page, shots_dir, f"{root_name}-during-2"),
    ]

    if candidate is not None:
        methods.append(_click_tagged_pause_control(page, fallback_index, fallback_name))
    else:
        methods.append(_press_space_for_pause(page))
    note_progress("pause:second_triggered")
    page.wait_for_timeout(1200)
    note_progress("pause:second_wait_done")
    after_state = _tagged_pause_state(page, use_tag)
    note_progress("pause:after_state_read")

    after_samples = [
        _motion_sample(page, shots_dir, f"{root_name}-after-0"),
        _motion_sample(page, shots_dir, f"{root_name}-after-2"),
    ]

    label_fallback = "Space" if trigger == "keyboard:Space" else "control"
    before_name = before_tag_state.get("name") or before_tag_state.get("label") or ""
    mid_name = mid_state.get("name") or mid_state.get("label") or ""
    after_name = after_state.get("name") or after_state.get("label") or ""
    state_entries = []
    for state_name, label, samples in (
        ("before", before_name or label_fallback, before_samples),
        ("afterFirstClick", mid_name or label_fallback, during_samples),
        ("afterSecondClick", after_name or label_fallback, after_samples),
    ):
        pm = samples[0].get("motion") or {}
        state_entries.append({
            "state": state_name,
            "label": label,
            "pixelDiff": samples[0].get("pixelDiff"),
            "screenshots": samples[0].get("screenshots", []),
            "motion": pm,
            "samples": [
                {"pixelDiff": s.get("pixelDiff"), "motion": s.get("motion"), "screenshots": s.get("screenshots")}
                for s in samples
            ],
        })

    labels = [e["label"] for e in state_entries]

    def phase_medians(samples_group: list[dict]) -> tuple[float | None, float | None]:
        ms = [s["motion"] for s in samples_group if s.get("motion")]
        return (
            _median([m.get("meanAbsMaxChannel", 0) for m in ms]) if ms else None,
            _median([m.get("changedFractionGt8", 0) for m in ms]) if ms else None,
        )

    b_mean, b_f8 = phase_medians(before_samples)
    d_mean, d_f8 = phase_medians(during_samples)
    a_mean, a_f8 = phase_medians(after_samples)

    running_mean = min(v for v in (b_mean, a_mean) if v is not None) if (b_mean is not None and a_mean is not None) else None
    running_f8 = min(v for v in (b_f8, a_f8) if v is not None) if (b_f8 is not None and a_f8 is not None) else None
    ratio_mean = (d_mean / running_mean) if (d_mean is not None and running_mean and running_mean > 0) else None
    ratio_f8 = (d_f8 / running_f8) if (d_f8 is not None and running_f8 and running_f8 > 0) else None
    ratios = [r for r in (ratio_mean, ratio_f8) if r is not None]
    max_ratio = max(ratios) if ratios else None
    baseline_measurable = bool(
        running_mean is not None and running_mean >= 0.05
        and running_f8 is not None and running_f8 >= 0.0002
    )
    motion_reduced = bool(baseline_measurable and max_ratio is not None and max_ratio <= 0.3)
    resumed_ok = True
    if motion_reduced and d_mean is not None and a_mean is not None:
        resumed_ok = bool(
            (a_mean >= max(0.15, d_mean * 3.0))
            or (a_f8 is not None and d_f8 is not None and a_f8 >= max(0.0005, d_f8 * 3.0))
        )
    motion_collapsed = bool(motion_reduced and resumed_ok)
    pause_state_confirmed = bool(
        (before_name and mid_name and before_name != mid_name and RESUME_NAME.search(mid_name))
        or (mid_state.get("pressed") is not None and mid_state.get("pressed") != before_tag_state.get("pressed"))
        or (mid_state.get("pausedBadge") and not before_tag_state.get("pausedBadge"))
    )

    ratios_out = {
        "meanAbsRatioDuringToRunning": round(ratio_mean, 4) if ratio_mean is not None else None,
        "changedGt8RatioDuringToRunning": round(ratio_f8, 4) if ratio_f8 is not None else None,
        "maxRatio": round(max_ratio, 4) if max_ratio is not None else None,
        "beforeMeanAbs": b_mean, "duringMeanAbs": d_mean, "afterMeanAbs": a_mean,
        "beforeFracGt8": b_f8, "duringFracGt8": d_f8, "afterFracGt8": a_f8,
        "baselineMeasurable": baseline_measurable,
        "resumedToRunning": resumed_ok,
    }

    if motion_collapsed:
        status = "pass"
        reason = (
            f"{trigger} 暂停后全分辨率画面运动收敛（during/running 运动比={max_ratio:.3f}，"
            f"meanAbs={d_mean:.2f} vs 运行参考 {running_mean:.2f}），第二次触发后恢复"
        )
    elif motion_reduced and not resumed_ok:
        status = "unverified"
        reason = (
            f"{trigger} 后暂停/恢复闭环未确认：before/after meanAbs={b_mean}/{a_mean}，"
            f"during meanAbs={d_mean}（运行参考 {running_mean:.2f}）"
        )
    elif baseline_measurable and max_ratio is not None and max_ratio > 0.5 and pause_state_confirmed:
        status = "fail"
        reason = (
            f"暂停状态已由控件状态确认（labels={labels}），但暂停期间画面仍在运动："
            f"during/running 运动比={max_ratio:.2f}（meanAbs {d_mean:.2f} vs {running_mean:.2f}，"
            f"像素变化率>8={d_f8:.4f} vs {running_f8:.4f}）"
        )
    else:
        status = "unverified"
        mr = f"{max_ratio:.2f}" if max_ratio is not None else "n/a"
        reason = (
            f"{trigger} 后未确认画面冻结（运动比={mr}，during meanAbs={d_mean}、"
            f"运行参考 meanAbs={running_mean}，状态指示确认={pause_state_confirmed}）"
        )

    try:
        raf_after = raf_stats(page.evaluate("() => (window.__deliveryProbe ? window.__deliveryProbe.raf.slice() : [])"))
    except Exception:
        raf_after = {}
    return {
        "available": True,
        "trigger": trigger,
        "shortcutHints": shortcut_hints,
        "labels": labels,
        "clickMethods": methods,
        "states": state_entries,
        "motionRatios": ratios_out,
        "pauseStateConfirmed": pause_state_confirmed,
        "controlChangesMotion": motion_collapsed,
        "rafAfter": raf_after,
        "status": status,
        "reason": reason,
    }


def run_pause_resume(page, shots_dir: Path) -> dict:
    try:
        snapshot = page.evaluate(SNAPSHOT_JS)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "status": "unverified", "reason": "snapshot failed: " + str(exc)[:200]}
    candidate = _pause_button_in(snapshot)
    shortcut_hints = _space_pause_hints(page)
    if candidate is not None and _tag_pause_control(page, candidate["index"]):
        btn_res = _run_pause_sequence(page, shots_dir, "pause-button", candidate, shortcut_hints)
        if btn_res["status"] == "unverified" and shortcut_hints:
            key_res = _run_pause_sequence(page, shots_dir, "keyboard:Space", None, shortcut_hints)
            key_res["buttonAttempt"] = {
                "status": btn_res["status"], "reason": btn_res["reason"], "labels": btn_res["labels"],
            }
            return key_res
        return btn_res
    if shortcut_hints:
        return _run_pause_sequence(page, shots_dir, "keyboard:Space", None, shortcut_hints)
    return {
        "available": False,
        "status": "unverified",
        "reason": "no pause-labelled control or documented Space shortcut hint found",
    }


def load_only(browser, url: str, viewport: tuple[int, int], dpr: float, wait_ms: int,
              shot_path: Path | None = None, block_external: bool = False) -> dict:
    context, page, buffers, loadinfo = load_page(browser, url, viewport, dpr, timeout_ms=45000, block_external=block_external)
    try:
        tmp_poll = (
            shot_path.with_name("_mobile_paint_poll.png")
            if shot_path is not None
            else Path(tempfile.gettempdir()) / f"delivery-probe-mobile-paint-{os.getpid()}.png"
        )
        started = time.monotonic()
        paint = wait_for_canvas_paint(
            page, None, wait_ms, tmp_poll, viewport,
            nav_started_mono=loadinfo.get("navStartedMono"),
        )
        page.wait_for_timeout(500)
        note_progress("mobile:wait_done")
        shot = None
        if shot_path is not None:
            try:
                page.screenshot(path=str(shot_path), timeout=20000)
                shot = shot_path.name
            except Exception:
                shot = None
        note_progress("mobile:shot_done")
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception as exc:  # noqa: BLE001
            snapshot = {"error": str(exc)[:300]}
        note_progress("mobile:snapshot_done")
        return {
            "url": url,
            "gotoWallMs": loadinfo["gotoWallMs"],
            "navError": loadinfo["navError"],
            "readiness": {
                "strategy": "bounded paint detection (center stddev>2.5 twice, skipping loading overlay) + 500ms settle",
                "budgetMs": wait_ms,
                "paintDetected": paint["detected"],
                "waitedMs": round((time.monotonic() - started) * 1000),
                "stableCanvasPaintFromNavMs": paint.get("stableCanvasPaintMs"),
                "loaderSkips": paint.get("loaderSkips"),
            },
            "runtime": compress_runtime(buffers),
            "snapshot": compress_snapshot(snapshot),
            "screenshots": [shot] if shot else [],
        }
    finally:
        context.close()
        note_progress("mobile:context_closed")


def compress_runtime(buffers: dict) -> dict:
    bad = [r for r in buffers["responses"] if r["status"] >= 400]
    errors = [m for m in buffers["console"] if m["type"] == "error"]
    resource_errors = [m for m in errors if RESOURCE_LOAD_CONSOLE.search(m["text"])]
    app_errors = [m for m in errors if not RESOURCE_LOAD_CONSOLE.search(m["text"])]
    return {
        "pageErrors": buffers["pageErrors"],
        "consoleErrors": app_errors[:30],
        "consoleResourceErrors": resource_errors[:30],
        "requestFailures": buffers["requestFailed"][:60],
        "badResponses": bad[:60],
        "dialogs": buffers["dialogs"],
    }


def compress_snapshot(snapshot: dict) -> dict:
    if not isinstance(snapshot, dict) or "viewport" not in snapshot:
        return snapshot if isinstance(snapshot, dict) else {"error": "snapshot unavailable"}
    return {
        "url": snapshot.get("url"),
        "title": snapshot.get("title"),
        "viewport": snapshot.get("viewport"),
        "scroll": snapshot.get("scroll"),
        "bodyTextChars": snapshot.get("bodyTextChars"),
        "canvases": snapshot.get("canvases"),
        "images": [
            {
                "srcAttr": i.get("srcAttr"),
                "complete": i.get("complete"),
                "naturalWidth": i.get("naturalWidth"),
                "naturalHeight": i.get("naturalHeight"),
                "visible": i.get("visible"),
            }
            for i in snapshot.get("images", [])
        ],
        "buttons": len(snapshot.get("buttons", [])),
        "dialogs": snapshot.get("dialogs"),
        "loading": snapshot.get("loading"),
        "errorUi": snapshot.get("errorUi"),
        "overflow": snapshot.get("overflow"),
        "hud": snapshot.get("hud"),
        "probe": snapshot.get("probe"),
    }


def run_subpath(browser, sub_srv: dict, entry_rel: str, viewport: tuple[int, int], shots_dir: Path,
                block_external: bool = False) -> dict:
    url = sub_srv["base"] + sub_srv["prefix"] + entry_rel
    context, page, buffers, loadinfo = load_page(browser, url, viewport, 1.0, timeout_ms=45000, block_external=block_external)
    try:
        page.wait_for_timeout(2500)
        note_progress("subpath:wait_done")
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception as exc:  # noqa: BLE001
            snapshot = {"error": str(exc)[:300]}
        note_progress("subpath:snapshot_done")
        shot = shots_dir / "deployment-subpath.png"
        try:
            page.screenshot(path=str(shot), timeout=15000)
        except Exception:
            shot = None
        note_progress("subpath:shot_done")
        broken = [
            img for img in snapshot.get("images", [])
            if img.get("srcAttr") and img.get("naturalWidth", 0) == 0
        ] if isinstance(snapshot, dict) else []
        runtime = compress_runtime(buffers)
        runtime["badResponses"] = merge_server_bad(
            runtime.get("badResponses", []), sub_srv["requests"],
        )[:120]
        return {
            "url": url,
            "prefix": sub_srv["prefix"],
            "gotoWallMs": loadinfo["gotoWallMs"],
            "navError": loadinfo["navError"],
            "runtime": runtime,
            "brokenImages": broken,
            "snapshot": compress_snapshot(snapshot),
            "screenshots": [shot.name] if shot else [],
            "requestLog": sub_srv["requests"][-120:],
        }
    finally:
        context.close()
        note_progress("subpath:context_closed")


def run_evidence_state(browser, base: str, entry_rel: str, query: str,
                       viewport: tuple[int, int], shots_dir: Path,
                       default_shot: Path | None, default_snapshot: dict,
                       block_external: bool = False) -> dict:
    separator = "&" if "?" in entry_rel else "?"
    url = base + "/" + entry_rel + separator + query.lstrip("?")
    note_progress("evidence_state:start")
    context, page, buffers, loadinfo = load_page(browser, url, viewport, 1.0, timeout_ms=60000, block_external=block_external)
    try:
        page.wait_for_timeout(2500)
        note_progress("evidence_state:wait_done")
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception as exc:  # noqa: BLE001
            snapshot = {"error": str(exc)[:300]}
        note_progress("evidence_state:snapshot_done")
        shot = shots_dir / "evidence-state.png"
        try:
            page.screenshot(path=str(shot), timeout=20000)
        except Exception:
            shot = None
        note_progress("evidence_state:shot_done")
        diff = diff_ratio(default_shot, shot) if default_shot and default_shot.exists() and shot else None
        note_progress("evidence_state:diff_done")
        default_canvas = (default_snapshot.get("canvases") or [{}])[0]
        evidence_canvas = (snapshot.get("canvases") or [{}])[0] if isinstance(snapshot, dict) else {}
        return {
            "query": query,
            "url": url,
            "gotoWallMs": loadinfo["gotoWallMs"],
            "navError": loadinfo["navError"],
            "pixelDiffFromDefault": diff,
            "canvasDefault": {
                "attr": [default_canvas.get("attrWidth"), default_canvas.get("attrHeight")],
                "css": [default_canvas.get("cssWidth"), default_canvas.get("cssHeight")],
                "drawingBuffer": (default_canvas.get("gl") or {}).get("drawingBufferWidth"),
            },
            "canvasEvidence": {
                "attr": [evidence_canvas.get("attrWidth"), evidence_canvas.get("attrHeight")],
                "css": [evidence_canvas.get("cssWidth"), evidence_canvas.get("cssHeight")],
                "drawingBuffer": (evidence_canvas.get("gl") or {}).get("drawingBufferWidth"),
            },
            "hudDefault": [h.get("text") for h in default_snapshot.get("hud", [])],
            "hudEvidence": [h.get("text") for h in (snapshot.get("hud", []) if isinstance(snapshot, dict) else [])],
            "runtime": compress_runtime(buffers),
            "screenshots": [shot.name] if shot else [],
        }
    finally:
        context.close()
        note_progress("evidence_state:context_closed")


VIEWPORT_GEOM_JS = r"""
() => ({
  w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio,
  canvases: [...document.querySelectorAll('canvas')].filter((c) => {
    const r = c.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(c).display !== 'none';
  }).map((c) => {
    const r = c.getBoundingClientRect();
    return [Math.round(r.width * 10) / 10, Math.round(r.height * 10) / 10, c.width, c.height];
  }),
})
"""


def _wait_viewport_settled(page, target_w: int, target_h: int, timeout_ms: int) -> dict:
    started = time.monotonic()
    prev_css_sig = None
    first_backings = None
    backing_changed = False
    stable_polls = 0
    last_g: dict = {}
    while (time.monotonic() - started) * 1000 < timeout_ms:
        note_progress("viewport_settle_poll")
        try:
            g = page.evaluate(VIEWPORT_GEOM_JS)
            last_g = g
            canvases = g.get("canvases", [])
            css_sig = (g.get("w"), g.get("h"), tuple((row[0], row[1]) for row in canvases))
            backings = tuple((row[2], row[3]) for row in canvases)
            if first_backings is None:
                first_backings = backings
            elif backings != first_backings:
                backing_changed = True
            if g.get("w") == target_w and g.get("h") == target_h and css_sig == prev_css_sig:
                stable_polls += 1
            else:
                stable_polls = 0
            if (time.monotonic() - started) * 1000 >= 1200 and stable_polls >= 1:
                break
            prev_css_sig = css_sig
        except Exception:
            prev_css_sig = None
        page.wait_for_timeout(300)
    return {
        "settledMs": round((time.monotonic() - started) * 1000),
        "stable": stable_polls >= 1,
        "backingChangedDuringSettle": backing_changed,
        "viewportGeometry": last_g,
    }


def _cycle_stage_summary(snapshot: dict, settle: dict, shot_path: Path | None) -> dict:
    vp = snapshot.get("viewport") or {}
    scroll = snapshot.get("scroll") or {}
    overflow = snapshot.get("overflow") or {}
    shot_name = None
    if shot_path is not None and shot_path.is_file():
        shot_name = shot_path.name
    return {
        "viewport": vp,
        "canvasRows": _cycle_canvas_rows(snapshot),
        "horizontalOverflow": scroll.get("horizontalOverflow"),
        "offenderCount": overflow.get("count") or 0,
        "topOffenders": (overflow.get("top") or [])[:3],
        "settle": settle,
        "screenshot": shot_name,
        "snapshot": compress_snapshot(snapshot),
    }


def evaluate_viewport_cycle(vc: dict) -> dict:
    if not isinstance(vc, dict) or vc.get("error"):
        return {
            "status": "unverified",
            "reason": str((vc.get("error") if isinstance(vc, dict) else None) or "no viewport cycle evidence"),
        }
    before, narrow, restored = vc.get("before"), vc.get("narrow"), vc.get("restored")
    if not all(isinstance(x, dict) and x.get("viewport") for x in (before, narrow, restored)):
        return {"status": "unverified", "reason": "incomplete viewport cycle stages"}

    base_w, base_h = (vc.get("baseViewport") or [1440, 900])[:2]
    narrow_w, narrow_h = (vc.get("narrowViewport") or [390, 844])[:2]
    n_vp = narrow["viewport"]
    r_vp = restored["viewport"]
    narrow_vp_ok = n_vp.get("width") == narrow_w and n_vp.get("height") == narrow_h
    restored_vp_ok = r_vp.get("width") == base_w and r_vp.get("height") == base_h

    b_rows, n_rows, r_rows = before.get("canvasRows", []), narrow.get("canvasRows", []), restored.get("canvasRows", [])
    css_restored = True
    aspect_narrow_ok = True
    aspect_restored_ok = True
    for idx, br in enumerate(b_rows):
        rr = r_rows[idx] if idx < len(r_rows) else None
        if rr is None:
            css_restored = False
            continue
        for axis in (0, 1):
            bw = br["css"][axis]
            tol = max(2.0, 0.03 * float(bw or 0))
            if abs(float(rr["css"][axis]) - float(bw or 0)) > tol or float(rr["buffer"][axis] or 0) <= 0:
                css_restored = False
    for nr in n_rows:
        if nr.get("aspectRelDiff") is None or nr["aspectRelDiff"] > 0.05:
            aspect_narrow_ok = False
    for rr in r_rows:
        if rr.get("aspectRelDiff") is None or rr["aspectRelDiff"] > 0.05:
            aspect_restored_ok = False

    narrow_overflow_free = not narrow.get("horizontalOverflow") and not (narrow.get("offenderCount") or 0)
    restored_overflow_free = not restored.get("horizontalOverflow") and not (restored.get("offenderCount") or 0)
    ok = all([
        narrow_vp_ok, restored_vp_ok, css_restored,
        aspect_narrow_ok, aspect_restored_ok,
        narrow_overflow_free, restored_overflow_free,
    ])

    def fmt_row(rows: list[dict]) -> str:
        if not rows:
            return "no-canvas"
        r = rows[0]
        return f"css={r['css']} buf={r['buffer']} aspectDiff={r['aspectRelDiff']} scale={r['scaleRelativeDpr']}"

    reason = (
        f"同页 {base_w}x{base_h}→{narrow_w}x{narrow_h}→{base_w}x{base_h}："
        f"视口恢复={restored_vp_ok}, canvas CSS 恢复={css_restored}, "
        f"窄屏比例/溢出OK={aspect_narrow_ok and narrow_overflow_free}, "
        f"恢复比例/溢出OK={aspect_restored_ok and restored_overflow_free}; "
        f"窄屏[{fmt_row(n_rows)}] 恢复[{fmt_row(r_rows)}]"
    )
    return {
        "status": "pass" if ok else "fail",
        "reason": reason,
        "narrowVpOk": narrow_vp_ok,
        "restoredVpOk": restored_vp_ok,
        "cssRestored": css_restored,
        "aspectNarrowOk": aspect_narrow_ok,
        "aspectRestoredOk": aspect_restored_ok,
        "narrowOverflowFree": narrow_overflow_free,
        "restoredOverflowFree": restored_overflow_free,
    }


def run_viewport_cycle(page, base_viewport: tuple[int, int], narrow_viewport: tuple[int, int],
                       shots_dir: Path) -> dict:
    try:
        before_snap = page.evaluate(SNAPSHOT_JS)
        before_settle = {"settledMs": 0, "stable": True}
        narrow_shot = shots_dir / f"viewport-narrow-{narrow_viewport[0]}x{narrow_viewport[1]}.png"
        restored_shot = shots_dir / "viewport-restored.png"

        page.set_viewport_size({"width": narrow_viewport[0], "height": narrow_viewport[1]})
        narrow_settle = _wait_viewport_settled(
            page, narrow_viewport[0], narrow_viewport[1], 6000,
        )
        page.wait_for_timeout(500)
        narrow_snap = page.evaluate(SNAPSHOT_JS)
        try:
            page.screenshot(path=str(narrow_shot), timeout=15000)
        except Exception:
            narrow_shot = None  # type: ignore[assignment]

        page.set_viewport_size({"width": base_viewport[0], "height": base_viewport[1]})
        restored_settle = _wait_viewport_settled(
            page, base_viewport[0], base_viewport[1], 7000,
        )
        page.wait_for_timeout(500)
        restored_snap = page.evaluate(SNAPSHOT_JS)
        try:
            page.screenshot(path=str(restored_shot), timeout=15000)
        except Exception:
            restored_shot = None  # type: ignore[assignment]

        return {
            "baseViewport": list(base_viewport),
            "narrowViewport": list(narrow_viewport),
            "before": _cycle_stage_summary(before_snap, before_settle, None),
            "narrow": _cycle_stage_summary(narrow_snap, narrow_settle, narrow_shot),
            "restored": _cycle_stage_summary(restored_snap, restored_settle, restored_shot),
        }
    except Exception as exc:  # noqa: BLE001
        try:
            page.set_viewport_size({"width": base_viewport[0], "height": base_viewport[1]})
        except Exception:
            pass
        return {"error": str(exc)[:300], "baseViewport": list(base_viewport), "narrowViewport": list(narrow_viewport)}


def run_file_offline(browser, file_url: str, viewport: tuple[int, int], shot_path: Path,
                     ready_budget_ms: int) -> dict:
    context = browser.new_context(
        viewport={"width": viewport[0], "height": viewport[1]},
        device_scale_factor=1.0,
        ignore_https_errors=True,
    )
    external_attempts: list[str] = []
    try:
        context.set_offline(True)
        context.add_init_script(RAF_INIT)
        page = context.new_page()
        page.set_default_timeout(10000)
        buffers = new_buffers()
        attach_listeners(page, buffers)

        def on_request(req):
            if (req.url or "").startswith(("http://", "https://")) and len(external_attempts) < 60:
                external_attempts.append(req.url)

        page.on("request", on_request)
        note_progress("file_offline:context_ready")
        started = time.monotonic()
        nav_error = None
        note_progress("file_offline:goto_start")
        try:
            page.goto(file_url, wait_until="load", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            nav_error = str(exc)[:500]
        note_progress("file_offline:goto_done")
        nav_started = started

        tmp_poll = shot_path.with_name("_file_offline_poll.png")
        box = (int(viewport[0] * 0.25), int(viewport[1] * 0.25), int(viewport[0] * 0.75), int(viewport[1] * 0.75))
        budget_ms = max(3000, int(ready_budget_ms))
        consecutive = 0
        paint_detected = False
        first_paint_nav_ms = None
        stable_paint_nav_ms = None
        last_std = None
        early_exit = None

        while (time.monotonic() - started) * 1000 < budget_ms:
            note_progress("file_offline_poll")
            elapsed_ms = (time.monotonic() - started) * 1000
            failed_local_now = [
                r for r in buffers["requestFailed"]
                if str(r.get("url", "")).startswith("file:")
                and r.get("resourceType") in CRITICAL_RESOURCE_TYPES
            ]
            if failed_local_now and elapsed_ms >= 3500 and not paint_detected:
                early_exit = "critical local file:// script/style/font request failed"
                break
            try:
                overlay = page.evaluate(LOADING_OVERLAY_JS)
            except Exception:
                overlay = False
            note_progress("file_offline:overlay_checked")
            if not overlay:
                try:
                    page.screenshot(path=str(tmp_poll), clip={
                        "x": box[0], "y": box[1], "width": box[2] - box[0], "height": box[3] - box[1],
                    }, timeout=10000)
                    with Image.open(tmp_poll) as im:
                        std = ImageStat.Stat(im.convert("L")).stddev[0]
                    last_std = round(std, 3)
                    note_progress("file_offline:shot_measured")
                    if std > 2.5:
                        now_nav = _page_nav_now_ms(page, nav_started)
                        note_progress("file_offline:nav_clock_done")
                        if first_paint_nav_ms is None:
                            first_paint_nav_ms = now_nav
                        consecutive += 1
                        if consecutive >= 2:
                            stable_paint_nav_ms = now_nav
                            paint_detected = True
                            page.wait_for_timeout(400)
                            note_progress("file_offline:paint_settled")
                            break
                    else:
                        consecutive = 0
                except Exception:
                    consecutive = 0
            note_progress("file_offline:before_sleep")
            time.sleep(0.5)
            note_progress("file_offline:after_sleep")

        note_progress("file_offline:loop_done")
        waited_ms = round((time.monotonic() - started) * 1000)
        shot_name = None
        analysis = {"stdLuma": 0.0, "canvases": []}
        if shot_path is not None:
            try:
                page.screenshot(path=str(shot_path), timeout=20000)
                shot_name = shot_path.name
            except Exception:
                shot_name = None
        note_progress("file_offline:full_shot_done")
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception as exc:  # noqa: BLE001
            snapshot = {"error": str(exc)[:200], "canvases": [], "images": [], "loading": {}}
        note_progress("file_offline:final_snapshot_done")
        if shot_name:
            try:
                analysis = analyze_screenshot(shot_path, snapshot)
            except Exception:
                pass
        note_progress("file_offline:analysis_done")

        failed_local = [
            r for r in buffers["requestFailed"]
            if str(r.get("url", "")).startswith("file:")
        ]
        critical_failed_local = [
            r for r in failed_local
            if r.get("resourceType") in CRITICAL_RESOURCE_TYPES
            or bool(SCRIPT_EXT.search(urlsplit(str(r.get("url", ""))).path))
        ]
        cors_errors = [
            m["text"][:300] for m in buffers["console"]
            if m.get("type") == "error" and re.search(r"CORS|ERR_FILE_NOT_FOUND|Failed to load module script", m.get("text", ""), re.I)
        ][:10]
        canvas_visible = any(c.get("visible") for c in snapshot.get("canvases", []))
        loading_overlay = bool((snapshot.get("loading") or {}).get("overlayVisible"))
        std_luma = analysis.get("stdLuma") or 0
        has_critical_failure = bool(critical_failed_local or cors_errors)
        content_ok = bool(
            nav_error is None
            and not has_critical_failure
            and (
                paint_detected
                or (canvas_visible and not loading_overlay and std_luma > 0.005)
                or (snapshot.get("bodyTextChars", 0) > 80 and not loading_overlay)
            )
        )
        canvas_aspect = evaluate_render_buffer(
            _first_visible_canvas_sample(snapshot.get("canvases", []), [h.get("text") for h in snapshot.get("hud", [])], "file")
        )
        return {
            "url": file_url,
            "strictOffline": True,
            "navError": nav_error,
            "waitedMs": waited_ms,
            "earlyExit": early_exit,
            "contentOk": content_ok,
            "paint": {
                "detected": paint_detected,
                "timeOrigin": "navigation",
                "firstCanvasPaintMs": first_paint_nav_ms,
                "stableCanvasPaintMs": stable_paint_nav_ms,
                "centerStdDev": last_std,
            },
            "externalRequestAttempts": external_attempts,
            "failedLocalRequests": failed_local[:30],
            "criticalLocalFailures": critical_failed_local[:20],
            "corsOrFileErrors": cors_errors,
            "canvasAspectStatus": canvas_aspect.get("status"),
            "runtime": compress_runtime(buffers),
            "screenshotAnalysis": analysis,
            "snapshot": compress_snapshot(snapshot),
            "screenshot": shot_name,
            "screenshots": [shot_name] if shot_name else [],
        }
    finally:
        context.close()
        note_progress("file_offline:context_closed")


# ---------------------------------------------------------------- checks

def _norm_hud_text(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def parse_hud_fps(texts: list[str]) -> float | None:
    cleaned = [_norm_hud_text(t) for t in (texts or []) if _norm_hud_text(t)]
    candidates = list(cleaned)
    for i in range(len(cleaned) - 1):
        a, b = cleaned[i], cleaned[i + 1]
        if re.fullmatch(r"\d+(?:\.\d+)?", a) or re.fullmatch(r"(?:fps|frames?\s*/\s*s)", b, re.I):
            candidates.append(f"{a} {b}")
        if re.fullmatch(r"(?:fps|frames?\s*/\s*s)", a, re.I) or re.fullmatch(r"\d+(?:\.\d+)?", b):
            candidates.append(f"{a} {b}")

    number_first = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:fps\b|frames?\s*/\s*s\b)", re.I)
    for text in candidates:
        matches = number_first.findall(text)
        if matches:
            return float(matches[-1])
    unit_first = re.compile(r"(?:\bfps\b|frames?\s*/\s*s)\s*[:：=]?\s*(\d+(?:\.\d+)?)(?!\s*[×x\d.])", re.I)
    for text in candidates:
        matches = unit_first.findall(text)
        if matches:
            return float(matches[-1])
    return None


def parse_hud_ms(texts: list[str]) -> float | None:
    values = []
    for text in texts:
        m = re.search(r"(\d+(?:\.\d+)?)\s*ms\s*/\s*(?:帧|frame)", _norm_hud_text(text), re.I)
        if m:
            values.append(float(m.group(1)))
    return values[-1] if values else None


def _normalize_buffer_sample(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    if "css" in item:
        css = item.get("css") or []
        buf = item.get("buffer") or item.get("attr")
        dpr = item.get("dpr") or 1.0
        hud_texts = item.get("hudTexts") or []
        label = str(item.get("label") or "")
    else:
        css = [item.get("cssWidth"), item.get("cssHeight")]
        gl = item.get("gl") or {}
        buf = [gl.get("drawingBufferWidth"), gl.get("drawingBufferHeight")]
        if not buf[0] or not buf[1]:
            buf = [item.get("attrWidth"), item.get("attrHeight")]
        dpr = item.get("devicePixelRatio") or item.get("dpr") or 1.0
        hud_texts = item.get("hudTexts") or []
        label = str(item.get("label") or "")
    try:
        cw, ch = float(css[0]), float(css[1])
        bw, bh = float(buf[0]), float(buf[1])
        dpr_v = float(dpr)
    except (TypeError, ValueError, IndexError):
        return None
    if min(cw, ch, bw, bh) <= 0 or dpr_v <= 0:
        return None
    scale_x = bw / (cw * dpr_v)
    scale_y = bh / (ch * dpr_v)
    aspect_rel = abs((bw / bh) - (cw / ch)) / (cw / ch)
    return {
        "label": label,
        "css": [cw, ch],
        "dpr": dpr_v,
        "buffer": [bw, bh],
        "hudTexts": hud_texts,
        "scaleX": scale_x,
        "scaleY": scale_y,
        "aspectRelDiff": aspect_rel,
    }


def _hud_render_buffer_claim(hud_texts: list[str]) -> list[int] | None:
    for raw in hud_texts or []:
        norm = _norm_hud_text(raw)
        if not re.search(r"render\s*buffer|drawingbuffer|渲染缓冲|渲染分辨率", norm, re.I):
            continue
        m = re.search(r"(\d{2,5})\s*[×xX]\s*(\d{2,5})", norm)
        if m:
            return [int(m.group(1)), int(m.group(2))]
    return None


def evaluate_render_buffer(samples: list[dict]) -> dict:
    entries = [e for e in (_normalize_buffer_sample(s) for s in (samples or [])) if e is not None]
    if not entries:
        return {
            "status": "unverified", "kind": "no-samples", "sampleCount": 0,
            "scaleX": None, "scaleY": None, "minScale": None, "maxScale": None,
            "maxAspectRelDiff": None, "claimMismatch": False, "hudClaim": None,
            "reason": "no valid visible canvas buffer samples",
        }
    anisotropic = [e for e in entries if e["aspectRelDiff"] > 0.05]
    claim_mismatches = []
    claim_checked = 0
    first_claim = None
    for e in entries:
        claim = _hud_render_buffer_claim(e["hudTexts"])
        if claim is not None:
            claim_checked += 1
            if first_claim is None:
                first_claim = claim
            if abs(claim[0] - e["buffer"][0]) > 2 or abs(claim[1] - e["buffer"][1]) > 2:
                claim_mismatches.append((e, claim))

    scales = [min(e["scaleX"], e["scaleY"]) for e in entries] + [e["scaleX"] for e in entries] + [e["scaleY"] for e in entries]
    min_scale = round(min(scales), 3)
    max_scale = round(max(scales), 3)
    first = entries[0]
    aspect_max = round(max(e["aspectRelDiff"] for e in entries), 4)
    # HUD text labels commonly refresh on a 1s timer while dynScale can step faster.
    # One isolated transition snapshot lagging by one HUD tick is recorded as lag,
    # not false reporting; half-or-more of claimed samples disagreeing is a false claim.
    claim_bad = bool(claim_checked and len(claim_mismatches) * 2 >= claim_checked)
    transient_lag_count = len(claim_mismatches) if not claim_bad else 0

    if anisotropic:
        worst = max(anisotropic, key=lambda e: e["aspectRelDiff"])
        kind = "aspect-mismatch"
        status = "fail"
        reason = (
            f"canvas buffer {worst['buffer'][0]:.0f}x{worst['buffer'][1]:.0f} 与 CSS "
            f"{worst['css'][0]:.0f}x{worst['css'][1]:.0f} 宽高比不一致（aspectRelDiff={worst['aspectRelDiff']:.3f}, "
            f"scale={worst['scaleX']:.2f}x{worst['scaleY']:.2f}），存在拉伸畸变"
        )
    elif claim_bad:
        e, claim = claim_mismatches[0]
        kind = "claim-mismatch"
        status = "fail"
        reason = (
            f"HUD 自报渲染缓冲在 {len(claim_mismatches)}/{claim_checked} 个带声明采样中与实测不一致"
            f"（例：自报 {claim[0]}x{claim[1]} vs 实际 drawingBuffer {e['buffer'][0]:.0f}x{e['buffer'][1]:.0f}）"
        )
    else:
        kind = "native-scale" if 0.97 <= min_scale and max_scale <= 1.03 else "uniform-scale"
        status = "pass"
        reason = (
            f"渲染缓冲与 CSS 宽高比一致（maxAspectRelDiff={aspect_max:.4f}），"
            f"相对物理像素的缩放比范围={min_scale}..{max_scale}（动态降分辨率/超采样策略本身不判失败）"
        )
        if transient_lag_count:
            reason += f"；HUD 缓冲标签有 {transient_lag_count} 处过渡期节拍滞后（{claim_checked - transient_lag_count}/{claim_checked} 采样一致），已记录未判虚报"

    return {
        "status": status,
        "kind": kind,
        "sampleCount": len(entries),
        "scaleX": round(first["scaleX"], 3),
        "scaleY": round(first["scaleY"], 3),
        "minScale": min_scale,
        "maxScale": max_scale,
        "maxAspectRelDiff": aspect_max,
        "claimMismatch": claim_bad,
        "claimChecked": claim_checked,
        "claimMismatchCount": len(claim_mismatches),
        "transientClaimMismatchCount": transient_lag_count,
        "hudClaim": first_claim,
        "reason": reason,
    }


def _first_visible_canvas_sample(canvas_list: list[dict], hud_texts: list[str], label: str) -> list[dict]:
    for c in canvas_list or []:
        if not c.get("visible", True):
            continue
        sample = dict(c)
        sample["hudTexts"] = hud_texts
        sample["label"] = label
        return [sample]
    return []


def _cycle_canvas_rows(snapshot: dict) -> list[dict]:
    rows = []
    for c in snapshot.get("canvases", []) or []:
        if not c.get("visible"):
            continue
        gl = c.get("gl") or {}
        bw = gl.get("drawingBufferWidth") or c.get("attrWidth")
        bh = gl.get("drawingBufferHeight") or c.get("attrHeight")
        cw, ch = c.get("cssWidth") or 0, c.get("cssHeight") or 0
        buf_aspect = (bw / bh) if bw and bh else None
        css_aspect = (cw / ch) if cw and ch else None
        aspect_diff = abs(buf_aspect - css_aspect) / css_aspect if (buf_aspect and css_aspect) else None
        rows.append({
            "id": c.get("id") or "",
            "css": [cw, ch],
            "buffer": [bw, bh],
            "aspectRelDiff": round(aspect_diff, 4) if aspect_diff is not None else None,
            "scaleRelativeDpr": [
                round(bw / (cw * (c.get("devicePixelRatio") or 1)), 3) if bw and cw else None,
                round(bh / (ch * (c.get("devicePixelRatio") or 1)), 3) if bh and ch else None,
            ],
        })
    return rows


def make_check(check_id: str, label: str, status: str, severity: str, summary: str, evidence=None) -> dict:
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "severity": severity,
        "summary": summary,
        "evidence": evidence,
    }


def build_checks(result: dict) -> list[dict]:
    checks: list[dict] = []
    refs = result["packageRefs"]
    runtime = result["runtime"]
    snapshot = result["defaultState"]["snapshot"]
    service = result["service"]

    entry_responses = [r for r in result["http"]["responses"] if r["url"].split("?")[0] == service["entryUrl"].split("?")[0]]
    entry_status = entry_responses[-1]["status"] if entry_responses else None
    nav_ok = result["coldStart"]["navError"] is None and entry_status is not None and 200 <= entry_status < 400
    checks.append(make_check(
        "entry_navigated", "入口页面可加载", "pass" if nav_ok else "fail", "blocker",
        f"entry status={entry_status}, navError={result['coldStart']['navError']}",
        {"entryUrl": service["entryUrl"], "entryStatus": entry_status},
    ))

    checks.append(make_check(
        "package_refs", "包内引用资源完整", "pass" if not refs["missing"] else "fail",
        "blocker" if any(ref_severity(r["kind"]) == "blocker" for r in refs["missing"]) else "major",
        f"{refs['counts']['missing']} missing local reference(s) of {refs['counts']['total']}",
        {"missing": refs["missing"][:30], "counts": refs["counts"]},
    ))

    page_errors = runtime["pageErrors"]
    checks.append(make_check(
        "page_errors", "无未捕获页面异常", "pass" if not page_errors else "fail", "blocker",
        f"{len(page_errors)} page error(s)",
        page_errors[:10],
    ))

    console_errors = runtime["consoleErrors"]
    checks.append(make_check(
        "console_errors", "无 console error", "pass" if not console_errors else "fail", "major",
        f"{len(console_errors)} console error(s)",
        console_errors[:10],
    ))

    critical_bad = [
        r for r in result["http"]["badResponses"]
        if r["resourceType"] in CRITICAL_RESOURCE_TYPES
    ]
    noncritical_bad = [r for r in result["http"]["badResponses"] if r not in critical_bad]
    failed_critical = [
        r for r in result["http"]["requestFailures"]
        if r["resourceType"] in CRITICAL_RESOURCE_TYPES
    ]
    checks.append(make_check(
        "http_critical_assets", "关键脚本/样式/字体请求成功",
        "pass" if not critical_bad and not failed_critical else "fail", "blocker",
        f"{len(critical_bad)} bad critical response(s), {len(failed_critical)} failed critical request(s)",
        {"bad": critical_bad[:20], "failed": failed_critical[:20]},
    ))

    images = snapshot.get("images", [])
    broken_images = [
        img for img in images
        if img.get("srcAttr") and (not img.get("complete") or img.get("naturalWidth", 0) == 0)
    ]
    if not nav_ok:
        checks.append(make_check(
            "image_decode", "全部 <img> 解码成功（complete 且 naturalWidth>0）",
            "unverified", "major",
            f"entry navigation failed (navError={result['coldStart']['navError']}); image decode not evaluated on error page",
            {"navError": result["coldStart"]["navError"], "entryStatus": entry_status},
        ))
    else:
        checks.append(make_check(
            "image_decode", "全部 <img> 解码成功（complete 且 naturalWidth>0）",
            "pass" if not broken_images else "fail", "major",
            f"{len(broken_images)} broken image(s) of {len(images)}",
            broken_images[:20],
        ))

    default_loading = snapshot.get("loading") or {}
    end_state = result.get("endState") or {}
    end_snap = end_state.get("snapshot") or snapshot
    end_loading = end_snap.get("loading") or {}
    default_error = snapshot.get("errorUi") or {}
    end_error = end_snap.get("errorUi") or {}
    has_visible_error = bool(default_error.get("visible") or end_error.get("visible"))
    cold = result.get("coldStart") or {}
    paint = cold.get("canvasPaint") or {}
    budget_ms = cold.get("timeoutMs")
    first_paint_ms = paint.get("firstCanvasPaintMs")
    paint_ms = first_paint_ms if isinstance(first_paint_ms, (int, float)) else paint.get("elapsedMs")
    paint_detected = first_paint_ms is not None
    stable_paint_detected = bool(paint.get("detected"))
    loader_skips = paint.get("loaderSkips")

    canvas_visible = any(c.get("visible") for c in snapshot.get("canvases", []))
    overlay_covering = bool(default_loading.get("overlayVisible"))
    plain_visible = not overlay_covering and (canvas_visible or (
        snapshot.get("bodyTextChars", 0) > 20 and result["defaultState"]["screenshotAnalysis"]["stdLuma"] > 0.01
    ))
    visible_content = plain_visible or has_visible_error
    checks.append(make_check(
        "visible_content", "默认状态有可见内容（加载遮罩不算）", "pass" if visible_content else "fail", "blocker",
        f"visibleCanvas={canvas_visible}, loaderOverlay={overlay_covering}, bodyTextChars={snapshot.get('bodyTextChars')}, progress={default_loading.get('progressPercent')}, errorBannerVisible={has_visible_error}",
        {"canvases": snapshot.get("canvases", [])[:4], "loading": default_loading, "errorUi": default_error},
    ))

    std_luma = result["defaultState"]["screenshotAnalysis"].get("stdLuma") or 0
    max_phase_diff = max(((p.get("maxPixelDiff") or 0.0) for p in result.get("phases", [])), default=0.0)
    has_other_frame_signal = (
        (std_luma > 0.005 or max_phase_diff > 0.002)
        and (canvas_visible or snapshot.get("bodyTextChars", 0) > 20)
        and not overlay_covering
    )
    visible_frame = paint_detected or has_other_frame_signal
    paint_within_budget = (
        paint_detected
        and isinstance(paint_ms, (int, float))
        and isinstance(budget_ms, (int, float))
        and paint_ms <= budget_ms
    )
    fcp_ms = cold.get("fcpMs")
    fcp_within_budget = (
        has_other_frame_signal
        and isinstance(fcp_ms, (int, float))
        and isinstance(budget_ms, (int, float))
        and fcp_ms <= budget_ms
    )
    within_first_frame_budget = paint_within_budget or fcp_within_budget
    cold_ok = has_visible_error or within_first_frame_budget
    cold_status = "pass" if cold_ok else "fail"
    checks.append(make_check(
        "cold_start", "首帧预算内有有效画面或明确可见错误降级（导航起点同一时钟）", cold_status, "major",
        f"origin=navigation, visibleFrame={visible_frame}, withinFirstFrameBudget={within_first_frame_budget}, firstCanvasPaintDetected={paint_detected}, paintMs(firstCanvasFromNav)={paint_ms}ms vs budgetMs={budget_ms}ms, stableCanvasPaintMs={cold.get('stableCanvasPaintMs')} (stableDetected={stable_paint_detected}), loadEventMs={cold.get('loadEventMs')}, fcpMs={cold.get('fcpMs')}, elapsedFromNavMs={paint.get('elapsedMs')}, stdLuma={std_luma}, errorBannerVisible={has_visible_error}",
        {
            "timeOrigin": "navigation",
            "visibleFrame": visible_frame,
            "withinFirstFrameBudget": within_first_frame_budget,
            "paintDetected": paint_detected,
            "stablePaintDetected": stable_paint_detected,
            "stdLuma": std_luma,
            "maxPhaseDiff": max_phase_diff,
            "paintWaitMs": paint_ms,
            "paintElapsedFromNavMs": paint.get("elapsedMs"),
            "budgetMs": budget_ms,
            "budgetExhausted": cold.get("budgetExhausted", False),
            "firstCanvasPaintMs": cold.get("firstCanvasPaintMs"),
            "stableCanvasPaintMs": cold.get("stableCanvasPaintMs"),
            "gotoWallMs": cold.get("gotoWallMs"),
            "loadEventMs": cold.get("loadEventMs"),
            "fcpMs": cold.get("fcpMs"),
            "loaderSkips": loader_skips,
            "centerStdDev": paint.get("centerStdDev"),
        },
    ))

    phase_loadings = [p.get("loading") for p in result.get("phases", []) if isinstance(p.get("loading"), dict) and p.get("loading")]
    checkpoints = [default_loading] + phase_loadings + [end_loading]
    active_count = sum(1 for l in checkpoints if l.get("active"))
    end_progress = end_loading.get("progressPercent")
    default_progress = default_loading.get("progressPercent")
    c0 = snapshot.get("capturedAtMs")
    c1 = end_snap.get("capturedAtMs")
    observed_window_ms = round(c1 - c0, 1) if isinstance(c0, (int, float)) and isinstance(c1, (int, float)) else None
    end_unfinished = end_progress is not None and end_progress < 100
    stalled = (
        bool(end_loading.get("active"))
        and active_count >= 2
        and not has_visible_error
        and (bool(end_loading.get("overlayVisible")) or end_unfinished)
    )
    checks.append(make_check(
        "loading_stalled", "加载层未持续卡死且无错误假死", "pass" if not stalled else "fail", "major",
        f"loaderActiveSamples={active_count}/{len(checkpoints)}, defaultProgress={default_progress}%, endProgress={end_progress}%, sessionWallMs={(result.get('endState') or {}).get('mainSessionWallMs')}ms, observedWindowMs={observed_window_ms}, paintWaitMs={paint_ms}ms, budgetMs={budget_ms}ms, loaderSkips={loader_skips}, errorBannerVisible={has_visible_error}",
        {
            "activeSamples": active_count,
            "totalSamples": len(checkpoints),
            "defaultLoading": default_loading,
            "endLoading": end_loading,
            "phaseLoading": phase_loadings,
            "observedWindowMs": observed_window_ms,
            "errorUi": end_error,
        },
    ))

    overflow = snapshot.get("scroll", {}).get("horizontalOverflow")
    checks.append(make_check(
        "horizontal_overflow", "桌面视口无横向溢出", "pass" if not overflow else "fail", "risk",
        f"horizontalOverflow={overflow}, scrollWidth={snapshot.get('scroll', {}).get('documentScrollWidth')}",
        snapshot.get("overflow"),
    ))

    clicks = result["interactions"]["clicks"]
    click_errors = [c for c in clicks if not c.get("clickOk")]
    changed_clicks = [c for c in clicks if c.get("changed")]
    if click_errors:
        interaction_status = "unverified"
    elif not clicks:
        interaction_status = "unverified"
    elif changed_clicks:
        interaction_status = "pass"
    else:
        interaction_status = "unverified"
    checks.append(make_check(
        "interaction", "主要控件真实点击并观察响应", interaction_status,
        "risk" if interaction_status != "pass" else "risk",
        f"{len(clicks)} click(s), {len(changed_clicks)} produced a visible/URL/dialog change, {len(click_errors)} click error(s)",
        {"clicks": clicks, "pointer": result["interactions"]["pointer"]},
    ))

    phases = result["phases"]
    phase_motion = max((p.get("maxPixelDiff") or 0.0) for p in phases) if phases else 0.0
    checks.append(make_check(
        "motion_evidence", "多相位连拍检测到帧间变化",
        "pass" if phase_motion > 0.002 else "unverified", "risk",
        f"max inter-frame pixel diff={phase_motion}",
        {"phases": [{"name": p["name"], "maxPixelDiff": p["maxPixelDiff"], "raf": p["raf"]} for p in phases]},
    ))

    pause = result.get("pauseResume") or {}
    checks.append(make_check(
        "pause_resume", "暂停/恢复（暂停控件或 Space 快捷键提示；全分辨率运动对照）",
        pause.get("status", "unverified"), "risk",
        pause.get("reason") or pause.get("error") or "",
        pause,
    ))

    subpath = (result.get("deployment") or {}).get("subpath") or {}
    sub_runtime = subpath.get("runtime") or {}
    sub_bad_critical = [
        r for r in sub_runtime.get("badResponses", []) if r.get("resourceType") in CRITICAL_RESOURCE_TYPES
    ]
    sub_failed_critical = [
        r for r in sub_runtime.get("requestFailures", []) if r.get("resourceType") in CRITICAL_RESOURCE_TYPES
    ]
    if subpath.get("error"):
        checks.append(make_check(
            "portable_deployment", "相对子路径部署不依赖站点根绝对路径", "unverified", "risk",
            f"subpath stage not verified: {subpath.get('error')}", subpath,
        ))
    else:
        sub_ok = not sub_bad_critical and not sub_failed_critical and not subpath.get("navError")
        checks.append(make_check(
            "portable_deployment", "相对子路径部署不依赖站点根绝对路径",
            "pass" if sub_ok else "fail", "risk",
            f"subpath entry {subpath.get('url')}: {len(sub_bad_critical)} critical 404(s), {len(sub_failed_critical)} failed critical request(s), navError={subpath.get('navError')}",
            {
                "url": subpath.get("url"),
                "badCritical": sub_bad_critical[:20],
                "failedCritical": sub_failed_critical[:20],
                "brokenImages": (subpath.get("brokenImages") or [])[:10],
            },
        ))

    file_proto = (result.get("deployment") or {}).get("fileProtocol") or {}
    if file_proto.get("error"):
        checks.append(make_check(
            "file_offline", "file:// 严格离线打开（context.set_offline(True)）", "unverified", "risk",
            f"file:// offline stage not verified: {file_proto.get('error')}", file_proto,
        ))
    else:
        fp_crit = file_proto.get("criticalLocalFailures") or []
        fp_cors = file_proto.get("corsOrFileErrors") or []
        fp_external = file_proto.get("externalRequestAttempts") or []
        fp_status = "pass" if file_proto.get("contentOk") else "fail"
        checks.append(make_check(
            "file_offline", "file:// 严格离线打开（context.set_offline(True)）",
            fp_status, "risk",
            f"strictOffline=True, contentOk={file_proto.get('contentOk')}, criticalLocalFailures={len(fp_crit)}, fileCorsOrMissingErrors={len(fp_cors)}, externalAttempts={len(fp_external)}, navError={file_proto.get('navError')}, earlyExit={file_proto.get('earlyExit')}, firstFailure={(fp_crit[0].get('url') if fp_crit else (fp_cors[0] if fp_cors else None))}",
            {
                "strictOffline": file_proto.get("strictOffline"),
                "contentOk": file_proto.get("contentOk"),
                "criticalLocalFailures": fp_crit[:10],
                "corsOrFileErrors": fp_cors,
                "externalRequestAttempts": fp_external[:20],
                "paint": file_proto.get("paint"),
                "failedLocalRequests": (file_proto.get("failedLocalRequests") or [])[:15],
            },
        ))

    mobile = (result.get("deployment") or {}).get("mobile") or {}
    mobile_snap = mobile.get("snapshot") or {}
    mobile_overflow = (mobile_snap.get("scroll") or {}).get("horizontalOverflow")
    overflow_info = mobile_snap.get("overflow") or {}
    offender_count = overflow_info.get("count") or 0
    top_offenders = overflow_info.get("top") or []
    mob_canvases = [c for c in (mobile_snap.get("canvases") or []) if c.get("visible")]
    mob_aspect = evaluate_render_buffer([
        {**c, "hudTexts": [h.get("text") for h in (mobile_snap.get("hud") or [])], "label": "mobile"}
        for c in mob_canvases
    ])
    mobile_aspect_bad = bool(mob_canvases) and mob_aspect.get("status") == "fail"
    if mobile.get("error"):
        checks.append(make_check(
            "mobile_layout", "窄屏（390x844 DPR2）可加载、无可见横向溢出且 canvas 宽高比无畸变",
            "unverified", "risk", f"mobile stage not verified: {mobile.get('error')}", mobile,
        ))
    else:
        mobile_ok = not mobile.get("navError") and not mobile_overflow and not offender_count and not mobile_aspect_bad
        first_off = top_offenders[0] if top_offenders else None
        first_desc = (
            f"{first_off.get('tag')}#{first_off.get('id')} overflowRight={first_off.get('overflowRight')}px"
            if first_off else "none"
        )
        readiness = mobile.get("readiness") or {}
        checks.append(make_check(
            "mobile_layout", "窄屏（390x844 DPR2）可加载、无可见横向溢出且 canvas 宽高比无畸变",
            "pass" if mobile_ok else "fail", "risk",
            f"horizontalOverflow={mobile_overflow}, visibleOverflowOffenders={offender_count}, worst={first_desc}, canvasAspectStatus={mob_aspect.get('status') if mob_canvases else 'no-canvas'}, maxAspectRelDiff={mob_aspect.get('maxAspectRelDiff')}, readinessPainted={readiness.get('paintDetected')}, mobileWaitedMs={readiness.get('waitedMs')}, navError={mobile.get('navError')}",
            {
                "horizontalOverflow": mobile_overflow,
                "offenderCount": offender_count,
                "topOffenders": top_offenders[:5],
                "canvasAspect": mob_aspect,
                "readiness": readiness,
                "navError": mobile.get("navError"),
            },
        ))

    vc_raw = result.get("viewportCycle") or {}
    vc_eval = evaluate_viewport_cycle(vc_raw)
    checks.append(make_check(
        "viewport_restore", "同页桌面→窄屏(390x844)→桌面恢复与 canvas 比例一致", vc_eval["status"], "risk",
        vc_eval["reason"],
        {**vc_eval, "before": (vc_raw.get("before") or {}).get("canvasRows"), "narrow": (vc_raw.get("narrow") or {}).get("canvasRows"), "restored": (vc_raw.get("restored") or {}).get("canvasRows")},
    ))

    favicon_bad = [
        r for r in result["http"]["badResponses"]
        if "favicon" in str(r.get("url", "")).lower()
    ]
    if favicon_bad:
        checks.append(make_check(
            "favicon_optional", "favicon 缺失（非阻断）", "fail", "risk",
            f"{len(favicon_bad)} favicon request(s) returned 4xx", favicon_bad[:5],
        ))

    visible_canvas = next((c for c in snapshot.get("canvases", []) if c.get("visible")), None)
    rb_samples: list[dict] = []
    hud_now = [h.get("text") for h in snapshot.get("hud", [])]
    rb_samples.extend(_first_visible_canvas_sample(snapshot.get("canvases", []), hud_now, "default"))
    for sample in result.get("measurementSamples", []) or []:
        cs_list = sample.get("canvases") or []
        if not cs_list:
            continue
        cs0 = cs_list[0]
        rb_samples.append({
            "css": cs0.get("css"),
            "buffer": cs0.get("drawingBuffer"),
            "attr": cs0.get("attr"),
            "dpr": cs0.get("dpr") or 1.0,
            "hudTexts": sample.get("hudTexts") or [],
            "label": sample.get("label") or "measurement",
        })
    rb_eval = evaluate_render_buffer(rb_samples)
    rb_summary = rb_eval["reason"]
    if visible_canvas and rb_eval.get("scaleX") is not None:
        gl = visible_canvas.get("gl") or {}
        bw = gl.get("drawingBufferWidth") or visible_canvas.get("attrWidth")
        bh = gl.get("drawingBufferHeight") or visible_canvas.get("attrHeight")
        rb_summary = (
            f"{rb_eval['reason']} | sample drawingBuffer={bw}x{bh}, "
            f"css={visible_canvas.get('cssWidth')}x{visible_canvas.get('cssHeight')}, "
            f"scaleRange={rb_eval.get('minScale')}..{rb_eval.get('maxScale')}, HUDclaim={rb_eval.get('hudClaim')}"
        )
    checks.append(make_check(
        "render_buffer_scale", "内部渲染缓冲与 CSS 的比例关系（均匀动态缩放合法；畸变/HUD虚报判失败）",
        rb_eval.get("status", "unverified"), "risk",
        rb_summary if visible_canvas or rb_samples else "no visible canvas",
        {"evaluation": rb_eval, "canvas": visible_canvas, "samples": len(rb_samples)},
    ))

    hud_vs_raf = []
    for sample in result.get("measurementSamples", []):
        raf = sample.get("raf") or {}
        hud_fps = parse_hud_fps(sample.get("hudTexts", []))
        hud_ms = parse_hud_ms(sample.get("hudTexts", []))
        mean_ms = raf.get("meanMs")
        p50 = raf.get("p50Ms")
        intervals = raf.get("intervals") or 0
        measured_fps = round(1000.0 / mean_ms, 1) if mean_ms and mean_ms > 0 else raf.get("fpsFromMean")
        if hud_fps is not None and measured_fps:
            hud_vs_raf.append({
                "label": sample.get("label"),
                "hudFps": hud_fps,
                "hudMs": hud_ms,
                "rafMeanMs": mean_ms,
                "rafP50Ms": p50,
                "rafMeanFps": measured_fps,
                "intervals": intervals,
                "ratioHudToMeasuredMean": round(hud_fps / measured_fps, 2) if measured_fps > 0 else None,
            })
    # Compare against MEAN rAF frame interval, never p50 alone (p50 hides periodic jank).
    # Require enough intervals so one outlier cannot manufacture a mismatch, and an
    # obvious gap (>35% ratio and >=8 fps absolute difference).
    mismatch = [
        v for v in hud_vs_raf
        if v["intervals"] >= 8 and v["ratioHudToMeasuredMean"] is not None
        and (v["ratioHudToMeasuredMean"] > 1.35 or v["ratioHudToMeasuredMean"] < 0.74)
        and abs(v["hudFps"] - v["rafMeanFps"]) >= 8
    ]
    if mismatch:
        hud_status = "fail"
    elif hud_vs_raf:
        hud_status = "pass"
    else:
        hud_status = "unverified"
    parts = [
        f"{s['label']}: HUD {s['hudFps']}fps vs rAF-mean {s['rafMeanFps']}fps (meanMs={s['rafMeanMs']}, p50Ms={s['rafP50Ms']}, n={s['intervals']})"
        for s in hud_vs_raf[:2]
    ]
    observed_hud = []
    for sample in result.get("measurementSamples", [])[:3]:
        observed_hud.extend((sample.get("hudTexts") or [])[:3])
    hud_summary = f"mismatch={len(mismatch)}/{len(hud_vs_raf)} mean-based: " + (
        "; ".join(parts) if parts else f"no numeric HUD FPS sample parsed (observed HUD texts={observed_hud[:6]})"
    )
    checks.append(make_check(
        "hud_vs_raf", "HUD 自报 FPS（含 FRAMES / S 与拆分节点）与同一时间窗 rAF 均值对照",
        hud_status, "major",
        hud_summary,
        {"samples": hud_vs_raf, "mismatches": mismatch[:10], "observedHudTexts": observed_hud[:12], "method": "mean rAF interval (1000/meanMs), intervals>=8, ratio outside [0.74,1.35] and abs delta >=8fps; p50 recorded for reference only"},
    ))

    hud_texts = [h.get("text") for h in snapshot.get("hud", [])]
    checks.append(make_check(
        "hud_claim_separation", "HUD 自报值与独立测量分开记录", "unverified", "risk",
        f"recorded {len(hud_texts)} HUD text(s); not used to infer real performance or resolution",
        {
            "hudTexts": hud_texts,
            "canvas": snapshot.get("canvases", [])[:2],
            "raf": result["phases"][0]["raf"] if phases else None,
            "measurementSamples": result.get("measurementSamples", []),
        },
    ))

    if result.get("evidenceState"):
        checks.append(make_check(
            "evidence_state_diff", "证据状态（debug/pose/固定时间）差异已记录", "unverified", "risk",
            f"query={result['evidenceState']['query']}, pixelDiffFromDefault={result['evidenceState']['pixelDiffFromDefault']}",
            {
                "canvasDefault": result["evidenceState"]["canvasDefault"],
                "canvasEvidence": result["evidenceState"]["canvasEvidence"],
                "hudDefault": result["evidenceState"]["hudDefault"],
                "hudEvidence": result["evidenceState"]["hudEvidence"],
            },
        ))

    checks.append(make_check(
        "quality_verdict", "视觉与动态语义质量",
        "unverified", "major",
        "Automated probe checks mechanics only; visual fidelity, motion direction and aesthetic quality need reviewer judgment on the saved evidence.",
        {"reviewerInputs": ["phases", "screenshots", "interactions", "pauseResume", "evidenceState"]},
    ))
    return checks


def verdict_from_checks(checks: list[dict]) -> str:
    blocking = [
        c for c in checks
        if c["status"] == "fail" and c["severity"] in ("blocker", "major")
    ]
    return "fail" if blocking else "unverified"


def build_findings(result: dict) -> list[dict]:
    findings = []
    for check in result["checks"]:
        if check["status"] == "fail":
            findings.append({
                "severity": check["severity"],
                "id": check["id"],
                "summary": check["summary"],
            })
    for ref in result["packageRefs"]["missing"]:
        findings.append({
            "severity": ref_severity(ref["kind"]),
            "id": "missing_ref",
            "summary": f"{ref['kind']} missing: {ref['raw']} -> {ref['resolved']}",
        })
    deduped = []
    seen = set()
    for f in findings:
        key = (f["id"], f["summary"] if isinstance(f["summary"], str) else json.dumps(f["summary"], sort_keys=True, ensure_ascii=False))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)
    return deduped


# ---------------------------------------------------------------- reports

def write_report(result: dict, out_dir: Path) -> None:
    checks = result["checks"]
    lines = []
    lines.append(f"# 交付隔离验收：{result['slug']}")
    lines.append("")
    lines.append(f"- 结论：**{result['verdict'].upper()}**")
    lines.append(f"- 质量判定：**unverified**（自动探针只验证运行时机制，不判定视觉与动态语义质量）")
    lines.append(f"- 生成时间：{result['generatedAt']}")
    lines.append(f"- 源目录：`{result['source']['deliverable']}`")
    lines.append(f"- 隔离目录：`{result['isolation']['root']}`")
    lines.append(f"- 部署根：`{result['service']['deployRoot']}`（HTTP prefix `{result['service']['prefix']}`）")
    lines.append(f"- 入口：{result['service']['entryUrl']}")
    env = result.get("environment") or {}
    lines.append(
        f"- 浏览器：`{env.get('chromium')}`；GPU 模式：{env.get('gpuModeEffective')}（请求 {env.get('gpuModeRequested')}）；"
        f"WebGL renderer：{env.get('webglRenderer') or '非 WebGL / 无 renderer'}；软件光栅：{env.get('softwareRenderer')}"
    )
    lines.append("")
    lines.append("## 阻断/风险项")
    lines.append("")
    failing = [c for c in checks if c["status"] == "fail"]
    if failing:
        lines.append("| 严重度 | 检查 | 证据摘要 |")
        lines.append("|---|---|---|")
        for c in failing:
            lines.append(f"| {c['severity']} | {c['id']} | {c['summary'].replace('|', '/')} |")
    else:
        lines.append("未发现 blocker/major 失败项。")
    lines.append("")
    lines.append("## 检查清单")
    lines.append("")
    lines.append("| id | 状态 | 严重度 | 摘要 |")
    lines.append("|---|---|---|---|")
    for c in checks:
        lines.append(f"| {c['id']} | {c['status']} | {c['severity']} | {c['summary'].replace('|', '/')} |")
    lines.append("")
    lines.append("## 冷启动")
    lines.append("")
    cold = result["coldStart"]
    lines.append(f"- goto 墙钟：{cold.get('gotoWallMs')} ms")
    lines.append(f"- loadEvent：{cold.get('loadEventMs')} ms；DOMContentLoaded：{cold.get('domContentLoadedMs')} ms；FCP：{cold.get('fcpMs')} ms")
    lines.append(f"- 首个 rAF 回调：{cold.get('firstRafMs')} ms（页面时间轴；不代表首帧已渲染）")
    lines.append(f"- 画布中心首次出现非均匀像素（自导航起点）：{cold.get('firstCanvasPaintMs')} ms；连续两帧稳定：{cold.get('stableCanvasPaintMs')} ms（与 loadEvent/FCP 同一 navigation 时钟；已跳过加载遮罩）")
    lines.append("")
    lines.append("## 多相位帧耗时（独立 rAF 采样，测量窗口内不截图）")
    lines.append("")
    lines.append("| 相位 | 窗口 ms | 帧数 | 帧间最大像素差 | p50 ms | p90 ms | 均值 ms | 由均值反推 fps |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for p in result["phases"]:
        raf = p.get("raf") or {}
        lines.append(
            f"| {p['name']} | {p.get('measureMs')} | {len(p.get('frames', []))} | {p.get('maxPixelDiff')} | "
            f"{raf.get('p50Ms')} | {raf.get('p90Ms')} | {raf.get('meanMs')} | {raf.get('fpsFromMean')} |"
        )
    lines.append("")
    lines.append("### 同一时间窗的 HUD 与内部缓冲")
    lines.append("")
    lines.append("| 相位 | HUD 自报 | canvas attr | CSS | drawingBuffer | rAF p50 |")
    lines.append("|---|---|---|---|---|---|")
    for sample in result.get("measurementSamples", []):
        hud = "; ".join(sample.get("hudTexts") or []) or "-"
        canvases = sample.get("canvases") or [{}]
        canvas = canvases[0] if canvases else {}
        raf = sample.get("raf") or {}
        lines.append(
            f"| {sample.get('label')} | {hud.replace('|', '/')} | {canvas.get('attr')} | {canvas.get('css')} | "
            f"{canvas.get('drawingBuffer')} | {raf.get('p50Ms')} |"
        )
    lines.append("")
    lines.append("## 画面与缓冲测量（分开记录，不做 4K=实时 推断）")
    lines.append("")
    for c in result["defaultState"]["snapshot"].get("canvases", []):
        gl = c.get("gl") or {}
        lines.append(
            f"- canvas#{c.get('index')} `{c.get('id') or c.get('className')}`："
            f"attr={c.get('attrWidth')}x{c.get('attrHeight')}，css={c.get('cssWidth')}x{c.get('cssHeight')}，"
            f"drawingBuffer={gl.get('drawingBufferWidth')}x{gl.get('drawingBufferHeight')}，"
            f"maxTextureSize={gl.get('maxTextureSize')}，DPR={c.get('devicePixelRatio')}"
        )
    hud = [h.get("text") for h in result["defaultState"]["snapshot"].get("hud", [])]
    lines.append(f"- HUD 自报文本（仅记录，随时间变化）：{hud if hud else '未识别到 FPS/分辨率类文本'}")
    analysis = result["defaultState"]["screenshotAnalysis"]
    lines.append(f"- 截图亮度：均值 {analysis['meanLuma']}，暗部占比 {analysis['darkFraction']}，亮部占比 {analysis['brightFraction']}")
    if analysis.get("canvases"):
        lines.append(f"- 画布中心亮度：{analysis['canvases']}")
    low = [t for t in analysis.get("textContrast", []) if t.get("flag")]
    if low:
        lines.append(f"- 低对比文本（启发式，{len(low)} 处）：")
        for t in low[:6]:
            lines.append(f"  - `{t['text']}` contrast={t['contrast']} bg={t['bgDominant']} color={t['color']}")
    lines.append("")
    lines.append("## 图片完整性")
    lines.append("")
    images = result["defaultState"]["snapshot"].get("images", [])
    if not images:
        lines.append("页面无 `<img>`。")
    for img in images:
        lines.append(
            f"- `{img.get('srcAttr')}`：complete={img.get('complete')} "
            f"natural={img.get('naturalWidth')}x{img.get('naturalHeight')} visible={img.get('visible')}"
        )
    lines.append("")
    lines.append("## 交互与暂停/恢复")
    lines.append("")
    for click in result["interactions"]["clicks"]:
        lines.append(
            f"- 点击 `{click['name']}`：method={click['method']}，pixelDiff={click['pixelDiff']}，"
            f"changed={click['changed']}，dialogs {click['dialogsBefore']}->{click['dialogsAfter']}"
        )
    pointer = result["interactions"]["pointer"]
    lines.append(f"- 拖拽：{pointer.get('drag')}")
    lines.append(f"- 滚轮：{pointer.get('wheel')}")
    pause = result["pauseResume"]
    lines.append(f"- 暂停/恢复：{pause.get('status')}，{pause.get('reason')}")
    for state in pause.get("states", []):
        lines.append(
            f"  - {state['state']}：label=`{state.get('label')}`，截图像素差={state.get('pixelDiff')}"
        )
    lines.append("")
    if result.get("evidenceState"):
        ev = result["evidenceState"]
        lines.append("## 证据状态差异（不参与默认验收）")
        lines.append("")
        lines.append(f"- query：`{ev['query']}`")
        lines.append(f"- 与默认截图差异：{ev['pixelDiffFromDefault']}")
        lines.append(f"- 默认 canvas：{ev['canvasDefault']}")
        lines.append(f"- 证据 canvas：{ev['canvasEvidence']}")
        lines.append(f"- 默认 HUD：{ev['hudDefault']}")
        lines.append(f"- 证据 HUD：{ev['hudEvidence']}")
        lines.append("")
    lines.append("## 包内静态引用")
    lines.append("")
    missing = result["packageRefs"]["missing"]
    if missing:
        for ref in missing:
            lines.append(f"- 缺失 {ref['kind']}：`{ref['raw']}` → `{ref['resolved']}`（来自 `{ref['from']}`）")
    else:
        lines.append("未发现缺失的本地引用。")
    remote = result["packageRefs"]["remote"]
    if remote:
        lines.append("- 远程引用（离线/自包含要求下需关注）：")
        for ref in remote[:10]:
            lines.append(f"  - `{ref['raw']}`（来自 `{ref['from']}`）")
    lines.append("")
    lines.append("## 产物")
    lines.append("")
    for shot in result["artifacts"]["screenshots"]:
        lines.append(f"- `{shot}`")
    lines.append("")
    lines.append("## 已知限制")
    lines.append("")
    lines.append("- 自动探针不判定视觉还原度、构图、材质与动态方向（如曲柄/车轮是否同向）；这些只提供连拍与测量入口，由 reviewer 判断。")
    lines.append("- `fpsFromMean` 由 rAF 间隔反推；只有 `environment.softwareRenderer=true`（如显式 `--gpu-mode swiftshader` 或硬件回退）时属于软件光栅性能，不能直接当真实 GPU 帧率。")
    lines.append("- 均匀动态降分辨率不判 `render_buffer_scale` 失败；只有 canvas 缓冲宽高比拉伸畸变或 HUD 渲染缓冲自报与实际不符才判 risk fail。")
    lines.append("- `file_offline`（`file://` + `context.set_offline(True)`）与 `viewport_restore` 是 risk 级部署/恢复证据，不改变本地 HTTP 主契约的 blocker/major 裁决。")
    lines.append("- 所有阶段均实际执行并由各自单步操作/就绪超时约束（无总预算阶段跳过）；探针监督仅按无进展 idle backstop、runaway outer backstop 或父取消中止，中止结果如实标 unverified。`mechanicalStatus=no_blocker_fail` 仅表示无 blocker/major fail，具体未核验项见 `unverifiedCheckIds`。")
    lines.append("- 交互只点击可见且名称非破坏性的控件；未识别语义的控件只记录，不写场景专用断言。")
    lines.append("- 子路径检查固定使用 `/deploy/<slug>/` 前缀；真实部署可能不同，但能暴露站点根绝对路径。")
    lines.append("")
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def write_index(results: list[dict], out_root: Path) -> None:
    index = {
        "schema": SCHEMA,
        "probeVersion": PROBE_VERSION,
        "generatedAt": now_iso(),
        "cases": [
            {
                "slug": r["slug"],
                "verdict": r["verdict"],
                "quality": "unverified",
                "source": r["source"]["deliverable"],
                "isolation": r["isolation"]["root"],
                "entryUrl": r["service"]["entryUrl"],
                "findings": [
                    {"severity": f["severity"], "id": f["id"], "summary": f["summary"]}
                    for f in r["findings"]
                ],
                "checks": [
                    {"id": c["id"], "status": c["status"], "severity": c["severity"], "summary": c["summary"]}
                    for c in r["checks"]
                ],
                "artifacts": r["artifacts"],
                "probeError": r.get("probeError"),
            }
            for r in results
        ],
    }
    (out_root / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = ["# 交付隔离验收汇总", "", f"生成时间：{index['generatedAt']}", ""]
    lines.append("| 用例 | 结论 | 质量 | 主要发现 |")
    lines.append("|---|---|---|---|")
    for item in index["cases"]:
        major = [f for f in item["findings"] if f["severity"] in ("blocker", "major")]
        summary = "; ".join(str(f["summary"])[:120] for f in major[:3]) or "无 blocker/major"
        lines.append(f"| {item['slug']} | {item['verdict']} | unverified | {summary.replace('|', '/')} |")
    lines.append("")
    for item in index["cases"]:
        lines.append(f"## {item['slug']}")
        lines.append("")
        lines.append(f"- 结论：**{item['verdict']}**；质量：unverified")
        lines.append(f"- 隔离根：`{item['isolation']}`")
        lines.append(f"- 入口：{item['entryUrl']}")
        lines.append(f"- 报告：`{Path(item['artifacts']['dir']) / 'report.md'}`")
        lines.append("")
    (out_root / "index.md").write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- orchestration

def run_case(case: dict, out_root: Path, opts: dict) -> dict:
    global _PROGRESS_PATH
    started_ms = int(time.time() * 1000)
    slug = case["slug"]
    src = Path(case["deliverable"]).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"deliverable not found: {src}")
    out_dir = out_root / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    _PROGRESS_PATH = out_dir / "_probe_progress.jsonl"
    try:
        _PROGRESS_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    note_progress("case_start")
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    src_manifest = build_manifest(src, skip_defaults=True)
    src_manifest_summary = {
        "fileCount": src_manifest["fileCount"],
        "totalBytes": src_manifest["totalBytes"],
        "treeSha256": src_manifest["treeSha256"],
    }

    def unavailable(reason_code: str, detail: str) -> ProbeUnavailable:
        err = ProbeUnavailable(reason_code, detail)
        err.source_manifest = src_manifest_summary
        return err

    explicit_browser = configured_browser_executable(opts)
    if Image is None:
        raise unavailable("pillow_missing", "Pillow is not importable in the selected Python interpreter")
    if importlib.util.find_spec("playwright") is None:
        raise unavailable("playwright_missing", "playwright is not installed in the selected Python interpreter")
    if explicit_browser is not None and not explicit_browser.is_file():
        raise unavailable("chromium_missing", f"configured browser executable does not exist: {explicit_browser}")
    resolved_browser = explicit_browser if explicit_browser is not None else find_chromium()

    isolation_root = out_root / "isolated" / slug
    excluded = copy_deliverable(src, isolation_root)
    dst_manifest = build_manifest(isolation_root)
    dst_map = {f["path"]: f["sha256"] for f in dst_manifest["files"]}
    mismatched = [
        f["path"] for f in src_manifest["files"]
        if dst_map.get(f["path"]) != f["sha256"]
    ]

    entry_rel = case.get("entry") or discover_entry(isolation_root)
    if not entry_rel:
        raise FileNotFoundError("no HTML entry in deliverable")
    refs = collect_refs(isolation_root / entry_rel, isolation_root)

    viewport = tuple(opts["viewport"])
    result = {
        "schema": SCHEMA,
        "probeVersion": PROBE_VERSION,
        "generatedAt": now_iso(),
        "startedAtEpochMs": started_ms,
        "finishedAtEpochMs": None,
        "probeStatus": "running",
        "browserEvidenceAvailable": False,
        "qualityVerdict": "unverified",
        "slug": slug,
        "source": {
            "deliverable": str(src),
            "entryRel": entry_rel,
            "notes": case.get("notes", ""),
        },
        "isolation": {
            "root": str(isolation_root),
            "copyVerified": not mismatched,
            "mismatched": mismatched[:20],
            "excludedFromCopy": excluded,
            "sourceManifest": src_manifest_summary,
            "manifest": dst_manifest,
        },
        "service": {},
        "environment": {
            "playwright": package_version("playwright"),
            "chromium": str(resolved_browser) if resolved_browser is not None else None,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "headless": True,
            "viewport": list(viewport),
            "deviceScaleFactor": 1,
            "blockExternal": bool(opts.get("blockExternal", False)),
            "gpuModeRequested": opts.get("gpuMode") or os.environ.get("DELIVERY_PROBE_GPU_MODE") or "hardware",
            "gpuModeEffective": None,
            "browserUserProfileRealigned": False,
            "launchArgs": None,
            "launchFallback": None,
            "webglRenderer": None,
            "softwareRenderer": None,
            "totalBudgetMs": opts.get("totalBudgetMs") or 0,
            "totalBudgetApplied": False,
            "stageBudgetPolicy": "per-stage operation/readiness timeouts; host idle-backstop supervision (no total wall cap)",
        },
        "packageRefs": refs,
        "coldStart": {},
        "defaultState": {},
        "endState": {},
        "viewportCycle": {},
        "measurementSamples": [],
        "runtime": {},
        "http": {},
        "phases": [],
        "interactions": {"clicks": [], "pointer": {}},
        "pauseResume": {},
        "deployment": {},
        "evidenceState": None,
        "checks": [],
        "verdict": "unverified",
        "findings": [],
        "artifacts": {},
        "probeErrors": [],
    }

    with contextlib.ExitStack() as stack:
        root_srv = stack.enter_context(serve(isolation_root, "/"))
        sub_srv = stack.enter_context(serve(isolation_root, f"/deploy/{slug}/"))
        entry_url = root_srv["base"] + "/" + entry_rel
        result["service"] = {
            "host": root_srv["host"],
            "port": root_srv["port"],
            "prefix": root_srv["prefix"],
            "deployRoot": str(isolation_root),
            "entryUrl": entry_url,
        }

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            bundled_exe = Path(pw.chromium.executable_path)
            if explicit_browser is not None:
                launch_exe = explicit_browser
            elif bundled_exe.is_file():
                launch_exe = None
            else:
                launch_exe = resolved_browser
            if launch_exe is None and not bundled_exe.is_file():
                raise unavailable(
                    "chromium_missing",
                    f"playwright chromium executable not found at {pw.chromium.executable_path}",
                )
            result["environment"]["chromium"] = str(launch_exe or bundled_exe)
            gpu_mode = (opts.get("gpuMode") or os.environ.get("DELIVERY_PROBE_GPU_MODE") or "hardware").strip().lower()
            browser_env = _browser_launch_env()
            result["environment"]["browserUserProfileRealigned"] = bool(
                browser_env and browser_env.get("USERPROFILE") != os.environ.get("USERPROFILE")
            )
            try:
                args_used = launch_args(gpu_mode)
                browser = pw.chromium.launch(
                    headless=True,
                    executable_path=str(launch_exe) if launch_exe else None,
                    args=args_used,
                    env=browser_env,
                )
                result["environment"]["gpuModeEffective"] = gpu_mode
                result["environment"]["launchArgs"] = args_used
            except Exception as exc:  # noqa: BLE001
                if gpu_mode in ("swiftshader", "software"):
                    raise unavailable("chromium_launch_failed", _launch_error_summary(exc, 1200)) from exc
                try:
                    fallback_args = launch_args("swiftshader")
                    browser = pw.chromium.launch(
                        headless=True,
                        executable_path=str(launch_exe) if launch_exe else None,
                        args=fallback_args,
                        env=browser_env,
                    )
                    result["environment"]["gpuModeEffective"] = "swiftshader"
                    result["environment"]["launchArgs"] = fallback_args
                    result["environment"]["launchFallback"] = _launch_error_summary(exc, 400)
                except Exception as fallback_exc:  # noqa: BLE001
                    raise unavailable(
                        "chromium_launch_failed",
                        f"hardware launch failed ({_launch_error_summary(exc, 450)}); software fallback also failed ({_launch_error_summary(fallback_exc, 450)})",
                    ) from fallback_exc

            note_progress("browser_launched")

            def safe_stage(stage_name: str, fn):
                try:
                    return fn()
                except Exception as stage_exc:  # noqa: BLE001
                    result.setdefault("probeErrors", []).append({"stage": stage_name, "error": str(stage_exc)[:300]})
                    return {"error": str(stage_exc)[:400]}

            block_external = bool(opts.get("blockExternal", False))
            main_started_mono = time.monotonic()
            try:
                context, page, buffers, loadinfo = load_page(
                    browser, entry_url, viewport, 1.0,
                    timeout_ms=60000,
                    block_external=block_external,
                )
                note_progress("main_goto_done")
                try:
                    nav_started_mono = loadinfo.get("navStartedMono") or main_started_mono
                    try:
                        page.wait_for_function(
                            "() => window.__deliveryProbe && window.__deliveryProbe.raf.length > 0",
                            timeout=15000,
                        )
                    except Exception:
                        pass
                    note_progress("raf_wait_done")
                    first_raf = None
                    try:
                        first_raf = page.evaluate("() => (window.__deliveryProbe && window.__deliveryProbe.raf.length) ? window.__deliveryProbe.raf[0] : null")
                    except Exception:
                        pass
                    try:
                        page.wait_for_function(
                            "() => document.fonts ? document.fonts.status === 'loaded' : true",
                            timeout=5000,
                        )
                    except Exception:
                        pass
                    note_progress("fonts_wait_done")
                    pre_paint_snapshot = page.evaluate(SNAPSHOT_JS)
                    note_progress("pre_paint_snapshot_done")
                    canvas = next((c for c in pre_paint_snapshot.get("canvases", []) if c.get("visible")), None)
                    paint_wait_budget = int(opts["firstFrameTimeoutMs"])
                    paint = wait_for_canvas_paint(
                        page,
                        canvas.get("rect") if canvas else None,
                        paint_wait_budget,
                        out_dir / "_paint_poll.png",
                        viewport,
                        nav_started_mono=nav_started_mono,
                    )
                    budget_exhausted = False
                    page.wait_for_timeout(400)
                    snapshot = page.evaluate(SNAPSHOT_JS)
                    default_shot = shots_dir / "00-default.png"
                    page.screenshot(path=str(default_shot), timeout=20000)
                    screenshot_analysis = analyze_screenshot(default_shot, snapshot)
                    nav = snapshot.get("navTiming") or {}
                    result["coldStart"] = {
                        "gotoWallMs": loadinfo["gotoWallMs"],
                        "navError": loadinfo["navError"],
                        "timeOrigin": "navigation",
                        "domContentLoadedMs": nav.get("domContentLoadedMs"),
                        "loadEventMs": nav.get("loadEventMs"),
                        "fcpMs": snapshot.get("fcpMs"),
                        "firstRafMs": round(first_raf, 1) if isinstance(first_raf, (int, float)) else None,
                        "firstCanvasPaintMs": paint["firstCanvasPaintMs"],
                        "stableCanvasPaintMs": paint["stableCanvasPaintMs"],
                        "canvasPaint": paint,
                        "timeoutMs": opts["firstFrameTimeoutMs"],
                        "effectivePaintWaitBudgetMs": paint_wait_budget,
                        "budgetExhausted": budget_exhausted,
                    }
                    result["defaultState"] = {
                        "snapshot": snapshot,
                        "screenshotAnalysis": screenshot_analysis,
                        "screenshot": default_shot.name,
                    }
                    webgl_canvas = next(
                        ((c.get("gl") or {}).get("renderer") for c in snapshot.get("canvases", []) if (c.get("gl") or {}).get("renderer")),
                        None,
                    )
                    result["environment"]["webglRenderer"] = webgl_canvas
                    result["environment"]["softwareRenderer"] = is_software_renderer(webgl_canvas) if webgl_canvas else None

                    for idx, phase_name in enumerate(("phase-initial", "phase-steady")):
                        result["phases"].append(capture_phase(
                            page, phase_name, shots_dir, opts["phaseFrames"], opts["phaseGapMs"],
                            opts["frameWindowMs"],
                        ))
                        if idx == 0:
                            page.wait_for_timeout(1200)
                    # Pause runs before exploratory clicks: buttons like RT debug-view
                    # toggles or open drawers can otherwise turn the default scene into
                    # a static/different view and distort the running baseline.
                    result["pauseResume"] = safe_stage(
                        "pause_resume",
                        lambda: run_pause_resume(page, shots_dir),
                    )
                    result["interactions"] = safe_stage(
                        "interactions",
                        lambda: run_interactions(page, context, shots_dir, opts["interactionLimit"]),
                    )
                    if result["interactions"].get("error"):
                        result["interactions"] = {"clicks": [], "pointer": {}, "error": result["interactions"]["error"]}
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(200)
                    except Exception:
                        pass
                    result["phases"].append(capture_phase(
                        page, "phase-after-controls", shots_dir, opts["phaseFrames"], opts["phaseGapMs"],
                        opts["frameWindowMs"],
                    ))
                    result["measurementSamples"] = [
                        {
                            "label": p["name"],
                            "raf": p["raf"],
                            "hudTexts": p.get("hudTexts", []),
                            "canvases": p.get("canvasState", []),
                        }
                        for p in result["phases"]
                    ]

                    console_errors = [m for m in buffers["console"] if m["type"] == "error"]
                    result["runtime"] = {
                        "console": buffers["console"][:120],
                        "consoleErrors": [m for m in console_errors if not RESOURCE_LOAD_CONSOLE.search(m["text"])][:60],
                        "consoleResourceErrors": [m for m in console_errors if RESOURCE_LOAD_CONSOLE.search(m["text"])][:60],
                        "pageErrors": buffers["pageErrors"],
                        "requestFailures": buffers["requestFailed"][:120],
                        "dialogs": buffers["dialogs"],
                    }
                    bad = merge_server_bad(
                        [r for r in buffers["responses"] if r["status"] >= 400],
                        root_srv["requests"],
                    )
                    result["http"] = {
                        "responses": buffers["responses"][:300],
                        "badResponses": bad[:120],
                        "requestFailures": buffers["requestFailed"][:120],
                        "requestLog": root_srv["requests"][-300:],
                    }
                    try:
                        end_snapshot = page.evaluate(SNAPSHOT_JS)
                        end_shot = shots_dir / "00-after-probe.png"
                        page.screenshot(path=str(end_shot), timeout=20000)
                        result["endState"] = {
                            "snapshot": end_snapshot,
                            "screenshotAnalysis": analyze_screenshot(end_shot, end_snapshot),
                            "screenshot": end_shot.name,
                        }
                    except Exception:  # noqa: BLE001
                        result["endState"] = {
                            "snapshot": result["defaultState"]["snapshot"],
                            "screenshotAnalysis": result["defaultState"]["screenshotAnalysis"],
                            "screenshot": default_shot.name,
                        }
                    result["endState"]["mainSessionWallMs"] = round((time.monotonic() - main_started_mono) * 1000)
                    note_progress("end_state_done")
                    result["viewportCycle"] = safe_stage(
                        "viewport_cycle",
                        lambda: run_viewport_cycle(
                            page, viewport, (390, 844), shots_dir,
                        ),
                    )
                    note_progress("viewport_cycle_done")
                finally:
                    context.close()
                    note_progress("main_context_closed")

                result["deployment"]["subpath"] = safe_stage(
                    "subpath",
                    lambda: run_subpath(
                        browser, sub_srv, entry_rel, viewport, shots_dir, block_external=block_external,
                    ),
                )
                note_progress("subpath_done")

                mobile_shot = shots_dir / "mobile-390x844.png"
                result["deployment"]["mobile"] = safe_stage(
                    "mobile",
                    lambda: load_only(
                        browser, entry_url, (390, 844), 2.0, 15000, mobile_shot,
                        block_external=block_external,
                    ),
                )
                note_progress("mobile_done")

                file_url = (isolation_root / entry_rel).resolve().as_uri()
                result["deployment"]["fileProtocol"] = safe_stage(
                    "file_offline",
                    lambda: run_file_offline(
                        browser, file_url, viewport, shots_dir / "file-protocol-offline.png", 15000,
                    ),
                )
                note_progress("file_offline_done")

                if case.get("evidenceQuery"):
                    result["evidenceState"] = safe_stage(
                        "evidence_state",
                        lambda: run_evidence_state(
                            browser, root_srv["base"], entry_rel, case["evidenceQuery"],
                            viewport, shots_dir, default_shot, result["defaultState"]["snapshot"],
                            block_external=block_external,
                        ),
                    )
                note_progress("evidence_state_done")
            finally:
                note_progress("browser_close_start")
                try:
                    browser.close()
                except Exception:
                    pass
                note_progress("browser_close_done")

    note_progress("building_checks")
    result["checks"] = build_checks(result)
    result["verdict"] = verdict_from_checks(result["checks"])
    result["findings"] = build_findings(result)
    result["probeStatus"] = "completed"
    result["browserEvidenceAvailable"] = True
    result["finishedAtEpochMs"] = int(time.time() * 1000)
    result["artifacts"] = {
        "dir": str(out_dir),
        "screenshots": sorted(
            p.name for p in shots_dir.glob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg")
        ),
    }
    note_progress("writing_result")
    write_json_atomic(out_dir / "result.json", result)
    write_report(result, out_dir)
    return result


def load_cases(path: Path) -> tuple[list[dict], dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    defaults = data.get("defaults", {})
    cases = []
    for item in data.get("cases", []):
        case = {**defaults, **item}
        case["deliverable"] = str((base / case["deliverable"]).resolve())
        cases.append(case)
    return cases, defaults


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Isolated delivery acceptance probe")
    parser.add_argument("--cases", type=Path, help="cases.json with case list")
    parser.add_argument("--deliverable", type=Path, help="single deliverable directory")
    parser.add_argument("--slug", help="single case slug")
    parser.add_argument("--entry", help="entry HTML relative to deliverable")
    parser.add_argument("--evidence-query", default=None, help="documented debug/pose/fixed-time query")
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--only", default="", help="comma-separated slugs")
    parser.add_argument("--viewport", default="1440x900")
    parser.add_argument("--first-frame-timeout-ms", type=int, default=120000)
    parser.add_argument("--phase-frames", type=int, default=4)
    parser.add_argument("--phase-gap-ms", type=int, default=500)
    parser.add_argument("--interaction-limit", type=int, default=6)
    parser.add_argument("--frame-window-ms", type=int, default=2000)
    parser.add_argument("--browser-executable", default=None, help="explicit Chromium executable path")
    parser.add_argument("--block-external", action="store_true", help="abort non-loopback HTTP requests to simulate offline/external failure")
    parser.add_argument("--gpu-mode", default=None, choices=["hardware", "swiftshader", "software"], help="default hardware; explicit software only for no-GPU runs")
    parser.add_argument("--total-budget-ms", type=int, default=0, help="deprecated compatibility flag; not used to cap total run or skip stages")
    args = parser.parse_args(argv)

    if not args.cases and not (args.deliverable and args.slug):
        parser.error("provide --cases, or both --deliverable and --slug")

    width, height = (int(x) for x in args.viewport.lower().split("x", 1))
    opts = {
        "viewport": (width, height),
        "firstFrameTimeoutMs": args.first_frame_timeout_ms,
        "phaseFrames": args.phase_frames,
        "phaseGapMs": args.phase_gap_ms,
        "interactionLimit": args.interaction_limit,
        "frameWindowMs": args.frame_window_ms,
        "browserExecutable": args.browser_executable,
        "blockExternal": args.block_external,
        "gpuMode": args.gpu_mode,
        "totalBudgetMs": args.total_budget_ms,
    }

    if args.cases:
        cases, _ = load_cases(args.cases)
        for case in cases:
            if "frameWindowMs" in case:
                case["frameWindowMs"] = int(case["frameWindowMs"])
    else:
        cases = [{
            "slug": args.slug,
            "deliverable": str(args.deliverable.resolve()),
            "entry": args.entry,
            "evidenceQuery": args.evidence_query,
            "notes": "",
            "frameWindowMs": args.frame_window_ms,
        }]
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if only:
        cases = [c for c in cases if c["slug"] in only]

    out_root = args.out.resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    results = []
    for case in cases:
        slug = case["slug"]
        case_started_ms = int(time.time() * 1000)
        case_dir = out_root / slug
        case_dir.mkdir(parents=True, exist_ok=True)
        # A crashed or timed-out run must never leave a previous run's result.json behind.
        (case_dir / "result.json").unlink(missing_ok=True)
        print(f"[probe] {slug}: {case['deliverable']}", flush=True)
        base_result = {
            "schema": SCHEMA,
            "probeVersion": PROBE_VERSION,
            "generatedAt": now_iso(),
            "startedAtEpochMs": case_started_ms,
            "finishedAtEpochMs": None,
            "slug": slug,
            "source": {"deliverable": case.get("deliverable", ""), "entryRel": case.get("entry"), "notes": case.get("notes", "")},
            "verdict": "unverified",
            "quality": "unverified",
            "qualityVerdict": "unverified",
            "checks": [],
            "findings": [],
            "artifacts": {"dir": str(case_dir), "screenshots": []},
            "isolation": {"root": str(out_root / "isolated" / slug)},
            "service": {"entryUrl": None},
        }
        try:
            case_opts = {**opts, **({"frameWindowMs": case["frameWindowMs"]} if case.get("frameWindowMs") else {})}
            result = run_case(case, out_root, case_opts)
            results.append(result)
            print(f"[probe] {slug}: {result['verdict']} ({len(result['findings'])} findings)", flush=True)
        except ProbeUnavailable as exc:
            error = {
                **base_result,
                "probeStatus": "unverified",
                "browserEvidenceAvailable": False,
                "finishedAtEpochMs": int(time.time() * 1000),
                "probeUnavailable": {"reasonCode": exc.reason_code, "detail": exc.detail},
                "isolation": {
                    "root": str(out_root / "isolated" / slug),
                    "sourceManifest": exc.source_manifest,
                },
            }
            write_json_atomic(case_dir / "result.json", error)
            results.append(error)
            print(f"[probe] {slug}: UNAVAILABLE ({exc.reason_code}): {exc.detail}", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001
            error = {
                **base_result,
                "probeStatus": "error",
                "browserEvidenceAvailable": False,
                "finishedAtEpochMs": int(time.time() * 1000),
                "probeError": {"error": str(exc)[:1000], "traceback": traceback.format_exc()[-4000:]},
            }
            write_json_atomic(case_dir / "result.json", error)
            results.append(error)
            print(f"[probe] {slug}: PROBE ERROR: {exc}", file=sys.stderr, flush=True)

    write_index(results, out_root)
    print(f"[probe] wrote {out_root / 'index.json'}", flush=True)
    if any(r.get("probeError") for r in results):
        return 1
    if any(r.get("probeUnavailable") for r in results):
        return EXIT_UNAVAILABLE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
