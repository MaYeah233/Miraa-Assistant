"""Core/dependency architecture checks, local discovery, mirror downloads, and diagnostics."""
from pathlib import Path
from urllib.parse import urlsplit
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

from engine import VERSION
from file_batch import publish_files
from runtime_config import BASE, DEFAULT_SETTINGS, iter_ffmpeg_candidates, save_settings

WHISPER_FILES = (
    ('config.json', 500),
    ('tokenizer.json', 100_000),
    ('vocabulary.txt', 100_000),
    ('model.bin', 1_400_000_000),
)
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
            ('HuggingFace 官方源', 'https://huggingface.co/Systran/faster-whisper-medium/resolve/main/'),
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
            ('HuggingFace 官方源', 'https://huggingface.co/Systran/faster-whisper-medium/resolve/main/'),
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
            ('HuggingFace 官方源', 'https://huggingface.co/Systran/faster-whisper-medium/resolve/main/'),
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
            ('HuggingFace 官方源', 'https://huggingface.co/Systran/faster-whisper-medium/resolve/main/'),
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
        return Path(sys.executable).resolve()
    return bundled


def _probe_python_imports(py_exe, force_probe=False):
    py_exe = Path(py_exe)
    all_mods = TRANSFER_MODULES + PROCESS_MODULES
    if not py_exe.is_file():
        return False, {m: f'未找到 Python 解释器：{py_exe}' for m in all_mods}

    resolved = str(py_exe.resolve())
    site_dir = py_exe.parent / 'Lib' / 'site-packages'
    if not site_dir.is_dir():
        site_dir = py_exe.parent.parent / 'Lib' / 'site-packages'
    try:
        site_mtime = site_dir.stat().st_mtime_ns if site_dir.is_dir() else 0
    except OSError:
        site_mtime = 0
    cache_key = (resolved, site_mtime)

    if not force_probe:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached is not None:
                return cached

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
    flags = ['-I'] if py_exe.is_relative_to(BASE) else []
    try:
        res = _run_hidden([resolved, *flags, '-X', 'utf8', '-c', probe_code, specs_payload], timeout=25)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f'exit {res.returncode}').strip()[:200]
            result = (False, {m: err for m in all_mods})
        else:
            bad = json.loads((res.stdout or '{}').strip() or '{}')
            result = (True, bad)
    except Exception as exc:
        result = (False, {m: str(exc)[:200] for m in all_mods})

    with _PROBE_LOCK:
        _PROBE_CACHE.clear()
        _PROBE_CACHE[cache_key] = result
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
        'affected_features': 'WebUI 服务与局域网向手机 Miraa 投送（体积小，仅数 MB）',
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
        'affected_features': '歌曲人声分离与日语逐词对齐；仅投送已有视频可暂不安装',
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


def _check_whisper_model(settings):
    models_root = Path(settings.get('models') or (BASE / 'models'))
    target_dir = models_root / 'faster_whisper' / 'medium'
    missing = []
    corrupt = []
    total_bytes = 0
    for filename, min_size in WHISPER_FILES:
        fp = target_dir / filename
        if not fp.is_file():
            missing.append(filename)
        else:
            sz = fp.stat().st_size
            total_bytes += sz
            if sz < min_size:
                corrupt.append(f'{filename}({sz}B)')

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

    return {
        'id': 'whisper_model',
        'name': 'Faster-Whisper 日语对齐模型',
        'required_level': '字幕处理必需',
        'affected_features': '处理日语字幕时需要；只投送已有视频的话可以不装',
        'ok': ok,
        'status_text': status_text,
        'detail': detail,
        'path': str(target_dir),
        'source': '本地 models 目录' if ok else '待下载或导入（约 1.43 GB）',
        'size_mb': round(total_bytes / (1024 * 1024), 1) if total_bytes else 1460.0,
        'can_reinstall': True,
        'can_import_local': True,
    }


