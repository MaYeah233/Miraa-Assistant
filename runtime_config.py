"""Resolve bundled files relative to the app, including after moving the folder."""
from pathlib import Path
import json
import os
import shutil
import sys

BASE = Path(__file__).resolve().parent
PATHS = {'python': 'runtime/python.exe', 'ffmpeg': 'bin/ffmpeg.exe', 'models': 'models', 'cache': 'cache/audio'}

DEFAULT_SETTINGS = {
    'portable': True,
    'python': 'runtime/python.exe',
    'ffmpeg': 'bin/ffmpeg.exe',
    'cache': 'cache/audio',
    'models': 'models',
    'device_name': 'Miraa助手',
    'address': '',
    'copy_video': True,
    'mode': 'song',
    'device': 'cpu',
    'alignment_model': 'auto',
    'custom_ffmpeg': '',
    'mirror_profile': 'auto_cn',
    'initialized': False,
    'check_updates': False,
}


def iter_ffmpeg_candidates(settings=None):
    """Yield ordered (source, Path) candidates: custom -> bundled -> PATH -> common Windows dirs."""
    candidates = []
    seen = set()

    def push(source, path_obj):
        if not path_obj:
            return
        key = str(path_obj).lower()
        if key not in seen:
            seen.add(key)
            candidates.append((source, Path(path_obj)))

    if settings and settings.get('custom_ffmpeg'):
        push('自定义路径', settings['custom_ffmpeg'])

    bundled = BASE / 'bin' / 'ffmpeg.exe'
    if bundled.is_file():
        push('内置 bin 目录', bundled)

    which_ff = shutil.which('ffmpeg')
    if which_ff:
        push('系统 PATH 自动发现', which_ff)

    local_app = os.environ.get('LOCALAPPDATA', '')
    user_prof = os.environ.get('USERPROFILE', '')
    if local_app:
        winget_pkgs = Path(local_app) / 'Microsoft' / 'WinGet' / 'Packages'
        if winget_pkgs.is_dir():
            for match in winget_pkgs.glob('Gyan.FFmpeg*/*/bin/ffmpeg.exe'):
                push('WinGet FFmpeg', match)
            for match in winget_pkgs.glob('BtbN.FFmpeg*/*/bin/ffmpeg.exe'):
                push('WinGet FFmpeg', match)

    common_dirs = [
        Path(local_app) / 'Microsoft' / 'WinGet' / 'Links' if local_app else None,
        Path(user_prof) / 'scoop' / 'shims' if user_prof else None,
        Path(r'C:\ProgramData\chocolatey\bin'),
        Path(r'C:\ffmpeg\bin'),
        Path(r'C:\Program Files\ffmpeg\bin'),
        Path(r'C:\Program Files (x86)\ffmpeg\bin'),
    ]
    for folder in common_dirs:
        if folder and (folder / 'ffmpeg.exe').is_file():
            push('本机常见安装目录', folder / 'ffmpeg.exe')

    return candidates


def load_settings():
    target = BASE / 'settings.json'
    if target.is_file():
        data = json.loads(target.read_text(encoding='utf-8-sig'))
    else:
        data = dict(DEFAULT_SETTINGS)
    for k, v in DEFAULT_SETTINGS.items():
        data.setdefault(k, v)
    from engine.devices import DEVICE_CHOICES, MODEL_CHOICES
    if data['device'] not in DEVICE_CHOICES:
        data['device'] = 'cpu'
    if data['alignment_model'] not in MODEL_CHOICES:
        data['alignment_model'] = 'auto'
    if data.get('portable', True):
        data['portable'] = True
        data.update({name: str(BASE / value) for name, value in PATHS.items()})
        bundled_py = BASE / PATHS['python']
        if not bundled_py.is_file() and sys.executable and Path(sys.executable).is_file():
            data['python'] = str(Path(sys.executable).absolute())

    custom = (data.get('custom_ffmpeg') or '').strip()
    if custom:
        cand = Path(custom)
        if cand.is_dir():
            cand = cand / 'ffmpeg.exe'
        if cand.is_file():
            data['ffmpeg'] = str(cand.resolve())
    elif not Path(data['ffmpeg']).is_file():
        for _, cand in iter_ffmpeg_candidates(data):
            exe = cand / 'ffmpeg.exe' if cand.is_dir() else cand
            if exe.is_file():
                data['ffmpeg'] = str(exe.resolve())
                break
    return data


def save_settings(data):
    saved = dict(data)
    if saved.get('portable'):
        saved.update(PATHS)
    target = BASE / 'settings.json'
    temporary = target.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(target)
