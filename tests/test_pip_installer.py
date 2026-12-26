"""Exercise installer output and simulate slow transfers without using the network."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import dependency_manager as deps


class PipOutput(unittest.TestCase):
    def test_real_child_stdout_and_stderr_are_visible_before_exit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        installer = deps.DependencyInstaller(lambda: {})
        signal = root / 'received'
        # A buffered stdout would only be flushed on exit and the child would time out.
        script = """
import pathlib, sys, time
print('Collecting 日语')
print('WARNING: 测试', file=sys.stderr)
deadline = time.monotonic() + 5
while not pathlib.Path(sys.argv[1]).exists():
    if time.monotonic() > deadline:
        sys.exit(1)
    time.sleep(.02)
print('Successfully installed sample-1')
"""
        original = installer._log

        def observe(line):
            original(line)
            if installer.get_state()['logs'] == ['Collecting 日语', 'WARNING: 测试']:
                signal.touch()

        with patch.object(installer, '_log', side_effect=observe):
            code = installer._run_pip_command([sys.executable, '-c', script, str(signal)], root / 'pip.log')
        self.assertEqual(code, 0, installer.logs)
        self.assertEqual(installer.get_state()['logs'][-1], 'Successfully installed sample-1')

    def test_only_recent_bounded_redacted_lines_are_published(self):
        installer = deps.DependencyInstaller(lambda: {})
        progress = deps._PipProgress(installer)
        for i in range(250):
            progress.line(f'Collecting item{i}', i)
        progress.line('WARNING: ' + 'a' * 10000, 251)
        progress.line('Authorization: Bearer private-value', 252)
        progress.line('Retrying /simple/pkg?token=private-value', 253)
        progress.line('Downloading https://user:password@example.invalid/private-value/certifi.whl?sig=private-value', 254)
        state = installer.get_state()
        self.assertEqual(len(state['logs']), 60)
        self.assertIn('item249', str(state['logs']))
        self.assertNotIn('item0', str(state['logs']))
        self.assertLessEqual(max(map(len, state['logs'])), 600)
        self.assertNotIn('user:password', str(state))
        self.assertNotIn('private-value', str(state))
        self.assertIn('certifi.whl', state['message'])


class PipWatchdog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / 'pip.log'
        self.installer = deps.DependencyInstaller(lambda: {})
        self.clock = self.enterContext(patch.object(deps, 'time'))
        self.clock.monotonic.return_value = 0
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.popen = self.enterContext(patch.object(deps.subprocess, 'Popen', return_value=self.proc))

    def run_child(self, tick):
        def advance(_delay):
            self.clock.monotonic.return_value += 200
            if self.clock.monotonic.return_value > 2000:
                self.fail('pip monitor did not stop')
            tick(self.clock.monotonic.return_value)
        self.clock.sleep.side_effect = advance
        return self.installer._run_pip_command(['python', '-m', 'pip'], self.log, idle_timeout=600)

    def append(self, content):
        with self.log.open('ab') as stream:
            stream.write(content)

    def test_download_can_outlast_both_240_seconds_and_idle_window(self):
        snapshots = []
        def tick(now):
            snapshots.append(self.installer.get_state())
            if now == 200:
                self.append(b'Downloading torch-2.7.whl (132 MB)\nProgress 0 of 138412032\n')
            elif now < 1400:
                self.append(f'Progress {now * 102400} of 138412032\n'.encode())
            else:
                self.proc.poll.return_value = 0

        self.assertEqual(self.run_child(tick), 0)
        self.assertTrue(all(item['indeterminate'] for item in snapshots))
        self.assertIn('torch-2.7.whl', snapshots[-1]['message'])
        self.assertIn('117.2 / 132.0 MB', snapshots[-1]['message'])
        self.assertGreater(snapshots[-1]['speed_mb'], 0)
        self.assertFalse(any('Progress ' in line for line in self.installer.logs))
        self.proc.terminate.assert_not_called()
        self.assertIsNone(self.installer._active_proc)
        self.assertFalse(self.installer.get_state()['indeterminate'])

    def test_silent_wheel_growth_in_private_temp_resets_timeout(self):
        original = os.environ.get('TEMP')
        def tick(now):
            env = self.popen.call_args.kwargs['env']
            self.assertEqual(env['TMPDIR'], env['TEMP'])
            self.assertEqual(env['TMP'], env['TEMP'])
            self.assertNotEqual(env['TEMP'], original)
            folder = Path(env['TEMP']) / 'pip-unpack-test'
            folder.mkdir(exist_ok=True)
            with (folder / 'a.whl').open('ab') as stream:
                stream.write(b'x' * 8192)
            if now == 1400:
                self.proc.poll.return_value = 0

        self.assertEqual(self.run_child(tick), 0)
        self.assertIn('a.whl', self.installer.message)
        self.proc.terminate.assert_not_called()
        self.assertEqual(os.environ.get('TEMP'), original)
        self.assertFalse(Path(self.popen.call_args.kwargs['env']['TEMP']).exists())

    def test_old_pip_last_wheel_does_not_override_installation_or_success(self):
        snapshots = {}

        def tick(now):
            snapshots[now] = self.installer.get_state()
            if now == 200:
                self.append(b'Downloading certifi.whl (160 kB)\r\n')
            elif now == 400:
                self.append(b'Installing collected packages: requests, certifi\r\n')
            elif now == 600:
                self.append(b'Successfully installed requests-2 certifi-1\r\n')
            else:
                self.proc.poll.return_value = 0
            if now >= 400:
                folder = Path(self.popen.call_args.kwargs['env']['TEMP']) / 'pip-unpack-final'
                folder.mkdir(exist_ok=True)
                with (folder / 'certifi.whl').open('ab') as stream:
                    stream.write(b'x')

        self.assertEqual(self.run_child(tick), 0)
        self.assertIn('certifi.whl', snapshots[400]['message'])
        self.assertIn('正在安装 2', snapshots[600]['message'])
        self.assertIn('安装成功', snapshots[800]['message'])
        self.assertEqual(snapshots[600]['speed_mb'], 0)
        self.assertTrue(any(line.startswith('Installing collected packages:') for line in snapshots[600]['logs']))

    def test_counters_stop_at_completion_and_do_not_flood_logs(self):
        progress = deps._PipProgress(self.installer)
        progress.line('Downloading certifi.whl', 0)
        progress.line('Progress 200 of None', 1)
        progress.line('Progress 2048 of 2048', 2)
        self.assertIn('下载完成', self.installer.message)
        self.assertEqual(self.installer.speed_mb, 0)
        progress.line('Building wheel for sample (pyproject.toml): started', 3)
        progress.line('Progress 2048 of 2048', 4)
        self.assertIn('构建', self.installer.message)
        self.assertEqual(len(self.installer.logs), 2)

    def test_unchanged_counter_does_not_mask_stall(self):
        with self.assertRaisesRegex(deps.PipIdleTimeout, '600'):
            self.run_child(lambda now: self.append(b'Progress 1024 of 2048\n'))
        self.assertEqual(self.clock.monotonic.return_value, 800)
        self.proc.terminate.assert_called_once()
        self.assertIsNone(self.installer._active_proc)

    def test_split_utf8_and_unterminated_final_line_are_not_lost(self):
        output = 'Collecting 依赖\nProgress 123 of 0\n最后一行'.encode()
        def tick(now):
            if now == 200:
                self.append(output[:12])
            elif now == 400:
                self.append(output[12:20])
            else:
                self.append(output[20:])
                self.proc.poll.return_value = 0
        self.assertEqual(self.run_child(tick), 0)
        self.assertEqual(self.installer.logs, ['Collecting 依赖', '最后一行'])
        self.assertNotIn(' / 0.0', self.installer.message)

    def test_cancellation_during_polling_terminates_child(self):
        with self.assertRaisesRegex(RuntimeError, '取消'):
            self.run_child(lambda now: self.installer.cancel_event.set())
        self.proc.terminate.assert_called_once()
        self.assertIsNone(self.installer._active_proc)


class PipMirrors(unittest.TestCase):
    def setUp(self):
        self.installer = deps.DependencyInstaller(lambda: {})
        self.probe = self.enterContext(patch.object(deps, '_probe_python_imports', return_value=(True, {})))
        self.run = self.enterContext(patch.object(self.installer, '_run_pip_command'))
        self.enterContext(patch.object(deps, '_check_python_components',
            return_value=({'missing_modules': ['Crypto']}, {'missing_modules': ['torch']})))
        self.profile = {'pypi': [('one', 'https://one.invalid'), ('two', 'https://two.invalid')]}

    def install(self, force=False):
        self.installer._install_one('python_process', self.profile, {'python': sys.executable},
                                    force=force, step_idx=1, total_steps=4)

    def test_idle_mirror_switches_once_and_checks_imports(self):
        self.run.side_effect = [deps.PipIdleTimeout('inactive'), 0]
        self.install()
        self.assertEqual(self.run.call_count, 2)
        for call, (_, url) in zip(self.run.call_args_list, self.profile['pypi']):
            argv = call.args[0]
            self.assertIn(url, argv)
            self.assertIn(deps.MODULE_TO_PACKAGE['torch'], argv)
            self.assertIn('raw', argv)
            self.assertIn('-u', argv)
            self.assertEqual(argv[argv.index('-X') + 1], 'utf8')
            self.assertNotIn('--dry-run', argv)
            self.assertNotIn('--quiet', argv)
            self.assertNotIn('--no-cache-dir', argv)
        self.assertEqual(self.installer.get_state()['progress'], 50)
        self.probe.assert_called_once()
        self.assertIn('inactive', str(self.installer.logs))
        self.assertIn('正在验证', str(self.installer.logs))
        self.assertIn('通过导入验证', self.installer.message)

    def test_error_tail_does_not_expose_index_credentials(self):
        def fail(cmd, path):
            path.write_text('ERROR: https://name:private@example.invalid/pypi?token=private', encoding='utf-8')
            return 1

        self.run.side_effect = fail
        with self.assertRaises(RuntimeError) as failure:
            self.install()
        self.assertIn('example.invalid', str(failure.exception))
        self.assertNotIn('private', str(failure.exception))
        self.assertNotIn('private', str(self.installer.get_state()))

    def test_rejecting_progress_flag_only_retries_same_mirror_without_raw(self):
        def run(cmd, log):
            if 'raw' in cmd:
                log.write_text("option --progress-bar: invalid choice: 'raw'", encoding='utf-8')
                return 2
            return 0
        self.run.side_effect = run
        self.install(force=True)
        self.assertEqual(self.run.call_count, 2)
        second = self.run.call_args.args[0]
        self.assertIn('https://one.invalid', second)
        self.assertIn('off', second)
        self.assertIn('--force-reinstall', second)

    def test_cancel_does_not_change_mirror(self):
        def stop(*args):
            self.installer.cancel()
            return -1
        self.run.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, '取消'):
            self.install()
        self.run.assert_called_once()
        self.probe.assert_not_called()

    def test_failures_retain_both_mirror_names_and_errors(self):
        self.run.side_effect = [1, deps.PipIdleTimeout('no data')]
        with self.assertRaisesRegex(RuntimeError, 'one.*退出码 1.*two.*no data'):
            self.install()
        self.assertEqual(self.run.call_count, 2)
        self.probe.assert_not_called()

    def test_local_import_failure_is_not_retried_as_a_network_problem(self):
        self.run.return_value = 0
        self.probe.return_value = (True, {'torch': 'DLL missing'})
        with self.assertRaisesRegex(RuntimeError, 'DLL missing'):
            self.install()
        self.run.assert_called_once()
