"""Run python -m scripts.build_release [--tag vX.Y.Z] from a clean checkout."""
import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from app_update import ASSET, PREFIX, PROGRAM_FILES, Release, unpack
from engine import VERSION

ROOT = Path(__file__).resolve().parents[1]


def build(tag, out):
    if tag != f'v{VERSION}':
        raise ValueError(f'标签 {tag} 与 engine/__init__.py 版本 v{VERSION} 不一致')
    out.mkdir(parents=True, exist_ok=True)
    path = out / ASSET
    with ZipFile(path, 'w') as archive:
        for name in PROGRAM_FILES:
            if name == '使用说明.txt':
                guide = (ROOT / 'scripts' / name).read_text(encoding='utf-8')
                content = f'Miraa 助手 {tag} · Windows 10/11 x64 联网便携版\n\n{guide}'.encode('utf-8-sig')
            else:
                content = (ROOT / name).read_bytes()
            if not name.endswith('.png'):
                content = content.replace(b'\r\n', b'\n')
            if name.endswith(('.bat', '.ps1', '.txt')):
                content = content.replace(b'\n', b'\r\n')
            item = ZipInfo(PREFIX + name)
            item.create_system = 0
            item.external_attr = 32
            archive.writestr(item, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    unpack(data, Release(VERSION, len(data), digest))
    (out / (ASSET + '.sha256')).write_bytes(f'{digest}  {ASSET}\n'.encode())
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default=f'v{VERSION}')
    parser.add_argument('--out', type=Path, default=ROOT / 'dist')
    args = parser.parse_args()
    print(build(args.tag, args.out))
