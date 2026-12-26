"""No downloads or GPU needed. Exercise only private, disposable installations."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine import setup_acceleration as setup


class AccelerationInstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / '测试 安装' / 'runtime'
        self.gpu = self.root / 'accelerators'
        self.enterContext(patch.object(setup, 'overlay_path', side_effect=lambda backend: self.gpu / backend))
        self.enterContext(patch.object(setup.sys, 'platform', 'win32'))
        self.cpu = self.root / 'Lib/site-packages/torch/old'
        self.cpu.parent.mkdir(parents=True)
        self.cpu.write_bytes(b'cpu')
        for backend in ('cuda', 'xpu'):
            (self.gpu / backend).mkdir(parents=True)
            (self.gpu / backend / 'old').write_bytes(backend.encode())

    @staticmethod
    def fake_install(argv):
        if '--target' in argv:
            folder = Path(argv[argv.index('--target') + 1])
            for module in ('torch', 'torchaudio'):
                (folder / module).mkdir(parents=True)
                (folder / module / '__init__.py').touch()

    def test_each_runtime_uses_its_own_pinned_wheels_and_a_fresh_probe(self):
        for backend, build in [('cuda', 'cu126'), ('xpu', 'xpu')]:
            runner = Mock(side_effect=self.fake_install)
            setup.install(backend, runner, python=self.root / 'python.exe')
            pip, probe = [call.args[0] for call in runner.call_args_list]
            version = f'{setup.TORCH_VERSION}+{build}'
            self.assertIn(f'torch=={version}', pip)
            self.assertIn(f'torchaudio=={version}', pip)
            self.assertIn(f'https://download.pytorch.org/whl/{build}', pip)
            self.assertIn('--only-binary=:all:', pip)
            self.assertNotIn('--no-deps', pip)
            self.assertEqual(pip[0], str(self.root / 'python.exe'))
            self.assertEqual(pip[0], probe[0])
            self.assertIn('-I', probe)
            self.assertEqual(probe[-2:], [pip[pip.index('--target') + 1], version])
            self.assertTrue((self.gpu / backend / 'torch/__init__.py').is_file())
            self.assertFalse((self.gpu / backend / 'old').exists())
            if backend == 'cuda':
                self.assertEqual((self.gpu / 'xpu/old').read_bytes(), b'xpu')
            self.assertEqual(self.cpu.read_bytes(), b'cpu')
            self.assertEqual({p.name for p in self.gpu.iterdir()}, {'cuda', 'xpu'})

    def test_failure_or_cancel_does_not_publish(self):
        for failure in ('pip', 'probe'):
            def fail(argv):
                self.fake_install(argv)
                if ('--target' in argv) == (failure == 'pip'):
                    raise RuntimeError('cancelled')
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                setup.install('xpu', fail)
            self.assertEqual((self.gpu / 'xpu/old').read_bytes(), b'xpu')
            self.assertEqual({p.name for p in self.gpu.iterdir()}, {'cuda', 'xpu'})

    def test_failed_swap_restores_previous_runtime(self):
        rename = Path.rename

        def blocked(path, dest):
            if path.name == 'new':
                raise PermissionError('locked')
            return rename(path, dest)

        with patch.object(Path, 'rename', blocked), self.assertRaisesRegex(PermissionError, 'locked'):
            setup.install('cuda', self.fake_install)
        self.assertEqual((self.gpu / 'cuda/old').read_bytes(), b'cuda')

    def test_failed_rollback_retains_the_old_build(self):
        rename = Path.rename

        def blocked(path, dest):
            if path.name in ('new', 'previous'):
                raise PermissionError('locked')
            return rename(path, dest)

        with patch.object(Path, 'rename', blocked), self.assertRaisesRegex(RuntimeError, '保留备份'):
            setup.install('xpu', self.fake_install)
        backup, = self.gpu.glob('.xpu-*/previous/old')
        self.assertEqual(backup.read_bytes(), b'xpu')

    def test_verification_rejects_wrong_wheels_and_fallback_to_site_packages(self):
        for module in ('torch', 'torchaudio'):
            stage = self.gpu / 'cuda'
            modules = {name: Mock(__name__=name, __file__=str(stage / name / '__init__.py'))
                       for name in ('torch', 'torchaudio')}
            with patch.dict(sys.modules, modules), patch('engine.devices.activate_overlay'), \
                    patch.object(setup.metadata, 'version') as version:
                version.side_effect = lambda name: '2.11.0+cpu' if name == module else '2.11.0+cu126'
                with self.assertRaisesRegex(RuntimeError, module):
                    setup.verify_overlay(stage, '2.11.0+cu126')
                version.side_effect = None
                version.return_value = '2.11.0+cu126'
                modules[module].__file__ = str(self.cpu)
                with self.assertRaisesRegex(RuntimeError, module):
                    setup.verify_overlay(stage)

    def test_invalid_device_or_platform_never_runs_pip(self):
        runner = Mock()
        with self.assertRaises(ValueError):
            setup.install('../../other', runner)
        with patch.object(setup.sys, 'platform', 'linux'), self.assertRaises(RuntimeError):
            setup.install('xpu', runner)
        runner.assert_not_called()
