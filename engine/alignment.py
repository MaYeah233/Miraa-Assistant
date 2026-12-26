"""Batch worker. Processes audio locally; writes only new export/cache directories."""
from pathlib import Path
import gc
import hashlib
import json
import os
import subprocess
import sys
import tempfile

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
STAGE_NAMES = {'separation': '人声分离', 'alignment': '字幕对齐'}


def _attention_on_cpu(module, inputs, output):
    # stable-ts reads attention scores via subsequent hooks. Keep sparse head
    # indexing and the float64 DTW CPU path independent of XPU operator coverage.
    values, scores = output
    return values, None if scores is None else scores.cpu()


def _load_torch_whisper(settings, device):
    import stable_whisper
    import whisper
    from dependency_manager import TORCH_WHISPER_SHA256, torch_whisper_path

    path = torch_whisper_path(settings)
    if not path.is_file() or digest_file(path) != TORCH_WHISPER_SHA256:
        raise ValueError('PyTorch 对齐模型 medium.pt 缺失或 SHA-256 校验失败，请重新安装。')
    # Local paths prevent implicit downloads. Whisper only installs its tuned
    # attention heads when loaded by name, so restore them for this exact model.
    model = stable_whisper.load_model(str(path), device='cpu').eval()
    model.set_alignment_heads(whisper._ALIGNMENT_HEADS['medium'])
    # Moving the entire model would also move its sparse "alignment_heads"
    # buffer to XPU. Only the dense inference modules need to run on the GPU.
    if device != 'cpu':
        model.encoder.to(device)
        model.decoder.to(device)
        # CPU timing also avoids Whisper's Triton dependency on Windows CUDA.
        for layer in model.alignment_heads.indices()[0].unique().tolist():
            model.decoder.blocks[layer].cross_attn.register_forward_hook(_attention_on_cpu)
    return model


class AudioTrack:
    """Keep the decoded track on disk. Each call reads just one alignment window."""
    def __init__(self, path):
        import soundfile as sf
        info = sf.info(path)
        if info.samplerate != 16000 or info.channels != 1 or not info.frames:
            raise ValueError('没有可用的 16 kHz 单声道音频。')
        self.path = path
        self.frames = info.frames

    def __len__(self):
        return self.frames

    def __getitem__(self, window):
        import soundfile as sf
        data, _ = sf.read(self.path, start=window.start, stop=window.stop, dtype='float32')
        return data


