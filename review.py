"""Optional in-app review of completed Miraa packages. Only edit known output files."""
from functools import lru_cache
from pathlib import Path
import hashlib
import math
import re
import subprocess
import tempfile

from drop_protocol import check_media_digest, validate_native
from engine.core import write_srt
from engine.media import (AUDIO_TIMELINE, audio_cache_name, audio_filter, fingerprint, media_duration, probe_media,
                          select_audio, single_audio_timeline)
from file_batch import publish_files
from subtitle_sync import parse_srt, synchronize_cues
from workflow import now, read_json, write_json

NATIVE = '日语逐词.json'
MANIFEST = 'material.json'
JP = '日语.srt'
CN = '中文.srt'
MEDIA_TYPES = {
    '.mp4': 'video/mp4', '.mkv': 'video/x-matroska', '.webm': 'video/webm',
    '.mov': 'video/quicktime', '.avi': 'video/x-msvideo', '.m4a': 'audio/mp4',
    '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.flac': 'audio/flac',
}


@lru_cache(maxsize=64)
def _media_digest(path, identity):
    # Reuse the check across range requests and waveform edits until the file changes.
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    if fingerprint(path) != identity:
        raise ValueError('音视频在读取期间发生变化，请重新打开。')
    return digest


@lru_cache(maxsize=64)
def _legacy_probe(ffmpeg, path, identity):
    # Repeated waveform and seek requests for old packages share this probe.
    return probe_media(ffmpeg, path)


def _aac_padding_ms(probe, index):
    # An older export used decoded length including the final AAC frame.
    stream = next((s for s in probe.get('streams', []) if s.get('index') == index), {})
    if stream.get('codec_name') != 'aac':
        return 0
    try:
        rate = int(stream.get('sample_rate', 0))
    except (ValueError, TypeError):
        return 0
    return math.ceil(1024 * 1000 / rate) if rate >= 8000 else 0


