"""Batch worker. Processes audio locally; writes only new export/cache directories."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback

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

    def ffmpeg(self, args):
        result = subprocess.run([self.settings['ffmpeg'], '-v', 'error', *args], capture_output=True,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise ValueError('无法读取音视频：' + result.stderr.decode('utf-8', errors='replace')[:700])
        return result.stdout

    def audio(self, media, mode, key, job_id):
        import numpy as np
        import soundfile as sf
        import torch
        folder = self.cache / key
        folder.mkdir(exist_ok=True)
        output = folder / ('vocals_16k.wav' if mode == 'song' else 'mix_16k.wav')
        if output.exists():
            emit('progress', job=job_id, message='复用已处理的音频')
            audio, sr = sf.read(output, dtype='float32')
            assert sr == 16000
            return audio
        if mode != 'song':
            raw = self.ffmpeg(['-i', str(media), '-vn', '-ac', '1', '-ar', '16000', '-f', 'f32le', 'pipe:1'])
            audio = np.frombuffer(raw, np.float32).copy()
        else:
            emit('progress', job=job_id, message='正在使用内置模型分离人声')
            if self.settings.get('portable') and not (self.models / 'torch' / 'hub' / 'checkpoints' / '955717e8-8726e21a.th').is_file():
                raise ValueError('内置人声分离模型缺失，请重新完整解压 Miraa助手。')
            from demucs.pretrained import get_model
            from demucs.apply import apply_model
            from torchaudio.functional import resample
            if self.separator is None:
                self.separator = get_model('htdemucs').cpu().eval()
            self.check()
            raw = self.ffmpeg(['-i', str(media), '-vn', '-ac', '2', '-ar', '44100', '-f', 'f32le', 'pipe:1'])
            mix = torch.from_numpy(np.frombuffer(raw, np.float32).copy().reshape(-1, 2).T)
            ref = mix.mean(0)
            std, mean = ref.std(), ref.mean()
            if std <= 1e-8:
                raise ValueError('音轨基本静音，无法对齐歌词。')
            torch.manual_seed(0)
            with torch.inference_mode():
                sources = apply_model(self.separator, ((mix-mean)/std)[None], device='cpu', shifts=1,
                                      split=True, overlap=.25, progress=False, num_workers=0)[0]
                vocals = sources[self.separator.sources.index('vocals')] * std + mean
                assert vocals.shape == mix.shape
                audio = resample(vocals.mean(0), 44100, 16000).numpy()
        self.check()
        temporary = output.with_name(output.stem + '.tmp.wav')
        sf.write(temporary, audio, 16000, subtype='FLOAT')
        temporary.replace(output)
        return audio

    def align(self, audio, cues, job_id):
        import numpy as np
        import stable_whisper
        if self.whisper is None:
            emit('progress', job=job_id, message='正在加载日语对齐模型，请稍候…')
            local_model = self.models / 'faster_whisper' / 'medium'
            if not (local_model / 'model.bin').is_file():
                raise ValueError('内置日语对齐模型缺失，请重新完整解压 Miraa助手。')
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
            emit('progress', job=job_id, message=f'逐句对齐 {i+1} / {len(cues)}',
                 done=i, total=len(cues))
            aligned = self.whisper.align_words(audio, [{'start': lower, 'end': upper, 'text': cue['text']}],
                language='ja', normalize_text=False, regroup=False, suppress_silence=True,
                min_word_dur=.04, verbose=None)
            row = json.loads(json.dumps(aligned.to_dict(), default=lambda v:v.tolist() if isinstance(v,np.ndarray) else v.item()))['segments'][0]
            row['text'] = cue['text']
            result.append(row)
        return result

