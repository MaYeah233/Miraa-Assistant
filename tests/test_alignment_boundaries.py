"""LRC parsing and Whisper window limits, without downloading a model."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine import alignment
from engine.core import clean_srt_text, make_native, read_subtitle_pair
from review import Review
from tests.test_miraa import SampleEngine
import workflow


class LyricTests(unittest.TestCase):
    def parse(self, text, duration=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'demo.lrc'
            path.write_text(text, encoding='utf-8')
            return read_subtitle_pair(path, duration=duration)

    def test_open_lyric_at_or_past_media_end_reports_out_of_range(self):
        for text in ('[00:02.00]雨', '[00:02.00]雨\n[00:02.00]下雨'):
            for duration in (2, 1.999):
                with self.subTest(text=text, duration=duration):
                    with self.assertRaisesRegex(ValueError, '字幕开始时间超出视频长度'):
                        self.parse(text, duration)

    def test_open_bilingual_lyric_uses_only_a_known_later_media_end(self):
        for duration, end in ((None, 3), (0, 3), (2.25, 2.25)):
            with self.subTest(duration=duration):
                jp, cn, _ = self.parse('[00:02.00]雨\n[00:02.00]下雨', duration)
                for track in (jp, cn):
                    self.assertEqual((track[0]['end'], track[0]['lrc_end']), (end, 'media'))

    def test_bilingual_brackets_and_bracket_only_lines(self):
        jp, cn, _ = self.parse(
            '[00:00.50][春]が来た\n[00:00.50][春天]到了\n'
            '[00:02.50][雨]\n[00:02.50][下雨]')
        self.assertEqual([cue['text'] for cue in jp], ['[春]が来た', '[雨]'])
        self.assertEqual([cue['text'] for cue in cn], ['[春天]到了', '[下雨]'])

    def test_single_line_multiple_timestamps_offset_and_word_timing(self):
        jp, cn, _ = self.parse(
            '[ti:歌]\n[ar:歌手][offset:-250]\n'
            '[00:01.25][00:04.25]<00:01.25>[春]の<00:01.80>[雨]\n'
            '[00:06.25][by:編集者]また[君]に')
        self.assertFalse(cn)
        self.assertEqual([(cue['start'], cue['text']) for cue in jp],
                         [(1, '[春]の[雨]'), (4, '[春]の[雨]'), (6, 'また[君]に')])

    def test_blank_time_markers_close_both_tracks_without_becoming_lyrics(self):
        jp, cn, _ = self.parse(
            '[offset:+250]\n[00:00.10]水\n[00:00.10]水\n[00:01.00]\n'
            '[00:03.00]雨\n[00:03.00]下雨\n[00:09.00]\n[00:09.00]')
        for track in (jp, cn):
            self.assertEqual([(cue['start'], cue['end']) for cue in track], [(.35, 1.25), (3.25, 9.25)])

    def test_srt_import_modes_strip_styles_then_decode_entities_once(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / 'sample.wav'
        source.touch()
        jp = '<i>&lt;東京&gt;</i>に行く &amp; &amp;lt;'
        cn = '<b>去&lt;东京&gt;</b> &amp; &amp;lt;'
        files = {}
        for name, text in (('japanese', jp), ('chinese', cn), ('both', jp + '\n' + cn)):
            path = root / f'{name}.srt'
            path.write_text('1\n00:00:01,000 --> 00:00:02,000\n' + text, encoding='utf-8')
            files[name] = str(path)
        jobs = [{'video': str(source), 'subtitle': files['both']},
                {'video': str(source), 'layout': 'separate', 'japanese': files['japanese'], 'chinese': files['chinese']}]
        rows = workflow.run_jobs(jobs, {}, root / 'out', root / 'cancel', lambda *a, **kw: None, SampleEngine)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['status'], 'complete', row.get('error'))
            folder = Path(row['directory'])
            native = workflow.read_json(folder / '日语逐词.json')
            self.assertEqual(native['output']['segments'][0]['text'], '<東京>に行く & &lt;')
            self.assertIn('去<东京> & &lt;', (folder / '中文.srt').read_text(encoding='utf-8'))

    def test_literal_brackets_survive_reprocessing_exported_subtitles(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / 'sample.wav'
        source.touch()
        subtitle = root / 'both.srt'
        subtitle.write_text(
            '1\n00:00:01,000 --> 00:00:03,000\n'
            '<FONT face="Yu Gothic" color="#af0"><i>&lt;東京&gt;</i></FONT>へ行く &amp; &#60;Tokyo&#62;\n'
            '<B>去&lt;东京&gt;</B> &amp; &#x3C;Tokyo&#x3E;\n', encoding='utf-8')
        job = {'video': str(source), 'subtitle': str(subtitle)}
        jp, cn = '<東京>へ行く & <Tokyo>', '去<东京> & <Tokyo>'
        for run in (1, 2):
            with self.subTest(run=run):
                row, = workflow.run_jobs([job], {}, root / 'out', root / 'cancel', lambda *a, **kw: None, SampleEngine)
                self.assertEqual(row['status'], 'complete', row.get('error'))
                folder = Path(row['directory'])
                review = Review(folder)
                self.assertEqual(review.segments[0]['text'], jp)
                line, = review.view({})['lines']
                self.assertEqual(''.join(word['word'] for word in line['words']), jp)
                self.assertEqual(line['chinese'], cn)
                for name, expected in (('日语.srt', jp), ('中文.srt', cn)):
                    self.assertEqual((folder / name).read_text(encoding='utf-8').splitlines()[2], expected)
                job = {'video': str(source), 'layout': 'separate',
                       'japanese': str(folder / '日语.srt'), 'chinese': str(folder / '中文.srt')}

    def test_style_names_do_not_match_prefixes_or_comparisons(self):
        text = '<b站> <iPhone> <font-family> 2 < 3 > 1 <雨>'
        self.assertEqual(clean_srt_text(text), text)
        self.assertEqual(clean_srt_text('<u>雨</u>と<S>雪</s> <font color=red>花</font>'), '雨と雪 花')
        self.assertEqual(clean_srt_text('&lt;b&gt;見出し&lt;/b&gt;'), '<b>見出し</b>')


class AlignmentBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.engine = alignment.Engine.__new__(alignment.Engine)
        self.engine.check = Mock()
        self.engine.whisper = self.model = Mock()
        self.model.hf_tokenizer.encode.side_effect = lambda text, **_: Mock(ids=list(map(ord, text)))
        self.enterContext(patch.object(alignment, 'emit'))

    @staticmethod
    def result(*parts):
        rows = [{'words': [{'word': text, 'start': start, 'end': end}]}
                for text, start, end in parts]
        return Mock(to_dict=lambda: {'segments': rows})

    def test_interlude_preserves_short_first_lyric_and_next_start(self):
        def one_window(clip, segments, **options):
            self.assertLessEqual(len(clip), 30 * 16000)
            return self.result((segments[0]['text'], .35, 1.5))

        def multi_window(clip, tokens, **options):
            self.assertGreater(len(clip), 30 * 16000)
            return self.result((''.join(map(chr, tokens)), .35, 1.5))

        self.model.align_words.side_effect = one_window
        self.model.align.side_effect = multi_window
        for gap in (29, 30, 40):
            with self.subTest(gap=gap):
                cues = [{'start': .1, 'end': gap+.1, 'text': '今日はいい天気です。'},
                        {'start': gap+.1, 'end': gap+1.1, 'text': '駅まで歩きましょう。'}]
                segments = self.engine.align(range((gap+5)*16000), cues, 'test')
                first, second = make_native(segments, {})['output']['segments']
                self.assertEqual((first['end'], second['start']), (1.5, gap+.1))
        self.assertEqual(self.model.align.call_count, 2)

    def test_exact_sample_limit_after_padding(self):
        self.model.align_words.return_value = self.model.align.return_value = self.result(('水', .35, 1.5))
        for samples in (480000, 480001):
            cue = {'start': 1, 'end': .65 + samples / 16000 - .4, 'text': '水'}
            self.engine.align(range(35*16000), [cue], 'test')
        self.model.align_words.assert_called_once()
        self.model.align.assert_called_once()
        self.assertEqual(len(self.model.align_words.call_args.args[0]), 480000)
        self.assertEqual(len(self.model.align.call_args.args[0]), 480001)

    def test_final_lyric_uses_end_marker_or_remaining_audio(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model.align_words.return_value = self.result(('駅まで歩きましょう。', .3, 1.0))
        for name, body, seconds in (
                ('ended.lrc', '[00:00.10]駅まで歩きましょう。\n[00:09.00]', 9.4),
                ('same.srt', '1\n00:00:00,100 --> 00:00:09,000\n駅まで歩きましょう。', 9.4),
                ('short.lrc', '[00:00.10]駅まで歩きましょう。\n[00:01.00]', 1.4),
                ('open.lrc', '[00:00.10]駅まで歩きましょう。', 10)):
            with self.subTest(name=name):
                path = root / name
                path.write_text(body, encoding='utf-8')
                cues = read_subtitle_pair(path)[0]
                self.engine.align(range(10 * 16000), cues, 'test')
                self.assertEqual(len(self.model.align_words.call_args.args[0]), round(16000 * seconds))

    def test_long_sentence_keeps_all_words_and_absolute_times(self):
        text = '今日はいい天気です。　駅まで歩きましょう。'
        cue = {'start': 12, 'end': 52, 'text': text}
        self.model.align.return_value = self.result(
            ('今日はいい天気です。', .35, 15), ('　駅まで歩きましょう。', 31, 40.35))
        result = self.engine.align(range(60*16000), [cue], 'test')
        self.model.align_words.assert_not_called()
        self.model.hf_tokenizer.encode.assert_called_once_with(text, add_special_tokens=False)
        clip, tokens = self.model.align.call_args.args
        self.assertEqual(len(clip), round(40.75*16000))
        self.assertEqual(''.join(map(chr, tokens)), text)
        segment, = make_native(result, {})['output']['segments']
        self.assertEqual(''.join(w['word'] for w in segment['words']), text)
        self.assertEqual((segment['start'], segment['end']), (12, 52))
        self.assertEqual(segment['words'][-1]['start'], 42.65)

    def test_long_cue_passes_plain_ids_from_hugging_face_encoding(self):
        try:
            from tokenizers import Tokenizer, models, processors
        except ImportError:
            self.skipTest('需要 faster-whisper 的 tokenizers 依赖')
        text = '雨　雪'
        tokenizer = Tokenizer(models.WordLevel({text: 1, '<s>': 2, '</s>': 3}))
        tokenizer.post_processor = processors.TemplateProcessing(
            single='<s> $A </s>', special_tokens=[('<s>', 2), ('</s>', 3)])
        self.assertEqual(tokenizer.encode(text).ids, [2, 1, 3])
        self.model.hf_tokenizer = tokenizer
        self.engine._align_cue(range(35 * 16000), text)
        self.assertEqual(self.model.align.call_args.args[1], [1])

    def test_long_sentence_without_matching_words_reports_line_number(self):
        self.model.align.return_value = None
        with self.assertRaisesRegex(ValueError, '第 1 句'):
            self.engine.align(range(40*16000), [{'start': 0, 'end': 40, 'text': '雨'}], 'test')
