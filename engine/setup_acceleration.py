"""Install a requested PyTorch build independently of the base and other GPU builds."""
from importlib import metadata
from pathlib import Path
import shutil
import sys
import tempfile

from engine.devices import overlay_path

ROOT = Path(__file__).resolve().parents[1]
BUILDS = {'cuda': 'cu126', 'xpu': 'xpu'}
TORCH_VERSION = '2.11.0'


def verify_overlay(directory, version=None):
    """Run only in a fresh interpreter so no imported DLL can lock the installation."""
    from engine.devices import activate_overlay
    directory = Path(directory).resolve()
    activate_overlay(directory)
    import torch
    import torchaudio

    for module in (torch, torchaudio):
        if not Path(module.__file__).resolve().is_relative_to(directory):
            raise RuntimeError(f'未能从加速目录加载 {module.__name__}，请重新安装。')
        if version and metadata.version(module.__name__) != version:
            raise RuntimeError(f'加速目录中的 {module.__name__} 版本不匹配，需要 {version}。')


def install(backend, run_command, *, python=sys.executable):
    """run_command must wait for its child and raise on failure or cancellation."""
    if backend not in BUILDS:
        raise ValueError('请选择 CUDA 或 Intel XPU。')
    if sys.platform != 'win32' or sys.maxsize <= 2**32:
        raise RuntimeError('加速包的一键安装仅支持 Windows x64。其他系统请使用已有的 PyTorch 环境。')

    build = BUILDS[backend]
    version = f'{TORCH_VERSION}+{build}'
    target = overlay_path(backend)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.resolve() != target or (target.exists() and not target.is_dir()):
        raise ValueError(f'请检查加速运行库目录 {target}')

    # Stage on the same volume. Preserve the previous build if rollback itself fails.
    work = Path(tempfile.mkdtemp(prefix=f'.{backend}-', dir=target.parent))
    stage = work / 'new'
    previous = work / 'previous'
    interpreter = [str(python), '-I', '-B', '-u', '-X', 'utf8']
    published = False
    try:
        # XPU wheels depend on the SYCL and oneMKL runtime wheels. Let pip resolve
        # those into the same private target without modifying site-packages.
        run_command([
            *interpreter, '-m', 'pip', '--isolated', '--disable-pip-version-check', 'install',
            '--index-url', f'https://download.pytorch.org/whl/{build}',
            '--target', str(stage), '--only-binary=:all:', '--no-compile', '--no-cache-dir',
            '--no-input', '--no-warn-script-location', f'torch=={version}', f'torchaudio=={version}',
        ])
        run_command([
            *interpreter, '-c',
            'import sys\nsys.path.insert(0, sys.argv[1])\n'
            'from engine.setup_acceleration import verify_overlay\nverify_overlay(*sys.argv[2:])',
            str(ROOT), str(stage), version,
        ])
        if target.exists():
            target.rename(previous)
        try:
            stage.rename(target)
            published = True
        except BaseException:
            if previous.exists():
                try:
                    previous.rename(target)
                except OSError as error:
                    raise RuntimeError(f'无法恢复旧版加速包，已保留备份于 {previous}') from error
            raise
    finally:
        if published or not previous.exists():
            shutil.rmtree(work, ignore_errors=True)