def _revision(folder, names):
    digest = hashlib.sha256()
    for name in names:
        path = folder / name
        if path.is_symlink():
            raise ValueError('不能编辑链接指向的字幕文件。')
        if path.is_file():
            digest.update(name.encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _text(value):
    if not isinstance(value, str) or not value or any(c in value for c in '\r\n\0'):
        raise ValueError('每个词和中文译文都需要单行文字。')
    return value


class Review:
    def __init__(self, folder, *, audio_only=False):
        self.folder = Path(folder)
        self.names = (NATIVE, JP, CN, MANIFEST)
        if not audio_only:
            self.revision = _revision(self.folder, self.names)
        self.info = read_json(self.folder / MANIFEST)
        if (self.info.get('status') != 'complete' or self.info.get('japanese') != NATIVE
                or self.info.get('chinese') not in ('', None, CN)):
            raise ValueError('请选择助手已完成的标准结果包。')
        self.video = (self.folder / self.info['video']).resolve()
        if self.video.suffix.lower() not in MEDIA_TYPES:
            raise ValueError('不支持此音视频格式。')
        self.media_kind = MEDIA_TYPES[self.video.suffix.lower()].split('/')[0]
        self.duration = self.info.get('duration')
        self._recheck_duration = (self.video.suffix.lower() in ('.mkv', '.webm')
                                  and self.info.get('audio_timeline') != AUDIO_TIMELINE)
        self.legacy_end_ms = None
        self._stored_end_ms = None
        self.audio_stream = self.info.get('audio_stream')
        count = self.info.get('audio_stream_count', 1)
        self.audio_stream_count = count if type(count) is int and count > 0 else None
        self.legacy_vocals = False
        if self.audio_stream is not None and (type(self.audio_stream) is not int or self.audio_stream < 0):
            raise ValueError('无效的音轨编号，请重新处理素材。')
        expected = self.info.get('video_sha256')
        if audio_only and expected and self.info.get('mode') in ('song', 'dialogue'):
            self.local = {'mode': self.info['mode']}
        else:
            self.native = read_json(self.folder / NATIVE)
            validate_native(self.native)
            self.segments = self.native['output']['segments']
            self.local = self.native.setdefault('local_alignment', {})
        original = self.local.get('audio_sha256')
        if expected or original:
            check_media_digest(self.video, _media_digest(self.video, fingerprint(self.video)), expected, original)
        if audio_only:
            return
        self._stored_end_ms = round(self.segments[-1]['end'] * 1000)
        self.cn = None
        if self.info.get('chinese'):
            self.cn = parse_srt((self.folder / CN).read_text(encoding='utf-8-sig'))
            if len(self.cn) != len(self.segments):
                raise ValueError('日语和中文的句数不匹配，无法同步校对。')

    def _audio_file(self, settings, original):
        key = self.info.get('video_sha256') or ''
        mode = self.local.get('mode')
        if not original and self.audio_stream is not None and re.fullmatch('[0-9a-f]{64}', key):
            name = audio_cache_name(mode, self.audio_stream)
            path = Path(settings['cache']) / key / name
            if mode == 'song' and self.legacy_vocals and not path.is_file():
                path = path.with_name('vocals_16k.wav')
            if path.is_file():
                return path
        return self.video

    def vocals_file(self, settings):
        if self.local.get('mode') == 'song':
            self.probe_duration(settings)
            path = self._audio_file(settings, False)
            if path != self.video and path.resolve() == Path(settings['cache']).resolve() / path.parent.name / path.name:
                return path.resolve()
        return None

    def _audio_filter(self, start):
        tail = self.duration - start if self.duration and self.media_kind == 'video' else None
        return audio_filter(tail)

    def transcode(self, settings, start):
        """Stream from a requested time. Closing this iterator also stops FFmpeg."""
        self.probe_duration(settings)
        command = [
            settings['ffmpeg'], '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-ss', f'{start:.6f}', '-i', str(self.video), '-sn', '-dn', '-ac', '2',
            '-af', self._audio_filter(start),
        ]
        # Legacy results without a recorded stream can still use FFmpeg's automatic selection.
        if self.audio_stream is not None:
            if self.media_kind == 'video':
                command += ['-map', '0:V:0?']
            command += ['-map', f'0:{self.audio_stream}']
        if self.media_kind == 'video':
            command += [
                '-c:v', 'libvpx', '-threads', '2',
                '-vf', "scale='min(iw,1280)':'min(ih,720)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                '-deadline', 'realtime', '-cpu-used', '6', '-b:v', '2M', '-pix_fmt', 'yuv420p',
                '-c:a', 'libopus', '-b:a', '128k', '-f', 'webm', '-live', '1', '-cluster_time_limit', '500',
            ]
        else:
            command += ['-vn', '-c:a', 'libmp3lame', '-b:a', '160k', '-f', 'mp3']
        with subprocess.Popen(command + ['pipe:1'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            try:
                while chunk := process.stdout.read1(64 * 1024):
                    yield chunk
            finally:
                if process.poll() is None:
                    process.kill()

    def probe_duration(self, settings):
        # Old video results counted only decoded samples and may omit a delayed intro.
        simple_audio = self.media_kind == 'audio' and self.video.suffix.lower() != '.m4a'
        if not self._recheck_duration and self.duration and self.audio_stream_count and (
                self.audio_stream is not None or (simple_audio and self.local.get('mode') != 'song')):
            return
        if not settings.get('ffmpeg'):
            return
        try:
            probe = _legacy_probe(settings['ffmpeg'], self.video, fingerprint(self.video))
            self._recheck_duration = False
            if not self.duration or self.media_kind == 'video':
                self.duration = media_duration(probe) or self.duration
            if self.audio_stream is None or self.audio_stream_count is None:
                index, self.audio_stream_count = select_audio(probe)
                # Recovering a missing count must not change the recorded track.
                if self.audio_stream is None:
                    self.audio_stream = index
                    self.legacy_vocals = single_audio_timeline(probe)
                    if self.media_kind == 'video' and self._stored_end_ms and self.duration_ms:
                        overrun = self._stored_end_ms - self.duration_ms
                        if 0 < overrun <= _aac_padding_ms(probe, index):
                            self.legacy_end_ms = self._stored_end_ms
        except (OSError, ValueError):
            pass

    @property
    def duration_ms(self):
        # Match the alignment engine's round(seconds, 3), even on half-ms ties.
        return round(round(self.duration, 3) * 1000) if self.duration else None

    def view(self, settings):
        self.probe_duration(settings)
        return {
            'revision': self.revision, 'title': self.info['title'], 'duration': self.duration,
            'duration_ms': self.duration_ms, 'legacy_end_ms': self.legacy_end_ms,
            'multiple_audio': (self.audio_stream_count or 1) > 1,
            'lines': [{'words': s['words'], 'chinese': self.cn[i]['text'] if self.cn else None}
                      for i, s in enumerate(self.segments)],
            'flags': self.local.get('review_flags', []),
            'reviewed': self.local.get('reviewed_lines', []),
            'vocals': self.vocals_file(settings) is not None,
        }

    def audio(self, settings, start, end, original=False):
        if not 0 <= start < end or not math.isfinite(end) or end - start > 90:
            raise ValueError('请选择 90 秒以内的试听片段。')
        self.probe_duration(settings)
        source = self._audio_file(settings, original)
        command = [
            settings['ffmpeg'], '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-ss', str(start), '-i', str(source), '-t', str(end - start),
        ]
        if source == self.video:
            if self.audio_stream is not None:
                command += ['-map', f'0:{self.audio_stream}']
            command += ['-af', self._audio_filter(start)]
        command += ['-vn', '-ac', '1', '-ar', '16000', '-f', 'f32le', 'pipe:1']
        result = subprocess.run(command, capture_output=True, timeout=25,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode or not result.stdout:
            raise ValueError('无法读取此段音频，请检查媒体文件和 FFmpeg。')
        return result.stdout

    def save(self, settings, payload):
        if payload.get('revision') != self.revision:
            raise ValueError('文件已被其他操作修改，请重新打开校对。')
        self.probe_duration(settings)
        lines = payload.get('lines')
        if not isinstance(lines, list) or len(lines) != len(self.segments):
            raise ValueError('校对不能增删句子。')
        changed = False
        for i, (line, segment) in enumerate(zip(lines, self.segments)):
            words = line.get('words') if isinstance(line, dict) else None
            if not isinstance(words, list) or len(words) != len(segment['words']):
                raise ValueError(f'第 {i+1} 句的词数发生了变化。')
            for old, word in zip(segment['words'], words):
                if not isinstance(word, dict):
                    raise ValueError('无法识别的词记录。')
                old['word'] = _text(word.get('word'))
                for key in ('start', 'end'):
                    t = word.get(key)
                    if type(t) not in (float, int) or not math.isfinite(t):
                        raise ValueError('时间必须是有效数字。')
                    old[key] = round(t, 3)
            text = ''.join(w['word'] for w in segment['words'])
            if not text.strip():
                raise ValueError(f'第 {i+1} 句不能为空。')
            if text != segment['text']:
                changed = True
                segment.update(text=text, tokens=[])
            start = segment['words'][0]['start']
            segment.update(start=start, end=segment['words'][-1]['end'], seek=round(start * 100))
            if self.cn is not None:
                translation = line.get('chinese')
                if translation != self.cn[i]['text']:
                    if not _text(translation).strip():
                        raise ValueError(f'第 {i+1} 句的中文不能为空。')
                    self.cn[i]['text'] = translation

        self.native['output']['word_timestamps'] = [w for s in self.segments for w in s['words']]
        validate_native(self.native)
        last_word = self.segments[-1]['words'][-1]
        end_ms = round(last_word['end'] * 1000)
        if self.duration_ms is not None and end_ms > self.duration_ms:
            # Preserve only the exact legacy tail. Requiring its start to be
            # in range also keeps every preceding word inside the media.
            if end_ms != self.legacy_end_ms or round(last_word['start'] * 1000) >= self.duration_ms:
                raise ValueError('结束时间超出媒体时长。')
        reviewed = payload.get('reviewed', [])
        if not isinstance(reviewed, list) or any(type(n) is not int or not 1 <= n <= len(lines) for n in reviewed):
            raise ValueError('已校对的句子编号无效。')
        if changed:
            self.local['source_text_preserved'] = False
        self.local.update(manually_edited_in_preview=True, reviewed_lines=sorted(set(reviewed)),
                          edit_exported_at=now().isoformat(timespec='seconds'))
        self.info.update(reviewed_lines=self.local['reviewed_lines'], duration=self.duration,
                         review_flags=self.local.get('review_flags', []))

        with tempfile.TemporaryDirectory(dir=self.folder, prefix='.review-') as tmp:
            stage = Path(tmp)
            write_json(stage / NATIVE, self.native)
            write_srt(self.native, stage / JP)
            if self.cn:
                synced, _ = synchronize_cues(self.cn, self.segments)
                (stage / CN).write_text(synced, encoding='utf-8', newline='\n')
            write_json(stage / MANIFEST, self.info)
            if self.revision != _revision(self.folder, self.names):
                raise ValueError('文件已被其他操作修改，请重新打开校对。')
            # Preserve the first machine result separately from the active set.
            replacements = {}
            for name in self.names:
                target = self.folder / name
                backup = target.with_suffix(target.suffix + '.bak')
                if (stage / name).exists() and target.is_file() and not backup.exists():
                    copy = stage / backup.name
                    copy.write_bytes(target.read_bytes())
                    replacements[copy] = backup
            replacements.update({stage / n: self.folder / n for n in self.names if (stage / n).exists()})
            publish_files(replacements)
        self.revision = _revision(self.folder, self.names)
        if end_ms != self.legacy_end_ms:
            self.legacy_end_ms = None
        return {'revision': self.revision, 'legacy_end_ms': self.legacy_end_ms}
