"""Run python -m scripts.build_release [--tag vX.Y.Z] to build both Windows ZIPs."""
import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from app_update import ASSET, PREFIX, PROGRAM_FILES, Release, unpack
from engine import VERSION
from scripts.bundled_runtime import runtime_files

ROOT = Path(__file__).resolve().parents[1]
PORTABLE_ASSET = 'Miraa-Assistant-win-x64.zip'


def _write_zip(path, files):
    with ZipFile(path, 'w') as archive:
        for name, content in files.items():
            item = ZipInfo(PREFIX + name)
            item.create_system = 0
            item.external_attr = 32
            archive.writestr(item, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if path.name == ASSET:
        unpack(data, Release(VERSION, len(data), digest))
    else:
        with ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise ValueError('便携包完整性校验失败。')
    path.with_suffix('.zip.sha256').write_bytes(f'{digest}  {path.name}\n'.encode())
    return path


def build(tag, out):
    """Build and validate the program-only archive used for updates."""
    if tag != f'v{VERSION}':
        raise ValueError(f'标签 {tag} 与 engine/__init__.py 版本 v{VERSION} 不一致')
    out.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in PROGRAM_FILES:
        if name == '使用说明.txt':
            guide = (ROOT / 'scripts' / name).read_text(encoding='utf-8')
            content = f'Miraa 助手 {tag} · Windows 10/11 x64\n\n{guide}'.encode('utf-8-sig')
        else:
            content = (ROOT / name).read_bytes()
        if not name.endswith('.png'):
            content = content.replace(b'\r\n', b'\n')
        if name.endswith(('.bat', '.ps1', '.txt')):
            content = content.replace(b'\n', b'\r\n')
        files[name] = content
    return _write_zip(out / ASSET, files)


def build_release(tag, out):
    update = build(tag, out)
    with ZipFile(update) as archive:
        files = {name: archive.read(PREFIX + name) for name in PROGRAM_FILES}
    # Manual extraction over an installation must never write into its live runtime/.
    files.update({'runtime-bundled/' + name: data for name, data in runtime_files().items()})
    portable = _write_zip(out / PORTABLE_ASSET, files)
    return portable, update


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default=f'v{VERSION}')
    parser.add_argument('--out', type=Path, default=ROOT / 'dist')
    args = parser.parse_args()
    for path in build_release(args.tag, args.out):
        print(path)
