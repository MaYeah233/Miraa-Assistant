"""Batch worker. Processes audio locally; writes only new export/cache directories."""
from functools import lru_cache
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile

from engine.media import (audio_cache_name, audio_filter, fingerprint, first_video,
                          media_duration, probe_media, select_audio)

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')


def emit(event, **values):
    print(json.dumps({'event': event, **values}, ensure_ascii=False), flush=True)


class Cancelled(Exception):
    pass


def digest_file(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(4*1024*1024), b''):
            value.update(block)
    return value.hexdigest()


SONG_WINDOW_SECONDS = 30
SONG_CONTEXT_SECONDS = 2


@lru_cache(maxsize=32)
def _audio_info(ffmpeg, media, media_hash, identity):
    # A repeated job for the same file and content needs no second probe.
    probe = probe_media(ffmpeg, media)
    index, count = select_audio(probe)
    # For audio-only files use the decoded length, excluding encoder padding.
    return index, count, media_duration(probe) if first_video(probe) else None


def _check_source(media, identity):
    try:
        current = fingerprint(Path(media))
    except OSError:
        current = None
    if current != identity:
        _audio_info.cache_clear()
        raise ValueError('处理期间音视频发生变化，请重新处理。')


class AudioTrack:
    """Keep the decoded track on disk. Each call reads just one alignment window."""
    def __init__(self, path, audio_stream=None, audio_stream_count=1, duration=None):
        import soundfile as sf
        info = sf.info(path)
        if info.samplerate != 16000 or info.channels != 1 or not info.frames:
            raise ValueError('没有可用的 16 kHz 单声道音频。')
        self.path = path
        self.frames = info.frames
        self.audio_stream = audio_stream
        self.audio_stream_count = audio_stream_count
        self.duration = duration or self.frames / 16000

    def __len__(self):
        return self.frames

    def __getitem__(self, window):
        import soundfile as sf
        data, _ = sf.read(self.path, start=window.start, stop=window.stop, dtype='float32')
        return data


