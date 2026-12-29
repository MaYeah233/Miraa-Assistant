"""Regressions for media matching, legacy reports and optional cover images."""
import hashlib
from http.client import HTTPConnection
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from drop_protocol import DropServer, Material
from engine.media import probe_media
from library import scan_library
from review import Review
from tests.test_review import make_package, set_media
from workflow import read_json, write_json
import webui


class Transfers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = make_package(self.root, self.root / 'out', chinese=False)
        self.manifest = self.folder / 'material.json'
        self.native = self.folder / '日语逐词.json'
        self.cache = self.root / 'cache'

    def prepare(self, ffmpeg='ffmpeg', folder=None):
        items, errors = scan_library(folder or self.folder)
        self.assertFalse(errors)
        return Material(items[0]['entry'], ffmpeg, self.cache)

    def transfer_controller(self):
        self.enterContext(patch.object(webui, 'BASE', self.root))
        self.enterContext(patch.object(webui, 'load_settings', return_value={'ffmpeg': 'ffmpeg'}))
        for name in ('sync_active_ffmpeg', 'save_settings', 'diagnose_for_action'):
            self.enterContext(patch.object(webui, name))
        self.enterContext(patch.object(webui, 'network_addresses', return_value=[('test', '127.0.0.1')]))
        # Run scan/start/stop synchronously without opening a network listener.
        self.enterContext(patch('webui.threading.Thread', side_effect=lambda target, daemon: Mock(start=target)))
        self.enterContext(patch('webui.DropServer'))
        self.material = self.enterContext(patch('webui.Material'))
        return webui.WebController()

    def test_rejected_share_does_not_apply_settings(self):
        ctrl = self.transfer_controller()
        snapshot = ctrl.refresh_library(str(self.folder))
        rev = snapshot['library_revision']
        checked = ctrl.update_checked('all', None, rev)['checked']
        ctrl.update_manual(dict(action='add', entry=snapshot['library_items'][0]['entry']))
        original = dict(ctrl.settings)
        address = ctrl.selected_address, ctrl.address_user_chosen
        valid = dict(source='library', library_revision=rev, checked=checked)
        stale = dict(device_name='旧设备', copy_video=False, mode='dialogue', address='127.0.0.2')
        for message, request, settings in [
            ('列表已变更', dict(source='manual', manual_revision=0), stale),
            ('目录已切换', dict(valid, library_revision=rev - 1), stale),
            ('勾选的素材', dict(valid, checked=[]), stale),
            ('没有可用网络', valid, dict(stale, address='')),
            ('设备名称', valid, dict(stale, device_name='长' * 13)),
        ]:
            with self.subTest(message=message), patch.object(webui, 'write_json') as write:
                with self.assertRaisesRegex(ValueError, message):
                    ctrl.start_sharing(dict(request, settings=settings))
                webui.save_settings.assert_not_called()
                write.assert_not_called()
                self.assertEqual(ctrl.settings, original)
                self.assertEqual((ctrl.selected_address, ctrl.address_user_chosen), address)
                self.assertEqual(ctrl.share_revision, 0)
        self.material.assert_not_called()

    def test_failed_share_diagnosis_discards_all_pending_settings(self):
        ctrl = self.transfer_controller()
        rev = ctrl.refresh_library(str(self.folder))['library_revision']
        checked = ctrl.update_checked('all', None, rev)['checked']
        original = dict(ctrl.settings)

        def fail(action, settings):
            settings.update(ffmpeg='detected')
            raise webui.DependencyError('python_transfer', '缺少依赖', '投送运行库缺失')

        webui.diagnose_for_action.side_effect = fail
        with self.assertRaisesRegex(webui.DependencyError, '投送运行库缺失'):
            ctrl.start_sharing(dict(library_revision=rev, checked=checked, settings={'device_name': '旧设备'}))
        self.assertEqual(ctrl.settings, original)
        webui.save_settings.assert_not_called()
        self.material.assert_not_called()

    def test_share_does_not_overwrite_settings_changed_during_diagnosis(self):
        ctrl = self.transfer_controller()
        rev = ctrl.refresh_library(str(self.folder))['library_revision']
        checked = ctrl.update_checked('all', None, rev)['checked']
        latest = dict(ctrl.settings, device_name='新设备')

        def change_settings(action, settings):
            ctrl._apply_settings({'device_name': '新设备'})
            settings.update(ffmpeg='detected')

        webui.diagnose_for_action.side_effect = change_settings
        with self.assertRaisesRegex(ValueError, '设置或任务已变更'):
            ctrl.start_sharing(dict(library_revision=rev, checked=checked, settings={'device_name': '旧设备'}))
        self.assertEqual(ctrl.settings, latest)
        webui.save_settings.assert_called_once_with(latest)
        self.material.assert_not_called()

    def test_only_the_displayed_selection_or_manual_revision_can_be_shared(self):
        ctrl = self.transfer_controller()

        def post(path, **payload):
            return ctrl.handle_api('POST', '/api/' + path, {}, payload)[1]

        snapshot = post('library/root', root=str(self.folder))
        revision = snapshot['library_revision']
        selected = post('library/check', action='all', library_revision=revision)
        entry = selected['library_items'][0]['entry']
        with self.assertRaisesRegex(ValueError, '勾选'):
            post('share/start', source='library', library_revision=revision, checked=[])
        self.material.assert_not_called()
        webui.diagnose_for_action.side_effect = lambda action, settings: settings.update(ffmpeg='detected')
        first = post('share/start', source='library', library_revision=revision, checked=selected['checked'],
                     settings={'device_name': '新设备', 'mode': 'dialogue'})
        self.assertTrue(first['sharing'])
        self.assertEqual(self.material.call_args.args[:2], (entry, 'detected'))
        self.assertEqual(first['share_name'], '新设备')
        self.assertEqual(first['settings']['mode'], 'dialogue')
        webui.save_settings.assert_called_once_with(ctrl.settings)
        post('share/stop', share_revision=first['share_revision'])

        queue = post('manual/update', action='add', entry=entry)
        old = queue['manual_revision']
        queue = post('manual/update', action='update', index=0, manual_revision=old, entry=dict(entry, title='新标题'))
        with self.assertRaisesRegex(ValueError, '列表已变更'):
            post('share/start', source='manual', manual_revision=old)
        second = post('share/start', source='manual', manual_revision=queue['manual_revision'])
        self.assertTrue(second['sharing'])
        self.assertEqual(self.material.call_args.args[0]['title'], '新标题')
        with self.assertRaisesRegex(ValueError, '刷新页面'):
            post('share/stop')
        with self.assertRaisesRegex(ValueError, '任务已变更'):
            post('share/stop', share_revision=first['share_revision'])
        self.assertFalse(ctrl.share_cancel.is_set())
        self.assertTrue(ctrl.get_state()['sharing'])
        post('share/stop', share_revision=second['share_revision'])

    def test_external_file_replacement_cannot_mix_new_media_with_old_subtitles(self):
        info = read_json(self.manifest)
        external = self.root / 'sample.wav'
        write_json(self.manifest, dict(info, video=str(external)))
        with patch('drop_protocol.probe_media', return_value={'format': {'duration': 6}}):
            self.prepare()
            Review(self.folder)
            # Keep both file name and size unchanged.
            external.write_bytes(b'x' * external.stat().st_size)
            for open_item in (self.prepare, lambda: Review(self.folder),
                              lambda: Review(self.folder, audio_only=True)):
                with self.assertRaisesRegex(ValueError, '重新处理'):
                    open_item()
            # Both digest sources work independently. Old exports with neither still open.
            native = read_json(self.native)
            digest = native['local_alignment'].pop('audio_sha256')
            write_json(self.native, native)
            with self.assertRaisesRegex(ValueError, '重新处理'):
                self.prepare()
            info.pop('video_sha256')
            write_json(self.manifest, dict(info, video=str(external)))
            self.prepare()
            Review(self.folder)
            native['local_alignment']['audio_sha256'] = digest
            write_json(self.native, native)
            with self.assertRaisesRegex(ValueError, '重新处理'):
                self.prepare()
            with self.assertRaisesRegex(ValueError, '重新处理'):
                Review(self.folder, audio_only=True)

    def test_renamed_identical_media_uses_one_digest_across_preview_requests(self):
        original = self.folder / 'sample.wav'
        other = original.rename(self.folder / 'renamed.wav')
        write_json(self.manifest, dict(read_json(self.manifest), video=other.name))
        with patch('review.hashlib.file_digest', wraps=hashlib.file_digest) as digest:
            Review(self.folder)
            Review(self.folder, audio_only=True)
            digest.assert_called_once()
        with patch('drop_protocol.probe_media', return_value={'format': {'duration': 6}}):
            self.assertTrue(self.prepare().video.samefile(other))

    def test_shared_subtitles_in_one_report_have_independent_selection_ids(self):
        root = self.root / 'legacy'
        root.mkdir()
        for name in ('a.wav', 'b.wav', 'jp.json', 'cn.srt'):
            (root / name).touch()
        jobs = [dict(media='a.wav', json='jp.json'), dict(media='b.wav', json='jp.json'),
                dict(media='b.wav', json='jp.json', chinese_srt='cn.srt')]
        write_json(root / '处理报告.json', {'jobs': [*jobs, jobs[0]]})
        items, errors = scan_library(root)
        self.assertFalse(errors)
        self.assertEqual(len(items), 3)
        for item in items:
            checked = {item['id']}
            self.assertEqual([row for row in items if row['id'] in checked], [item])
        self.assertEqual(scan_library(root)[0], items)

    def test_video_skips_attached_pic_and_allows_missing_thumbnail(self):
        info = {'format': {'duration': 6}, 'streams': [
            {'index': 0, 'codec_type': 'video', 'disposition': {'attached_pic': 1}},
            {'index': 2, 'codec_type': 'video', 'width': 160, 'height': 90}]}
        with patch('drop_protocol.probe_media', return_value=info), patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b'')
            item = self.prepare()
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('-map') + 1], '0:2')
            self.assertLess(args.index('-protocol_whitelist'), args.index('-i'))
            self.assertEqual(args[args.index('-protocol_whitelist') + 1], 'file,pipe')
            self.assertEqual(item.media_type, 'video')
            self.assertAlmostEqual(item.metadata['ratio'], 16/9)
            self.assertIsNone(item.metadata['thumbnailPath'])
            run.side_effect = subprocess.TimeoutExpired('ffmpeg', 40)
            self.assertIsNone(self.prepare().thumbnail)

    def test_thumbnail_rebuilds_truncated_or_unreadable_cache(self):
        info = {'format': {'duration': 6}, 'streams': [{'index': 0, 'codec_type': 'video'}]}
        jpeg = b'\xff\xd8\xff\xe0frame\xff\xd9'
        with patch('drop_protocol.probe_media', return_value=info), patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=jpeg)
            self.assertEqual(self.prepare().thumbnail, jpeg)
            path, = self.cache.iterdir()
            self.assertEqual(self.prepare().thumbnail, jpeg)
            run.assert_called_once()
            path.write_bytes(jpeg[:-2])
            self.assertEqual(self.prepare().thumbnail, jpeg)
            self.assertEqual(path.read_bytes(), jpeg)
            with patch.object(Path, 'read_bytes', side_effect=PermissionError('cache busy')):
                self.assertEqual(self.prepare().thumbnail, jpeg)
            self.assertEqual(run.call_count, 3)

    def test_failed_thumbnail_publish_keeps_memory_image_and_cleans_unique_temp_files(self):
        info = {'format': {'duration': 6}, 'streams': [{'index': 0, 'codec_type': 'video'}]}
        jpeg = b'\xff\xd8\xff\xe0frame\xff\xd9'
        attempts = []

        def blocked(source, dest):
            self.assertEqual(source.parent.resolve(), self.cache.resolve())
            self.assertEqual(source.read_bytes(), jpeg)
            self.assertNotEqual(source, dest)
            self.assertFalse(dest.exists())
            attempts.append(source)
            raise PermissionError('cache busy')

        with patch('drop_protocol.probe_media', return_value=info), patch('subprocess.run') as run, \
                patch.object(Path, 'replace', blocked):
            run.return_value = subprocess.CompletedProcess([], 0, stdout=jpeg)
            for _ in range(2):
                item = self.prepare()
                self.assertEqual(item.thumbnail, jpeg)
                self.assertTrue(item.metadata['thumbnailPath'])
                self.assertEqual(list(self.cache.iterdir()), [])
            self.assertEqual(len(set(attempts)), 2)
            run.return_value = subprocess.CompletedProcess([], 0, stdout=jpeg[:-2])
            self.assertIsNone(self.prepare().thumbnail)

    def test_interrupted_write_preserves_existing_thumbnail(self):
        info = {'format': {'duration': 6}, 'streams': [{'index': 0, 'codec_type': 'video'}]}
        old = b'\xff\xd8old\xff\xd9'
        fresh = b'\xff\xd8new\xff\xd9'
        create = tempfile.NamedTemporaryFile

        def interrupted(**kwargs):
            stream = create(**kwargs)
            write = stream.write

            def write_part(data):
                write(data[:2])
                raise OSError('disk full')

            stream.write = write_part
            return stream

        with patch('drop_protocol.probe_media', return_value=info), patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=old)
            self.assertEqual(self.prepare().thumbnail, old)
            run.return_value = subprocess.CompletedProcess([], 0, stdout=fresh)
            with patch.object(Path, 'read_bytes', side_effect=PermissionError('busy')), \
                    patch.object(tempfile, 'NamedTemporaryFile', interrupted):
                self.assertEqual(self.prepare().thumbnail, fresh)
            path, = self.cache.iterdir()
            self.assertEqual(path.read_bytes(), old)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 ffprobe')
    def test_mp3_album_art_and_video_can_share_one_transfer(self):
        ffmpeg = shutil.which('ffmpeg')
        audio = ['-f', 'lavfi', '-i', 'sine=frequency=440:d=6']
        picture = ['-f', 'lavfi', '-i', 'color=c=cyan:s=160x90:r=1:d=1']
        items = []
        for name, options in [
            ('plain.mp3', ['-c:a', 'libmp3lame']),
            ('cover.mp3', [*picture, '-map', '0:a', '-map', '1:v', '-c:a', 'libmp3lame', '-c:v', 'mjpeg',
                           '-disposition:v:0', 'attached_pic', '-id3v2_version', '3']),
            ('video.mkv', ['-f', 'lavfi', '-i', 'color=s=160x90:d=6', '-c:v', 'ffv1', '-c:a', 'pcm_s16le']),
        ]:
            folder = shutil.copytree(self.folder, self.root / (name + '-out'))
            path = folder / name
            subprocess.run([ffmpeg, '-nostdin', '-v', 'error', *audio, *options, str(path)],
                           check=True, timeout=15)
            if name == 'cover.mp3':
                self.assertTrue(any(s['disposition']['attached_pic'] for s in probe_media(ffmpeg, path)['streams']))
            set_media(folder, path)
            items.append(self.prepare(ffmpeg, folder))
        self.assertEqual([item.media_type for item in items], ['audio', 'audio', 'video'])
        self.assertIsNone(items[1].metadata['thumbnailPath'])
        self.assertTrue(items[2].thumbnail.startswith(b'\xff\xd8'))
        server = DropServer(items, '127.0.0.1').start(advertise=False)
        self.addCleanup(server.stop)
        conn = HTTPConnection('127.0.0.1', server.port, timeout=5)
        self.addCleanup(conn.close)
        for item in items:
            conn.request('GET', '/download?materialId=' + item.id)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), item.video.read_bytes())
