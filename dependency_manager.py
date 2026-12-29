"""Core/dependency architecture checks, local discovery, mirror downloads, and diagnostics."""
from contextlib import nullcontext, suppress
from functools import lru_cache, partial
from pathlib import Path
from stat import S_ISREG
from urllib.parse import urlsplit
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib

from engine import VERSION
from file_batch import publish_files
from runtime_config import BASE, DEFAULT_SETTINGS, iter_ffmpeg_candidates, save_settings

WHISPER_FILES = (
    ('config.json', 500),
    ('tokenizer.json', 100_000),
    ('vocabulary.txt', 100_000),
    ('model.bin', 1_400_000_000),
)
WHISPER_DOWNLOAD_BYTES = {
    'config.json': 2257, 'tokenizer.json': 2_203_239, 'vocabulary.txt': 459_861, 'model.bin': 1_527_906_378,
}
WHISPER_RECEIPT = '.miraa-weights.json'
# Pin downloads only. Local conversions can differ and UI polls must not rehash 1.5 GB.
WHISPER_HF_ROOT = 'https://huggingface.co/Systran/faster-whisper-medium/resolve/'
WHISPER_OFFICIAL = WHISPER_HF_ROOT + '08e178d48790749d25932bbc082711ddcfdfbc4f/'
WHISPER_DOWNLOAD_SHA256 = {
    'config.json': '3622a2ddc41ec0e0fd4e68c13c6830f03b90c38d89aaad184de02c8c642cf807',
    'tokenizer.json': 'fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab',
    'model.bin': '9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae',
    'vocabulary.txt': '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913',
}
FFMPEG_MIN_BYTES = 10_000_000
DEMUCS_FILENAME = '955717e8-8726e21a.th'
DEMUCS_MIN_BYTES = 80_000_000
DEMUCS_SHA_PREFIX = '8726e21a'

TRANSFER_SPECS = (
    ('Crypto', 'Crypto.Cipher.AES', 'pycryptodome>=3.19,<5'),
    ('zeroconf', 'zeroconf', 'zeroconf>=0.130,<1'),
    ('ifaddr', 'ifaddr', 'ifaddr>=0.2,<1'),
)
PROCESS_SPECS = (
    ('torch', 'torch', 'torch>=2.1,<3'),
    ('torchaudio', 'torchaudio', 'torchaudio>=2.1,<3'),
    ('numpy', 'numpy', 'numpy>=1.24,<3'),
    ('soundfile', 'soundfile', 'soundfile>=0.12,<1'),
    ('scipy', 'scipy', 'scipy>=1.10,<2'),
    ('numba', 'numba', 'numba>=0.58,<1'),
    ('ctranslate2', 'ctranslate2', 'ctranslate2>=4.0,<5'),
    ('faster_whisper', 'faster_whisper', 'faster-whisper>=1.0,<2'),
    ('stable_whisper', 'stable_whisper', 'stable-ts>=2.16,<3'),
    ('demucs', 'demucs', 'demucs>=4.0,<5'),
)

TRANSFER_MODULES = tuple(spec[0] for spec in TRANSFER_SPECS)
PROCESS_MODULES = tuple(spec[0] for spec in PROCESS_SPECS)
TRANSFER_PACKAGES = [spec[2] for spec in TRANSFER_SPECS]
PROCESS_PACKAGES = [spec[2] for spec in PROCESS_SPECS]
PIP_PACKAGES = TRANSFER_PACKAGES + PROCESS_PACKAGES
MODULE_TO_PACKAGE = {mod: pkg for mod, _, pkg in (TRANSFER_SPECS + PROCESS_SPECS)}

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE = {}
_DEMUCS_LOCK = threading.Lock()
_VERIFIED_DEMUCS = None
_WHISPER_LOCK = threading.Lock()
_WHISPER_CHECK = None

