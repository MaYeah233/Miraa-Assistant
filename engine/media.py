"""Shared FFmpeg stream selection and timing. No inference dependencies."""
import json
import math
from pathlib import Path
import subprocess


# v1 omitted stream identity and offsets. v2 did not repair short packet gaps
# and could pad Matroska files to an absolute end timestamp.
AUDIO_TIMELINE = 3


def fingerprint(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def probe_media(ffmpeg, path):
    exe = Path(ffmpeg)
    probe = exe.with_name('ffprobe' + exe.suffix)
    entries = ('format=format_name,duration,start_time:'
               'stream=index,codec_type,codec_name,sample_rate,width,height,channels,start_time:'
               'stream_disposition=attached_pic,default')
    command = [str(probe), '-v', 'error', '-protocol_whitelist', 'file,pipe']

    def query(*args):
        result = subprocess.run(
            [*command, *args, '-of', 'json', str(path)], capture_output=True, check=True,
            timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return json.loads(result.stdout)

    try:
        info = query('-show_entries', entries)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError('无法读取音视频信息，请检查媒体文件和 FFprobe。') from error
    # A Matroska muxer may store the final PTS as duration. Check the last
    # packets before subtracting a shared origin. MP4 already reports a span.
    container = info.get('format') or {}
    if {'matroska', 'webm'}.intersection((container.get('format_name') or '').split(',')):
        duration = media_duration(info)
        try:
            origin = float(container.get('start_time') or 0)
            if duration and 0 < origin < duration:
                tail = query('-read_intervals', f'{max(origin, duration - 1):.6f}%+#4096',
                             '-show_entries', 'packet=stream_index,pts_time,duration_time')
                packets = tail.get('packets', [])
                # The read cap bounds memory for sparse indexes. A full batch
                # may stop before EOF, so it cannot prove where the file ends.
                if len(packets) >= 4096:
                    return info
                streams = {s.get('index') for s in info.get('streams', [])
                           if s.get('codec_type') in ('audio', 'video')
                           and not (s.get('disposition') or {}).get('attached_pic')}
                end = max(float(p['pts_time']) + float(p.get('duration_time') or 0)
                          for p in packets if p.get('stream_index') in streams and p.get('pts_time'))
                if abs(end - duration) < min(.05, origin / 2):
                    container['duration'] = round(duration - origin, 6)
        except (OSError, TypeError, ValueError, subprocess.SubprocessError):
            # Non-seekable or incomplete input: keep the reported duration.
            pass
    return info


def select_audio(probe):
    tracks = [s for s in probe.get('streams', []) if s.get('codec_type') == 'audio']
    if not tracks:
        raise ValueError('无法读取音视频：没有可用的音轨。')

    # Prefer the designated default, then the most channels, then file order.
    def priority(stream):
        disposition = stream.get('disposition') or {}
        return disposition.get('default') or 0, stream.get('channels') or 0

    stream = max(tracks, key=priority)
    return stream['index'], len(tracks)


def first_video(probe):
    return next((s for s in probe.get('streams', []) if s.get('codec_type') == 'video'
                 and not (s.get('disposition') or {}).get('attached_pic')), None)


def single_audio_timeline(probe):
    """Legacy vocals are usable only when frame zero has the same meaning."""
    tracks = [s for s in probe.get('streams', []) if s.get('codec_type') == 'audio']
    return (len(tracks) == 1 and first_video(probe) is None
            and tracks[0].get('start_time') == probe.get('format', {}).get('start_time'))


def media_duration(probe):
    try:
        seconds = float(probe.get('format', {}).get('duration', 0))
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def audio_cache_name(mode, stream_index):
    prefix = 'vocals' if mode == 'song' else 'mix'
    return f'{prefix}_16k_v{AUDIO_TIMELINE}_{stream_index}.wav'


def audio_filter(duration=None):
    # FFmpeg timestamps are relative to the input seek point. Keep delayed audio
    # on that clock, including gaps, and fill a video-only tail when known.
    # Repair missing packets (usually 20 ms or more), leaving sub-ms timestamp
    # rounding and ordinary codec jitter alone.
    filters = 'aresample=async=1:first_pts=0:min_hard_comp=0.010'
    if duration and duration > 0:
        filters += f',apad=whole_dur={duration:.6f}'
    return filters
