# -*- coding: utf-8 -*-
"""联网检查、下载并启动 dsh-pet 更新安装包。

更新协议刻意保持为静态 JSON + 完整 Inno Setup 安装包：manifest 可以通过
GitHub API / CDN 多源获取，安装包则按 manifest 中的 URL 顺序回退。客户端在
启动安装器前校验 HTTPS、大小和 SHA-256，避免把网络错误当成可执行文件运行。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__
from . import http_util
from . import platform_facts

APP_VERSION = __version__
REPO = 'MerZlin/dsh-pet-indesktop'
RELEASE_API = f'https://api.github.com/repos/{REPO}/releases/latest'
REPO_URL = f'https://github.com/{REPO}'
QUARK_PAN_URL = 'https://pan.quark.cn/s/68fc681ae486'
_UPDATE_JSON_URLS = (
    f'https://cdn.jsdelivr.net/gh/{REPO}@main/update.json',
    f'https://fastly.jsdelivr.net/gh/{REPO}@main/update.json',
    f'https://gcore.jsdelivr.net/gh/{REPO}@main/update.json',
)
_USER_AGENT = 'dsh-pet-standalone-updater'
_TRUSTED_ASSET_HOSTS = {
    'github.com',
    'objects.githubusercontent.com',
    'github-releases.githubusercontent.com',
    'release-assets.githubusercontent.com',
    'cdn.jsdelivr.net',
    'fastly.jsdelivr.net',
    'gcore.jsdelivr.net',
    # GitHub 加速镜像（分件下载的回退线路；内容身份由 sha256 校验兜底，
    # 镜像本身不需要可信——投毒只会摘要不过、换下一条）
    'gh-proxy.com',
    'mirror.ghproxy.com',
}
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024


class _TrustedRedirect(http_util.SafeRedirectHandler):
    """逐跳校验重定向：初始 URL 过白名单不够——重定向目标也必须 https +
    白名单主机，不许被跳板带到别的源（素材镜像 host 进白名单后，这条
    就是防"镜像当跳板"的闸）。

    策略本体（限跳数、禁止 https→http 降级、跨源剥敏感头）在
    :class:`pet.http_util.SafeRedirectHandler`：那是网络公共层里**唯一**一份，
    这里只把"可信主机"这一条接上去（每一跳都要过 ``_trusted_https_url``）。
    """

    def __init__(self) -> None:
        super().__init__(max_redirects=http_util.DEFAULT_MAX_REDIRECTS,
                         allow=_trusted_https_url)


def trusted_urlopen(req_or_url, *, timeout: float):
    """带**逐跳重定向校验**的 urlopen（更新器与素材包下载的统一出口）。"""
    return urllib.request.build_opener(_TrustedRedirect()).open(req_or_url, timeout=timeout)


def _fetch_json(url: str, timeout: float):
    """GET JSON；任何失败返回 None。"""
    try:
        req = urllib.request.Request(
            url,
            headers={'Accept': 'application/json', 'User-Agent': _USER_AGENT},
        )
        with trusted_urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_MANIFEST_BYTES + 1)
            if len(raw) > _MAX_MANIFEST_BYTES:
                return None
            return json.loads(raw.decode('utf-8'))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _trusted_https_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url))
    except ValueError:
        return False
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip('.')
    if host in _TRUSTED_ASSET_HOSTS:
        if host.endswith('github.com') and host == 'github.com':
            return f'/{REPO}/' in parsed.path or parsed.path.startswith(f'/{REPO}/releases/')
        return True
    return False


#: GitHub API 根（"换签名直链"用）。模块级常量：测试可以整条指到本地假 API。
_GITHUB_API_ROOT = 'https://api.github.com'
#: ``https://github.com/<owner>/<repo>/releases/download/<tag>/<asset>``
_RELEASE_PATH_RE = re.compile(r'\A/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/]+)/?\Z')
#: 换来的直链允许落在哪些域：必须仍是可信下载域（不许把跳板换到别处）。
_CDN_HOSTS = frozenset({
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
    'github-releases.githubusercontent.com',
})


def release_parts(url: str) -> tuple[str, str, str, str] | None:
    """从 Release 下载链接里取 ``(owner, repo, tag, asset)``；不是这种链接返回 None。"""
    parsed = urllib.parse.urlparse(str(url))
    if parsed.scheme.lower() != 'https':
        return None
    if (parsed.hostname or '').lower() != 'github.com':
        return None
    match = _RELEASE_PATH_RE.match(parsed.path or '')
    if match is None:
        return None
    return tuple(urllib.parse.unquote(item) for item in match.groups())  # type: ignore[return-value]


def resolve_github_asset(url: str, *, timeout: float = 12.0) -> str:
    """把 github.com 的 Release 链接换成**签名 CDN 直链**；换不到就原样返回。

    **为什么需要这一步**：下载实际走的是
    ``github.com/.../releases/download/...`` → 302 → ``release-assets.githubusercontent.com``。
    在部分网络里第一跳（github.com）TCP 直接被吞，进度条就永远停在"正在连接…"；
    而 ``api.github.com`` 与 CDN 都可达。走 API 拿一次 302 的 Location，等于把
    "连不上的那一跳"换成"连得上的那一跳"——**字节完全一样**（同一个 asset，同样的
    大小与 SHA-256 复核），所以解析失败/结果不可信时逐字节回落到原 URL 是安全的。

    签名地址有时效，所以每次下载前现取、不落盘。任何一步失败都回落原链接，
    绝不让"加速"变成新的失败点。
    """
    parts = release_parts(url)
    if parts is None:
        return str(url)
    owner, repo, tag, asset_name = parts
    try:
        release_url = (f'{_GITHUB_API_ROOT}/repos/{urllib.parse.quote(owner)}/'
                       f'{urllib.parse.quote(repo)}/releases/tags/{urllib.parse.quote(tag)}')
        request = urllib.request.Request(release_url, headers={
            'Accept': 'application/vnd.github+json', 'User-Agent': _USER_AGENT})
        with trusted_urlopen(request, timeout=timeout) as response:
            raw = response.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_BYTES:
            return str(url)
        payload = json.loads(raw.decode('utf-8'))
        assets = payload.get('assets') if isinstance(payload, dict) else None
        asset_id = next(
            (int(item['id']) for item in assets or ()
             if isinstance(item, dict) and str(item.get('name') or '') == asset_name),
            None)
        if asset_id is None:
            return str(url)
        asset_request = urllib.request.Request(
            f'{_GITHUB_API_ROOT}/repos/{urllib.parse.quote(owner)}/'
            f'{urllib.parse.quote(repo)}/releases/assets/{asset_id}',
            headers={'Accept': 'application/octet-stream', 'User-Agent': _USER_AGENT,
                     'Range': 'bytes=0-0'})
        # 让 urllib 跟完 302，只取最终地址：CDN 那边回 206、只发 1 个字节。
        with trusted_urlopen(asset_request, timeout=timeout) as response:
            # `opener.open` 把最终地址写在 `.url`（跟完 302 之后的那一条）；
            # `addinfourl` 形态才需要 `geturl()`。
            final = str(getattr(response, 'url', '') or '')
            if not final and hasattr(response, 'geturl'):
                final = str(response.geturl() or '')
    except Exception as exc:  # noqa: BLE001 - 解析失败一律回落原链接
        logging.getLogger(__name__).info(
            '更新包直链解析失败（回落原链接）：host=api.github.com type=%s',
            type(exc).__name__)
        return str(url)
    parsed = urllib.parse.urlparse(final)
    if (parsed.scheme.lower() != 'https'
            or (parsed.hostname or '').lower() not in _CDN_HOSTS):
        logging.getLogger(__name__).info('更新包直链解析结果不在可信 CDN 域，回落原链接')
        return str(url)
    return final


def _asset_details(name: str, value) -> dict | None:
    """把旧版 name -> url 和新版结构化 asset 统一成内部结构。"""
    if isinstance(value, str):
        urls = [value]
        details = {}
    elif isinstance(value, dict):
        details = value
        urls = details.get('urls') or details.get('mirrors') or details.get('url')
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list):
            urls = []
    else:
        return None
    # 解析阶段保留旧版/测试/企业镜像地址；真正下载前再做 HTTPS +
    # trusted-origin 校验，这样检查更新仍能展示候选版本，同时不会执行不可信文件。
    urls = [str(url).strip() for url in urls if str(url).strip()]
    if not urls:
        return None
    result = {
        'name': str(details.get('fileName') or details.get('name') or name),
        'urls': urls,
        'url': urls[0],
        'size': int(details['size']) if str(details.get('size', '')).isdigit() else None,
        'sha256': str(details.get('sha256') or details.get('digest') or '').removeprefix('sha256:').strip().lower() or None,
        'platform': str(details.get('platform') or '').lower() or None,
        'kind': str(details.get('kind') or '').lower() or None,
        'variant': str(details.get('variant') or '').lower() or None,
    }
    return result


def _normalise_assets(raw_assets) -> tuple[dict[str, str], dict[str, dict]]:
    assets: dict[str, str] = {}
    details: dict[str, dict] = {}
    if not isinstance(raw_assets, dict):
        return assets, details
    for name, value in raw_assets.items():
        item = _asset_details(str(name), value)
        if item is None:
            continue
        key = str(name)
        assets[key] = item['url']
        details[key] = item
    return assets, details


def _release_from_payload(data: dict) -> dict | None:
    if not isinstance(data, dict) or not data.get('version'):
        return None
    assets, asset_details = _normalise_assets(data.get('assets') or {})
    return {
        'version': str(data['version']).lstrip('vV'),
        'html_url': str(data.get('html_url') or REPO_URL),
        'notes': str(data.get('notes') or ''),
        'assets': assets,
        'asset_details': asset_details,
    }


def latest_release(timeout: float = 5.0) -> dict | None:
    """多源查询最新版本信息（GitHub API 优先，静态 CDN 兜底）。"""
    release = _fetch_json(RELEASE_API, timeout)
    if isinstance(release, dict) and release.get('tag_name'):
        assets, asset_details = _normalise_assets({
            str(a['name']): {
                'url': str(a['browser_download_url']),
                'size': a.get('size'),
                'digest': a.get('digest'),
                'name': str(a['name']),
            }
            for a in release.get('assets', [])
            if a.get('name') and a.get('browser_download_url')
        })
        return {
            'version': str(release['tag_name']).lstrip('vV'),
            'html_url': str(release.get('html_url') or REPO_URL),
            'notes': str(release.get('body') or ''),
            'assets': assets,
            'asset_details': asset_details,
        }
    for url in _UPDATE_JSON_URLS:
        data = _fetch_json(url, timeout)
        result = _release_from_payload(data) if isinstance(data, dict) else None
        if result is not None:
            return result
    return None


def version_parts(tag: str) -> list[int]:
    out: list[int] = []
    for seg in str(tag).lstrip('vV').split('.'):
        digits = ''
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        out.append(int(digits) if digits else 0)
    return out


def is_newer(latest_tag: str, current: str = APP_VERSION) -> bool:
    return version_parts(latest_tag) > version_parts(current)


def select_windows_installer(release: dict, *, include_chat: bool = True) -> dict | None:
    """按当前 Windows 构建变体选择 Inno Setup 安装包。"""
    if not platform_facts.is_windows() or not isinstance(release, dict):
        return None
    wanted = 'dsh-pet-standalone-webm-chat-setup.exe' if include_chat else 'dsh-pet-standalone-webm-setup.exe'
    details = (release.get('asset_details') or {}).get(wanted)
    if details is not None:
        return details
    url = (release.get('assets') or {}).get(wanted)
    if url:
        return _asset_details(wanted, url)
    return None


def _safe_filename(name: str) -> str:
    value = Path(str(name)).name
    value = re.sub(r'[^A-Za-z0-9._() -]+', '_', value).strip(' .')
    return value or 'dsh-pet-update.exe'


def download_asset(
    asset: dict,
    target_dir: str | os.PathLike,
    *,
    timeout: float = 30.0,
    progress: Callable[[int, int | None], None] | None = None,
) -> Path:
    """下载并验证安装包；某个镜像失败会尝试下一个镜像。"""
    urls = list(asset.get('urls') or ([asset.get('url')] if asset.get('url') else []))
    expected_size = asset.get('size')
    expected_hash = str(asset.get('sha256') or '').lower() or None
    if not any(_trusted_https_url(url) for url in urls):
        raise RuntimeError('untrusted URL: ' + (urls[0] if urls else ''))
    if expected_size is None or expected_hash is None:
        raise ValueError('更新资产缺少 size 或 SHA-256，已停止自动安装')
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    final_path = target_dir / _safe_filename(asset.get('name') or 'dsh-pet-update.exe')
    #: GitHub Release 的 `github.com/.../releases/download/...` 先换成签名 CDN 直链
    #: （见 :func:`resolve_github_asset`）；**原 URL 一定留在候选表里**——解析失败、
    #: CDN 不可信或 CDN 这条也不好用时就逐字节回落到它（同一个 asset、同一份
    #: size/SHA-256，两条路下下来的字节必须相同）。
    candidates: list[str] = []
    for url in urls:
        resolved = resolve_github_asset(url, timeout=min(12.0, max(1.0, float(timeout))))
        if resolved and resolved != url and resolved not in candidates:
            candidates.append(resolved)
        if url not in candidates:
            candidates.append(url)
    urls = candidates
    errors = []
    for url in urls:
        if not _trusted_https_url(url):
            errors.append(f'untrusted URL: {url}')
            continue
        partial = final_path.with_suffix(final_path.suffix + '.part')
        digest = hashlib.sha256()
        total = int(expected_size) if expected_size is not None else None
        received = 0
        try:
            req = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
            with trusted_urlopen(req, timeout=timeout) as response, partial.open('wb') as output:
                header_total = response.headers.get('Content-Length')
                if total is None and header_total and header_total.isdigit():
                    total = int(header_total)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > _MAX_DOWNLOAD_BYTES or (total is not None and received > total):
                        raise ValueError('download exceeds declared size')
                    digest.update(chunk)
                    output.write(chunk)
                    if progress:
                        progress(received, total)
            if total is not None and received != total:
                raise ValueError(f'size mismatch: expected {total}, got {received}')
            actual_hash = digest.hexdigest()
            if expected_hash and actual_hash != expected_hash:
                raise ValueError(f'SHA-256 mismatch: expected {expected_hash}, got {actual_hash}')
            partial.replace(final_path)
            return final_path
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(f'{url}: {exc}')
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
    raise RuntimeError('；'.join(errors) or '没有可用的下载地址')


def can_auto_install() -> bool:
    """仅冻结的 Windows 安装版允许自动拉起安装器。"""
    return platform_facts.is_windows() and bool(getattr(__import__('sys'), 'frozen', False))


def start_installer(installer_path: str | os.PathLike) -> None:
    """启动 Inno Setup 安装器；调用方随后退出当前应用。"""
    path = str(Path(installer_path).resolve())
    if not platform_facts.is_windows():
        raise RuntimeError('当前平台不支持自动安装，请打开下载页手动更新。')
    if not Path(path).is_file():
        raise FileNotFoundError(path)
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(
        [path, '/SILENT', '/CLOSEAPPLICATIONS', '/NORESTART'],
        close_fds=True,
        creationflags=flags,
        cwd=str(Path(path).parent),
    )


def update_cache_dir(config_dir: str | os.PathLike | None = None) -> Path:
    if config_dir:
        return Path(config_dir) / 'updates'
    return Path(tempfile.gettempdir()) / 'dsh-pet-updates'
