"""GPU routing. ML libraries are never imported in the UI server."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
GPU_TYPES = ('cuda', 'xpu')
DEVICE_CHOICES = ('cpu', 'auto', *GPU_TYPES)
MODEL_CHOICES = ('auto', 'torch')
_DLL_HANDLES = []


def overlay_path(backend):
    if backend not in GPU_TYPES:
        raise ValueError('加速运行库仅支持 CUDA 和 Intel XPU。')
    return ROOT / 'runtime' / 'accelerators' / backend


def activate_overlay(path):
    """Only called in a disposable worker or installer validation process."""
    path = Path(path).resolve()
    if not (path / 'torch' / '__init__.py').is_file():
        raise ValueError('未找到独立的 PyTorch 运行库，请重新安装。')
    if 'torch' in sys.modules:
        raise RuntimeError('请在加载 PyTorch 前选择计算设备。')
    if os.name == 'nt':
        dirs = [str(path / d) for d in ('torch/lib', 'Library/bin', 'bin', 'Scripts')
                if (path / d).is_dir()]
        handles = []
        try:
            for directory in dirs:
                handles.append(os.add_dll_directory(directory))
        except OSError:
            for handle in handles:
                handle.close()
            raise
        _DLL_HANDLES.extend(handles)
        os.environ['PATH'] = os.pathsep.join([*dirs, os.environ.get('PATH', '')])
    sys.path.insert(0, str(path))


def _torch_check(backend):
    import torch
    gpu = getattr(torch, backend, None)
    if not gpu or not gpu.is_available():
        raise RuntimeError(f'PyTorch {torch.__version__} 未检测到可用的 {backend.upper()} 设备，请检查运行库和驱动。')
    x = torch.ones((16, 16), device=backend)
    if (x @ x)[0, 0].item() != 16:
        raise RuntimeError('显卡矩阵计算自检失败。')
    return gpu.get_device_name(0)


def _ct2_check():
    import ctranslate2
    if ctranslate2.get_cuda_device_count() < 1 or 'float16' not in ctranslate2.get_supported_compute_types('cuda'):
        raise RuntimeError('CTranslate2 未检测到支持 FP16 的 CUDA 设备。')
    if sys.platform == 'win32':
        import ctypes
        for name in ('cublas64_12.dll', 'cudnn64_9.dll'):
            try:
                ctypes.WinDLL(name)
            except OSError as exc:
                raise RuntimeError(f'找不到可用的 {name}，请检查 CUDA 运行库。') from exc


def inspect_runtime(backend):
    result = {'backend': backend, 'name': '', 'torch': False, 'ct2': False, 'errors': []}
    try:
        result['name'] = _torch_check(backend)
        result['torch'] = True
    except Exception as exc:
        result['errors'].append(str(exc)[:220])
    if backend == 'cuda':
        try:
            _ct2_check()
            result['ct2'] = True
        except Exception as exc:
            result['errors'].append(str(exc)[:220])
    return result


def probe(settings, backend):
    """Keep driver faults, DLLs and mutually incompatible torch builds isolated."""
    overlay = overlay_path(backend)
    python = Path(settings.get('python') or sys.executable)
    flags = ['-I'] if python.is_relative_to(ROOT / 'runtime') else []
    try:
        result = subprocess.run([str(python), *flags, '-B', '-X', 'utf8', str(ROOT / 'process_worker.py'),
                                 '--probe', backend], cwd=ROOT, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=45,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or f'退出码 {result.returncode}').strip()[-250:])
        info = json.loads(result.stdout.strip().splitlines()[-1])
        info['overlay'] = overlay.is_dir()
        return info
    except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError, IndexError) as exc:
        return {'backend': backend, 'name': '', 'torch': False, 'ct2': False,
                'errors': [f'{backend.upper()} 检测失败。{str(exc)[:260]}'], 'overlay': False}


def _models(settings):
    from dependency_manager import _check_whisper_model, _check_torch_whisper
    return _check_whisper_model(settings)['ok'], _check_torch_whisper(settings)['ok']


def alignment_backend(settings, device):
    if device == 'xpu':
        return 'torch'
    faster, shared = _models(settings)
    if shared and (not faster or settings.get('alignment_model') == 'torch'):
        return 'torch'
    if device == 'cuda' and shared and not settings.get('_accelerator', {}).get('ct2', True):
        return 'torch'
    return 'faster'


def _usable(info, stage, settings):
    if stage == 'separation':
        return info['torch']
    faster, shared = _models(settings)
    if info['backend'] == 'cuda' and faster and info['ct2']:
        if not (shared and settings.get('alignment_model') == 'torch'):
            return True
    return shared and info['torch']


def prepare_worker(settings, emit):
    """Pick one torch distribution for the entire batch, before importing any models."""
    settings.pop('_accelerator', None)
    choice = settings.get('device')
    if choice not in ('auto', *GPU_TYPES):
        return
    emit('device', message='正在检查加速环境…')
    candidates = GPU_TYPES if choice == 'auto' else (choice,)
    song = settings.get('mode', 'song') == 'song'
    best_score = -1
    for backend in candidates:
        info = probe(settings, backend)
        score = 2 * int(_usable(info, 'alignment', settings)) + int(song and info['torch'])
        if score > best_score:
            best, best_score = info, score
        if score == 2 + int(song):
            break
    if best_score and best.get('overlay'):
        try:
            activate_overlay(overlay_path(best['backend']))
        except (OSError, ValueError, RuntimeError) as error:
            best.update(torch=False, ct2=False, errors=[str(error)])
    settings['_accelerator'] = best


def select_device(settings, stage):
    """Return the actual stage device and a user-facing name or fallback reason."""
    choice = settings.get('device')
    if choice not in ('auto', *GPU_TYPES):
        return 'cpu', ''
    info = settings.get('_accelerator')
    if info is None:  # Direct engine callers use the current Python environment.
        for backend in (GPU_TYPES if choice == 'auto' else (choice,)):
            info = inspect_runtime(backend)
            if _usable(info, stage, settings):
                break
    if _usable(info, stage, settings):
        return info['backend'], info['name']
    if info['backend'] == 'xpu' and info['torch'] and stage == 'alignment':
        return 'cpu', 'Intel XPU 对齐需要通用模型 medium.pt，已使用 CPU。'
    return 'cpu', ' '.join(info['errors']) or '没有可用的加速环境，已使用 CPU。'
