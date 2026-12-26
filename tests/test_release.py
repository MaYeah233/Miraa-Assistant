"""Offline packaging checks plus an end-to-end check of the actual Release build in CI."""
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from app_update import ASSET, PREFIX, PROGRAM_FILES
from scripts import bundled_runtime
from scripts.build_release import PORTABLE_ASSET, build_release
from engine import VERSION


def archive_bytes(names):
    data = io.BytesIO()
    with ZipFile(data, 'w') as archive:
        for name in names:
            archive.writestr(name, b'test')
    return data.getvalue()


class PackagingTests(unittest.TestCase):
    def test_unverified_download_aborts_build(self):
        with tempfile.TemporaryDirectory() as out, patch(
                'urllib.request.urlopen', return_value=io.BytesIO(b'corrupt')):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                build_release('v' + VERSION, Path(out))
            self.assertFalse((Path(out) / PORTABLE_ASSET).exists())

    def test_incomplete_unsafe_or_colliding_runtime_is_rejected(self):
        for names, error in ((['python.exe'], '缺少文件'), (['../runtime/python.exe'], '异常'),
                             (['D:/file'], '异常'), (['foo', 'FOO'], '重复')):
            with self.subTest(names=names), patch.object(bundled_runtime, 'WHEELS', ()), patch.object(
                    bundled_runtime, '_download', return_value=archive_bytes(names)):
                with self.assertRaisesRegex(ValueError, error):
                    bundled_runtime.runtime_files()

    def test_portable_and_update_share_only_program_files(self):
        python = archive_bytes(['python.exe', 'python311.zip', 'python311.dll', 'python311._pth'])
        pip = archive_bytes(['pip/__init__.py', 'pip/__main__.py', 'pip.dist-info/LICENSE'])
        with tempfile.TemporaryDirectory() as out, patch.object(
                bundled_runtime, 'WHEELS', bundled_runtime.WHEELS[:1]), patch.object(
                bundled_runtime, '_download', side_effect=[python, pip]):
            portable, update = build_release('v' + VERSION, Path(out))
            self.assertEqual(portable.name, 'Miraa-Assistant-win-x64.zip')
            self.assertEqual(update.name, ASSET)
            for path in (portable, update):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                self.assertEqual(path.with_suffix('.zip.sha256').read_text().split(), [digest, path.name])
            with ZipFile(portable) as full, ZipFile(update) as small:
                self.assertEqual(set(small.namelist()), {PREFIX + n for n in PROGRAM_FILES})
                for name in small.namelist():
                    self.assertEqual(small.read(name), full.read(name))
                extras = set(full.namelist()) - set(small.namelist())
                self.assertTrue(all(n.startswith(PREFIX + 'runtime-bundled/') for n in extras))
                self.assertIn(PREFIX + 'runtime-bundled/Lib/site-packages/pip.dist-info/LICENSE', extras)


@unittest.skipUnless(os.getenv('MIRAA_RELEASE_DIR'), '先构建便携包并指定 MIRAA_RELEASE_DIR')
class PortableLaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name) / '便携 测试'
        self.app = self.base / PREFIX
        self.runtime = self.app / 'runtime'
        self.bundle = self.app / 'runtime-bundled'
        self.extract()

    def extract(self):
        with ZipFile(Path(os.environ['MIRAA_RELEASE_DIR']) / PORTABLE_ASSET) as archive:
            archive.extractall(self.base)

    def bootstrap(self, success=True):
        shell = 'powershell.exe' if os.name == 'nt' else 'pwsh'
        result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                 '-File', str(self.app / 'bootstrap_runtime.ps1')],
                                cwd=self.app, capture_output=True, timeout=30)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertFalse((self.app / 'cache/bootstrap_tmp').exists())

    def test_first_start_and_manual_overlay_keep_installed_packages(self):
        self.bootstrap()
        self.assertFalse(self.bundle.exists())
        self.assertIn('Lib/site-packages', (self.runtime / 'python311._pth').read_text().splitlines())
        self.assertTrue((self.runtime / 'Lib/sitecustomize.py').is_file())
        if os.name == 'nt':
            python = [str(self.runtime / 'python.exe'), '-I', '-B', '-X', 'utf8']
            subprocess.run([*python, '-m', 'pip', '--version'], cwd=self.app, check=True, timeout=30)
            subprocess.run([*python, '-c', 'import webui, sitecustomize, pip, pathlib, sys; '
                            'assert pathlib.Path(pip.__file__).is_relative_to(pathlib.Path(sys.executable).parent)'],
                           cwd=self.app, check=True, timeout=30)
        pip = self.runtime / 'Lib/site-packages/pip/__init__.py'
        pip.write_bytes(b'# local pip')
        custom = self.runtime / 'Lib/site-packages/local.py'
        custom.write_bytes(b'local package')
        self.extract()
        self.bootstrap()
        self.assertEqual(pip.read_bytes(), b'# local pip')
        self.assertEqual(custom.read_bytes(), b'local package')

    def test_only_empty_runtime_can_be_replaced(self):
        self.runtime.mkdir()
        marker = self.runtime / 'keep'
        marker.write_bytes(b'existing')
        self.bootstrap(success=False)
        self.assertEqual(marker.read_bytes(), b'existing')
        self.assertFalse((self.runtime / 'python.exe').exists())
        marker.unlink()
        self.bootstrap()
        self.assertTrue((self.runtime / 'python.exe').is_file())

    def test_broken_bundle_does_not_activate_or_download(self):
        (self.bundle / 'Lib/site-packages/pip/__main__.py').unlink()
        self.bootstrap(success=False)
        self.assertFalse(self.runtime.exists())
