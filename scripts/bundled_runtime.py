"""Assemble a Windows runtime independently of the build machine's Python installation."""
import hashlib
import io
from pathlib import PureWindowsPath
import urllib.request
from zipfile import ZipFile

# Python.org embeddable amd64 archive and pure-Python wheels from PyPI.
# Pin the URLs and hashes. Only use wheels with no .data install scheme.
PYTHON = (
    'https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip',
    '009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b',
)
WHEELS = (
    ('https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e426097e4/'
     'pip-26.3.1-py3-none-any.whl', '5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb'),
    ('https://files.pythonhosted.org/packages/ef/55/6dc6d6bb953bdfc52519a0059592c52b6e3b8ad51cf8256dffceb55b0610/'
     'setuptools-84.2.1-py3-none-any.whl', 'ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2'),
    ('https://files.pythonhosted.org/packages/2e/29/69cfbb602cd91690c55d38ba9fe53e6a7e76a6fa647bf38f19c138d25449/'
     'wheel-0.48.0-py3-none-any.whl', '3217dcc807155e45db462d7ef2431f5ddda0d7273b700d05a67b271ceb1287ab'),
    ('https://files.pythonhosted.org/packages/ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/'
     'packaging-26.4-py3-none-any.whl', '81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2'),
)


def _download(url, digest):
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(32 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f'{url} 的 SHA-256 校验失败。')
    return data


def runtime_files():
    """Place the wheels directly in site-packages. Miraa invokes python -m pip."""
    files = {}
    seen = set()
    for source in (PYTHON, *WHEELS):
        prefix = '' if source == PYTHON else 'Lib/site-packages/'
        with ZipFile(io.BytesIO(_download(*source))) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                name = entry.orig_filename
                path = PureWindowsPath(name)
                target = prefix + name
                if (path.anchor or '..' in path.parts or path.as_posix() != name
                        or ':' in name or '\x00' in name or '.data/' in name
                        or target.casefold() in seen):
                    raise ValueError(f'运行环境包含异常或重复的路径 {name!r}')
                seen.add(target.casefold())
                files[target] = archive.read(entry)
    required = {'python.exe', 'python311.dll', 'python311.zip', 'python311._pth',
                'Lib/site-packages/pip/__init__.py', 'Lib/site-packages/pip/__main__.py'}
    if required - files.keys():
        raise ValueError(f'运行环境缺少文件 {sorted(required - files.keys())}')
    return files