def _check_demucs_model(settings):
    models_root = Path(settings.get('models') or (BASE / 'models'))
    fp = models_root / 'torch' / 'hub' / 'checkpoints' / DEMUCS_FILENAME
    if not fp.is_file():
        ok = False
        status_text = '未安装'
        detail = f'缺少歌曲人声分离权重 {DEMUCS_FILENAME}'
        size_mb = 80.2
    else:
        sz = fp.stat().st_size
        size_mb = round(sz / (1024 * 1024), 1)
        if sz < DEMUCS_MIN_BYTES:
            ok = False
            status_text = '模型文件不完整'
            detail = f'文件过小（{size_mb} MB），请重新下载'
        else:
            ok = True
            status_text = '已就绪'
            detail = f'HTDemucs 人声分离权重完整（{size_mb} MB）'

    return {
        'id': 'demucs_model',
        'name': 'HTDemucs 人声分离模型',
        'required_level': '歌曲模式必需',
        'affected_features': '歌曲模式用来分离人声和背景音乐；对话模式和投送不用装',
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
    wh = _check_whisper_model(settings)
    dm = _check_demucs_model(settings)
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
            for filename, _ in WHISPER_FILES:
                shutil.copy2(src / filename, stage / filename)
            publish_files({stage / name: dest / name for name, _ in WHISPER_FILES})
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
            staged.replace(dest)
        return {'ok': True, 'path': str(dest)}

    raise ValueError('该组件不支持本地导入。')


def _install_ffmpeg_pair(stage_dir, bin_dir):
    """Validate staged FFmpeg binaries and atomically swap them into bin_dir with rollback on failure."""
    test_ffmpeg_pair(stage_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    new_files = {}
    backups = []
    installed = []
    try:
        for name in ('ffmpeg.exe', 'ffprobe.exe'):
            tmp_target = bin_dir / f'.{name}.installing'
            tmp_target.unlink(missing_ok=True)
            new_files[name] = tmp_target
            shutil.copy2(stage_dir / name, tmp_target)
        for name in ('ffmpeg.exe', 'ffprobe.exe'):
            dest = bin_dir / name
            bak = bin_dir / f'.{name}.bak'
            bak.unlink(missing_ok=True)
            if dest.exists():
                dest.replace(bak)
                backups.append((dest, bak))
            new_files[name].replace(dest)
            installed.append(dest)
        return test_ffmpeg_pair(bin_dir)
    except Exception:
        for dest in installed:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
        for dest, bak in backups:
            if bak.exists():
                bak.replace(dest)
        raise
    finally:
        for tmp_target in new_files.values():
            try:
                tmp_target.unlink(missing_ok=True)
            except OSError:
                pass
        for _, bak in backups:
            try:
                bak.unlink(missing_ok=True)
            except OSError:
                pass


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
                'message': self.message,
                'speed_mb': round(self.speed_mb, 2),
                'mirror_name': self.mirror_name,
                'error': self.error,
                'logs': list(self.logs[-60:]),
            }

    def _log(self, text):
        with self.lock:
            self.logs.append(text)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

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

    def _run_pip_command(self, cmd, log_path, on_line=None, timeout=900):
        with log_path.open('wb') as log_sink:
            proc = subprocess.Popen(
                cmd,
                stdout=log_sink,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        with self.lock:
            self._active_proc = proc
        offset = 0
        started = time.monotonic()
        try:
            while True:
                if self.cancel_event.is_set():
                    self._terminate_proc(proc)
                    raise RuntimeError('用户已取消安装。')
                if time.monotonic() - started > timeout:
                    self._terminate_proc(proc)
                    raise RuntimeError('pip 执行超时，请切换网络镜像后重试。')
                code = proc.poll()
                if log_path.is_file():
                    with log_path.open('r', encoding='utf-8', errors='replace') as reader:
                        reader.seek(offset)
                        new_text = reader.read()
                        offset = reader.tell()
                    if new_text:
                        for raw_line in new_text.splitlines():
                            text = raw_line.strip()
                            if text:
                                self._log(text)
                                if on_line:
                                    on_line(text)
                if code is not None:
                    return code
                time.sleep(0.15)
        finally:
            with self.lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def start(self, target, mirror_profile='auto_cn', force=False):
        with self.lock:
            if self.active:
                raise ValueError('已有安装或下载任务正在进行，请稍候。')
            self.active = True
            self.target = target
            self.progress = 0.0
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
                    allowed = {'python_transfer', 'ffmpeg'} if target == 'share_missing' else None
                    queue = [
                        c['id'] for c in status['components']
                        if not c['ok'] and c['can_reinstall'] and (allowed is None or c['id'] in allowed)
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

                with self.lock:
                    self.progress = 100.0
                    self.speed_mb = 0.0
                    self.message = '依赖安装/修复完成！'
                self._log('全部选定依赖已安装并验证通过。')
            except Exception as error:
                with self.lock:
                    self.error = str(error)
                    self.message = '安装未完成：' + str(error)
                self._log('错误：' + str(error))
            finally:
                with _PROBE_LOCK:
                    _PROBE_CACHE.clear()
                with self.lock:
                    self.active = False
                    self._active_proc = None
                if self.on_complete:
                    self.on_complete()

        threading.Thread(target=run, daemon=True).start()
        return self.get_state()

    def _download_with_mirrors(self, urls, dest_path, min_bytes=0, label='', step_idx=0, total_steps=1,
                               weight=1.0, base_frac=0.0, expected_sha256=''):
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_name(dest_path.name + '.part')
        meta_path = dest_path.with_name(dest_path.name + '.part.meta')
        last_err = None

        for mirror_label, url in urls:
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            with self.lock:
                self.mirror_name = mirror_label
                self.message = f'正在从【{mirror_label}】下载 {label}…'
            self._log(f'尝试源 {mirror_label}: {url}')
            try:
                prev_url = meta_path.read_text(encoding='utf-8').strip() if meta_path.is_file() else ''
                if part_path.is_file() and prev_url != url:
                    part_path.unlink(missing_ok=True)
                meta_path.write_text(url, encoding='utf-8')

                known_total = None
                restarted = False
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
                            part_path.unlink(missing_ok=True)
                            restarted = True
                            known_total = None
                            continue
                        raise
                    with response as resp:
                        status_code = getattr(resp, 'status', 200)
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
                        raise ValueError(f'下载被提前中断（声明 {expected_resp_bytes} 字节，实际仅接收 {received_this_resp} 字节）')
                    # Some mirrors cap the size of a single Range response.
                    if status_code != 206 or downloaded == total:
                        break

                actual_size = part_path.stat().st_size
                if total and actual_size != total:
                    raise ValueError(f'下载总长度不一致（{actual_size}/{total} 字节）')
                if min_bytes and actual_size < min_bytes:
                    raise ValueError(f'下载文件过小（{actual_size} 字节），换用下一个源重试')
                if expected_sha256:
                    digest = hashlib.sha256()
                    with part_path.open('rb') as fp:
                        for block in iter(lambda: fp.read(1024 * 1024), b''):
                            digest.update(block)
                    actual_sha = digest.hexdigest().lower()
                    if actual_sha != expected_sha256.lower():
                        part_path.unlink(missing_ok=True)
                        meta_path.unlink(missing_ok=True)
                        raise ValueError(f'下载文件 SHA256 校验失败（{actual_sha[:12]}）')

                meta_path.unlink(missing_ok=True)
                part_path.replace(dest_path)
                return dest_path
            except Exception as err:
                last_err = err
                self._log(f'{mirror_label} 下载失败：{err}')
                if self.cancel_event.is_set():
                    raise
                continue
        raise RuntimeError(f'{label} 所有下载源均失败：{last_err}')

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
                if dest.is_file() and dest.stat().st_size >= min_sz and not force:
                    self._log(f'跳过已完整的 {filename}')
                else:
                    urls = [(name, root + filename) for name, root in profile['whisper']]
                    staged = stage / filename
                    self._download_with_mirrors(urls, staged, min_bytes=min_sz, label=f'Whisper/{filename}',
                                                step_idx=step_idx, total_steps=total_steps, weight=weight, base_frac=base)
                    replacements[staged] = dest
                base += weight
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            publish_files(replacements)
            return

        if comp == 'demucs_model':
            dest = models_root / 'torch' / 'hub' / 'checkpoints' / DEMUCS_FILENAME
            if dest.is_file() and dest.stat().st_size >= DEMUCS_MIN_BYTES and not force:
                self._log('Demucs 模型已完整，跳过下载。')
                return
            staged = dest.with_suffix('.installing')
            self._download_with_mirrors(profile['demucs'], staged, min_bytes=DEMUCS_MIN_BYTES,
                                        label='HTDemucs 人声分离模型', step_idx=step_idx, total_steps=total_steps)
            with staged.open('rb') as stream:
                sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            if not sha.startswith(DEMUCS_SHA_PREFIX):
                staged.unlink(missing_ok=True)
                raise RuntimeError(f'Demucs 模型 SHA256 校验失败（{sha[:12]}），已删除本次下载。')
            if self.cancel_event.is_set():
                raise RuntimeError('用户已取消下载。')
            staged.replace(dest)
            return

        if comp == 'ffmpeg':
            tmp_dir = Path(tempfile.mkdtemp(prefix='miraa_ffmpeg_'))
            try:
                archive = tmp_dir / 'ffmpeg.zip'
                self._download_with_mirrors(profile['ffmpeg'], archive, min_bytes=10_000_000,
                                            label='FFmpeg Windows 构建包', step_idx=step_idx, total_steps=total_steps, weight=0.85)
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消下载。')
                with self.lock:
                    self.message = '正在解压并校验 ffmpeg.exe 与 ffprobe.exe…'
                stage_dir = tmp_dir / 'stage'
                stage_dir.mkdir(parents=True, exist_ok=True)
                extracted = {}
                with zipfile.ZipFile(archive, 'r') as zf:
                    bad_entry = zf.testzip()
                    if bad_entry is not None:
                        raise RuntimeError(f'FFmpeg 压缩包校验损坏（{bad_entry}），请重新下载。')
                    for member in zf.infolist():
                        name = Path(member.filename).name.lower()
                        if name in ('ffmpeg.exe', 'ffprobe.exe') and not member.is_dir():
                            out_path = stage_dir / name
                            with zf.open(member) as src, out_path.open('wb') as dst:
                                shutil.copyfileobj(src, dst)
                            extracted[name] = out_path
                if 'ffmpeg.exe' not in extracted or 'ffprobe.exe' not in extracted:
                    raise RuntimeError('压缩包内未找到 ffmpeg.exe 或 ffprobe.exe。')
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消下载。')
                info = _install_ffmpeg_pair(stage_dir, BASE / 'bin')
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
                self._log('对应 Python 运行库已通过导入自检，无需重新安装。')
                return

            py_flags = ['-I'] if py_exe.is_relative_to(BASE) else []
            target_mods = (
                TRANSFER_MODULES if comp == 'python_transfer'
                else PROCESS_MODULES if comp == 'python_process'
                else (TRANSFER_MODULES + PROCESS_MODULES)
            )
            last_err = None
            for mirror_label, index_url in profile['pypi']:
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                installed_ok = self._install_python_via_plan(
                    py_exe, py_flags, to_install, mirror_label, index_url, force, step_idx, total_steps
                )
                if not installed_ok:
                    # Fallback to direct pip install if --dry-run --report wasn't able to resolve cleanly
                    with self.lock:
                        self.mirror_name = mirror_label
                        self.speed_mb = 0.0
                        self.message = f'正在通过【{mirror_label}】解析并安装 Python 依赖包…'
                        self.progress = ((step_idx + 0.25) / total_steps) * 100
                    cmd = [str(py_exe), *py_flags, '-m', 'pip', 'install', '--no-warn-script-location', '-i', index_url]
                    if force:
                        cmd.append('--force-reinstall')
                    cmd.extend(to_install)
                    self._log('执行：' + ' '.join(cmd))
                    fb_dir = Path(tempfile.mkdtemp(prefix='miraa_pip_fb_'))
                    try:
                        def _on_pip_line(text):
                            if text.startswith('Collecting '):
                                with self.lock:
                                    self.message = f'下载阶段 · 正在解析 {text[11:].split()[0]}…'
                            elif text.startswith('Downloading '):
                                with self.lock:
                                    self.message = f'下载阶段 · {text[12:]}'
                            elif text.startswith('Installing collected packages:'):
                                pkgs = [p.strip() for p in text.split(':', 1)[1].split(',') if p.strip()]
                                with self.lock:
                                    self.progress = ((step_idx + 0.72) / total_steps) * 100
                                    self.message = f'安装阶段 · 正在解压安装共 {len(pkgs)} 个依赖包…'

                        code = self._run_pip_command(cmd, fb_dir / 'pip.log', on_line=_on_pip_line, timeout=1800)
                    finally:
                        shutil.rmtree(fb_dir, ignore_errors=True)
                    installed_ok = (code == 0)
                    if not installed_ok:
                        last_err = f'pip 退出码 {code}'

                if installed_ok:
                    ok, bad = _probe_python_imports(py_exe, force_probe=True)
                    still_bad = [m for m in target_mods if m in bad]
                    if not ok or still_bad:
                        detail = '；'.join(f'{m}: {bad.get(m, "导入失败")}' for m in still_bad) or '解释器自检失败'
                        raise RuntimeError(f'依赖已下载但导入自检未通过（可能是系统缺少 VC++ 运行库或版本冲突）：{detail}')
                    return
            raise RuntimeError(f'Python 依赖安装失败：{last_err}')

        raise ValueError(f'不支持自动安装的组件：{comp}')

    def _install_python_via_plan(self, py_exe, py_flags, to_install, mirror_label, index_url, force, step_idx, total_steps):
        tmp_dir = Path(tempfile.mkdtemp(prefix='miraa_pip_'))
        try:
            plan_path = tmp_dir / 'plan.json'
            with self.lock:
                self.mirror_name = mirror_label
                self.speed_mb = 0.0
                self.message = f'解析阶段 · 正在向【{mirror_label}】查询所需 Python 依赖包…'
                self.progress = ((step_idx + 0.03) / total_steps) * 100
            plan_cmd = [
                str(py_exe), *py_flags, '-m', 'pip', 'install',
                '--dry-run', '--quiet', '--report', str(plan_path),
                '-i', index_url,
            ]
            if force:
                plan_cmd.append('--ignore-installed')
            plan_cmd.extend(to_install)
            plan_log = tmp_dir / 'plan.log'
            code = self._run_pip_command(plan_cmd, plan_log, timeout=240)
            if code != 0 or not plan_path.is_file():
                err_txt = plan_log.read_text(encoding='utf-8', errors='replace').strip()[:300] if plan_log.is_file() else ''
                self._log(f'{mirror_label} 依赖计划生成失败，回退常规安装：{err_txt}')
                return False

            report = json.loads(plan_path.read_text(encoding='utf-8'))
            items = report.get('install') or []
            total_pkgs = len(items)
            if total_pkgs == 0:
                self._log('Python 核心运行库已完整，无需额外下载。')
                return True

            self._log(f'共需下载并安装 {total_pkgs} 个依赖包')
            downloaded_pkgs = []
            dl_span = 0.62
            for idx, item in enumerate(items, 1):
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消下载。')
                meta = item.get('metadata') or {}
                pkg_name = meta.get('name') or 'package'
                pkg_ver = meta.get('version') or ''
                dl_info = item.get('download_info') or {}
                dl_url = dl_info.get('url', '')
                if not dl_url:
                    return False
                archive_info = dl_info.get('archive_info') or {}
                hashes = archive_info.get('hashes') or {}
                legacy_hash = archive_info.get('hash') or ''
                expected_sha = hashes.get('sha256') or (legacy_hash[7:] if legacy_hash.startswith('sha256=') else '')

                filename = Path(urlsplit(dl_url).path).name or f'{pkg_name}-{pkg_ver}.whl'
                dest_file = tmp_dir / filename
                base_frac = 0.05 + dl_span * ((idx - 1) / total_pkgs)
                weight = dl_span / total_pkgs
                if dl_url.startswith('file://'):
                    local_src = Path(urllib.request.url2pathname(urlsplit(dl_url).path))
                    if not local_src.is_file():
                        return False
                    shutil.copy2(local_src, dest_file)
                    with self.lock:
                        self.progress = ((step_idx + base_frac + weight) / total_steps) * 100
                        self.message = f'下载阶段（第 {idx}/{total_pkgs} 个）：复用本地缓存 {pkg_name} {pkg_ver}'
                else:
                    self._download_with_mirrors(
                        [(mirror_label, dl_url)],
                        dest_file,
                        min_bytes=100,
                        label=f'下载阶段（第 {idx}/{total_pkgs} 个）：{pkg_name} {pkg_ver}',
                        step_idx=step_idx,
                        total_steps=total_steps,
                        weight=weight,
                        base_frac=base_frac,
                        expected_sha256=expected_sha,
                    )
                downloaded_pkgs.append((pkg_name, pkg_ver, dest_file))

            wheels = [p for p in downloaded_pkgs if p[2].suffix.lower() == '.whl']
            sdists = [p for p in downloaded_pkgs if p[2].suffix.lower() != '.whl']
            ordered = wheels + sdists
            with self.lock:
                self.speed_mb = 0.0

            for idx, (pkg_name, pkg_ver, pkg_path) in enumerate(ordered, 1):
                if self.cancel_event.is_set():
                    raise RuntimeError('用户已取消安装。')
                remaining = len(ordered) - idx
                with self.lock:
                    self.progress = ((step_idx + 0.67 + 0.33 * ((idx - 1) / len(ordered))) / total_steps) * 100
                    self.message = f'安装阶段（第 {idx}/{len(ordered)} 个，剩余 {remaining} 个）：正在安装 {pkg_name} {pkg_ver}'
                inst_cmd = [str(py_exe), *py_flags, '-m', 'pip', 'install', '--no-index', '--no-warn-script-location']
                if pkg_path.suffix.lower() == '.whl':
                    inst_cmd.append('--no-deps')
                else:
                    inst_cmd.extend(['--find-links', str(tmp_dir)])
                if force:
                    inst_cmd.append('--force-reinstall')
                inst_cmd.append(str(pkg_path))
                inst_log = tmp_dir / f'inst_{idx}.log'
                code = self._run_pip_command(inst_cmd, inst_log, timeout=600)
                if code != 0:
                    err_txt = inst_log.read_text(encoding='utf-8', errors='replace') if inst_log.is_file() else ''
                    self._log(f'安装 {pkg_name} 失败：{err_txt[-500:]}')
                    return False
                with self.lock:
                    self.progress = ((step_idx + 0.67 + 0.33 * (idx / len(ordered))) / total_steps) * 100
            return True
        except RuntimeError:
            raise
        except Exception as err:
            self._log(f'{mirror_label} 分步安装异常：{err}')
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
