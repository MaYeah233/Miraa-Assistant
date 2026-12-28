from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave

import library
from engine.media import audio_cache_name
from review import Review
from tests.test_review import make_package, set_media
import webui
import workflow


class ReviewMediaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = make_package(self.root, self.root / 'output')
        self.manifest = self.folder / 'material.json'
        self.info = workflow.read_json(self.manifest)
        self.media = self.folder / self.info['video']
        self.settings = {'cache': str(self.root / 'cache'), 'ffmpeg': 'ffmpeg'}
        self.enterContext(patch.object(webui, 'BASE', self.root))
        self.enterContext(patch.object(webui, 'load_settings', return_value=self.settings))
        self.enterContext(patch.object(webui, 'sync_active_ffmpeg'))
        self.enterContext(patch.object(webui.WebController, 'refresh_network'))
        self.enterContext(patch.object(webui.WebController, 'refresh_library'))
        self.controller = webui.WebController()
        self.controller.library_items, _ = library.scan_library(self.folder)
        self.item = self.controller.library_items[0]
        self.server = webui.create_server(self.controller, port=0)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.auth = {'X-Miraa-Token': self.server.api_token}
        self.url = '/api/review?id=' + self.item['id']

    def request(self, url, method='GET', headers=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        try:
            conn.request(method, url, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def review(self):
        status, _, body = self.request(self.url, headers=self.auth)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_media_capability_does_not_grant_api_access_or_accept_paths(self):
        self.assertEqual(self.request(self.url)[0], 403)
        data = self.review()
        self.assertEqual(data['media_kind'], 'audio')
        self.assertNotIn('vocals_url', data)
        url = data['media_url']
        self.assertNotIn(self.server.api_token, url)
        self.assertNotIn(self.media.name, url)
        self.assertNotEqual(url, data['fallback_url'])
        for invalid in ['/api/review/media', url + 'a', url + '&ticket=other', url + '&source=vocals',
                        url + '&path=material.json', url + '&start=1',
                        self.url + '&' + url.split('?')[1], '/api/review/audio?' + url.split('?')[1]]:
            with self.subTest(url=invalid):
                self.assertEqual(self.request(invalid)[0], 403)
        self.assertEqual(self.request('/api/review/media', headers=self.auth)[0], 403)
        self.assertEqual(self.request(url, 'POST', self.auth)[0], 415)
        origin = f'http://127.0.0.1:{self.server.server_port}'
        self.assertEqual(self.request(url, headers={'Origin': origin, 'Referer': origin + '/'})[0], 200)
        for headers in [{'Host': 'elsewhere.invalid'}, {'Origin': 'https://elsewhere.invalid'},
                        {'Referer': 'https://elsewhere.invalid'}, {'Sec-Fetch-Site': 'cross-site'},
                        {'Origin': origin.replace('127.0.0.1', 'localhost')}]:
            with self.subTest(headers=headers):
                self.assertEqual(self.request(url, 'HEAD', headers)[0], 403)
                self.assertEqual(self.request(url, headers=headers)[0], 403)

    def test_full_file_and_byte_ranges(self):
        original = bytes(range(256)) * 3000
        self.media.write_bytes(original)
        set_media(self.folder, self.media)
        url = self.review()['media_url']
        for method in ('GET', 'HEAD'):
            status, headers, body = self.request(url, method)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'], 'audio/wav')
            self.assertEqual(headers['Accept-Ranges'], 'bytes')
            self.assertEqual(headers['Cross-Origin-Resource-Policy'], 'same-origin')
            self.assertEqual(int(headers['Content-Length']), len(original))
            self.assertEqual(body, original if method == 'GET' else b'')
            for value, start, stop in [('0-0', 0, 1), ('1024-', 1024, len(original)),
                                        ('-256', len(original)-256, len(original)),
                                        ('18-9999999', 18, len(original)), ('-9999999', 0, len(original))]:
                with self.subTest(method=method, value=value):
                    status, headers, body = self.request(url, method, {'Range': 'bytes=' + value})
                    self.assertEqual(status, 206)
                    self.assertEqual(headers['Content-Range'], f'bytes {start}-{stop-1}/{len(original)}')
                    self.assertEqual(int(headers['Content-Length']), stop - start)
                    self.assertEqual(body, original[start:stop] if method == 'GET' else b'')
        for value in ['bytes=768000-', 'bytes=5-3', 'bytes=-0', 'bytes=-', 'bytes=0-9,10-14', 'other=1-']:
            with self.subTest(value=value):
                status, headers, body = self.request(url, headers={'Range': value})
                self.assertEqual(status, 416)
                self.assertEqual(headers['Content-Range'], f'bytes */{len(original)}')
                self.assertEqual(body, b'')

    def test_ticket_is_bound_to_completed_item_and_current_file(self):
        url = self.review()['media_url']
        self.item['reviewable'] = False
        self.assertEqual(self.request(url)[0], 403)
        self.item['reviewable'] = True
        workflow.write_json(self.manifest, dict(self.info, status='processing'))
        self.assertEqual(self.request(url)[0], 403)
        other = self.root / 'another.mp4'
        other.write_bytes(b'other')
        workflow.write_json(self.manifest, dict(self.info, video=str(other)))
        self.assertEqual(self.request(url)[0], 403)
        workflow.write_json(self.manifest, self.info)
        self.media.write_bytes(b'replaced')
        self.assertEqual(self.request(url)[0], 403)
        self.controller.jobs = [{'id': 'job', 'output': str(self.folder), 'status': '完成'}]
        self.url = '/api/review?id=job'
        status, _, body = self.request(self.url, headers=self.auth)
        self.assertEqual(status, 400)
        self.assertIn('重新处理', json.loads(body)['error'])
        set_media(self.folder, self.media)
        url = self.review()['media_url']
        self.assertEqual(self.request(url)[2], b'replaced')
        self.controller.jobs.clear()
        self.assertEqual(self.request(url)[0], 403)

    def test_vocals_require_song_cache_and_never_fall_back_to_original(self):
        self.info['audio_stream'] = 0
        cache = Path(self.settings['cache']) / self.info['video_sha256'] / audio_cache_name('song', 0)
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b'vocals')
        self.assertNotIn('vocals_url', self.review())
        workflow.write_json(self.manifest, dict(self.info, mode='song'))
        native = self.folder / self.info['japanese']
        data = workflow.read_json(native)
        data['local_alignment']['mode'] = 'song'
        workflow.write_json(native, data)
        data = self.review()
        self.assertTrue(data['vocals'])
        self.assertEqual(self.request(data['vocals_url'], headers={'Range': 'bytes=1-'})[2], b'ocals')
        self.assertEqual(self.request(data['media_url'])[2], b'placeholder')
        cache.unlink()
        self.assertEqual(self.request(data['vocals_url'])[0], 403)
        self.assertNotIn('vocals_url', self.review())

    def test_transcode_only_on_demand_and_stops_when_stream_closed(self):
        with patch('review.subprocess.Popen') as popen:
            url = self.review()['fallback_url']
            self.assertEqual(self.request(url, 'HEAD')[0], 200)
            for value in ('nan', 'inf', '-1', '6', 'invalid', ''):
                self.assertEqual(self.request(url + '&start=' + value)[0], 400)
            popen.assert_not_called()
            process = popen.return_value.__enter__.return_value
            process.poll.return_value = None
            process.stdout.read1.return_value = b'a chunk'
            chunks = Review(self.folder).transcode(self.settings, 0)
            self.assertEqual(next(chunks), b'a chunk')
            chunks.close()
            process.kill.assert_called_once()
            process.stdout.read1.assert_called_once()

    def make_delayed_video(self):
        video = self.folder / 'delayed.mkv'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=6',
                        '-itsoffset', '2', '-f', 'lavfi', '-i', 'sine=frequency=330:d=4',
                        '-c:v', 'ffv1', '-c:a', 'pcm_s16le', str(video)], check=True, timeout=15)
        return video

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 ffprobe')
    def test_legacy_delayed_video_save_probes_duration_on_fresh_review(self):
        set_media(self.folder, self.make_delayed_video(), duration=4)
        manifest = workflow.read_json(self.manifest)
        for duration in (4, None):
            with self.subTest(old_duration=duration):
                if duration is None:
                    manifest.pop('duration')
                workflow.write_json(self.manifest, manifest)
                payload = Review(self.folder).view({})
                self.assertEqual(payload['duration'], duration)
                word = payload['lines'][-1]['words'][-1]
                word['end'] = 6.001
                with self.assertRaisesRegex(ValueError, '超出媒体时长'):
                    Review(self.folder).save(self.settings, payload)
                word['end'] = 6
                Review(self.folder).save(self.settings, payload)
                saved = Review(self.folder)
                self.assertEqual(saved.duration, 6)
                self.assertEqual(saved.segments[-1]['end'], 6)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 ffprobe')
    def test_legacy_video_ticket_uses_probed_duration_and_track(self):
        set_media(self.folder, self.make_delayed_video(), duration=4, mode='song')
        native = self.folder / self.info['japanese']
        doc = workflow.read_json(native)
        doc['local_alignment']['mode'] = 'song'
        workflow.write_json(native, doc)
        cache = Path(self.settings['cache']) / doc['local_alignment']['audio_sha256']
        cache.mkdir(parents=True)
        (cache / audio_cache_name('song', 1)).write_bytes(b'vocals')
        view = self.review()
        self.assertEqual(view['duration'], 6)
        self.assertEqual(self.request(view['vocals_url'])[2], b'vocals')
        self.assertEqual(self.request(view['fallback_url'] + '&start=4.5')[0], 200)
        self.assertEqual(self.request(view['fallback_url'] + '&start=6')[0], 400)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
    def test_audio_fallback_seeks_and_clip_endpoint_still_works(self):
        with wave.open(str(self.media), 'wb') as dest:
            dest.setparams((1, 2, 16000, 0, 'NONE', ''))
            dest.writeframes(bytes(2 * 16000 * 3))
        set_media(self.folder, self.media)
        data = self.review()
        status, headers, body = self.request(data['fallback_url'] + '&start=2', headers={'Range': 'bytes=0-'})
        self.assertEqual(status, 200, body[:200])
        self.assertEqual(headers['Content-Type'], 'audio/mpeg')
        self.assertEqual(headers['Accept-Ranges'], 'none')
        self.assertTrue(18000 < len(body) < 26000, len(body))  # 1 second of 160 kb/s MP3
        url = self.url.replace('/api/review?', '/api/review/audio?') + '&start=0&end=1'
        status, headers, body = self.request(url, headers=self.auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'application/octet-stream')
        self.assertEqual(len(body), 16000 * 4)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
    def test_non_native_video_streams_webm(self):
        video = self.folder / 'test.mkv'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=1',
                        '-f', 'lavfi', '-i', 'anullsrc=d=1', '-c:v', 'ffv1', '-c:a', 'pcm_s16le', str(video)],
                       check=True, timeout=10)
        set_media(self.folder, video)
        data = self.review()
        self.assertEqual(data['media_kind'], 'video')
        self.assertEqual(self.request(data['media_url'], 'HEAD')[1]['Content-Type'], 'video/x-matroska')
        status, headers, body = self.request(data['fallback_url'] + '&start=0.2')
        self.assertEqual(status, 200, body[:200])
        self.assertEqual(headers['Content-Type'], 'video/webm')
        self.assertTrue(body.startswith(bytes.fromhex('1a45dfa3')))
        self.assertIn(b'V_VP8', body)
        self.assertIn(b'A_OPUS', body)
