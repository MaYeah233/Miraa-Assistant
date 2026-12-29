"""Core regressions plus opt-in browser exercises against a temporary WebUI."""
import io
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import dependency_manager as deps
import drop_protocol
import library
import runtime_config
import subtitle_sync
import webui
import workflow

repo = Path(__file__).resolve().parents[1]


class SampleEngine:
    """仅提供确定的词时间，用于验证导出和同步，不进行模型推理。"""
    def __init__(self, settings, cancel_file):
        pass

    def check(self):
        pass

    def audio(self, *args):
        return range(16000 * 6)

    def align(self, audio, cues, job_id):
        return [
            dict(text=cue["text"], words=[
                dict(word=cue["text"], start=cue["start"] + 0.1, end=cue["end"] - 0.1)
            ]) for cue in cues
        ]


class Samples(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        media = self.root / "demo.mp4"
        media.write_bytes(b"placeholder")
        self.sub = self.root / "demo.srt"
        self.job = dict(video=str(media), layout="bilingual", subtitle=str(self.sub))

    def export(self, japanese="東京に行く"):
        self.sub.write_text(
            f"1\n00:00:01,000 --> 00:00:03,000\n{japanese}\n去东京\n", encoding="utf-8")
        row, = workflow.run_jobs([self.job], {}, self.root / "out", self.root / "cancel",
                                 lambda *args, **kwargs: None, engine_factory=SampleEngine)
        self.assertEqual(row["status"], "complete", row.get("error"))
        return Path(row["directory"])

    def test_bilingual_lrc_with_offset(self):
        path = self.root / "both.lrc"
        path.write_text("[offset:+200]\n[00:00.80]水です\n[00:00.80]是水\n", encoding="utf-8")
        jp, cn = workflow.bilingual_tracks(path)
        self.assertEqual((jp[0]["start"], cn[0]["start"], cn[0]["text"]), (1, 1, "是水"))

    def test_old_acceleration_preferences_do_not_change_cpu_or_phone_settings(self):
        settings = {'device': 'xpu', 'alignment_model': 'torch', 'device_name': '书房电脑'}
        workflow.write_json(self.root / 'settings.json', settings)
        with patch.object(runtime_config, 'BASE', self.root):
            loaded = runtime_config.load_settings()
        self.assertEqual(loaded['device_name'], settings['device_name'])
        self.assertNotIn('device', loaded)
        self.assertNotIn('alignment_model', loaded)

    def test_unmatched_lrc_rejected(self):
        path = self.root / "bad.lrc"
        path.write_text("[00:01.00]水です\n[00:02.00]是水\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            workflow.bilingual_tracks(path)

    def test_same_time_srt_pair(self):
        self.sub.write_text("1\n00:00:01,000 --> 00:00:03,000\n水です\n\n"
                            "2\n00:00:01,000 --> 00:00:03,000\n是水\n", encoding="utf-8")
        jp, cn = workflow.input_tracks(self.job)
        self.assertEqual((jp[0]["text"], cn[0]["text"]), ("水です", "是水"))

    def test_export_and_sync(self):
        folder = self.export()
        native = workflow.read_json(folder / "日语逐词.json")
        drop_protocol.validate_native(native)
        self.assertEqual(native["output"]["segments"][0]["text"], "東京に行く")
        cues = subtitle_sync.parse_srt((folder / "中文.srt").read_text(encoding="utf-8"))
        self.assertEqual(cues, [dict(start=1100, end=2900, text="去东京")])
        items, errors = library.scan_library(folder)
        self.assertFalse(errors)
        self.assertEqual([entry["ready"] for entry in items], [True])

    def test_escaped_text_survives_export(self):
        folder = self.export("&lt;東京&gt;に行く")
        native = workflow.read_json(folder / "日语逐词.json")
        self.assertEqual(native["output"]["segments"][0]["text"], "<東京>に行く")

    def test_incomplete_resume_is_not_published(self):
        dest = self.root / "sample.bin"
        url = "https://example.invalid/sample.bin"
        (self.root / "sample.bin.part").write_bytes(b"a" * 60)
        (self.root / "sample.bin.part.meta").write_text(url, encoding="utf-8")
        def response(request, **kwargs):
            if request.get_header("Range") == "bytes=90-":
                raise OSError("connection lost")
            self.assertEqual(request.get_header("Range"), "bytes=60-")
            reply = io.BytesIO(b"b" * 30)
            reply.status = 206
            reply.headers = {"Content-Range": "bytes 60-89/100", "Content-Length": "30"}
            return reply
        installer = deps.DependencyInstaller(lambda: {})
        with patch("urllib.request.urlopen", side_effect=response):
            try:
                installer._download_with_mirrors([("mock", url)], dest, min_bytes=80)
            except (RuntimeError, ValueError):
                pass
        self.assertFalse(dest.exists(), "只收到了 90/100 字节，不应写成正式文件")

    def test_failed_reinstall_keeps_previous_model(self):
        model = self.root / "faster_whisper" / "medium"
        model.mkdir(parents=True)
        sizes = [(name, 1) for name, _ in deps.WHISPER_FILES]
        for name, _ in sizes:
            (model / name).write_bytes(b"previous")
        installer = deps.DependencyInstaller(lambda: {})
        with patch.object(deps, "WHISPER_FILES", tuple(sizes)), \
             patch.object(installer, "_download_with_mirrors", side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                installer._install_one("whisper_model", {"whisper": [("mock", "https://example.invalid/")]},
                                       {"models": str(self.root)}, force=True)
        self.assertEqual({p.name: p.read_bytes() for p in model.iterdir() if p.is_file()},
                         {name: b"previous" for name, _ in sizes}, "重装失败应保留旧文件")


@unittest.skipUnless(os.getenv("MIRAA_BROWSER_TESTS") == "1", "设置 MIRAA_BROWSER_TESTS=1 启用界面检查")
class QueueUI(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shutil.copytree(repo / "web", root / "web")
        (root / "settings.json").write_text('{"initialized":true}', encoding="utf-8")
        for module in (webui, runtime_config, workflow, deps):
            self.enterContext(patch.object(module, "BASE", root))
        self.enterContext(patch.object(webui, "sync_active_ffmpeg", return_value=None))
        self.enterContext(patch.object(webui, "network_addresses", return_value=[]))
        self.enterContext(patch.object(webui.WebController, "refresh_init_status",
                                       return_value={"components": [], "summary": {}, "should_open_wizard": False}))
        self.controller = webui.WebController()
        server = webui.create_server(self.controller, host="127.0.0.1", port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("MIRAA_CHROMIUM"))
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.set_default_timeout(6000)
        self.page.goto(f"http://127.0.0.1:{server.server_port}")
        self.page.wait_for_function("state !== null")
        self.page.locator("button[data-layout=separate]").click()

    def drop_group(self, label):
        page = self.page
        page.evaluate(r"""i => {
            const dt = new DataTransfer();
            dt.items.add(new File(['placeholder'], i+'.mp4', {type:'video/mp4'}));
            dt.items.add(new File(['1\n00:00:01,000 --> 00:00:03,000\nテスト'+i+'\n'],
                                  i+'.ja.srt', {type:'text/plain'}));
            document.getElementById('processDropBanner').dispatchEvent(
                new DragEvent('drop',{bubbles:true, cancelable:true, dataTransfer:dt}));
        }""", label)
        page.wait_for_function("i=>['inJapanese','inChinese'].some(id=>document.getElementById(id).value.endsWith(i+'.ja.srt'))",
                               arg=label)

    def test_replacing_draft_is_atomic_on_upload_failure(self):
        self.drop_group("A")
        first = self.page.evaluate("draftJob()")
        self.page.route("**/api/upload-stream?name=B.ja.srt",
                        lambda route: route.fulfill(status=400, json={"error": "模拟中断"}))
        self.page.evaluate("""() => {
            const dt = new DataTransfer();
            dt.items.add(new File(['movie'], 'B.mp4'));
            dt.items.add(new File(['sub'], 'B.ja.srt'));
            document.getElementById('inVideo').dispatchEvent(
                new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:dt}));
        }""")
        self.page.wait_for_function("document.querySelector('#toast').textContent === '模拟中断'")
        self.assertEqual(self.page.evaluate("draftJob()"), first)
        self.assertTrue(self.page.locator('#addJobBtn').is_enabled())

    def test_new_draft_replaces_unqueued_subtitles(self):
        self.drop_group("A")
        self.drop_group("B")
        draft = self.page.evaluate("draftJob()")
        self.assertTrue(draft["japanese"].endswith("B.ja.srt"))
        self.assertEqual(draft["chinese"], "")

    def add_group(self, label):
        page = self.page
        self.drop_group(label)
        with page.expect_response("**/api/jobs/add") as response:
            page.locator("#addJobBtn").click()
        self.assertTrue(response.value.ok, response.value.text())
        page.wait_for_function("n=>state.jobs.length===n", arg=len(self.controller.jobs))

    def test_new_group_resets_previous_subtitles(self):
        self.add_group("A")
        self.add_group("B")
        job = self.controller.jobs[-1]
        actual = tuple(Path(job.get(key, "")).name for key in ("video", "japanese", "chinese"))
        self.assertEqual(actual, ("B.mp4", "B.ja.srt", ""))

    def manual_drop(self, label, *extensions, target='manualDropBanner'):
        self.page.evaluate("""({label, files, target}) => {
            const dt = new DataTransfer();
            for (const [ext, content] of Object.entries(files)) {
                dt.items.add(new File([content], label + '.' + ext));
            }
            document.getElementById(target).dispatchEvent(new DragEvent('drop',
                {bubbles:true, cancelable:true, dataTransfer:dt}));
        }""", {'label': label, 'target': target, 'files': {
            ext: self.manual_files[ext] for ext in extensions}})
        self.page.wait_for_function("!document.getElementById('manAddBtn').disabled")

    def open_manual(self):
        from tests.test_review import make_package
        folder = make_package(self.controller.output.parent, self.controller.output)
        self.manual_files = {'wav': 'placeholder', 'json': (folder / '日语逐词.json').read_text(encoding='utf-8'),
                             'srt': (folder / '中文.srt').read_text(encoding='utf-8')}
        self.page.locator('[data-page=advanced]').click()
        self.manual_drop('A', 'wav', 'json', 'srt')
        self.page.locator('#manTitle').fill('A 的自定义名称')

    def test_manual_group_without_translation_never_reuses_previous_entry(self):
        self.open_manual()
        page = self.page
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 1')
        self.assertFalse(any(page.evaluate('manualPayload()')[k] for k in ('title', 'video', 'japanese', 'chinese')))
        # Re-select A, then replace the entire draft by dropping B over a field.
        page.locator('#manualList .list-item').click()
        self.assertTrue(page.locator('#manChinese').input_value().endswith('A.srt'))
        self.manual_drop('B', 'wav', 'json', target='manVideo')
        self.assertEqual(page.locator('#manualList .selected').count(), 0)
        page.locator('#manUpdateBtn').click()
        self.assertIn('请先在下方列表选中', page.locator('#toast').text_content())
        self.assertEqual(self.controller.manual[0]['title'], 'A 的自定义名称')
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 2')
        first, second = self.controller.manual
        self.assertEqual(first['title'], 'A 的自定义名称')
        self.assertEqual((second['title'], second['chinese']), ('B.wav', ''))
        with patch('drop_protocol.probe_media', return_value={'format': {'duration': 6}}):
            item = drop_protocol.Material(second, 'ffmpeg', self.controller.output / 'cache')
        self.assertIsNone(item.cn_text)
        self.assertFalse(item.metadata['setting']['showBothSubtitles'])

    def test_manual_chinese_sync_resets_after_add_and_group_drop(self):
        self.open_manual()
        page = self.page
        sync = page.locator('#manSyncCn')
        sync.uncheck()
        page.locator('#manAddBtn').click()
        page.wait_for_function("state.manual.length === 1 && !document.getElementById('manAddBtn').disabled")
        self.assertTrue(sync.is_checked())

        page.locator('#manualList .list-item').click()
        self.assertFalse(sync.is_checked())
        self.manual_drop('B', 'wav', 'json', 'srt')
        self.assertTrue(sync.is_checked())
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 2')
        first, second = workflow.read_json(webui.BASE / 'advanced_queue.json')
        self.assertFalse(first['sync_chinese'])
        self.assertTrue(second['chinese'].endswith('B.srt'))
        self.assertTrue(second['sync_chinese'])

    def test_manual_failed_group_preserves_draft_and_single_drop_updates_only_one_field(self):
        self.open_manual()
        page = self.page
        page.locator('#manAddBtn').click()
        page.locator('#manualList .list-item').click()
        page.locator('#manTitle').fill('A 尚未保存的修改')
        page.locator('#manSyncCn').uncheck()
        before = page.evaluate('manualPayload()')
        page.route("**/api/upload-stream?name=B.json",
                   lambda route: route.fulfill(status=400, json={"error": "模拟中断"}))
        self.manual_drop('B', 'wav', 'json')
        self.assertEqual(page.locator('#toast').text_content(), '模拟中断')
        self.assertEqual(page.evaluate('manualPayload()'), before)
        self.assertEqual(page.locator('#manualList .selected').count(), 1)
        self.manual_drop('new', 'srt', target='manChinese')
        after = page.evaluate('manualPayload()')
        self.assertTrue(after['chinese'].endswith('new.srt'))
        self.assertEqual(after, dict(before, chinese=after['chinese']))
        self.assertEqual(page.locator('#manualList .selected').count(), 1)
        with page.expect_response('**/api/manual/update') as response:
            page.locator('#manUpdateBtn').click()
        self.assertTrue(response.value.ok, response.value.text())
        self.assertEqual(self.controller.manual, [after])

    def test_switching_directories_never_shows_or_shares_previous_items(self):
        from tests.test_review import make_package
        ctrl, page = self.controller, self.page
        make_package(ctrl.output.parent, ctrl.output)
        empty = ctrl.output.parent / 'empty'
        empty.mkdir()
        page.locator('[data-page=transfer]').click()
        page.wait_for_function('!state.scanning && state.library_items.length === 1')
        page.locator('#selectAllLibBtn').click()
        page.wait_for_function('state.checked.length === 1')
        previous = page.evaluate('state')
        gate = threading.Event()

        def scan(root):
            gate.wait(10)
            return library.scan_library(root)

        with patch.object(webui, 'scan_library', side_effect=scan), \
             patch.object(ctrl, 'open_dialog', return_value={'path': str(empty)}), \
             patch.object(webui, 'diagnose_for_action'), patch.object(webui, 'DropServer') as server:
            try:
                # Ordinary refreshes still let the user use the existing selection.
                page.locator('#refreshLibBtn').click()
                page.wait_for_function('state.scanning')
                self.assertTrue(page.locator('#sendCheckedBtn').is_enabled())
                page.locator('#chooseLibBtn').click()
                page.wait_for_function('state.library_pending')
                # A delayed poll for the previous directory must not restore its controls.
                page.evaluate('s => renderState(s)', previous)
                self.assertEqual(page.locator('#libraryRootInput').input_value(), str(empty))
                self.assertEqual(page.locator('#libraryList .list-item').count(), 0)
                for button in ('selectAllLibBtn', 'sendCheckedBtn', 'openSelectedResultBtn'):
                    self.assertTrue(page.locator('#' + button).is_disabled())
                for action in ('toggle', 'all', 'set'):
                    with self.assertRaisesRegex(ValueError, '扫描'):
                        ctrl.update_checked(action, previous['checked'][0], ctrl.library_revision)
                with self.assertRaisesRegex(ValueError, '扫描'):
                    ctrl.start_sharing(previous)
            finally:
                gate.set()
            page.wait_for_function('!state.scanning && !state.library_pending')
            self.assertEqual(page.evaluate('state.library_items'), [])
            self.assertFalse(ctrl.checked)
            with self.assertRaisesRegex(ValueError, '切换'):
                ctrl.update_checked('all', None, previous['library_revision'])
            with self.assertRaisesRegex(ValueError, '切换'):
                ctrl.start_sharing(previous)
            server.assert_not_called()
        page.locator('#useOutputBtn').click()
        page.wait_for_function('state.library_items.length === 1 && !state.scanning')
        self.assertFalse(ctrl.checked)

    def test_manual_share_rechecks_queue_after_dependency_diagnosis(self):
        ctrl, page = self.controller, self.page
        with patch.object(webui, 'network_addresses', return_value=[('test', '127.0.0.1')]):
            ctrl.refresh_network()
        self.open_manual()
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 1 && state.settings.address')
        page.locator('#optDeviceName').fill('旧窗口')
        ctrl._apply_settings(dict(device_name='新窗口', mode='dialogue', copy_video=False))
        original = dict(ctrl.settings)
        saved = (webui.BASE / 'settings.json').read_bytes()
        entered, resume = threading.Event(), threading.Event()

        def diagnose(action, settings):
            settings.update(ffmpeg='detected', python='detected')
            entered.set()
            resume.wait(10)

        with patch.object(webui, 'diagnose_for_action', side_effect=diagnose), \
             patch.object(webui, 'DropServer') as server, page.expect_response('**/api/share/start') as response:
            try:
                page.locator('#manualSendBtn').click()
                self.assertTrue(entered.wait(3))
                # Another window must still be able to edit the queue during a slow probe.
                self.assertTrue(ctrl.lock.acquire(timeout=1))
                try:
                    ctrl.update_manual(dict(action='remove', indices=[0], manual_revision=ctrl.manual_revision))
                finally:
                    ctrl.lock.release()
            finally:
                resume.set()
        self.assertEqual(response.value.status, 400)
        self.assertIn('手动列表已变更', response.value.json()['error'])
        self.assertEqual(ctrl.settings, original)
        self.assertEqual((webui.BASE / 'settings.json').read_bytes(), saved)
        server.assert_not_called()

    def test_manual_double_remove_and_edits_from_another_page(self):
        self.open_manual()
        page = self.page
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 1')
        self.manual_drop('B', 'wav', 'json')
        page.locator('#manAddBtn').click()
        page.wait_for_function('state.manual.length === 2')
        page.locator('#manualList .list-item').first.click()
        page.locator('#manTitle').fill('A 的草稿')
        old = page.evaluate('state.manual_revision')
        draft = page.evaluate('manualPayload()')
        other = page.context.browser.new_page()
        other.set_default_timeout(6000)
        other.goto(page.url)
        other.locator('[data-page=advanced]').click()
        other.locator('#manualList .list-item').first.click()
        gate = threading.Event()
        update = self.controller.update_manual

        def delayed(payload):
            gate.wait(10)
            return update(payload)

        with patch.object(self.controller, 'update_manual', side_effect=delayed) as requests:
            try:
                other.locator('#manRemoveBtn').dblclick()
                self.assertTrue(other.locator('#manRemoveBtn').is_disabled())
                self.assertTrue(other.locator('#manUpdateBtn').is_disabled())
            finally:
                gate.set()
            other.wait_for_function('state.manual.length === 1')
            self.assertEqual(requests.call_count, 1)
        page.wait_for_function('state.manual.length === 1')
        self.assertEqual(page.locator('#manualList .selected').count(), 0)
        self.assertEqual(page.evaluate('manualPayload()'), draft)
        page.locator('#manUpdateBtn').click()
        for change in (dict(action='update', index=0, entry=draft), dict(action='remove', indices=[0])):
            with self.assertRaisesRegex(ValueError, '列表已变更'):
                update(dict(change, manual_revision=old))
        saved = workflow.read_json(webui.BASE / 'advanced_queue.json')
        self.assertEqual([entry['title'] for entry in saved], ['B.wav'])
        self.assertEqual(saved, self.controller.manual)

    def test_removed_task_stays_removed(self):
        self.add_group("A")
        self.page.locator("#clearInputBtn").click()
        self.add_group("B")
        self.page.locator("#jobsList .list-item").last.click()
        with self.page.expect_response("**/api/jobs/remove"):
            self.page.locator("#removeJobBtn").click()
        self.page.wait_for_function("state.jobs.length===1")
        captured = []
        def capture(cmd, **kwargs):
            captured.extend(workflow.read_json(cmd[-1])["jobs"])
            return Mock(stdout=[], wait=lambda: 0)
        with patch.object(webui, "diagnose_for_action", return_value=None), \
             patch.object(webui, "subprocess", Mock(Popen=capture, PIPE=-1, STDOUT=-2)):
            with self.page.expect_response("**/api/processing/start") as response:
                self.page.locator("#startProcessBtn").click()
            self.assertTrue(response.value.ok, response.value.text())
        self.assertEqual([Path(job["video"]).name for job in captured], ["A.mp4"])

    def test_optional_updates_are_in_advanced_and_install_needs_consent(self):
        import app_update
        page = self.page
        page.locator('[data-page=advanced]').click()
        self.assertFalse(page.locator('#autoUpdateCheck').is_checked())
        with page.expect_response('**/api/update/preference'):
            page.locator('#autoUpdateCheck').check()
        page.wait_for_function('state.settings.check_updates === true')
        self.assertTrue(runtime_config.load_settings()['check_updates'])
        with patch.object(app_update, 'latest', return_value=app_update.Release('99.2.0', 4096, 'a' * 64)), \
             patch.object(app_update, 'download') as download:
            page.locator('#checkUpdate').click()
            page.locator('#installUpdate').wait_for()
            self.assertIn('v99.2.0 · 4 KB', page.locator('#updateStatus').inner_text())
            self.assertTrue(page.locator('#updateNotes').get_attribute('href').endswith('/tag/v99.2.0'))
            page.once('dialog', lambda dialog: dialog.dismiss())
            page.locator('#installUpdate').click()
            download.assert_not_called()
            self.assertEqual(self.controller.update['phase'], 'available')
        page.locator('[data-page=process]').click()
        self.assertTrue(page.locator('#processDropBanner').is_visible())

    def test_optional_review_from_queue_and_reopen_in_transfer(self):
        from tests.test_review import make_package
        from review import Review
        page = self.page
        folder = make_package(self.controller.output.parent, self.controller.output)
        self.controller.jobs = [dict(id='done', status='完成', output=str(folder), video='sample.wav',
                                     title='sample.wav', layout='separate', japanese='test.srt')]
        self.controller.refresh_library()
        page.reload()
        page.locator('#jobsList .rv-open').wait_for()
        self.assertTrue(page.locator('#reviewPanel').is_hidden())
        page.locator('[data-page=transfer]').click()
        page.locator('#libraryList .check-box').check()
        page.wait_for_function('state.checked.length === 1')
        self.assertTrue(page.locator('#sendCheckedBtn').is_enabled())
        self.assertTrue(page.locator('#reviewPanel').is_hidden())
        page.locator('[data-page=process]').click()
        with patch.object(Review, 'audio', return_value=bytes(16000 * 4 * 4)):
            page.locator('#jobsList .rv-open').click()
            page.locator('#page-listen.active #reviewPanel').wait_for()
            self.assertTrue(page.locator('#rvEditor').is_hidden())
            page.locator('#rvNextFlag').click()
            page.wait_for_function("!document.querySelector('#rvPlayWord').disabled")
            self.assertIn('建议试听', page.locator('#rvFlag').inner_text())
            page.locator('#rvLoop').check()
            page.locator('#rvPlayLine').click()
            self.assertTrue(page.locator('#rvStop').is_enabled())
            page.locator('#rvStop').click()
            page.locator('#rvStart').fill('4.250')
            page.locator('#rvStart').blur()
            page.locator('#rvUndo').click()
            self.assertEqual(page.locator('#rvStart').input_value(), '4.100')
            page.locator('#rvText').fill('大雨です')
            page.locator('#rvChinese').fill('下大雨了')
            page.locator('#rvStart').fill('4.250')
            page.locator('#rvChecked').check()
            page.locator('#rvSave').click()
            page.wait_for_function("document.querySelector('#rvStatus').textContent.includes('已保存')")
            page.locator('#rvClose').click()
            page.locator('#listenLibrary .rv-open').wait_for()
            page.locator('[data-page=transfer]').click()
            page.locator('#libraryList .rv-open').click()
            page.locator('#page-listen.active #rvEditToggle').click()
            page.locator('#rvList button').nth(1).click()
            self.assertEqual(page.locator('#rvText').input_value(), '大雨です')
            self.assertEqual(page.locator('#rvStart').input_value(), '4.250')
            self.assertEqual(page.locator('#rvChinese').input_value(), '下大雨了')
            self.assertTrue(page.locator('#rvChecked').is_checked())
            self.assertTrue(page.locator('#libraryList .check-box').is_checked())


if __name__ == "__main__":
    unittest.main(verbosity=2)
