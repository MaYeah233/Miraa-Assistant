"""Exercise the listening page with a real, silent WAV and the temporary WebUI."""
import hashlib
import os
import shutil
import subprocess
import unittest
import wave

from tests import test_miraa
from tests.test_review import make_package
import workflow


@unittest.skipUnless(os.getenv('MIRAA_BROWSER_TESTS') == '1', '设置 MIRAA_BROWSER_TESTS=1 启用界面检查')
class ListeningUI(unittest.TestCase):
    def setUp(self):
        test_miraa.QueueUI.setUp(self)
        output = self.controller.output
        folder = self.folder = make_package(output.parent, output)
        # Replace the fixture's placeholder with six seconds of playable PCM.
        audio = folder / 'sample.wav'
        with wave.open(str(audio), 'wb') as stream:
            stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            stream.writeframes(bytes(6 * 16000 * 2))
        digest = hashlib.sha256(audio.read_bytes()).hexdigest()
        for name, key in [('material.json', 'video_sha256'), ('日语逐词.json', 'audio_sha256')]:
            data = workflow.read_json(folder / name)
            data.get('local_alignment', data)[key] = digest
            workflow.write_json(folder / name, data)
        self.controller.refresh_library()
        self.page.reload()
        self.page.locator('.nav-btn[data-page=listen]').click()
        self.library = self.page.locator('#page-listen #listenLibrary')
        self.item = self.library.locator('.rv-open')
        self.panel = self.page.locator('#page-listen #reviewPanel')
        self.item.wait_for()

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

    def open_video(self, name, video_codec, audio_codec):
        video = self.folder / name
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:d=6',
                        '-f', 'lavfi', '-i', 'anullsrc=d=6', '-c:v', video_codec, '-c:a', audio_codec, str(video)],
                       check=True, timeout=12)
        info = workflow.read_json(self.folder / 'material.json')
        workflow.write_json(self.folder / 'material.json', dict(info, video=video.name))
        self.controller.settings['ffmpeg'] = shutil.which('ffmpeg')
        self.item.click()
        player = self.panel.locator('video')
        player.wait_for()
        self.page.wait_for_function('document.querySelector("#rvMedia video").videoWidth === 160')
        return player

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
