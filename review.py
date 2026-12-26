"""Optional in-app review of completed Miraa packages. Only edit known output files."""
from pathlib import Path
import hashlib
import math
import re
import subprocess
import tempfile

from drop_protocol import validate_native
from engine.core import write_srt
from file_batch import publish_files
from subtitle_sync import parse_srt, synchronize_cues
from workflow import now, read_json, write_json

NATIVE = '日语逐词.json'
MANIFEST = 'material.json'
JP = '日语.srt'
CN = '中文.srt'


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
        if self.video.suffix.lower() not in {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4a', '.mp3', '.wav', '.flac'}:
            raise ValueError('不支持此音视频格式。')
        if audio_only and self.info.get('mode') in ('song', 'dialogue'):
            self.local = {'mode': self.info['mode']}
            return
        self.native = read_json(self.folder / NATIVE)
        validate_native(self.native)
        self.segments = self.native['output']['segments']
        self.local = self.native.setdefault('local_alignment', {})
        self.cn = None
        if self.info.get('chinese'):
            self.cn = parse_srt((self.folder / CN).read_text(encoding='utf-8-sig'))
            if len(self.cn) != len(self.segments):
                raise ValueError('日语和中文的句数不匹配，无法同步校对。')
        self.duration = self.info.get('duration')

    def _audio_file(self, settings, original):
        key = self.info.get('video_sha256', '')
        if not original and re.fullmatch('[0-9a-f]{64}', key):
            name = 'vocals_16k.wav' if self.local.get('mode') == 'song' else 'mix_16k.wav'
            path = Path(settings['cache']) / key / name
            if path.is_file():
                return path
        return self.video

    def probe_duration(self, settings):
        if self.duration:
            return
        # Older packages did not store duration.
        ffmpeg = Path(settings['ffmpeg'])
        probe = ffmpeg.with_name('ffprobe' + ffmpeg.suffix)
        try:
            result = subprocess.run([str(probe), '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                     '-show_entries', 'format=duration', '-of', 'csv=p=0', str(self.video)],
                                    capture_output=True, timeout=10,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            seconds = float(result.stdout)
            if math.isfinite(seconds) and seconds > 0:
                self.duration = seconds
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    def view(self, settings):
        self.probe_duration(settings)
        return {
            'revision': self.revision, 'title': self.info['title'], 'duration': self.duration,
            'lines': [{'words': s['words'], 'chinese': self.cn[i]['text'] if self.cn else None}
                      for i, s in enumerate(self.segments)],
            'flags': self.local.get('review_flags', []),
            'reviewed': self.local.get('reviewed_lines', []),
            'vocals': self.local.get('mode') == 'song' and self._audio_file(settings, False) != self.video,
        }

    def audio(self, settings, start, end, original=False):
        if not 0 <= start < end or not math.isfinite(end) or end - start > 90:
            raise ValueError('请选择 90 秒以内的试听片段。')
        source = self._audio_file(settings, original)
        result = subprocess.run([
            settings['ffmpeg'], '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-ss', str(start), '-i', str(source), '-t', str(end - start),
            '-vn', '-ac', '1', '-ar', '16000', '-f', 'f32le', 'pipe:1',
        ], capture_output=True, timeout=25, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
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
        if self.duration and self.segments[-1]['end'] > round(self.duration, 3):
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
        return {'revision': self.revision}
