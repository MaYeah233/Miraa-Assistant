"""Exercise the listening page with a real, silent WAV and the temporary WebUI."""
import os
import shutil
import subprocess
import unittest
import wave

from drop_protocol import DropServer, Material
from tests import test_miraa
from tests.test_review import make_package, set_media, set_words
from workflow import read_json


@unittest.skipUnless(os.getenv('MIRAA_BROWSER_TESTS') == '1', '设置 MIRAA_BROWSER_TESTS=1 启用界面检查')
class ListeningUI(unittest.TestCase):
    def setUp(self):
        test_miraa.QueueUI.setUp(self)
        output = self.controller.output
        self.folder = make_package(output.parent, output)
        self.write_wav(6 * 16000)
        self.controller.refresh_library()
        self.page.reload()
        self.page.locator('.nav-btn[data-page=listen]').click()
        self.library = self.page.locator('#page-listen #listenLibrary')
        self.item = self.library.locator('.rv-open')
        self.panel = self.page.locator('#page-listen #reviewPanel')
        self.item.wait_for()

    def write_wav(self, frames):
        audio = self.folder / 'sample.wav'
        with wave.open(str(audio), 'wb') as stream:
            stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            stream.writeframes(bytes(frames * 2))
        set_media(self.folder, audio, duration=frames / 16000, audio_stream=0)

    def open_player(self):
        self.item.click()
        self.panel.wait_for()
        self.rows = self.panel.locator('#rvList > button')
        self.rows.nth(1).wait_for()
        self.media = self.page.wait_for_function("""() =>
            [...document.querySelectorAll('#reviewPanel audio, #reviewPanel video')]
                .find(m => m.readyState >= 1 && Number.isFinite(m.duration))""")
        self.assertAlmostEqual(self.media.evaluate('m => m.duration'), 6, delta=.05)

    def test_navigation_search_optional_editing_and_back(self):
        nav = self.page.locator('.nav-btn').evaluate_all('buttons => buttons.map(b => b.dataset.page)')
        i = nav.index('listen')
        self.assertEqual(nav[i-1:i+2], ['transfer', 'listen', 'advanced'])
        self.assertTrue(self.panel.is_hidden())
        search = self.library.locator('#listenSearch')
        search.fill('没有匹配的素材')
        self.item.wait_for(state='hidden')
        search.fill('sample')
        self.open_player()
        self.assertTrue(self.library.is_hidden())
        self.assertTrue(self.panel.locator('#rvText').is_hidden())
        self.panel.locator('#rvEditToggle').click()
        self.panel.locator('#rvText').wait_for()
        self.panel.locator('#rvEditToggle').click()
        self.panel.locator('#rvText').wait_for(state='hidden')
        self.panel.locator('#rvClose').click()
        self.item.wait_for()
        self.assertTrue(self.panel.is_hidden())

    def test_play_pause_speed_subtitle_sync_and_leaving_page(self):
        self.open_player()
        play = self.panel.locator('#rvPlay')
        speed = self.panel.locator('#rvSpeed')
        rate = speed.evaluate('s => [...s.options].find(o => Number(o.value) !== 1).value')
        speed.select_option(rate)
        play.click()
        self.page.wait_for_function('m => !m.paused && m.currentTime > .1', arg=self.media)
        self.assertAlmostEqual(self.media.evaluate('m => m.playbackRate'), float(rate))
        play.click()
        self.page.wait_for_function('m => m.paused', arg=self.media)
        speed.select_option('1')

        # Let playback cross the second subtitle boundary without clicking the row.
        self.media.evaluate('m => { m.currentTime = 3.8; }')
        play.click()
        current = self.panel.locator('#rvList > button[aria-current=true]')
        current.filter(has_text='雨です').wait_for()
        self.assertEqual(current.count(), 1)
        self.assertFalse(self.media.evaluate('m => m.paused'))
        self.page.locator('.nav-btn[data-page=advanced]').click()
        self.page.wait_for_function('m => m.paused', arg=self.media)

    def test_sentence_seek_and_loop(self):
        self.open_player()
        self.rows.first.click()
        self.page.wait_for_function('m => m.currentTime >= 1 && m.currentTime < 2.9', arg=self.media)
        loop = self.panel.locator('#rvLoop')
        loop.check()
        if self.media.evaluate('m => m.paused'):
            self.panel.locator('#rvPlay').click()
        # The first aligned sentence runs from 1.1 to 2.9 seconds.
        self.media.evaluate('m => { m.currentTime = 2.75; }')
        self.page.wait_for_function('m => !m.paused && m.currentTime >= 1 && m.currentTime < 2',
                                    arg=self.media)
        self.assertEqual(self.rows.first.get_attribute('aria-current'), 'true')
        loop.uncheck()
        self.media.evaluate('m => { m.currentTime = 2.75; }')
        self.page.wait_for_function('m => !m.paused && m.currentTime > 3.1', arg=self.media)
        self.panel.locator('#rvClose').click()
        self.item.wait_for()
        self.assertTrue(self.media.evaluate('m => m.paused'))

    def test_dirty_edit_guards_back_and_sidebar_navigation(self):
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        word = self.panel.locator('#rvText')
        word.fill('水でした')
        for selector in ('#rvClose', '.nav-btn[data-page=transfer]'):
            self.page.once('dialog', lambda dialog: dialog.dismiss())
            self.page.locator(selector).click()
            self.assertTrue(self.panel.is_visible())
            self.assertEqual(word.input_value(), '水でした')
        self.page.once('dialog', lambda dialog: dialog.accept())
        self.page.locator('#rvClose').click()
        self.item.wait_for()

    def test_single_click_switches_words_even_if_previous_word_grows(self):
        set_words(self.folder, 0, [dict(word='水', start=1.1, end=2), dict(word='です', start=2, end=2.9)])
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        field = self.panel.locator('#rvText')
        words = self.panel.locator('#rvWords button')
        for value in ('これはきれいなお水', 'お水'):
            words.first.click()
            field.fill(value)
            words.nth(1).click()
            self.assertEqual(words.nth(1).get_attribute('aria-pressed'), 'true')
            self.assertEqual(field.input_value(), 'です')
        field.fill('でした')
        with self.page.expect_response('**/api/review/save') as response:
            self.panel.locator('#rvSave').click()
        self.assertTrue(response.value.ok, response.value.text())
        first = read_json(self.folder / '日语逐词.json')['output']['segments'][0]
        self.assertEqual([w['word'] for w in first['words']], ['お水', 'でした'])
        self.assertIn('お水でした', (self.folder / '日语.srt').read_text(encoding='utf-8'))

    def test_undo_discards_invalid_field_before_previous_translation(self):
        # At this width the invalid-time message can wrap and move the footer.
        self.page.set_viewport_size({'width': 1152, 'height': 720})
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        self.panel.locator('#rvChinese').fill('第一句已修正')
        self.panel.locator('#rvNext').click()
        end = self.panel.locator('#rvEnd')
        end.fill('6.001')
        undo = self.panel.locator('#rvUndo')
        undo.click()
        self.assertEqual(end.input_value(), '4.900')
        self.assertNotIn('起止时间', self.panel.locator('#rvStatus').inner_text())
        self.assertEqual(self.rows.nth(1).get_attribute('aria-current'), 'true')
        self.assertIn('第一句已修正', self.rows.first.inner_text())
        self.assertTrue(self.panel.locator('#rvSave').is_enabled())
        undo.click()
        self.assertEqual(self.panel.locator('#rvChinese').input_value(), '是水')
        self.assertTrue(self.panel.locator('#rvSave').is_disabled())

    def test_single_click_saves_translation_that_wraps_in_the_editor(self):
        self.page.set_viewport_size({'width': 1152, 'height': 950})
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        translation = '下雨的时候，记得带上雨伞。' * 6
        self.panel.locator('#rvChinese').fill(translation)
        with self.page.expect_response('**/api/review/save') as response:
            self.panel.locator('#rvSave').click()
        self.assertTrue(response.value.ok, response.value.text())
        self.assertIn(translation, (self.folder / '中文.srt').read_text(encoding='utf-8'))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 ffprobe')
    def test_stop_sharing_and_save_without_losing_edits_or_stopping_another_session(self):
        controller = self.controller
        controller.settings['ffmpeg'] = shutil.which('ffmpeg')
        item = Material(controller.library_items[0]['entry'], controller.settings['ffmpeg'],
                        controller.output.parent / 'cache')
        server = DropServer([item], '127.0.0.1').start(advertise=False)
        self.addCleanup(server.stop)
        with controller.lock:
            controller.server = server
            controller.share_revision += 1
        self.page.wait_for_function('state.sharing')
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        chinese = self.panel.locator('#rvChinese')
        chinese.fill('这是水')
        save = self.panel.locator('#rvSave')
        self.assertIn('停止投送', save.inner_text())
        self.page.once('dialog', lambda dialog: dialog.dismiss())
        save.click()
        self.assertIs(controller.server, server)
        self.assertEqual(chinese.input_value(), '这是水')
        self.assertTrue(save.is_enabled())

        def change_session(dialog):
            # Simulate another window starting a new session while the dialog is open.
            with controller.lock:
                controller.share_revision += 1
            dialog.accept()

        self.page.once('dialog', change_session)
        with self.page.expect_response('**/api/share/stop') as response:
            save.click()
        self.assertEqual(response.value.status, 400)
        self.assertIs(controller.server, server)
        self.assertEqual(chinese.input_value(), '这是水')
        self.page.wait_for_function('revision => state.share_revision === revision', arg=controller.share_revision)
        self.page.once('dialog', lambda dialog: dialog.accept())
        with self.page.expect_response('**/api/review/save') as response:
            save.click()
        self.assertTrue(response.value.ok, response.value.text())
        self.assertIsNone(controller.server)
        self.assertFalse(controller.sharing_preparing)
        self.assertTrue(server.stopping.is_set())
        self.panel.locator('#rvClose').click()
        self.open_player()
        self.panel.locator('#rvEditToggle').click()
        self.assertEqual(chinese.input_value(), '这是水')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 ffprobe')
    def test_legacy_aac_tail_allows_navigation_and_translation_only_save(self):
        video = self.folder / 'legacy.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:d=6',
                        '-f', 'lavfi', '-i', 'sine=d=6:frequency=440', '-c:v', 'mpeg4', '-c:a', 'aac', str(video)],
                       check=True, timeout=15)
        set_media(self.folder, video, audio_stream=None, duration=6.014)
        set_words(self.folder, -1, [dict(word='雨です', start=4.1, end=6.014)])
        self.controller.settings['ffmpeg'] = shutil.which('ffmpeg')
        self.controller.refresh_library()
        self.page.wait_for_function("state.library_items.some(i => i.entry.video.endsWith('legacy.mp4'))")
        self.item.click()
        self.panel.locator('#rvEditToggle').click()
        self.panel.locator('#rvNext').click()
        end = self.panel.locator('#rvEnd')
        self.assertEqual(end.input_value(), '6.014')
        self.page.wait_for_function("!document.getElementById('rvPlayLine').disabled")
        self.panel.locator('#rvPrev').click()
        self.assertEqual(self.panel.locator('#rvPosition').inner_text(), '第 1 / 2 句')
        self.panel.locator('#rvChinese').fill('这是水')
        with self.page.expect_response('**/api/review/save') as response:
            self.panel.locator('#rvSave').click()
        self.assertTrue(response.value.ok, response.value.text())
        self.assertEqual(read_json(self.folder / '日语逐词.json')['output']['segments'][-1]['end'], 6.014)
        self.panel.locator('#rvNext').click()
        end.fill('6.001')
        self.panel.locator('#rvSave').click()
        self.assertIn('起止时间', self.panel.locator('#rvStatus').inner_text())

    def test_last_word_uses_rounded_millisecond_boundary_for_saving_and_navigation(self):
        self.write_wav(78399)  # 4.8999375 s; last word ends at 4.900 s.
        self.controller.settings['ffmpeg'] = shutil.which('ffmpeg') or 'ffmpeg'
        self.item.click()
        self.panel.locator('#rvEditToggle').click()
        self.panel.locator('#rvList button').nth(1).click()
        end = self.panel.locator('#rvEnd')
        self.assertEqual(end.input_value(), '4.900')
        self.panel.locator('#rvChinese').fill('正在下雨')
        end.fill('4.901')
        self.panel.locator('#rvSave').click()
        self.assertIn('起止时间', self.panel.locator('#rvStatus').inner_text())
        end.fill('4.900')
        with self.page.expect_response('**/api/review/save') as response:
            self.panel.locator('#rvSave').click()
        self.assertTrue(response.value.ok, response.value.text())
        self.panel.locator('#rvPrev').click()
        self.assertEqual(self.panel.locator('#rvPosition').inner_text(), '第 1 / 2 句')
        self.assertIn('正在下雨', (self.folder / '中文.srt').read_text(encoding='utf-8'))

    def open_video(self, name, video_codec, audio_codec, dual=False):
        video = self.folder / name
        tracks = ['-map', '0:v', '-map', '1:a', '-map', '1:a', '-disposition:a:0', '0',
                  '-disposition:a:1', 'default'] if dual else []
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:d=6',
                        '-f', 'lavfi', '-i', 'anullsrc=d=6', *tracks, '-c:v', video_codec, '-c:a', audio_codec, str(video)],
                       check=True, timeout=12)
        set_media(self.folder, video, audio_stream=2 if dual else 1, audio_stream_count=2 if dual else 1)
        self.controller.settings['ffmpeg'] = shutil.which('ffmpeg')
        # The media path participates in the library ID. Wait for the new item
        # before opening it, including after a previous player's async refresh.
        self.controller.refresh_library()
        self.page.wait_for_function('name => !state.scanning && state.library_items.some(i => i.entry.video.endsWith(name))',
                                    arg=name)
        self.item.click()
        player = self.panel.locator('video')
        player.wait_for()
        self.page.wait_for_function('document.querySelector("#rvMedia video").videoWidth === 160')
        return player

    @unittest.skipUnless(shutil.which('ffmpeg'), '需要 FFmpeg')
    def test_two_playable_tracks_still_use_the_aligned_audio_stream(self):
        player = self.open_video('dual.webm', 'libvpx', 'libopus', dual=True)
        self.assertIn('&start=0', player.get_attribute('src'))

    @unittest.skipUnless(shutil.which('ffmpeg'), '需要 FFmpeg')
    def test_video_with_unsupported_audio_recovers_both_tracks(self):
        # Chromium can decode the VP8 picture while silently dropping AC-3.
        # Ordinary WebM with Opus must still play without transcoding.
        for name, codec in [('original.webm', 'libopus'), ('surround.mkv', 'ac3')]:
            with self.subTest(codec=codec):
                player = self.open_video(name, 'libvpx', codec)
                self.panel.locator('#rvList button').first.click()
                self.page.wait_for_function('''() => {
                    const m = document.querySelector('#rvMedia video');
                    return !m.paused && m.videoWidth && m.currentTime > .5 &&
                        m.webkitAudioDecodedByteCount > 0;
                }''')
                if codec == 'libopus':
                    self.assertNotIn('&start=', player.get_attribute('src'))
                self.assertEqual(player.evaluate('m => m.captureStream().getAudioTracks().length'), 1)
                current = self.panel.locator('#rvList button').first
                self.assertEqual(current.get_attribute('aria-current'), 'true')
                self.panel.locator('#rvClose').click()
                self.item.wait_for()

    @unittest.skipUnless(shutil.which('ffmpeg'), '需要 FFmpeg')
    def test_video_above_subtitles_with_compatibility_playback_and_seek(self):
        player = self.open_video('test.mkv', 'ffv1', 'pcm_s16le')
        self.assertIn('&start=', player.get_attribute('src'))
        self.assertLess(player.bounding_box()['y'], self.panel.locator('#rvList').bounding_box()['y'])
        self.panel.locator('#rvList button').nth(1).click()
        self.page.wait_for_function('''() => {
            const m = document.querySelector('#rvMedia video');
            return m.src.includes('&start=4.1') && !m.paused && m.currentTime > .1;
        }''')
        self.assertEqual(self.panel.locator('#rvElapsed').inner_text(), '0:04')
