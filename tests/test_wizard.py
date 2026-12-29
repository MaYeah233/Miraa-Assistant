"""First-run wizard regressions, with local responses instead of real installations."""
import os
import unittest
from unittest.mock import patch

import dependency_manager as deps
from tests import test_miraa


@unittest.skipUnless(os.getenv('MIRAA_BROWSER_TESTS') == '1', '设置 MIRAA_BROWSER_TESTS=1 启用界面检查')
class WizardUI(unittest.TestCase):
    def setUp(self):
        # Reuse the temporary server and browser without inheriting QueueUI's tests.
        test_miraa.QueueUI.setUp(self)
        self.installs = []
        self.status = self.initial_status()
        self.modal = self.page.locator('#initWizardModal')
        self.page.route('**/api/init/status*', lambda r: r.fulfill(json=self.status))
        self.page.route('**/api/init/install', self.install)
        self.page.route('**/api/init/complete', lambda r: r.fulfill(json=dict(self.status, should_open_wizard=False)))
        self.page.route('**/api/init/ffmpeg-test', self.ffmpeg_response)
        self.page.route('**/api/state', lambda r: r.fulfill(json=dict(
            self.controller.get_state(), initialized=False, installer=self.status['installer'])))
        self.enterContext(patch.object(self.controller.installer, 'start', side_effect=AssertionError('实际安装')))

    def initial_status(self):
        # Exercise the production summary and mirror schema.
        modules = deps.TRANSFER_MODULES + deps.PROCESS_MODULES
        missing = {name: f"ModuleNotFoundError: No module named '{name}'" for name in modules}
        ffmpeg = dict(version='ffmpeg version 7.1.1-full_build-www.gyan.dev',
                      ffmpeg=r'C:\Program Files\Miraa Assistant\bin\ffmpeg.exe', source='系统 PATH')
        with patch.object(deps, '_probe_python_imports', return_value=(True, missing)), \
             patch.object(deps, 'resolve_active_ffmpeg', return_value=ffmpeg), \
             patch.object(deps, 'discover_ffmpeg_candidates', return_value=[]):
            data = deps.check_all_dependencies({'models': str(self.controller.output.parent / 'models')})
        data.update(should_open_wizard=True, custom_ffmpeg='', installer=self.controller.installer.get_state())
        return data

    def install(self, route):
        body = route.request.post_data_json
        self.installs.append(body)
        self.status['installer'].update(active=True, target=body['target'], progress=38,
                                        message='正在下载投送基础库…', speed_mb=2.5, mirror_name='清华 TUNA 源')
        route.fulfill(json={'installer': self.status['installer'], 'init_status': self.status})

    def ffmpeg_response(self, route):
        self.status['custom_ffmpeg'] = route.request.post_data_json['path']
        route.fulfill(json={'test_result': {'active': {'version': 'ffmpeg version 7.1.1'}},
                            'init_status': self.status})

    def open_wizard(self):
        self.page.reload()
        self.modal.wait_for()
        self.assertFalse(self.installs)
        self.assertFalse(self.page.locator('#wizOptions').evaluate('e=>e.open'))
        self.assertNotIn('ModuleNotFoundError', self.modal.inner_text())
        self.assertNotIn('ffmpeg version', self.modal.inner_text())
        self.assertEqual(self.modal.locator('input[type=radio], .wizard-steps').count(), 0)

    def assert_install(self, button, target, mirror='auto_cn'):
        with self.page.expect_response('**/api/init/install'):
            self.page.locator(button).click()
        self.assertEqual([body['target'] for body in self.installs], [target])
        self.assertEqual(self.installs[0]['mirror_profile'], mirror)
        self.assertFalse(self.installs[0].get('force', False))
        self.page.locator('#wizInstallProgress').wait_for()
        self.assertTrue(self.page.locator('#wizCancelInstallBtn').is_enabled())
        self.assertTrue(self.page.locator('#wizInstallAllBtn').is_hidden())
        self.assertIn('38%', self.page.locator('#wizPercent').inner_text())

    def ready(self):
        self.status['summary'].update(missing_required=[], missing_share=[], ready_for_share=True, all_core_ready=True)
        for component in self.status['components']:
            component.update(ok=True, status_text='已就绪', detail='组件已安装')
        self.status['installer'].update(active=False, progress=100, message='安装完成')

    def test_first_screen_only_shows_missing_and_starts_bulk_install_in_place(self):
        self.open_wizard()
        self.assertIn('4 个组件', self.page.locator('#wizHeadline').inner_text())
        self.assertEqual(self.page.locator('#wizPending .setup-pending').count(), 4)
        self.assertNotIn('FFmpeg', self.page.locator('#wizPending').inner_text())
        self.assertTrue(self.page.locator('#wizInstallShareBtn').is_hidden())
        self.assertTrue(self.page.locator('#wizardFinishBtn').is_hidden())
        self.assert_install('#wizInstallAllBtn', 'all_missing')
        self.ready()
        self.page.locator('#wizardFinishBtn').wait_for()
        self.assertFalse(self.page.locator('#wizInstallAllBtn').is_visible())
        with self.page.expect_response('**/api/init/complete'):
            self.page.locator('#wizardFinishBtn').click()
        self.modal.wait_for(state='hidden')
        self.assertFalse(self.page.locator('.layout').evaluate('e => e.inert'))

    def test_partial_model_reports_small_repairs_in_kb_in_both_lists(self):
        model = next(c for c in self.status['components'] if c['id'] == 'whisper_model')
        model['size_mb'] = 0.002
        self.open_wizard()
        self.assertIn('约 2 KB', self.page.locator('#wizPending').inner_text())
        self.assertIn('约 2 KB', self.page.locator('#depList').text_content())

    def test_ready_on_open_does_not_offer_unnecessary_install(self):
        self.ready()
        self.open_wizard()
        self.assertTrue(self.page.locator('#wizardFinishBtn').is_visible())
        self.assertTrue(self.page.locator('#wizInstallAllBtn').is_hidden())
        self.assertFalse(self.installs)

    def test_pip_activity_then_download_progress_in_wizard_and_advanced(self):
        inst = self.status['installer']
        inst.update(active=True, target='all_missing', indeterminate=True, progress=38,
                    message='正在下载 torch-2.7.1-cp311-cp311-win_amd64.whl · 缓存已写入 120 MB',
                    mirror_name='清华 TUNA 源', speed_mb=2.5)
        page = self.page
        page.emulate_media(reduced_motion='no-preference')
        self.open_wizard()
        self.assertTrue(page.locator('#wizPercent').is_hidden())
        for prefix in ('#wizInstall', '#installer'):
            if prefix == '#installer':
                page.locator('#wizardSkipFootBtn').click()
                page.locator('button[data-page=advanced]').click()
            bar = page.locator(prefix + 'Bar')
            bar.wait_for()
            self.assertEqual(page.locator(prefix + 'Msg').inner_text(), inst['message'])
            sub = page.locator(prefix + 'Sub').inner_text()
            self.assertNotIn('%', sub)
            self.assertIn(inst['mirror_name'], sub)
            self.assertIn('2.5 MB/s', sub)
            self.assertIsNone(bar.locator('..').get_attribute('aria-valuenow'))
            self.assertNotEqual(bar.evaluate('e => getComputedStyle(e).animationName'), 'none')
            page.emulate_media(reduced_motion='reduce')
            self.assertEqual(bar.evaluate('e => getComputedStyle(e).animationName'), 'none')
            page.emulate_media(reduced_motion='no-preference')

        inst.update(indeterminate=False, progress=62, message='正在下载模型…')
        page.locator('#installerSub').filter(has_text='总进度 62%').wait_for()
        page.locator('#openWizardBtn').click()
        page.locator('#wizPercent').filter(has_text='62%').wait_for()
        for prefix in ('#wizInstall', '#installer'):
            bar = page.locator(prefix + 'Bar')
            self.assertEqual(bar.locator('..').get_attribute('aria-valuenow'), '62')
            self.assertEqual(bar.evaluate('e => e.style.width'), '62%')
            self.assertEqual(bar.evaluate('e => getComputedStyle(e).animationName'), 'none')
            self.assertEqual(page.locator(prefix + 'Msg').text_content(), inst['message'])

    def test_live_command_output_is_collapsible_and_survives_completion(self):
        page = self.page
        page.set_viewport_size({'width': 375, 'height': 740})
        inst = self.status['installer']
        inst.update(active=True, indeterminate=True, message='下载 certifi',
                    logs=['Collecting ' + 'a' * 350, 'Downloading certifi.whl'])
        self.open_wizard()
        details = page.locator('#wizLogDetails')
        log = page.locator('#wizLog')
        self.assertTrue(log.is_hidden())
        details.locator('summary').click()
        self.assertIn('Downloading certifi.whl', log.inner_text())
        self.assertTrue(page.locator('#wizBody').evaluate('e => e.scrollWidth <= e.clientWidth + 1'))
        inst.update(message='正在安装 51 个依赖包…')
        inst['logs'].extend(['Installing collected packages: certifi, <b>torch</b>'] * 25)
        log.filter(has_text='Installing collected packages:').wait_for()
        self.assertEqual(log.locator('b').count(), 0)
        self.assertIn('51', page.locator('#wizInstallMsg').inner_text())
        self.assertTrue(log.evaluate('e => e.scrollTop > 0'))
        log.evaluate('e => e.scrollTop = 0')
        inst['logs'].append('Successfully installed certifi')
        log.filter(has_text='Successfully installed').wait_for()
        self.assertEqual(log.evaluate('e => e.scrollTop'), 0)
        details.locator('summary').click()
        self.assertTrue(log.is_hidden())
        self.ready()
        page.locator('#wizardFinishBtn').click()
        page.locator('button[data-page=advanced]').click()
        page.locator('#installerLogDetails summary').click()
        self.assertIn('Successfully installed', page.locator('#installerLog').inner_text())

    def test_diagnostics_and_manual_ffmpeg_are_available_without_extra_steps(self):
        self.open_wizard()
        self.page.locator('#wizOptions > summary').click()
        details = self.page.locator('#wizInstallList details')
        self.assertEqual(details.count(), len(self.status['components']))
        self.assertEqual(self.page.locator('#wizInstallList details[open]').count(), 0)
        transfer = details.filter(has_text='ModuleNotFoundError').first
        transfer.locator('summary').click()
        self.assertIn('ModuleNotFoundError', transfer.inner_text())
        path = r'D:\Media Tools\bin'
        self.page.locator('#wizFfmpegInput').fill(path)
        with self.page.expect_response('**/api/init/ffmpeg-test') as request:
            self.page.locator('#wizTestFfmpegBtn').click()
        self.assertEqual(request.value.request.post_data_json['path'], path)
        self.page.locator('#wizMirrorSelect').select_option('official')
        self.assert_install('#wizInstallShareBtn', 'share_missing', 'official')

    def test_failure_is_readable_and_allows_retry(self):
        self.status['installer'].update(error='ModuleNotFoundError: test', message='failed')
        self.open_wizard()
        self.assertIn('未完成', self.page.locator('#wizHeadline').inner_text())
        self.page.locator('#wizFailure > summary').click()
        self.assertIn('ModuleNotFoundError', self.page.locator('#wizFailureText').inner_text())
        self.assert_install('#wizInstallAllBtn', 'all_missing')

    def test_dark_theme_and_narrow_viewport(self):
        self.page.set_viewport_size({'width': 375, 'height': 740})
        self.page.emulate_media(color_scheme='dark')
        self.open_wizard()
        self.assertTrue(self.page.locator('#wizBody').evaluate('e => e.scrollHeight <= e.clientHeight + 1'))
        for expanded in (False, True):
            if expanded:
                self.page.locator('#wizOptions > summary').click()
            for selector in ('#initWizardModal', '#wizBody'):
                self.assertTrue(self.page.locator(selector).evaluate('e => e.scrollWidth <= e.clientWidth + 1'))
        self.page.locator('#wizardSkipFootBtn').click()
        self.modal.wait_for(state='hidden')
        self.assertFalse(self.installs)