MIRROR_PROFILES = {
    'auto_cn': {
        'label': '国内镜像优先（魔搭 ModelScope + 清华/中科大源，推荐）',
        'pypi': [
            ('清华 TUNA 源', 'https://pypi.tuna.tsinghua.edu.cn/simple'),
            ('中科大 USTC 源', 'https://pypi.mirrors.ustc.edu.cn/simple'),
            ('阿里云源', 'https://mirrors.aliyun.com/pypi/simple'),
            ('PyPI 官方源', 'https://pypi.org/simple'),
        ],
        'whisper': [
            ('ModelScope 魔搭社区', 'https://www.modelscope.cn/models/Systran/faster-whisper-medium/resolve/master/'),
            ('ModelScope 社区备份', 'https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/master/'),
            ('HF-Mirror 国内镜像', 'https://hf-mirror.com/Systran/faster-whisper-medium/resolve/main/'),
            ('HuggingFace 官方源', WHISPER_OFFICIAL),
        ],
        'demucs': [
            ('PyTorch 官方 CDN', 'https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th'),
            ('HF-Mirror 镜像', 'https://hf-mirror.com/camenduru/memo/resolve/main/955717e8-8726e21a.th'),
        ],
        'ffmpeg': [
            ('GitHub 国内加速 (ghfast)', 'https://ghfast.top/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('GitHub 国内加速 (ghproxy)', 'https://mirror.ghproxy.com/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('BtbN 官方发布', 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('gyan.dev 官方发布', 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'),
        ],
    },
    'ustc': {
        'label': '中科大 USTC 源 + 魔搭 ModelScope',
        'pypi': [
            ('中科大 USTC 源', 'https://pypi.mirrors.ustc.edu.cn/simple'),
            ('清华 TUNA 源', 'https://pypi.tuna.tsinghua.edu.cn/simple'),
            ('PyPI 官方源', 'https://pypi.org/simple'),
        ],
        'whisper': [
            ('ModelScope 魔搭社区', 'https://www.modelscope.cn/models/Systran/faster-whisper-medium/resolve/master/'),
            ('ModelScope 社区备份', 'https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/master/'),
            ('HF-Mirror 国内镜像', 'https://hf-mirror.com/Systran/faster-whisper-medium/resolve/main/'),
            ('HuggingFace 官方源', WHISPER_OFFICIAL),
        ],
        'demucs': [
            ('PyTorch 官方 CDN', 'https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th'),
            ('HF-Mirror 镜像', 'https://hf-mirror.com/camenduru/memo/resolve/main/955717e8-8726e21a.th'),
        ],
        'ffmpeg': [
            ('GitHub 国内加速 (ghfast)', 'https://ghfast.top/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('BtbN 官方发布', 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('gyan.dev 官方发布', 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'),
        ],
    },
    'tuna': {
        'label': '清华 TUNA 源 + 魔搭 ModelScope',
        'pypi': [
            ('清华 TUNA 源', 'https://pypi.tuna.tsinghua.edu.cn/simple'),
            ('中科大 USTC 源', 'https://pypi.mirrors.ustc.edu.cn/simple'),
            ('PyPI 官方源', 'https://pypi.org/simple'),
        ],
        'whisper': [
            ('ModelScope 魔搭社区', 'https://www.modelscope.cn/models/Systran/faster-whisper-medium/resolve/master/'),
            ('ModelScope 社区备份', 'https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/master/'),
            ('HF-Mirror 国内镜像', 'https://hf-mirror.com/Systran/faster-whisper-medium/resolve/main/'),
            ('HuggingFace 官方源', WHISPER_OFFICIAL),
        ],
        'demucs': [
            ('PyTorch 官方 CDN', 'https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th'),
            ('HF-Mirror 镜像', 'https://hf-mirror.com/camenduru/memo/resolve/main/955717e8-8726e21a.th'),
        ],
        'ffmpeg': [
            ('GitHub 国内加速 (ghfast)', 'https://ghfast.top/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('BtbN 官方发布', 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('gyan.dev 官方发布', 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'),
        ],
    },
    'official': {
        'label': '官方源（直连 HuggingFace / PyPI / GitHub）',
        'pypi': [
            ('PyPI 官方源', 'https://pypi.org/simple'),
        ],
        'whisper': [
            ('HuggingFace 官方源', WHISPER_OFFICIAL),
        ],
        'demucs': [
            ('PyTorch 官方源', 'https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th'),
        ],
        'ffmpeg': [
            ('BtbN 官方发布', 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'),
            ('gyan.dev 官方发布', 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'),
        ],
    },
}

CORE_ARCHITECTURE = {
    'core_features': [
        {
            'name': '字幕处理核心',
            'desc': '音频解码、歌曲人声分离、日语逐词对齐与中文字幕时间同步（workflow.py / engine）',
            'requires': 'Python 运行库 + FFmpeg + Whisper 模型（歌曲模式另需 Demucs 模型）',
        },
        {
            'name': '局域网 Miraa 投送核心',
            'desc': '扫描处理结果目录、mDNS 服务广播、AES 加密信封与断点续传下载（drop_protocol.py）',
            'requires': 'Python 基础投送库 + FFmpeg / FFprobe（仅读取时长与生成封面）',
        },
    ],
    'dist_note': '分发轻量包时可只保留程序代码与基础框架，1.4 GB 以上的 Whisper/Demucs 模型及 FFmpeg 可在首次启动时由国内镜像按需补全。',
}


class DependencyError(ValueError):
    def __init__(self, component, title, message):
        super().__init__(message)
        self.component = component
        self.title = title
        self.message = message


def _run_hidden(cmd, timeout=6):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def test_ffmpeg_pair(path_input):
    """Validate an ffmpeg.exe path or directory containing ffmpeg.exe & ffprobe.exe."""
    if not path_input:
        raise ValueError('未提供 FFmpeg 路径。')
    candidate = Path(str(path_input).strip().strip('"').strip("'"))
    if candidate.is_dir():
        ffmpeg_exe = candidate / 'ffmpeg.exe'
        ffprobe_exe = candidate / 'ffprobe.exe'
    elif candidate.is_file():
        ffmpeg_exe = candidate
        ffprobe_exe = candidate.with_name('ffprobe.exe')
    else:
        raise ValueError(f'路径不存在：{candidate}')

    if not ffmpeg_exe.is_file():
        raise ValueError(f'未找到 ffmpeg.exe：{ffmpeg_exe}')
    if not ffprobe_exe.is_file():
        raise ValueError(f'同目录下未找到配套的 ffprobe.exe：{ffprobe_exe}')

    try:
        res_ff = _run_hidden([str(ffmpeg_exe), '-version'], timeout=6)
        res_fp = _run_hidden([str(ffprobe_exe), '-version'], timeout=6)
    except Exception as error:
        raise ValueError(f'无法运行 FFmpeg：{error}')
    if res_ff.returncode != 0 or res_fp.returncode != 0:
        detail = (res_ff.stderr or res_fp.stderr or '').strip()[:200]
        raise ValueError(f'FFmpeg 执行测试返回错误：{detail or "exit code != 0"}')

    version_line = (res_ff.stdout.splitlines()[0] if res_ff.stdout else 'FFmpeg 可用').strip()
    return {
        'ok': True,
        'ffmpeg': str(ffmpeg_exe.resolve()),
        'ffprobe': str(ffprobe_exe.resolve()),
        'version': version_line,
    }


def discover_ffmpeg_candidates(settings=None):
    """Collect ordered FFmpeg candidates: custom -> bundled -> PATH -> common Windows dirs."""
    return iter_ffmpeg_candidates(settings)


def resolve_active_ffmpeg(settings=None):
    """Return active tested FFmpeg info or None if none valid."""
    for source, path_obj in discover_ffmpeg_candidates(settings):
        try:
            info = test_ffmpeg_pair(path_obj)
            info['source'] = source
            return info
        except ValueError:
            continue
    return None


def sync_active_ffmpeg(settings):
    """Ensure settings['ffmpeg'] matches resolve_active_ffmpeg when a working binary exists."""
    if not settings:
        return None
    active = resolve_active_ffmpeg(settings)
    if active:
        settings['ffmpeg'] = active['ffmpeg']
    return active


def configure_ffmpeg(path_str, settings):
    """Set or clear custom FFmpeg path after verifying it executes properly."""
    cleaned = str(path_str or '').strip().strip('"').strip("'")
    if not cleaned:
        settings['custom_ffmpeg'] = ''
        active = resolve_active_ffmpeg(settings)
        settings['ffmpeg'] = active['ffmpeg'] if active else str(BASE / 'bin' / 'ffmpeg.exe')
        save_settings(settings)
        return {'cleared': True, 'active': active}

    info = test_ffmpeg_pair(cleaned)
    settings['custom_ffmpeg'] = info['ffmpeg']
    settings['ffmpeg'] = info['ffmpeg']
    save_settings(settings)
    info['source'] = '用户指定路径'
    return {'cleared': False, 'active': info}


def _resolve_python_exe(settings):
    configured = (settings.get('python') or '').strip() if settings else ''
    if configured:
        cand = Path(configured)
        if cand.is_file() or (settings and not settings.get('portable', True)):
            return cand
    bundled = BASE / 'runtime' / 'python.exe'
    if bundled.is_file():
        return bundled
    if sys.executable and Path(sys.executable).is_file():
        return Path(sys.executable).absolute()
    return bundled


def _probe_python_imports(py_exe, force_probe=False):
    py_exe = Path(py_exe)
    all_mods = TRANSFER_MODULES + PROCESS_MODULES
    if not py_exe.is_file():
        return False, {m: f'未找到 Python 解释器：{py_exe}' for m in all_mods}

    # Resolving a venv's symlink would run the system Python without its packages.
    interpreter = str(py_exe.absolute())
    site_dir = py_exe.parent / 'Lib' / 'site-packages'
    if not site_dir.is_dir():
        site_dir = py_exe.parent.parent / 'Lib' / 'site-packages'
    try:
        site_mtime = site_dir.stat().st_mtime_ns if site_dir.is_dir() else 0
    except OSError:
        site_mtime = 0
    cache_key = (interpreter, site_mtime)

    # A processing request may arrive while the newly opened UI is checking
    # dependencies. Share the same import subprocess, even for concurrent calls.
    with _PROBE_LOCK:
        if not force_probe and cache_key in _PROBE_CACHE:
            return _PROBE_CACHE[cache_key]
        result = _run_import_probe(interpreter, all_mods)
        _PROBE_CACHE.clear()
        _PROBE_CACHE[cache_key] = result
        return result


def _run_import_probe(interpreter, all_mods):
    specs_payload = json.dumps([(key, imp) for key, imp, _ in (TRANSFER_SPECS + PROCESS_SPECS)])
    probe_code = (
        "import importlib, json, sys\n"
        "bad = {}\n"
        "for key, imp in json.loads(sys.argv[1]):\n"
        "    try:\n"
        "        importlib.import_module(imp)\n"
        "    except Exception as exc:\n"
        "        bad[key] = f'{type(exc).__name__}: {str(exc)[:160]}'\n"
        "print(json.dumps(bad, ensure_ascii=False))\n"
    )
    flags = ['-I'] if Path(interpreter).is_relative_to(BASE) else []
    try:
        res = _run_hidden([interpreter, *flags, '-X', 'utf8', '-c', probe_code, specs_payload], timeout=25)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f'exit {res.returncode}').strip()[:200]
            result = (False, {m: err for m in all_mods})
        else:
            bad = json.loads((res.stdout or '{}').strip() or '{}')
            result = (True, bad)
    except Exception as exc:
        result = (False, {m: str(exc)[:200] for m in all_mods})

    return result


def _check_python_components(settings, force_probe=False):
    py_exe = _resolve_python_exe(settings)
    py_ok, bad_map = _probe_python_imports(py_exe, force_probe=force_probe)
    src_label = '本地 runtime 目录' if py_exe.is_relative_to(BASE) else '外部系统 Python'

    missing_transfer = [m for m in TRANSFER_MODULES if m in bad_map]
    missing_process = [m for m in PROCESS_MODULES if m in bad_map]

    def format_bad(mods):
        return '；'.join(f'{m}（{bad_map[m]}）' for m in mods if m in bad_map)

    tr_ok = py_ok and not missing_transfer
    if not py_ok:
        tr_detail = bad_map.get(TRANSFER_MODULES[0], f'未找到 Python 解释器：{py_exe}')
    elif missing_transfer:
        tr_detail = '不可用运行库：' + format_bad(missing_transfer)
    else:
        tr_detail = f'投送通信库完整（{len(TRANSFER_MODULES)} 项已验证可导入）'

    pr_ok = py_ok and not missing_process
    if not py_ok:
        pr_detail = bad_map.get(PROCESS_MODULES[0], f'未找到 Python 解释器：{py_exe}')
    elif missing_process:
        pr_detail = '不可用运行库：' + '、'.join(missing_process)
        first_err = bad_map.get(missing_process[0], '')
        if first_err and 'No module named' not in first_err:
            pr_detail += f'（示例异常：{first_err}）'
    else:
        pr_detail = f'字幕对齐运行库完整（{len(PROCESS_MODULES)} 项已验证可导入）'

    comp_transfer = {
        'id': 'python_transfer',
        'name': 'Python 投送基础库',
        'required_level': '投送与处理必需',
        'affected_features': '运行本地界面，并通过局域网向手机 Miraa 投送处理结果',
        'ok': tr_ok,
        'status_text': '已就绪' if tr_ok else '缺失或异常',
        'detail': tr_detail,
        'path': str(py_exe),
        'source': src_label,
        'size_mb': 8.0 if not tr_ok else None,
        'missing_modules': missing_transfer,
        'can_reinstall': True,
        'can_import_local': False,
    }
    comp_process = {
        'id': 'python_process',
        'name': 'Python 字幕对齐运行库',
        'required_level': '字幕处理必需',
        'affected_features': '歌曲人声分离与日语逐词对齐',
        'ok': pr_ok,
        'status_text': '已就绪' if pr_ok else '缺失或异常',
        'detail': pr_detail,
        'path': str(py_exe),
        'source': src_label,
        'size_mb': None,
        'missing_modules': missing_process,
        'can_reinstall': True,
        'can_import_local': False,
    }
    return comp_transfer, comp_process


def _check_ffmpeg(settings):
    active = resolve_active_ffmpeg(settings)
    custom = (settings.get('custom_ffmpeg') or '').strip()
    custom_error = ''
    if custom:
        try:
            test_ffmpeg_pair(custom)
        except ValueError as err:
            custom_error = str(err)

    discovered = []
    for source, path_obj in discover_ffmpeg_candidates(settings):
        try:
            res = test_ffmpeg_pair(path_obj)
            discovered.append({'source': source, 'ffmpeg': res['ffmpeg'], 'version': res['version']})
        except ValueError:
            pass

    ok = active is not None and not custom_error
    if custom_error:
        status_text = '指定路径无效'
        detail = custom_error
        path_val = custom
        source_val = '用户指定路径'
    elif active:
        status_text = '已就绪'
        detail = active['version']
        path_val = active['ffmpeg']
        source_val = active['source']
    else:
        status_text = '未检测到可用 FFmpeg'
        detail = '包内 bin 目录与系统 PATH 均未找到可用的 ffmpeg.exe + ffprobe.exe'
        path_val = str(BASE / 'bin' / 'ffmpeg.exe')
        source_val = '未找到'

    return {
        'id': 'ffmpeg',
        'name': 'FFmpeg 音视频工具',
        'required_level': '必需',
        'affected_features': '用来处理音频、读取视频时长并生成封面图',
        'ok': ok,
        'status_text': status_text,
        'detail': detail,
        'path': path_val,
        'source': source_val,
        'size_mb': round(Path(path_val).stat().st_size / (1024 * 1024), 1) if Path(path_val).is_file() else None,
        'discovered': discovered,
        'can_reinstall': True,
        'can_import_local': False,
    }


def _model_identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _verify_whisper_json(filename, path, cancel_event=None):
    try:
        with path.open(encoding='utf-8-sig') as stream:
            data = json.load(stream)
    except (ValueError, RecursionError) as error:
        raise ValueError(f'{filename} 不是有效的 JSON 文件。') from error
    if not isinstance(data, dict) or not data or 'error' in data:
        raise ValueError(f'{filename} 的模型配置格式不正确。')
    if filename == 'config.json':
        fields = ('lang_ids', 'suppress_ids', 'alignment_heads')
        if not any(isinstance(data.get(key), list) for key in fields):
            raise ValueError('config.json 缺少 Whisper 模型配置。')
    if filename == 'tokenizer.json' and not isinstance(data.get('model'), dict):
        raise ValueError('tokenizer.json 缺少分词器配置。')


@lru_cache(maxsize=8)
def _installed_json_ok(path, identity):
    # Polling the wizard should not parse the full tokenizer on every refresh.
    try:
        _verify_whisper_json(path.name, path)
    except ValueError:
        return False
    return _model_identity(path.stat()) == identity


def _verify_whisper_binary(path):
    """Walk CTranslate2 v6 records without importing the inference stack or loading tensors."""
    with path.open('rb') as stream:
        def read(length):
            value = stream.read(length)
            if len(value) != length:
                raise ValueError('model.bin 文件不完整。')
            return value

        def number(length=4):
            return int.from_bytes(read(length), 'little')

        def name():
            value = read(number(2))
            if not value.endswith(b'\0'):
                raise ValueError('model.bin 包含无效的变量名。')
            return value[:-1]

        # See CTranslate2's ModelSpec._serialize. Skip each tensor by its byte
        # count but require the complete variable and alias tables at EOF.
        if number() != 6 or name() != b'WhisperSpec' or not 1 <= number() <= 3:
            raise ValueError('model.bin 不是支持的 CTranslate2 Whisper 模型。')
        # CTranslate2 v6 dtype IDs: float32, int8, int16, int32, float16, bfloat16.
        item_sizes = (4, 1, 2, 4, 2, 2)
        missing = {b'encoder', b'decoder'}
        for _ in range(number()):
            missing.discard(name().split(b'/', 1)[0])
            elements = 1
            for _axis in range(number(1)):
                elements *= number()
            dtype, size = number(1), number()
            if dtype >= len(item_sizes) or elements * item_sizes[dtype] != size:
                raise ValueError('model.bin 张量类型或数据长度无效。')
            stream.seek(size, os.SEEK_CUR)
        for _ in range(number()):
            name()
            name()
        if stream.read(1) or missing:
            raise ValueError('model.bin 的编码器或解码器数据不完整。')


def _write_whisper_receipt(path, record):
    """Replace the receipt atomically, closing the temporary file first on Windows."""
    tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                      prefix=path.name + '.', suffix='.tmp', delete=False)
    staged = Path(tmp.name)
    try:
        with tmp:
            json.dump(record, tmp)
        staged.replace(path)
    finally:
        with suppress(OSError):
            staged.unlink(missing_ok=True)


def _whisper_weights_ok(path, identity, force_probe):
    """Imported conversions have their own digest. Older installations have no receipt."""
    global _WHISPER_CHECK
    receipt_path = path.with_name(WHISPER_RECEIPT)
    try:
        original = receipt_path.read_text(encoding='utf-8')
        record = json.loads(original)
        if not isinstance(record, dict):
            return False
    except FileNotFoundError:
        record = None
    key = (path, identity, record)
    if not force_probe and _WHISPER_CHECK and _WHISPER_CHECK[0] == key:
        return _WHISPER_CHECK[1]
    refresh_identity = False
    if record is None:
        try:
            _verify_whisper_binary(path)
            ok = True
        except ValueError:
            ok = False
    elif record.get('source') in ('official', 'local'):
        expected = record.get('sha256')
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            return False
        if record['source'] == 'official' and expected != WHISPER_DOWNLOAD_SHA256['model.bin']:
            return False
        refresh_identity = record.get('identity') != list(identity)
        ok = (not refresh_identity and not force_probe) or _sha256(path) == expected
    else:
        ok = False
    ok = ok and _model_identity(path.stat()) == identity
    if ok and refresh_identity:
        # A portable copy keeps the digest but gets a new file identity.
        # Don't overwrite a receipt replaced during the potentially long hash.
        if receipt_path.read_text(encoding='utf-8') != original:
            return False
        updated = dict(record, identity=list(identity))
        try:
            _write_whisper_receipt(receipt_path, updated)
        except OSError:
            # Read-only media can still reuse the verification in this process.
            pass
        else:
            key = (path, identity, updated)
    _WHISPER_CHECK = (key, ok)
    return ok


def _publish_whisper(files, *, local=False):
    """Commit the receipt last, so a write failure rolls the whole set back."""
    model = next((src for src in files if src.name == 'model.bin'), None)
    if model is None:
        return publish_files(files)
    # Local imports checked the staged binary structure. Official downloads
    # already passed the pinned SHA-256 check inside the mirror loop.
    digest = _sha256(model) if local else WHISPER_DOWNLOAD_SHA256['model.bin']
    dest = files[model]

    def record():
        receipt = {'source': 'local' if local else 'official', 'sha256': digest,
                   'identity': _model_identity(dest.stat())}
        _write_whisper_receipt(dest.with_name(WHISPER_RECEIPT), receipt)

    # Keep a concurrent status check from refreshing the old receipt mid-install.
    with _WHISPER_LOCK:
        publish_files(files, verify=record)


def _whisper_file_size(path, min_size, force_probe=False):
    """Return usable bytes, or zero for a missing, unreadable or broken file."""
    try:
        # An install can finish while we wait. Read the identity and size
        # under the same lock as the receipt so both refer to the same model.
        with _WHISPER_LOCK if path.name == 'model.bin' else nullcontext():
            stat = path.stat()
            if not S_ISREG(stat.st_mode) or stat.st_size < min_size:
                return 0
            if path.suffix == '.json' and not _installed_json_ok(path.absolute(), _model_identity(stat)):
                return 0
            if path.name == 'model.bin' and not _whisper_weights_ok(path.absolute(), _model_identity(stat), force_probe):
                return 0
            return stat.st_size
    except (OSError, ValueError):
        return 0


def _check_whisper_model(settings, force_probe=False):
    models_root = Path(settings.get('models') or (BASE / 'models'))
    target_dir = models_root / 'faster_whisper' / 'medium'
    missing = []
    corrupt = []
    total_bytes = 0
    for filename, min_size in WHISPER_FILES:
        fp = target_dir / filename
        size = _whisper_file_size(fp, min_size, force_probe)
        if size:
            total_bytes += size
        elif fp.is_file():
            corrupt.append(filename)
        else:
            missing.append(filename)

    ok = not missing and not corrupt
    if ok:
        status_text = '已就绪'
        detail = f'模型完整（约 {total_bytes / (1024**3):.2f} GB）'
    elif corrupt:
        status_text = '模型文件不完整'
        detail = '以下文件损坏或未下载完：' + '、'.join(corrupt)
    else:
        status_text = '未安装'
        detail = '缺少模型文件：' + '、'.join(missing)

    display_bytes = total_bytes if ok else sum(WHISPER_DOWNLOAD_BYTES[name] for name in missing + corrupt)
    return {
        'id': 'whisper_model',
        'name': 'Faster-Whisper 日语对齐模型',
        'required_level': '字幕处理必需',
        'affected_features': '将日语字幕逐词对齐到音频',
        'ok': ok,
        'status_text': status_text,
        'detail': detail,
        'path': str(target_dir),
        'source': '本地 models 目录' if ok else '待下载或导入',
        'size_mb': round(display_bytes / (1024 * 1024), 4),
        'can_reinstall': True,
        'can_import_local': True,
    }


def _verify_demucs(path, cancel_event=None):
    if path.stat().st_size < DEMUCS_MIN_BYTES:
        raise ValueError('Demucs 模型文件过小，请重新下载。')
    digest = _sha256(path, cancel_event)
    if not digest.startswith(DEMUCS_SHA_PREFIX):
        raise ValueError(f'Demucs 模型 SHA256 校验失败（{digest[:12]}），请重新下载 {DEMUCS_FILENAME}。')


def _check_demucs_model(settings, force_probe=False):
    global _VERIFIED_DEMUCS
    models_root = Path(settings.get('models') or (BASE / 'models'))
    fp = models_root / 'torch' / 'hub' / 'checkpoints' / DEMUCS_FILENAME
    if not fp.is_file():
        ok = False
        status_text = '未安装'
        detail = f'缺少歌曲人声分离权重 {DEMUCS_FILENAME}'
        size_mb = 80.2
    else:
        size_mb = None
        try:
            # Ordinary UI polls share one successful check. Repair always re-reads the file.
            with _DEMUCS_LOCK:
                stat = fp.stat()
                size_mb = round(stat.st_size / (1024 * 1024), 1)
                identity = _model_identity(stat)
                key = (fp.absolute(), identity)
                if force_probe or key != _VERIFIED_DEMUCS:
                    _VERIFIED_DEMUCS = None
                    _verify_demucs(fp)
                    if _model_identity(fp.stat()) != identity:
                        raise ValueError('Demucs 模型文件在校验期间发生变化，请重试。')
                    _VERIFIED_DEMUCS = key
        except (OSError, ValueError) as error:
            ok = False
            status_text = '模型文件校验失败'
            detail = str(error)
        else:
            ok = True
            status_text = '已就绪'
            detail = f'HTDemucs 人声分离权重完整（{size_mb} MB）'

    return {
        'id': 'demucs_model',
        'name': 'HTDemucs 人声分离模型',
        'required_level': '歌曲模式必需',
        'affected_features': '在歌曲模式下分离人声和背景音乐',
        'ok': ok,
        'status_text': status_text,
        'detail': detail,
        'path': str(fp),
        'source': '本地 models 目录' if ok else '待下载或导入（约 80 MB）',
        'size_mb': size_mb,
        'can_reinstall': True,
        'can_import_local': True,
    }


def check_all_dependencies(settings, force_probe=False):
    py_tr, py_pr = _check_python_components(settings, force_probe=force_probe)
    ff = _check_ffmpeg(settings)
    wh = _check_whisper_model(settings, force_probe=force_probe)
    dm = _check_demucs_model(settings, force_probe=force_probe)
    components = [py_tr, py_pr, ff, wh, dm]

    ready_for_share = py_tr['ok'] and ff['ok']
    ready_for_dialogue = py_tr['ok'] and py_pr['ok'] and ff['ok'] and wh['ok']
    ready_for_song = ready_for_dialogue and dm['ok']
    missing_required = [c['id'] for c in components if not c['ok']]
    missing_share = [c['id'] for c in (py_tr, ff) if not c['ok']]

    return {
        'architecture': CORE_ARCHITECTURE,
        'components': components,
        'summary': {
            'ready_for_share': ready_for_share,
            'ready_for_dialogue': ready_for_dialogue,
            'ready_for_song': ready_for_song,
            'missing_required': missing_required,
            'missing_share': missing_share,
            'all_core_ready': len(missing_required) == 0,
        },
        'mirror_profiles': [
            {'id': key, 'label': val['label']} for key, val in MIRROR_PROFILES.items()
        ],
        'active_mirror': settings.get('mirror_profile', 'auto_cn'),
    }


def diagnose_for_action(action, settings, mode='song'):
    """Pre-flight check before starting processing or sharing; raises DependencyError with clear remediation."""
    status = check_all_dependencies(settings)
    by_id = {c['id']: c for c in status['components']}

    ff = by_id['ffmpeg']
    if ff['ok'] and settings is not None:
        settings['ffmpeg'] = ff['path']
    py_tr = by_id['python_transfer']
    if py_tr['ok'] and settings is not None:
        settings['python'] = py_tr['path']

    if action == 'share':
        if not py_tr['ok']:
            raise DependencyError(
                'python_transfer',
                '缺少局域网投送运行库',
                f"无法启动“局域网投送”：{py_tr['detail']}。请打开【高级 → 初始化与环境检查】安装“Python 投送基础库”。",
            )
        if not ff['ok']:
            raise DependencyError(
                'ffmpeg',
                '缺少或无法使用 FFmpeg',
                f"无法启动“局域网投送”：投送前需要 FFmpeg/FFprobe 读取视频时长并生成封面（{ff['detail']}）。请在初始化界面自动检测、指定本机 FFmpeg 目录或一键下载。",
            )
        return

    if action == 'process':
        if not py_tr['ok']:
            raise DependencyError(
                'python_transfer',
                '缺少基础 Python 运行库',
                f"无法开始“字幕处理”：{py_tr['detail']}。请前往初始化界面安装。",
            )
        py_pr = by_id['python_process']
        if not py_pr['ok']:
            raise DependencyError(
                'python_process',
                '缺少字幕处理 Python 运行库',
                f"无法开始“字幕处理”：{py_pr['detail']}。请前往初始化界面从国内镜像安装。",
            )
        if not ff['ok']:
            raise DependencyError(
                'ffmpeg',
                '缺少或无法使用 FFmpeg',
                f"无法开始“字幕处理”：音频解码需要 FFmpeg（{ff['detail']}）。请前往初始化界面指定本机 FFmpeg 或下载安装。",
            )
        wh = by_id['whisper_model']
        if not wh['ok']:
            raise DependencyError(
                'whisper_model',
                '缺少 Faster-Whisper 日语对齐模型',
                f"无法开始“字幕处理”：缺少日语逐词对齐模型（{wh['detail']}）。请前往初始化界面下载，或导入电脑上已有的模型文件夹。",
            )
        if mode == 'song':
            dm = by_id['demucs_model']
            if not dm['ok']:
                raise DependencyError(
                    'demucs_model',
                    '缺少 HTDemucs 人声分离模型',
                    f"无法以“歌曲模式”处理：缺少人声分离模型（{dm['detail']}）。可在初始化界面补全该模型（约 80 MB），或在高级设置中切换为“对话模式”直接对齐。",
                )


def classify_runtime_error(error, settings, mode='song'):
    """Convert raw runtime errors into structured DependencyError if a required dependency is broken."""
    if isinstance(error, DependencyError):
        return error
    text = str(error)
    try:
        diagnose_for_action('process' if mode else 'share', settings, mode or 'song')
    except DependencyError as dep_err:
        return dep_err

    if '对齐模型缺失' in text:
        return DependencyError('whisper_model', 'Whisper 模型异常', text)
    if '分离模型缺失' in text:
        return DependencyError('demucs_model', 'Demucs 模型异常', text)
    if 'ffmpeg' in text.lower() or 'ffprobe' in text.lower() or '无法读取音视频' in text:
        return DependencyError('ffmpeg', 'FFmpeg 执行异常', f'{text}（可在初始化界面重新测试或重装 FFmpeg）')
    return None


def _sha256(path, cancel_event=None):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError('用户已取消校验。')
            digest.update(block)
    return digest.hexdigest()


def import_local_model(component, source_path, settings):
    """Import user-provided local Whisper folder or Demucs .th file into models/."""
    src = Path(str(source_path or '').strip().strip('"').strip("'"))
    models_root = Path(settings.get('models') or (BASE / 'models'))
    if component == 'whisper_model':
        if src.is_file() and src.name == 'model.bin':
            src = src.parent
        if not src.is_dir():
            raise ValueError('请选择包含 model.bin 的 faster-whisper-medium 文件夹。')
        for filename, min_size in WHISPER_FILES:
            fp = src / filename
            if not fp.is_file() or fp.stat().st_size < min_size:
                raise ValueError(f'所选文件夹缺少或损坏文件：{filename}')
        dest = models_root / 'faster_whisper' / 'medium'
        dest.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            stage = Path(tmp)
            for filename, min_size in WHISPER_FILES:
                shutil.copy2(src / filename, stage / filename)
                if not _whisper_file_size(stage / filename, min_size):
                    raise ValueError(f'导入的模型文件损坏：{filename}')
            _publish_whisper({stage / name: dest / name for name, _ in WHISPER_FILES}, local=True)
        return {'ok': True, 'path': str(dest)}

    if component == 'demucs_model':
        if not src.is_file() or src.stat().st_size < DEMUCS_MIN_BYTES:
            raise ValueError('请选择完整的 HTDemucs 模型文件（955717e8-8726e21a.th，约 80 MB）。')
        dest_dir = models_root / 'torch' / 'hub' / 'checkpoints'
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / DEMUCS_FILENAME
        with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
            staged = Path(tmp) / DEMUCS_FILENAME
            shutil.copy2(src, staged)
            _verify_demucs(staged)
            staged.replace(dest)
        return {'ok': True, 'path': str(dest)}

    raise ValueError('该组件不支持本地导入。')


class _LocalInstallError(RuntimeError):
    """Changing mirrors cannot fix a local storage failure."""


def _extract_ffmpeg(archive, cancel_event, *, stage):
    """Read every member to EOF for its CRC, writing only the two tools."""
    required = {'ffmpeg.exe', 'ffprobe.exe'}
    try:
        with zipfile.ZipFile(archive) as zf:
            extracted = set()
            for member in zf.infolist():
                if member.is_dir():
                    continue
                name = Path(member.filename).name.lower()
                if name in required:
                    if not member.file_size or name in extracted:
                        raise ValueError(f'FFmpeg 压缩包内 {name} 为空或重复。')
                    extracted.add(name)
                with zf.open(member) as src, ((stage / name).open('wb') if name in required else nullcontext()) as dst:
                    while chunk := src.read(1024 * 1024):
                        if cancel_event.is_set():
                            raise RuntimeError('用户已取消安装。')
                        if dst:
                            dst.write(chunk)
            if extracted != required:
                raise ValueError('压缩包内未找到 ffmpeg.exe 或 ffprobe.exe。')
        if cancel_event.is_set():
            raise RuntimeError('用户已取消安装。')
        test_ffmpeg_pair(stage)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as error:
        raise ValueError('FFmpeg 压缩包损坏或不受支持。') from error
    except OSError as error:
        raise _LocalInstallError(f'读写 FFmpeg 临时文件失败：{error}') from error


def _install_ffmpeg_pair(stage_dir, bin_dir, *, verified=False):
    """Validate staged FFmpeg binaries and atomically swap them into bin_dir with rollback on failure."""
    if not verified:
        test_ffmpeg_pair(stage_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    # The source may be in a system temp directory on a different volume.
    with tempfile.TemporaryDirectory(dir=bin_dir) as tmp:
        files = {}
        for name in ('ffmpeg.exe', 'ffprobe.exe'):
            staged = Path(tmp) / name
            shutil.copy2(stage_dir / name, staged)
            files[staged] = bin_dir / name

        info = {}

        def verify():
            info.update(test_ffmpeg_pair(bin_dir))

        publish_files(files, verify=verify)
        return info


# Limit *inactivity*, not the duration of a large wheel download.
PIP_IDLE_SECONDS = 600


class PipIdleTimeout(TimeoutError):
    """A mirror can be retried after pip has stopped making progress."""


def _installer_text(text):
    """Keep host and package names, never URL credentials or signed download links."""
    def public_url(match):
        try:
            url = urlsplit(match[0])
        except ValueError:
            return '[链接]'
        filename = url.path.rsplit('/', 1)[-1]
        suffix = '/' + filename if filename.endswith(('.whl', '.metadata', '.zip', '.tar.gz')) else ''
        return url.scheme + '://' + url.netloc.rsplit('@', 1)[-1] + suffix

    text = re.sub(r'''(?i)\b(?:https?|ftp)://[^\s'"<>]+''', public_url, text)
    text = re.sub(r'(?i)\b(bearer|basic)\s+\S+', r'\1 ***', text)
    text = re.sub(r'(?i)(\b(?:[\w-]*token|password|api[_-]?key|signature|secret)\s*[:=]\s*)[^\s&,;]+',
                  r'\1***', text)
    return text if len(text) <= 600 else text[:599] + '…'


def _pip_download_sizes(work):
    """Older pip versions can download silently. Inspect only this child's staging files."""
    sizes = {}
    try:
        for folder in work.iterdir():
            if not folder.name.startswith(('pip-unpack-', 'pip-download-')) or folder.is_symlink():
                continue
            try:
                for file in folder.iterdir():
                    if not file.is_symlink() and file.is_file():
                        sizes[file] = file.stat().st_size
            except OSError:
                continue  # pip can move or remove a directory while we sample it
    except OSError:
        pass
    return sizes


class _PipProgress:
    """Track the current transfer. pip doesn't know the total installation size."""
    def __init__(self, installer):
        self.installer = installer
        self.package = ''
        self.received = None
        self.last_sample = None
        self.last_line = None
        self.sizes = {}
        self.raw = False
        self.downloading = True

    def _show(self, message, speed=0.0):
        with self.installer.lock:
            self.installer.message = message
            self.installer.speed_mb = speed

    def _stage(self, message):
        # Older pip can leave wheels in pip-unpack-* throughout installation.
        self.downloading = False
        self._show(message)

    def _transfer(self, received, total, now):
        if self.received == received:
            return False
        speed = 0.0
        if self.last_sample is not None and received > self.received:
            speed = (received - self.received) / max(0.05, now - self.last_sample) / (1024 ** 2)
        self.received, self.last_sample = received, now
        amount = f'{received / (1024 ** 2):.1f}'
        if total:
            amount += f' / {total / (1024 ** 2):.1f}'
        if total and received >= total:
            self._show(f'{self.package or "依赖包"} 下载完成 · {amount} MB')
        else:
            self._show(f'下载 {self.package or "依赖包"} · {amount} MB', speed)
        return True

    def line(self, text, now):
        # --progress-bar raw emits byte counters, including when total is unknown.
        progress = re.fullmatch(r'Progress (\d+) of (\d+|None)', text)
        if progress:
            self.raw = True
            total = 0 if progress[2] == 'None' else int(progress[2])
            return self.downloading and self._transfer(int(progress[1]), total, now)
        if not text or text == self.last_line:
            return False
        self.last_line = text
        self.installer._log(text)
        for prefix, label in (('Collecting ', '解析'), ('Downloading ', '下载'),
                              ('Using cached ', '复用缓存'), ('Processing ', '处理')):
            if text.startswith(prefix):
                # pip may print an absolute URL, local path or a package specifier.
                item = _installer_text(text[len(prefix):].split(' (', 1)[0])
                self.package = item.replace('\\', '/').rsplit('/', 1)[-1][:90]
                self.downloading = prefix in ('Collecting ', 'Downloading ')
                self.received = self.last_sample = None
                self._show(f'{label} {self.package}')
                return True
        if text.startswith('Installing collected packages:'):
            count = len(text.partition(':')[2].split(','))
            self._stage(f'依赖已就绪，正在安装 {count} 个依赖包…')
        elif text.startswith('Successfully installed'):
            self._stage('Python 依赖安装成功，正在结束 pip 进程…')
        elif text.startswith('Building wheels for collected packages:'):
            self._stage('正在构建依赖包…')
        elif text.startswith('Building wheel for '):
            self._stage('正在构建 ' + _installer_text(text[len('Building wheel for '):].split(' (', 1)[0])[:90])
        elif text.startswith(('Installing build dependencies', 'Getting requirements to build wheel')):
            self._stage('正在准备安装所需的构建依赖…')
        elif text.startswith('Preparing metadata'):
            self._stage('正在准备依赖包信息…')
        return True

    def sample(self, work, now):
        sizes = _pip_download_sizes(work)
        changed = False
        for path, size in sizes.items():
            if size > self.sizes.get(path, 0):
                changed = True
                if self.downloading and not self.raw:
                    if self.package != path.name:
                        self.received = self.last_sample = None
                        self.package = path.name
                    self._transfer(size, 0, now)
        self.sizes = sizes
        return changed


class DependencyInstaller:
    """Background downloader/installer with domestic mirrors and verified Range resume."""

    def __init__(self, settings_getter, on_complete=None, settings_updater=None):
        self.settings_getter = settings_getter
        self.on_complete = on_complete
        self.settings_updater = settings_updater
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self._active_proc = None
        self.active = False
        self.target = ''
        self.progress = 0.0
        self.indeterminate = False
        self.message = '空闲'
        self.speed_mb = 0.0
        self.mirror_name = ''
        self.error = ''
        self.logs = []

    def get_state(self):
        with self.lock:
            return {
                'active': self.active,
                'target': self.target,
                'progress': round(self.progress, 1),
                'indeterminate': self.indeterminate,
                'message': self.message,
                'speed_mb': round(self.speed_mb, 2),
                'mirror_name': self.mirror_name,
                'error': self.error,
                'logs': list(self.logs[-60:]),
            }

    def _log(self, text):
        with self.lock:
            self.logs.append(_installer_text(text))
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def _stage(self, message):
        with self.lock:
            self.message = message
            self.speed_mb = 0.0
            self._log(message)

    @staticmethod
    def _terminate_proc(proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass

    def cancel(self):
        self.cancel_event.set()
        with self.lock:
            proc = self._active_proc
            if self.active:
                self.message = '正在取消安装…'
        self._terminate_proc(proc)

    def _run_pip_command(self, cmd, log_path, idle_timeout=PIP_IDLE_SECONDS):
        """Supervise a child in a private scratch directory, preserving pip's HTTP cache."""
        if self.cancel_event.is_set():
            raise RuntimeError('用户已取消安装。')
        with tempfile.TemporaryDirectory(prefix='mra-', ignore_cleanup_errors=True) as tmp:
            # -u -X utf8 cover isolated Python. Also configure child build tools.
            env = dict(os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTHONUNBUFFERED='1',
                       PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PIP_NO_COLOR='1')
            with log_path.open('wb', buffering=0) as sink:
                proc = subprocess.Popen(
                    cmd, stdout=sink, stderr=subprocess.STDOUT, env=env,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            with self.lock:
                self._active_proc = proc
                self.indeterminate = True
            try:
                return self._watch_pip(proc, log_path, Path(tmp), idle_timeout)
            finally:
                self._terminate_proc(proc)
                with self.lock:
                    self._active_proc = None
                    self.speed_mb = 0.0
                    self.indeterminate = False

    def _watch_pip(self, proc, log_path, work, idle_timeout):
        progress = _PipProgress(self)
        last_activity = last_scan = time.monotonic()
        pending = b''
        with log_path.open('rb') as reader:
            while True:
                code = proc.poll()
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                now = time.monotonic()
                # A poll may stop in the middle of a line or a UTF-8 character.
                lines = (pending + reader.read()).replace(b'\r', b'\n').split(b'\n')
                pending = lines.pop() if code is None else b''
                for line in lines:
                    if progress.line(line.decode('utf-8', errors='replace').strip(), now):
                        last_activity = now
                if code is not None:
                    return code
                if now - last_scan >= 1 or now - last_activity >= idle_timeout:
                    if progress.sample(work, now):
                        last_activity = now
                    last_scan = now
                if now - last_activity >= idle_timeout:
                    raise PipIdleTimeout(f'pip 连续 {idle_timeout:g} 秒未收到新进度。')
                if now - last_activity >= 3:
                    with self.lock:
                        self.speed_mb = 0.0
                time.sleep(0.2)

    def _pip_install(self, cmd, log_path):
        code = self._run_pip_command([*cmd, '--progress-bar', 'raw'], log_path)
        # pip before 24.1 cannot emit byte counters. Only retry option rejection
        # here. A network failure goes directly to the next configured mirror.
        if code and log_path.is_file():
            with log_path.open('rb') as log:
                error = log.read(4096)
            if b'--progress-bar' in error and b'raw' in error and b'invalid choice' in error:
                self._log('当前 pip 版本没有字节进度输出，改用临时文件监测。')
                return self._run_pip_command([*cmd, '--progress-bar', 'off'], log_path)
        return code

    def start(self, target, mirror_profile='auto_cn', force=False):
        with self.lock:
            if self.active:
                raise ValueError('已有安装或下载任务正在进行，请稍候。')
            self.active = True
            self.target = target
            self.progress = 0.0
            self.indeterminate = False
            self.speed_mb = 0.0
            self.mirror_name = ''
            self.error = ''
            self.message = '正在准备下载/安装任务…'
            self.logs = []
            self.cancel_event.clear()

        def run():
            try:
                settings = self.settings_getter()
                profile = MIRROR_PROFILES.get(mirror_profile, MIRROR_PROFILES['auto_cn'])
                if target in ('all_missing', 'share_missing'):
                    status = check_all_dependencies(settings, force_probe=True)
                    missing = status['summary']['missing_share' if target == 'share_missing' else 'missing_required']
                    queue = [
                        c['id'] for c in status['components']
                        if c['id'] in missing and c['can_reinstall']
                    ]
                    if not queue:
                        with self.lock:
                            self.progress = 100.0
                            self.message = '所需依赖均已完整，无需安装。'
                        return
                else:
                    queue = [target]

                total_steps = len(queue)
                for idx, comp in enumerate(queue):
                    if self.cancel_event.is_set():
                        raise RuntimeError('已取消安装任务。')
                    self._install_one(comp, profile, settings, force=force, step_idx=idx, total_steps=total_steps)

                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                with self.lock:
                    self.progress = 100.0
                    self.speed_mb = 0.0
                    self.message = '依赖安装/修复完成！'
                self._log('全部选定依赖已安装并验证通过。')
            except Exception as error:
                with self.lock:
                    self.error = _installer_text(str(error))
                    self.message = '安装未完成：' + self.error
                self._log('错误：' + self.error)
            finally:
                with _PROBE_LOCK:
                    _PROBE_CACHE.clear()
                with self.lock:
                    self.active = False
                    self.indeterminate = False
                    self.speed_mb = 0.0
                    self._active_proc = None
                if self.on_complete:
                    self.on_complete()

        threading.Thread(target=run, daemon=True).start()
        return self.get_state()

    def _download_with_mirrors(self, urls, dest_path, min_bytes=0, label='', step_idx=0, total_steps=1,
                               weight=1.0, base_frac=0.0, expected_sha256='', verify=None):
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep v0.4.3's partial usable, but give every other URL a separate file.
        legacy_part = dest_path.with_name(dest_path.name + '.part')
        meta_path = dest_path.with_name(dest_path.name + '.part.meta')
        try:
            legacy_url = meta_path.read_text(encoding='utf-8').strip() if legacy_part.is_file() else ''
        except (OSError, UnicodeError):
            legacy_url = ''
        # v0.4.3 used the moving HF branch. The pinned digest verifies the combined file.
        if expected_sha256 and legacy_url.startswith(WHISPER_HF_ROOT + 'main/'):
            legacy_url = WHISPER_OFFICIAL + legacy_url.removeprefix(WHISPER_HF_ROOT + 'main/')
        mirrors = []
        for mirror_label, url in urls:
            key = hashlib.sha256(url.encode('utf-8')).hexdigest()
            part_path = legacy_part if url == legacy_url else dest_path.with_name(f'{dest_path.name}.{key}.part')
            mirrors.append((mirror_label, url, part_path))
        mirrors.sort(key=lambda entry: entry[2].stat().st_size if entry[2].is_file() else 0, reverse=True)
        last_err = None

        def validate(path):
            self._stage(f'正在校验 {label}…')
            if expected_sha256:
                digest = _sha256(path, self.cancel_event)
                if digest != expected_sha256.lower():
                    raise ValueError(f'下载文件 SHA256 校验失败（{digest[:12]}）')
            if verify:
                verify(path, self.cancel_event)

        for mirror_label, url, part_path in mirrors:
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            with self.lock:
                self.mirror_name = mirror_label
                self.message = f'正在从【{mirror_label}】下载 {label}…'
            self._log(f'正在从{mirror_label}下载 {label or dest_path.name}。')
            total = 0
            wrote = False
            try:
                known_total = None
                restarted = False
                verified = False
                while True:
                    if self.cancel_event.is_set():
                        raise RuntimeError('用户已取消下载。')
                    existing = part_path.stat().st_size if part_path.is_file() else 0
                    headers = {'User-Agent': f'Miraa-Assistant/{VERSION}'}
                    if existing > 0:
                        headers['Range'] = f'bytes={existing}-'
                    req = urllib.request.Request(url, headers=headers)
                    try:
                        response = urllib.request.urlopen(req, timeout=25)
                    except urllib.error.HTTPError as error:
                        if existing and error.code == 416 and not restarted:
                            error.close()
                            # Cancellation during hashing can leave a complete file.
                            if (expected_sha256 or verify) and existing >= min_bytes:
                                try:
                                    validate(part_path)
                                except ValueError:
                                    if self.cancel_event.is_set():
                                        raise RuntimeError('用户已取消校验。')
                                else:
                                    verified = True
                                    total = existing
                                    break
                            part_path.unlink(missing_ok=True)
                            restarted = True
                            known_total = None
                            continue
                        raise
                    with response as resp:
                        status_code = getattr(resp, 'status', 200)
                        content_type = resp.headers.get('Content-Type', '').strip().lower()
                        if content_type.startswith(('text/html', 'application/xhtml+xml')):
                            # Reject before opening the partial, even if the mirror ignored Range.
                            raise ValueError('下载源返回了 HTML 网页，换用下一个源重试。')
                        content_len = resp.headers.get('Content-Length')
                        declared_len = int(content_len.strip()) if content_len and content_len.strip().isdigit() else None

                        if status_code == 206:
                            cr = resp.headers.get('Content-Range', '')
                            match = re.fullmatch(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', cr.strip(), re.I)
                            if not match or match[3] == '*':
                                raise ValueError('断点续传缺少有效 Content-Range，将重新下载。')
                            range_start, range_end = int(match[1]), int(match[2])
                            total = int(match[3])
                            if (range_start != existing or not range_start <= range_end < total
                                    or (known_total is not None and total != known_total)):
                                part_path.unlink(missing_ok=True)
                                raise ValueError('断点续传偏移不一致，将重新下载。')
                            expected_resp_bytes = range_end - range_start + 1
                            if declared_len is not None and declared_len != expected_resp_bytes:
                                raise ValueError('断点续传响应长度与 Content-Range 不一致。')
                            mode = 'ab'
                            downloaded = existing
                            known_total = total
                        else:
                            mode = 'wb'
                            downloaded = 0
                            expected_resp_bytes = declared_len
                            total = declared_len or 0

                        # A full response also reclaims the current part when opened in 'wb'.
                        if max(total, min_bytes) - existing > shutil.disk_usage(dest_path.parent).free:
                            raise _LocalInstallError(f'磁盘剩余空间不足，已保留下载进度。请清理 {dest_path.parent} 所在磁盘后重试。')
                        started = time.monotonic()
                        received_this_resp = 0
                        with part_path.open(mode) as stream:
                            while True:
                                if self.cancel_event.is_set():
                                    raise RuntimeError('用户已取消下载。')
                                chunk = resp.read(256 * 1024)
                                if not chunk:
                                    break
                                stream.write(chunk)
                                wrote = True
                                downloaded += len(chunk)
                                received_this_resp += len(chunk)
                                elapsed = max(0.05, time.monotonic() - started)
                                speed = (received_this_resp / (1024 * 1024)) / elapsed
                                if total > 0:
                                    file_frac = min(1.0, downloaded / total)
                                    overall = ((step_idx + base_frac + file_frac * weight) / total_steps) * 100
                                    msg = f'正在下载 {label}：{downloaded / (1024*1024):.1f} / {total / (1024*1024):.1f} MB（{file_frac * 100:.0f}% · {speed:.1f} MB/s）'
                                else:
                                    overall = ((step_idx + base_frac) / total_steps) * 100
                                    msg = f'正在下载 {label}：{downloaded / (1024*1024):.1f} MB（{speed:.1f} MB/s）'
                                with self.lock:
                                    self.progress = overall
                                    self.speed_mb = speed
                                    self.message = msg

                    if expected_resp_bytes is not None and received_this_resp != expected_resp_bytes:
                        if received_this_resp > expected_resp_bytes:
                            part_path.unlink(missing_ok=True)
                            raise ValueError('下载数据超过声明的字节数，将重新下载。')
                        raise ValueError(f'下载被提前中断（声明 {expected_resp_bytes} 字节，实际仅接收 {received_this_resp} 字节）')
                    # Some mirrors cap the size of a single Range response.
                    if status_code != 206 or downloaded == total:
                        break

                actual_size = part_path.stat().st_size
                if total and actual_size != total:
                    raise ValueError(f'下载总长度不一致（{actual_size}/{total} 字节）')
                if min_bytes and actual_size < min_bytes:
                    # Read errors and short declared bodies exit above. A clean EOF
                    # below the minimum is a bad response, even without Content-Length.
                    part_path.unlink(missing_ok=True)
                    raise ValueError(f'下载文件过小（{actual_size} 字节），换用下一个源重试')
                if not verified and (expected_sha256 or verify):
                    try:
                        validate(part_path)
                    except ValueError:
                        part_path.unlink(missing_ok=True)
                        raise

                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消下载。')
                part_path.replace(dest_path)
                self._trim_download_parts(dest_path, 0)
                self._stage(f'{label or dest_path.name} 下载完成。')
                return dest_path
            except Exception as err:
                if wrote:
                    self._trim_download_parts(dest_path, max(total, min_bytes, 1), {path for _, _, path in mirrors})
                if isinstance(err, (_LocalInstallError, PermissionError, FileNotFoundError)) or (isinstance(err, OSError) and
                        err.errno in (errno.EIO, errno.ENOSPC, errno.EROFS, errno.EACCES, errno.EPERM)):
                    raise
                last_err = err
                self._log(f'{mirror_label} 下载失败：{err}')
                if self.cancel_event.is_set():
                    raise
                continue
        raise RuntimeError(f'{label} 所有下载源均失败：{last_err}')

    def _trim_download_parts(self, dest_path, budget, active=()):
        """Prefer the longest usable resume, then spare fragments from other profiles."""
        pattern = re.compile(re.escape(dest_path.name) + r'(?:\.[a-f0-9]{64})?\.part')
        try:
            parts = [(path in active, path.stat().st_size, path) for path in dest_path.parent.iterdir()
                     if pattern.fullmatch(path.name) and path.is_file()]
            kept = 0
            for _, size, path in sorted(parts, reverse=True):
                if budget and size and (not kept or kept + size <= budget):
                    kept += size
                else:
                    path.unlink(missing_ok=True)
            if not dest_path.with_name(dest_path.name + '.part').is_file():
                dest_path.with_name(dest_path.name + '.part.meta').unlink(missing_ok=True)
        except OSError as error:
            self._log(f'清理下载临时文件失败：{error}')

    def _install_one(self, comp, profile, settings, force=False, step_idx=0, total_steps=1):
        models_root = Path(settings.get('models') or (BASE / 'models'))
        if comp == 'whisper_model':
            target_dir = models_root / 'faster_whisper' / 'medium'
            target_dir.mkdir(parents=True, exist_ok=True)
            stage = target_dir.parent / '.medium-downloading'
            replacements = {}
            base = 0.0
            for (filename, min_sz), weight in zip(WHISPER_FILES, (0.005, 0.005, 0.005, 0.985)):
                dest = target_dir / filename
                if not force and _whisper_file_size(dest, min_sz):
                    self._log(f'跳过已完整的 {filename}')
                else:
                    urls = [(name, root + filename) for name, root in profile['whisper']]
                    staged = stage / filename
                    verify = partial(_verify_whisper_json, filename) if dest.suffix == '.json' else None
                    self._download_with_mirrors(urls, staged, min_bytes=min_sz, label=f'Whisper/{filename}',
                                                step_idx=step_idx, total_steps=total_steps, weight=weight, base_frac=base,
                                                expected_sha256=WHISPER_DOWNLOAD_SHA256.get(filename), verify=verify)
                    replacements[staged] = dest
                base += weight
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            _publish_whisper(replacements)
            return

        if comp == 'demucs_model':
            dest = models_root / 'torch' / 'hub' / 'checkpoints' / DEMUCS_FILENAME
            if not force and _check_demucs_model(settings, force_probe=True)['ok']:
                self._log('Demucs 模型已完整，跳过下载。')
                return
            staged = dest.with_suffix('.installing')
            self._download_with_mirrors(profile['demucs'], staged, min_bytes=DEMUCS_MIN_BYTES,
                                        label='HTDemucs 人声分离模型', step_idx=step_idx, total_steps=total_steps,
                                        verify=_verify_demucs)
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            staged.replace(dest)
            return

        if comp == 'ffmpeg':
            tmp_dir = Path(tempfile.mkdtemp(prefix='miraa_ffmpeg_'))
            try:
                archive = tmp_dir / 'ffmpeg.zip'
                stage_dir = tmp_dir / 'stage'
                stage_dir.mkdir()
                self._download_with_mirrors(profile['ffmpeg'], archive, min_bytes=FFMPEG_MIN_BYTES,
                                            label='FFmpeg Windows 构建包', step_idx=step_idx, total_steps=total_steps,
                                            weight=0.85, verify=partial(_extract_ffmpeg, stage=stage_dir))
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消下载。')
                info = _install_ffmpeg_pair(stage_dir, BASE / 'bin', verified=True)
                updates = {'custom_ffmpeg': '', 'ffmpeg': info['ffmpeg']}
                if self.settings_updater:
                    self.settings_updater(updates)
                else:
                    latest = dict(self.settings_getter())
                    latest.update(updates)
                    save_settings(latest)
                self._log(f"FFmpeg 安装并校验成功：{info['version']}")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return

        if comp in ('python_transfer', 'python_process', 'python_core'):
            py_exe = _resolve_python_exe(settings)
            if not py_exe.is_file():
                raise RuntimeError(f'未找到 Python 解释器：{py_exe}。请使用“启动Miraa助手.bat”或配置正确的 Python。')
            self._stage('正在检查本机 Python 运行库…')
            py_tr, py_pr = _check_python_components(settings, force_probe=True)
            if force:
                to_install = (
                    TRANSFER_PACKAGES if comp == 'python_transfer'
                    else PROCESS_PACKAGES if comp == 'python_process'
                    else PIP_PACKAGES
                )
            else:
                missing = (
                    py_tr['missing_modules'] if comp == 'python_transfer'
                    else py_pr['missing_modules'] if comp == 'python_process'
                    else (py_tr['missing_modules'] + py_pr['missing_modules'])
                )
                to_install = [MODULE_TO_PACKAGE[m] for m in missing if m in MODULE_TO_PACKAGE]
            if not to_install:
                self._stage('对应 Python 运行库已通过导入自检，无需重新安装。')
                return

            py_flags = ['-I'] if py_exe.is_relative_to(BASE) else []
            target_mods = (
                TRANSFER_MODULES if comp == 'python_transfer'
                else PROCESS_MODULES if comp == 'python_process'
                else (TRANSFER_MODULES + PROCESS_MODULES)
            )
            # Let pip resolve and download in one pass. A separate dry run can
            # fetch entire wheels when the index lacks standalone metadata.
            failures = []
            for mirror_label, index_url in profile['pypi']:
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                with self.lock:
                    self.mirror_name = mirror_label
                    self.speed_mb = 0.0
                    self.message = f'正在从{mirror_label}解析 Python 依赖…'
                    self.progress = 100 * step_idx / total_steps
                self._log(f'{"切换到" if failures else "使用"}{mirror_label}安装 Python 依赖。')
                cmd = [str(py_exe), *py_flags, '-u', '-X', 'utf8', '-m', 'pip', 'install',
                       '--disable-pip-version-check', '--no-input', '--no-warn-script-location',
                       '--timeout', '60', '-i', index_url]
                if force:
                    cmd.append('--force-reinstall')
                cmd.extend(to_install)
                with tempfile.TemporaryDirectory(prefix='miraa-pip-', ignore_cleanup_errors=True) as tmp:
                    log_path = Path(tmp) / 'pip.log'
                    try:
                        code = self._pip_install(cmd, log_path)
                    except PipIdleTimeout as error:
                        reason = str(error)
                    else:
                        if not code:
                            break
                        reason = f'pip 退出码 {code}'
                        if log_path.is_file():
                            with log_path.open('rb') as log:
                                log.seek(max(0, log_path.stat().st_size - 4096))
                                tail = log.read().decode('utf-8', errors='replace').splitlines()
                            detail = next((line for line in reversed(tail) if 'ERROR:' in line), '')
                            if detail:
                                reason += ' · ' + _installer_text(detail)[:250]
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                failures.append(f'{mirror_label}：{reason}')
                self._log(failures[-1])
            else:
                raise RuntimeError('Python 依赖安装失败。' + '；'.join(failures))

            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消安装。')
            self._stage('pip 安装完成，正在验证已安装的 Python 运行库…')
            with self.lock:
                self.indeterminate = True
            try:
                ok, bad = _probe_python_imports(py_exe, force_probe=True)
            finally:
                with self.lock:
                    self.indeterminate = False
            still_bad = [m for m in target_mods if m in bad]
            if not ok or still_bad:
                detail = '；'.join(f'{m}: {bad.get(m, "导入失败")}' for m in still_bad) or '解释器自检失败'
                raise RuntimeError(f'依赖已下载但导入自检未通过（可能是系统缺少 VC++ 运行库或版本冲突）：{detail}')
            self._stage('Python 运行库已通过导入验证。')
            with self.lock:
                self.progress = 100 * (step_idx + 1) / total_steps
            return

        raise ValueError(f'不支持自动安装的组件：{comp}')