class Engine:
    _job_id = None
    _devices = None
    _backend = None
    device_report = None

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

    def _start_job(self, job_id):
        self._job_id = job_id
        self.device_report = {'separation': 'skipped', 'alignment': 'skipped',
                              'backend': None, 'fallbacks': []}

    def _start_stage(self, stage, job_id):
        if self.device_report is None or self._job_id != job_id:
            self._start_job(job_id)
        if self._devices is None:
            self._devices = {}
        if stage not in self._devices:
            from engine.devices import select_device
            self._devices[stage] = select_device(self.settings, stage)
        device, detail = self._devices[stage]
        message = f'{STAGE_NAMES[stage]} · {device.upper()}'
        if detail:
            message += f' · {detail}'
        if device == 'cpu' and self.settings.get('device') in ('cuda', 'xpu'):
            self.device_report['fallbacks'].append(message)
        emit('device', job=job_id, message=message)

    def _infer(self, stage, operation, *args):
        """Retry only a failed GPU window or cue. Other stages keep their device."""
        device = self._devices[stage][0]
        try:
            result = operation(*args)
        except Cancelled:
            raise
        except Exception as error:
            if device == 'cpu':
                raise
            reason = f'{device.upper()} 失败，改用 CPU 重试。{str(error).strip()[:280]}'
        else:
            if result is not None and self.device_report[stage] == 'skipped':
                self.device_report[stage] = device
            return result

        # Do not retain the failing traceback/model during the CPU retry.
        self.check()
        self._devices[stage] = ('cpu', reason)
        if stage == 'separation':
            self.separator = None
        else:
            self.whisper = None
        gc.collect()
        message = f'{STAGE_NAMES[stage]} · {reason}'
        self.device_report['fallbacks'].append(message)
        emit('device', job=self._job_id, message=message)
        self.device_report[stage] = device + '+cpu' if self.device_report[stage] == device else 'cpu'
        return operation(*args)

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
        device = self._devices['separation'][0]
        if self.separator is None:
            self.separator = get_model('htdemucs').to(device).eval()
        self.check()
        with torch.inference_mode():
            # Demucs moves only the split chunks to the accelerator, keeping the
            # full stereo window, normalization and output resampling on CPU.
            sources = apply_model(self.separator, ((mix-mean)/std)[None], device=device, shifts=1,
                                  split=True, overlap=.25, progress=False, num_workers=0)[0]
            vocals = sources[self.separator.sources.index('vocals')].cpu()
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
        self._start_stage('separation', job_id)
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
            device = self._devices['separation'][0].upper()
            emit('progress', job=job_id, message=f'正在分离人声 · {device} · 已处理 {output.tell() // 16000} 秒')
            audio = self._infer('separation', self._separate, np.frombuffer(pending, '<f4').reshape(-1, 2))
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

    def audio(self, media, mode, key, job_id):
        import soundfile as sf
        self._start_job(job_id)
        song = mode == 'song'
        folder = self.cache / key
        folder.mkdir(exist_ok=True)
        output = folder / ('vocals_16k.wav' if song else 'mix_16k.wav')
        if output.is_file() and not (song and self.settings.get('refresh_vocals') is True):
            try:
                cached = AudioTrack(output)
            except (ValueError, sf.LibsndfileError):
                emit('progress', job=job_id, message='音频缓存损坏，正在重新解码')
            else:
                if song:
                    self.device_report['separation'] = 'cached'
                    emit('device', job=job_id, message='人声分离 · 使用已有音频缓存')
                emit('progress', job=job_id, message='复用已处理的音频')
                return cached
        if song and self.settings.get('portable') and not (self.models / 'torch' / 'hub' / 'checkpoints' / '955717e8-8726e21a.th').is_file():
            raise ValueError('人声分离模型缺失，请在高级设置中安装。')
        cmd = [self.settings['ffmpeg'], '-nostdin', '-v', 'error', '-i', str(media), '-vn',
               '-ac', '2' if song else '1', '-ar', '44100' if song else '16000', '-f', 'f32le', 'pipe:1']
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
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
        return AudioTrack(output)

    def _load_whisper(self):
        from engine.devices import alignment_backend
        device = self._devices['alignment'][0]
        self._backend = alignment_backend(self.settings, device)
        backend = 'PyTorch' if self._backend == 'torch' else 'Faster-Whisper'
        emit('progress', job=self._job_id, message=f'正在加载日语对齐模型 · {device.upper()} · {backend}')
        if self._backend == 'torch':
            return _load_torch_whisper(self.settings, device)
        if device == 'xpu':
            raise ValueError('Intel XPU 字幕对齐需要 PyTorch 模型 medium.pt。')
        import stable_whisper
        local_model = self.models / 'faster_whisper' / 'medium'
        if not (local_model / 'model.bin').is_file():
            raise ValueError('内置日语对齐模型缺失，请在高级设置中安装。')
        return stable_whisper.load_faster_whisper(
            str(local_model), device=device, compute_type='float16' if device == 'cuda' else 'int8',
            cpu_threads=4, num_workers=1, local_files_only=True)

    def _align_words(self, clip, text):
        if self.whisper is None:
            self.whisper = self._load_whisper()
            self.check()
        self.device_report['backend'] = self._backend
        aligned = self.whisper.align_words(clip, [{'start': 0.0, 'end': len(clip) / 16000, 'text': text}],
            language='ja', normalize_text=False, regroup=False, suppress_silence=True,
            min_word_dur=.04, verbose=None)
        return aligned.to_dict().get('segments', [])

    def align(self, audio, cues, job_id):
        self.check()
        self._start_stage('alignment', job_id)
        result = []
        duration = len(audio)/16000
        for i, cue in enumerate(cues):
            self.check()
            lower = max(0, cue['start'] - .35)
            # Prevent the next lyric from taking the previous lyric's final vowel.
            if result:
                lower = max(lower, result[-1]['words'][-1]['end'])
            upper = min(duration, cue['end'] + .4)
            if i+1 < len(cues):
                next_start = cues[i+1]['start']
                if cue['end']-cue['start'] < 1 and next_start-cue['start'] < 12:
                    upper = min(duration, next_start+.15)
                else:
                    upper = min(upper, next_start+.15)
            elif cue['end']-cue['start'] < 3:
                upper = min(duration, max(upper, cue['start']+max(5, len(cue['text'])*.18)))
            if upper <= lower:
                raise ValueError(f'第 {i+1} 句没有可用的音频范围。')
            device = self._devices['alignment'][0].upper()
            emit('progress', job=job_id, message=f'逐句对齐 {i+1} / {len(cues)} · {device}',
                 done=i, total=len(cues))
            first, last = round(lower * 16000), round(upper * 16000)
            clip = audio[first:last]
            rows = self._infer('alignment', self._align_words, clip, cue['text'])
            if not rows or not rows[0].get('words'):
                raise ValueError(f'第 {i+1} 句未找到有效的词，请检查时间范围。')
            # Only word-level fields are consumed by make_native. Convert numeric
            # scalar types directly instead of serializing the full model result.
            words = []
            offset = first / 16000
            for word in rows[0]['words']:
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