class Engine:
    def __init__(self, settings, cancel_file):
        self.settings = settings
        self.cancel_file = Path(cancel_file)
        self.cache = Path(settings['cache'])
        self.cache.mkdir(parents=True, exist_ok=True)
        self.models = Path(settings['models'])
        os.environ['TORCH_HOME'] = str(self.models / 'torch')
        os.environ['HF_HOME'] = str(self.models / 'hf')
        os.environ['HF_HUB_DISABLE_IMPLICIT_TOKEN'] = '1'
        os.environ['HF_HUB_DISABLE_XET'] = '1'
        os.environ['TOKENIZERS_PARALLELISM'] = 'false'
        os.environ['NUMBA_CACHE_DIR'] = str(self.cache / 'numba')
        import torch
        torch.set_num_threads(4)
        self.whisper = None
        self.separator = None

    def check(self):
        if self.cancel_file.exists():
            raise Cancelled()

    def _separate(self, stereo):
        import torch
        from demucs.apply import apply_model
        from demucs.pretrained import get_model
        from torchaudio.functional import resample

        # Own the buffer: the pipe delivers immutable bytes.
        mix = torch.from_numpy(stereo.copy()).T
        ref = mix.mean(0)
        if len(ref) < 2:
            return None
        std, mean = ref.std(), ref.mean()
        if std <= 1e-8:
            return None
        if self.separator is None:
            self.separator = get_model('htdemucs').cpu().eval()
        self.check()
        with torch.inference_mode():
            sources = apply_model(self.separator, ((mix-mean)/std)[None], device='cpu', shifts=1,
                                  split=True, overlap=.25, progress=False, num_workers=0)[0]
            vocals = sources[self.separator.sources.index('vocals')]
            if vocals.shape != mix.shape:
                raise ValueError('分离后的人声长度不匹配。')
            return resample(vocals.mean(0) * std + mean, 44100, 16000).numpy()

    def _decode(self, pipe, output, song, job_id):
        import numpy as np
        if not song:
            while True:
                self.check()
                block = pipe.read(256 * 1024)
                if not block:
                    return
                output.write(np.frombuffer(block, '<f4'))

        # Include context on either side, emitting each sample only once. Whole-second
        # cuts align both sample grids; only the last partial window needs rounding.
        from torch import manual_seed
        manual_seed(0)
        stride = SONG_WINDOW_SECONDS * 44100
        margin = SONG_CONTEXT_SECONDS * 44100
        pending = b''
        left = 0
        audible = False
        while True:
            self.check()
            limit = left + stride + margin
            pending += pipe.read(limit * 8 - len(pending))
            frames = len(pending) // 8
            if frames <= left:
                break
            take = min(frames - left, stride)
            emit('progress', job=job_id, message=f'正在分离人声 · 已处理 {output.tell() // 16000} 秒')
            audio = self._separate(np.frombuffer(pending, '<f4').reshape(-1, 2))
            self.check()
            count = (take * 16000 + 44099) // 44100
            if audio is None:
                output.write(np.zeros(count, dtype='float32'))
            else:
                start = left * 16000 // 44100
                chunk = audio[start:start + count]
                if len(chunk) != count:
                    raise ValueError('重采样后的人声长度不匹配。')
                output.write(chunk)
                audible = True
            if frames == left + take:
                break
            pending = pending[(left + take - margin) * 8:]
            left = margin
        if not audible:
            raise ValueError('音轨基本静音，无法对齐歌词。')

    def audio(self, media, mode, key, job_id, identity=None):
        import soundfile as sf
        song = mode == 'song'
        folder = self.cache / key
        folder.mkdir(exist_ok=True)
        self.check()
        if identity is None:
            identity = fingerprint(Path(media))
        else:
            _check_source(media, identity)
        index, count, duration = _audio_info(self.settings['ffmpeg'], media, key, identity)
        _check_source(media, identity)
        output = folder / audio_cache_name(mode, index)
        if output.is_file():
            try:
                cached = AudioTrack(output, index, count, duration)
            except (ValueError, sf.LibsndfileError):
                emit('progress', job=job_id, message='音频缓存损坏，正在重新解码')
            else:
                emit('progress', job=job_id, message='复用已处理的音频')
                return cached
        if song and self.settings.get('portable') and not (self.models / 'torch' / 'hub' / 'checkpoints' / '955717e8-8726e21a.th').is_file():
            raise ValueError('人声分离模型缺失，请在高级设置中安装。')
        cmd = [self.settings['ffmpeg'], '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
               '-i', str(media), '-vn',
               '-map', f'0:{index}', '-af', audio_filter(duration)]
        if duration:
            cmd += ['-t', f'{duration:.6f}']
        cmd += ['-ac', '2' if song else '1', '-ar', '44100' if song else '16000', '-f', 'f32le', 'pipe:1']
        temporary = output.with_suffix('.tmp.wav')
        try:
            with tempfile.TemporaryFile(dir=folder) as errors, subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=errors,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
                try:
                    with sf.SoundFile(temporary, 'w', samplerate=16000, channels=1, subtype='FLOAT') as stream:
                        self._decode(proc.stdout, stream, song, job_id)
                    if proc.wait():
                        errors.seek(0)
                        raise ValueError('无法读取音视频：' + errors.read(1600).decode('utf-8', errors='replace')[:700])
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.check()
            AudioTrack(temporary)
            _check_source(media, identity)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
        return AudioTrack(output, index, count, duration)

    def _align_cue(self, clip, text):
        options = dict(language='ja', regroup=False, suppress_silence=True,
                       min_word_dur=.04, verbose=None)
        if len(clip) <= 30 * 16000:
            segment = {'start': 0.0, 'end': len(clip) / 16000, 'text': text}
            return self.whisper.align_words(clip, [segment], normalize_text=False, **options)

        # align_words treats the whole segment as one Whisper window. align
        # instead advances through 30 s windows, skipping long silent sections
        # and carrying the unaligned tokens forward. Use token IDs to preserve
        # the original whitespace (including Japanese full-width spaces).
        tokens = self.whisper.hf_tokenizer.encode(text, add_special_tokens=False).ids
        return self.whisper.align(clip, tokens, progress_callback=lambda *_: self.check(), **options)

    def align(self, audio, cues, job_id):
        self.check()
        if self.whisper is None:
            emit('progress', job=job_id, message='正在加载日语对齐模型，请稍候…')
            local_model = self.models / 'faster_whisper' / 'medium'
            if not (local_model / 'model.bin').is_file():
                raise ValueError('日语对齐模型缺失，请在高级设置中安装 Faster-Whisper 模型。')
            import stable_whisper
            self.whisper = stable_whisper.load_faster_whisper(str(local_model), device='cpu', compute_type='int8',
                cpu_threads=4, num_workers=1, local_files_only=True)
        result = []
        duration = len(audio)/16000
        for i, cue in enumerate(cues):
            self.check()
            lower = max(0, cue['start'] - .35)
            # Prevent the next lyric from taking the previous lyric's final vowel.
            if result:
                lower = max(lower, result[-1]['words'][-1]['end'])
            upper = min(duration, cue['end'] + .4)
            if cue.get('lrc_end') == 'media':
                upper = duration
            elif i+1 < len(cues):
                next_start = cues[i+1]['start']
                if (cue.get('lrc_end') != 'marker' and cue['end']-cue['start'] < 1
                        and next_start-cue['start'] < 12):
                    upper = min(duration, next_start+.15)
                else:
                    upper = min(upper, next_start+.15)
            elif cue.get('lrc_end') != 'marker' and cue['end']-cue['start'] < 3:
                upper = min(duration, max(upper, cue['start']+max(5, len(cue['text'])*.18)))
            if upper <= lower:
                raise ValueError(f'第 {i+1} 句没有可用的音频范围。')
            emit('progress', job=job_id, message=f'逐句对齐 {i+1} / {len(cues)}',
                 done=i, total=len(cues))
            first, last = round(lower * 16000), round(upper * 16000)
            aligned = self._align_cue(audio[first:last], cue['text'])
            rows = aligned.to_dict().get('segments', []) if aligned is not None else []
            aligned_words = [word for row in rows for word in row.get('words') or []]
            if not aligned_words:
                raise ValueError(f'第 {i+1} 句未找到有效的词，请检查时间范围。')
            # Only word-level fields are consumed by make_native. Convert numeric
            # scalar types directly instead of serializing the full model result.
            words = []
            offset = first / 16000
            for word in aligned_words:
                probability = word.get('probability')
                words.append({
                    'word': word['word'],
                    'start': round(float(word['start']) + offset, 3),
                    'end': round(float(word['end']) + offset, 3),
                    'probability': float(probability) if probability is not None else 1.0,
                    'tokens': [int(token) for token in word.get('tokens', [])],
                })
            result.append({'text': cue['text'], 'words': words})
        return result
