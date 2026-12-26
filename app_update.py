"""Portable releases. Only accept this repository's stable, verified program files."""
from dataclasses import dataclass
import hashlib
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from engine import VERSION
from file_batch import RollbackError, publish_files

REPO = 'MaYeah233/Miraa-Assistant'
RELEASES = f'https://github.com/{REPO}/releases'
LATEST = f'https://api.github.com/repos/{REPO}/releases/latest'
ASSET = 'Miraa-Assistant-win-x64.zip'
PREFIX = 'Miraa-Assistant/'
MAX_ZIP = 8 * 1024 * 1024
MAX_UNPACKED = 24 * 1024 * 1024
PROGRAM_FILES = (
    'LICENSE', '启动Miraa助手.bat', 'bootstrap_runtime.ps1', '使用说明.txt',
    'webui.py', 'workflow.py', 'dependency_manager.py', 'drop_protocol.py',
    'file_batch.py', 'library.py', 'process_worker.py', 'review.py',
    'runtime_config.py', 'subtitle_sync.py', 'app_update.py',
    'engine/__init__.py', 'engine/alignment.py', 'engine/core.py',
    'engine/devices.py', 'engine/setup_acceleration.py',
    'web/icon.png', 'web/index.html', 'web/review.css', 'web/review.js',
)


def version_key(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,6}){2}', value):
        raise ValueError('无法识别正式版本号。')
    return tuple(map(int, value.split('.')))


@dataclass(frozen=True)
class Release:
    version: str
    size: int
    digest: str

    @property
    def url(self):
        return f'{RELEASES}/download/v{self.version}/{ASSET}'

    def newer(self):
        return version_key(self.version) > version_key(VERSION)


def _fetch(url, limit):
    req = urllib.request.Request(url, headers={'User-Agent': f'Miraa-Assistant/{VERSION}'})
    with urllib.request.urlopen(req, timeout=15) as response:
        final = urlsplit(response.url)
        hosts = {'api.github.com'} if url == LATEST else {
            'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
        if final.scheme != 'https' or final.hostname not in hosts or response.status != 200:
            raise ValueError('更新地址异常，已停止下载。')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('更新数据超过大小限制。')
    return data


def latest():
    try:
        data = json.loads(_fetch(LATEST, 1024 * 1024))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise ValueError('暂未找到已发布的正式版。') from error
        raise
    tag = data.get('tag_name', '')
    if data.get('draft') or data.get('prerelease') or not tag.startswith('v'):
        raise ValueError('没有可用的正式版本。')
    version = tag[1:]
    if version_key(version) <= version_key(VERSION):
        return Release(version, 0, '')
    asset = next((a for a in data['assets'] if a['name'] == ASSET and a['state'] == 'uploaded'), None)
    if not asset or not 0 < asset['size'] <= MAX_ZIP:
        raise ValueError('没有可用的 Windows 便携包，请查看发布页。')
    digest = asset.get('digest') or ''
    if not re.fullmatch('sha256:[a-f0-9]{64}', digest):
        raise ValueError('发布包缺少 GitHub 的 SHA-256 校验信息，已停止更新。')
    return Release(version, asset['size'], digest[7:])


def unpack(data, release):
    """Validate the entire archive before writing anything to disk."""
    version_key(release.version)
    if (len(data) != release.size or len(data) > MAX_ZIP
            or hashlib.sha256(data).hexdigest() != release.digest):
        raise ValueError('更新包大小或 SHA-256 校验失败。')
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 150 or sum(item.file_size for item in entries) > MAX_UNPACKED:
            raise ValueError('更新包解压后过大。')
        for item in entries:
            name = item.filename.removeprefix(PREFIX)
            # Only app code and web assets can be added by future releases.
            extension = re.fullmatch(r'(?:(?:engine/)?[a-z_][a-z_0-9]*\.py|web/[a-z_][a-z_0-9-]*\.(?:js|css|png|html))', name)
            if (item.orig_filename != PREFIX + name or name in files
                    or (name not in PROGRAM_FILES and not extension)
                    or PureWindowsPath(name).is_reserved() or stat.S_ISLNK(item.external_attr >> 16)):
                raise ValueError('更新包包含不允许的文件或重复路径。')
            content = archive.read(item)
            if name.endswith('.py'):
                compile(content, name, 'exec')
            files[name] = content
    if not set(PROGRAM_FILES).issubset(files):
        raise ValueError('更新包缺少必要的程序文件。')
    version = re.search(rb"""(?m)^VERSION\s*=\s*['"]([0-9.]+)['"]""", files['engine/__init__.py'])
    if not version or version[1].decode() != release.version:
        raise ValueError('更新包与发布版本不匹配。')
    return files


def download(release):
    if not release.newer() or not 0 < release.size <= MAX_ZIP:
        raise ValueError('请选择更新的正式版本。')
    return unpack(_fetch(release.url, release.size), release)


def _restart(root, port, version, result, timeout=90):
    """Wait for this exact child to serve the requested version on the original port."""
    env = dict(os.environ, MIRAA_RESTART_PORT=str(port), MIRAA_UPDATE_RESULT=result)
    flags = ['-I'] if sys.flags.isolated else []
    child = subprocess.Popen([sys.executable, *flags, '-X', 'utf8', str(root / 'webui.py'), '--no-browser'],
                             env=env, cwd=root)
    deadline = time.monotonic() + timeout
    try:
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(.25)
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
            try:
                conn.request('GET', '/api/state')
                state = json.loads(conn.getresponse().read())
                if state.get('pid') == child.pid and state.get('version') == version:
                    return child
            except (OSError, http.client.HTTPException, ValueError):
                pass
            finally:
                conn.close()
        raise RuntimeError(f'v{version} 未能正常启动。')
    except BaseException:
        if child.poll() is None:
            child.kill()
        child.wait()
        raise


def install(root, port, version, files):
    """Called by the old process after closing its server. Keep backups until startup succeeds."""
    root = root.resolve()
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix='.update-', ignore_cleanup_errors=True) as tmp:
            staged = {}
            for name, content in files.items():
                target = root / name
                if target.resolve() != target or target.is_symlink():
                    raise ValueError(f'更新路径指向其他位置，无法替换 {name}')
                if target.is_file() and target.read_bytes() == content:
                    continue
                path = Path(tmp) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                # Avoid reusing a stale timestamp-based .pyc after a same-size replacement.
                if target.is_file() and int(target.stat().st_mtime) == int(path.stat().st_mtime):
                    os.utime(path, (time.time(), int(target.stat().st_mtime) + 1))
                staged[path] = target
            if not staged:
                raise ValueError('更新包没有变化。')
            publish_files(staged, verify=lambda: _restart(root, port, version, 'updated'))
    except RollbackError:
        # The exception includes the location of the retained backup.
        raise
    except Exception as error:
        print(f'更新失败，正在重新启动原版本。{error}', flush=True)
        _restart(root, port, VERSION, 'rollback')
