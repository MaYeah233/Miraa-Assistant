"""Verify policy and the controller boundary without importing a GPU driver."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import dependency_manager as deps
from engine import devices
import runtime_config
import webui


def result(backend, torch=True, ct2=False):
    return dict(backend=backend, name='test card', torch=torch, ct2=ct2, overlay=True, errors=[])


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.probe = self.enterContext(patch.object(devices, 'probe'))
        self.activate = self.enterContext(patch.object(devices, 'activate_overlay'))
        self.models = self.enterContext(patch.object(devices, '_models', return_value=(True, True)))
        self.settings = {'device': 'auto', 'mode': 'song'}

    def choose(self, *results):
        self.probe.side_effect = results
        devices.prepare_worker(self.settings, Mock())
        return tuple(devices.select_device(self.settings, name)[0] for name in ('separation', 'alignment'))

    def test_cpu_and_legacy_config_do_not_probe_gpu(self):
        for settings in ({}, {'device': 'cpu'}, {'device': '../cuda'}):
            devices.prepare_worker(settings, Mock())
            self.assertEqual(devices.select_device(settings, 'alignment')[0], 'cpu')
        self.probe.assert_not_called()
        self.activate.assert_not_called()
        self.models.assert_not_called()

    def test_auto_prefers_cuda_and_stops_before_xpu_probe(self):
        self.assertEqual(self.choose(result('cuda', ct2=True)), ('cuda', 'cuda'))
        self.probe.assert_called_once()
        self.activate.assert_called_once_with(devices.overlay_path('cuda'))
        self.assertEqual(devices.alignment_backend(self.settings, 'cuda'), 'faster')
        self.settings['alignment_model'] = 'torch'
        self.assertEqual(devices.alignment_backend(self.settings, 'cuda'), 'torch')

    def test_auto_uses_xpu_if_cuda_cannot_separate(self):
        self.assertEqual(self.choose(result('cuda', torch=False, ct2=True), result('xpu')), ('xpu', 'xpu'))
        self.activate.assert_called_once_with(devices.overlay_path('xpu'))
        self.assertEqual(devices.alignment_backend(self.settings, 'xpu'), 'torch')

    def test_manual_xpu_can_separate_without_optional_weights(self):
        self.settings['device'] = 'xpu'
        self.models.return_value = (True, False)
        self.assertEqual(self.choose(result('xpu')), ('xpu', 'cpu'))
        self.assertIn('medium.pt', devices.select_device(self.settings, 'alignment')[1])
        self.assertEqual(devices.alignment_backend(self.settings, 'cpu'), 'faster')

    def test_shared_model_is_sufficient_on_every_device(self):
        self.models.return_value = (False, True)
        self.assertEqual(self.choose(result('cuda', ct2=False)), ('cuda', 'cuda'))
        for backend in ('cpu', 'cuda', 'xpu'):
            self.assertEqual(devices.alignment_backend(self.settings, backend), 'torch')

    def test_broken_runtime_does_not_replace_the_cpu_install(self):
        self.activate.side_effect = OSError('driver error')
        self.assertEqual(self.choose(result('cuda', ct2=True)), ('cpu', 'cpu'))
        self.assertIn('driver error', devices.select_device(self.settings, 'alignment')[1])


class HardwareChecks(unittest.TestCase):
    def test_concurrent_dependency_checks_share_imports(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(deps, '_PROBE_CACHE', {}):
            exe = Path(folder) / 'python.exe'
            exe.touch()
            started = threading.Event()
            resume = threading.Event()

            def run(*args, **kwargs):
                started.set()
                resume.wait(5)
                return subprocess.CompletedProcess([], 0, '{}', '')

            with patch.object(deps, '_run_hidden', side_effect=run) as runner, ThreadPoolExecutor(2) as pool:
                initial = pool.submit(deps._probe_python_imports, exe)
                self.assertTrue(started.wait(5))
                other = pool.submit(deps._probe_python_imports, exe)
                resume.set()
                self.assertEqual(initial.result(), (True, {}))
                self.assertEqual(other.result(), (True, {}))
                runner.assert_called_once()
                deps._probe_python_imports(exe, force_probe=True)
                self.assertEqual(runner.call_count, 2)

    @unittest.skipIf(sys.platform == 'win32', 'Creating symlinks requires privileges on Windows')
    def test_venv_probe_preserves_interpreter_link(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(deps, '_PROBE_CACHE', {}):
            exe = Path(folder) / 'python'
            exe.symlink_to(sys.executable)
            with patch.object(deps, '_run_hidden', return_value=subprocess.CompletedProcess([], 0, '{}', '')) as run:
                self.assertEqual(deps._probe_python_imports(exe), (True, {}))
                self.assertEqual(run.call_args.args[0][0], str(exe))

    def test_probe_crash_or_timeout_is_nonfatal(self):
        for outcome in (subprocess.TimeoutExpired('test', 45), subprocess.CompletedProcess([], 11, '', 'driver crash')):
            with patch.object(subprocess, 'run', side_effect=[outcome]):
                info = devices.probe({}, 'xpu')
                self.assertFalse(info['torch'] or info['ct2'])
                self.assertTrue(info['errors'])
        with self.assertRaises(ValueError):
            devices.probe({}, '../other')

    def test_runtimes_are_checked_independently(self):
        with patch.object(devices, '_torch_check', side_effect=RuntimeError('CPU torch')), \
                patch.object(devices, '_ct2_check') as faster:
            self.assertFalse(devices.inspect_runtime('xpu')['torch'])
            faster.assert_not_called()
            self.assertTrue(devices.inspect_runtime('cuda')['ct2'])

    def test_probe_runs_matrix_operation(self):
        from unittest.mock import MagicMock
        torch = MagicMock()
        torch.xpu.is_available.return_value = True
        torch.xpu.get_device_name.return_value = 'Arc'
        tensor = torch.ones.return_value
        tensor.__matmul__.return_value.__getitem__.return_value.item.return_value = 16
        with patch.dict(sys.modules, {'torch': torch}):
            self.assertEqual(devices._torch_check('xpu'), 'Arc')
        torch.ones.assert_called_once_with((16, 16), device='xpu')

    def test_installation_failure_does_not_continue(self):
        installer = deps.DependencyInstaller(lambda: {})
        with patch('engine.setup_acceleration.install', side_effect=lambda _, run, **kw: run(['pip'])), \
                patch.object(installer, '_run_pip_command', return_value=1):
            with self.assertRaisesRegex(RuntimeError, 'CUDA'):
                installer._install_one('torch_cuda', {}, {})
            installer.cancel_event.set()
            with self.assertRaisesRegex(RuntimeError, '取消'):
                installer._install_one('torch_xpu', {}, {})

    def test_settings_are_validated_and_startup_is_lazy(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for module in (webui, runtime_config, deps):
            self.enterContext(patch.object(module, 'BASE', root))
        self.enterContext(patch.object(webui, 'sync_active_ffmpeg'))
        self.enterContext(patch.object(webui, 'network_addresses', return_value=[]))
        self.enterContext(patch.object(webui.WebController, 'refresh_library'))
        self.enterContext(patch.object(webui, 'check_all_dependencies', side_effect=AssertionError('eager check')))
        with patch.object(devices, 'probe') as probe:
            ctrl = webui.WebController()
            self.assertEqual(ctrl.get_state()['settings']['device'], 'cpu')
            with self.assertRaises(ValueError):
                ctrl._apply_settings({'device': 'cuda:../path'})
            ctrl._apply_settings({'device': 'xpu', 'alignment_model': 'torch'})
            self.assertEqual(runtime_config.load_settings()['device'], 'xpu')
            self.assertEqual(runtime_config.load_settings()['alignment_model'], 'torch')
            probe.assert_not_called()
            ctrl.processing = True
            with self.assertRaises(ValueError):
                ctrl.handle_api('POST', '/api/devices/probe', {}, {})
            ctrl.processing = False
            probe.side_effect = lambda _, key: result(key)
            _, info = ctrl.handle_api('POST', '/api/devices/probe', {}, {})
            self.assertEqual(set(info), {'cuda', 'xpu'})
            self.assertFalse(ctrl.probing_devices)
