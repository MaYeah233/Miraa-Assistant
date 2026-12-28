"""Miraa 1.15.2 LAN transfer compatibility, independently implemented.

Discovery and payload shapes were checked against the user's own Miraa device.
Only explicitly selected files are exposed; no directory-serving endpoint exists.
"""
from contextlib import suppress
from pathlib import Path
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import uuid

from engine import VERSION
from engine.media import first_video, media_duration, probe_media
from subtitle_sync import synchronize_chinese

SERVICE = '_myodrop._tcp.local.'


def encode_envelope(text, stamp=None, iv=None):
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    stamp = str(int(time.time() * 1000) if stamp is None else stamp)
    iv = os.urandom(16) if iv is None else iv
    key = b'miraa_hbFIwMWR_' + base64.b64encode(stamp.encode())[:8] + b'_wU9tnjQK'
    encrypted = AES.new(key, AES.MODE_CBC, iv=iv).encrypt(pad(text.encode('utf-8'), 16))
    return stamp.encode() + b':' + base64.b64encode(iv) + b':' + base64.b64encode(encrypted)


def decode_envelope(payload):
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    stamp, iv, data = payload.split(b':', 2)
    if not stamp.isdigit():
        raise ValueError('Invalid timestamp')
    key = b'miraa_hbFIwMWR_' + base64.b64encode(stamp)[:8] + b'_wU9tnjQK'
    cipher = AES.new(key, AES.MODE_CBC, iv=base64.b64decode(iv, validate=True))
    return unpad(cipher.decrypt(base64.b64decode(data, validate=True)), 16).decode('utf-8')


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def local_file(path):
    # Miraa's property name is intentionally spelled 'relatvePath'.
    return {'type': 'localInApp', 'relatvePath': path, 'identifier': None, 'folderType': 'documents'}


def validate_native(data):
    if data.get('status') != 'COMPLETED':
        raise ValueError('日文 JSON 不是已完成的逐词字幕，请选择字幕助手导出的原生 JSON。')
    output = data.get('output') or {}
    segments = output.get('segments') or []
    flat = []
    previous = 0
    if not segments:
        raise ValueError('日文 JSON 没有逐词字幕。')
    for segment in segments:
        words = segment.get('words') or []
        if not words or ''.join(w.get('word', '') for w in words) != segment.get('text'):
            raise ValueError('逐词文字与句子不一致，请重新导出。')
        for word in words:
            start, end = word.get('start'), word.get('end')
            if (isinstance(start, bool) or isinstance(end, bool)
                    or not isinstance(start, (int, float)) or not isinstance(end, (int, float))
                    or not math.isfinite(start) or not math.isfinite(end) or not previous <= start < end):
                raise ValueError('日文逐词时间无效，请检查字幕文件。')
            previous = end
        if segment.get('start') != words[0]['start'] or segment.get('end') != words[-1]['end']:
            raise ValueError('日文 JSON 的句子起止时间与逐词时间不一致，请重新导出或用试听页保存。')
        flat.extend(words)
    if output.get('word_timestamps') != flat:
        raise ValueError('逐词 JSON 的两份词时间记录不一致。')


def fingerprint(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def check_media_digest(path, actual, *expected):
    # Older results have no digest. Check every one recorded by a newer export.
    if any(value and str(value).lower() != actual for value in expected):
        raise ValueError(f'音视频与处理时的文件不一致，请恢复原文件或重新处理：{path.name}')


def _complete_jpeg(data):
    # A previous version could leave a truncated JPEG after an interrupted write.
    return len(data) > 4 and data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9')


def _thumbnail(ffmpeg, media, stream_index, duration, dest):
    """A missing frame or an unwritable cache must not block the transfer."""
    with suppress(OSError):
        cached = dest.read_bytes()
        if _complete_jpeg(cached):
            return cached
    try:
        result = subprocess.run([
            ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-ss', str(min(duration / 4, 18)), '-i', str(media),
            '-map', f'0:{stream_index}', '-frames:v', '1', '-vf', 'scale=480:-2',
            '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1',
        ], capture_output=True, timeout=40, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or not _complete_jpeg(result.stdout):
        return None
    # Publish only a closed, complete file. Concurrent transfers can share this
    # cache, and the current transfer already has the image in memory.
    temporary = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(result.stdout)
        temporary.replace(dest)
    except OSError:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return result.stdout


class Material:
    def __init__(self, entry, ffmpeg, cache):
        self.video = Path(entry['video']).resolve()
        self.japanese = Path(entry['japanese']).resolve()
        self.chinese = Path(entry['chinese']).resolve() if entry.get('chinese') else None
        for path in (self.video, self.japanese, self.chinese):
            if path and not path.is_file():
                raise ValueError(f'文件不存在：{path}')
        self.source_stats = {path: fingerprint(path) for path in (self.video, self.japanese, self.chinese) if path}
        self.jp_text = self.japanese.read_text(encoding='utf-8-sig')
        native = json.loads(self.jp_text)
        validate_native(native)
        self.cn_text = self.chinese.read_text(encoding='utf-8-sig') if self.chinese else None
        if self.cn_text is not None and not re.search(r'\d+:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d+:\d{2}:\d{2}[,.]\d{1,3}', self.cn_text):
            raise ValueError('中文字幕应为 UTF-8 编码的 SRT 文件。')
        self.sync_report = None
        if self.cn_text is not None and entry.get('sync_chinese', True):
            self.cn_text, self.sync_report = synchronize_chinese(self.cn_text, native['output']['segments'])
        content_hash, checksum = hashlib.sha256(), hashlib.md5()
        with self.video.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                content_hash.update(block)
                checksum.update(block)
        self.video_hash = content_hash.hexdigest()
        check_media_digest(self.video, self.video_hash, entry.get('video_sha256'),
                           (native.get('local_alignment') or {}).get('audio_sha256'))
        self.checksum = base64.b64encode(checksum.digest()).decode('ascii')
        self.length = self.video.stat().st_size
        self.id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'miraa-pc-drop:' + self.video_hash + ':' +
            hashlib.sha256(self.jp_text.encode()).hexdigest() + ':' + hashlib.sha256((self.cn_text or '').encode()).hexdigest()))
        self.title = str(entry.get('title') or self.video.name).strip()
        if not self.title:
            raise ValueError('请输入素材名称。')
        if self.sync_report:
            destination = Path(cache).parent / '已同步中文字幕'
            destination.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(self.title).stem).rstrip(' .')[:80] or '素材'
            synced = destination / f'{safe_name}_{self.id[:8]}_cn.srt'
            synced.write_text(self.cn_text, encoding='utf-8', newline='\n')
            self.sync_report['saved_file'] = str(synced)
        info = probe_media(ffmpeg, self.video)
        duration = media_duration(info)
        if duration is None:
            raise ValueError('视频时长无效。')
        if native['output']['word_timestamps'][-1]['end'] > duration + .5:
            raise ValueError('日文逐词时间超出视频长度，请确认配对正确。')
        video_stream = first_video(info)
        self.media_type = 'video' if video_stream else 'audio'
        self.thumbnail = None
        ratio = None
        if video_stream:
            if video_stream.get('width') and video_stream.get('height'):
                ratio = video_stream['width'] / video_stream['height']
            index = video_stream['index']
            thumbnail = Path(cache) / f'{self.video_hash[:24]}-{index}.jpg'
            self.thumbnail = _thumbnail(ffmpeg, self.video, index, duration, thumbnail)
        extension = self.video.suffix.lower() or '.mp4'
        media_path = '/downloads/' + self.id + extension
        main = {'name': '日语逐词', 'type': 'aiTranscribe', 'trackInfoJSON': None, 'srtFile': None,
                'transcribeJSONFile': local_file('/jsons/' + self.id + '.json'), 'localFileFormat': None}
        secondary = ({'name': '中文', 'type': 'localSubtitles', 'trackInfoJSON': None,
            'srtFile': local_file('/jsons/' + self.id + '-second.srt'), 'transcribeJSONFile': None,
            'localFileFormat': 'srt'} if self.chinese else None)
        self.metadata = {'title': self.title, 'path': media_path, 'date': datetime.now().isoformat(timespec='milliseconds'),
            'identifier': media_path, 'type': 'file', 'transcribeTaskID': None, 'transcribeStatus': 'completed',
            'fileStatus': 'downloaded', 'downloadedFilePath': None, 'setting': {'useAISubtitle': True,
            'showBothSubtitles': bool(self.chinese), 'useAutoTranslatedSubtitle': False,
            'mainSubtitleChoice': main, 'secondSubtitleChoice': secondary}, 'id': self.id,
            'duration': round(duration * 1000), 'thumbnailPath': '/thumbnails/' + self.id + '.jpg' if self.thumbnail else None,
            'mediaType': self.media_type, 'ratio': ratio,
            'position': 0, 'limitedDuration': None, 'summary': None, 'youtubeData': None, 'podcastData': None,
            'fileType': 'localInApp', 'subtitlePatchFileDeprecated': None, 'speed': None, 'subtitlePatchFile': None,
            'startTime': 0, 'repeatConfiguration': None, 'userSelectedLanguageFeature': None}

    def unchanged(self):
        return all(path.is_file() and fingerprint(path) == state for path, state in self.source_stats.items())


def byte_range(value, length):
    if value is None:
        return 0, length - 1, False
    match = re.fullmatch(r'bytes=(\d*)-(\d*)', value.strip())
    if not match or not any(match.groups()):
        raise ValueError('Unsupported range')
    first, last = match.groups()
    if not first:
        size = int(last)
        if size <= 0:
            raise ValueError('Invalid range')
        start, end = max(0, length - size), length - 1
    else:
        start, end = int(first), min(int(last), length - 1) if last else length - 1
    if not 0 <= start <= end < length:
        raise ValueError('Range outside file')
    return start, end, True


class DropServer:
    def __init__(self, materials, address, name='Miraa助手', port=0, on_event=None):
        self.materials = {item.id: item for item in materials}
        if not self.materials:
            raise ValueError('请先添加至少一个视频和逐词字幕。')
        self.address, self.name, self.port = address, name, port
        self.on_event = on_event or (lambda event: None)
        self.http = self.mdns = self.info = None
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.received = {}
        self.ranges = {}

    def event(self, kind, **details):
        self.on_event({'event': kind, 'time': datetime.now().isoformat(timespec='seconds'), **details})

    def delivered(self, client, item, asset, span=None):
        key = (client, item.id)
        with self.lock:
            done = self.received.setdefault(key, set())
            if asset == 'video':
                intervals = sorted(self.ranges.setdefault(key, []) + [list(span)])
                merged = []
                for start, end in intervals:
                    if merged and start <= merged[-1][1] + 1:
                        merged[-1][1] = max(end, merged[-1][1])
                    else:
                        merged.append([start, end])
                self.ranges[key] = merged
                if sum(end - start + 1 for start, end in merged) == item.length:
                    done.add(asset)
            else:
                done.add(asset)
            required = {'video', 'main', 'second'} if item.chinese else {'video', 'main'}
            if item.thumbnail:
                required.add('thumbnail')
            all_sent = required.issubset(done)
        self.event('delivered', client=client, title=item.title, asset=asset, all_files_sent=all_sent)

    def start(self, advertise=True):
        self.stopping.clear()
        owner = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args): pass
            def do_GET(self): self.handle_request(False)
            def do_HEAD(self): self.handle_request(True)
            def send_body(self, status, body=b'', mime='text/plain; charset=utf-8', extra=None, head=False):
                self.send_response(status)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                for key, value in (extra or {}).items(): self.send_header(key, value)
                self.end_headers()
                if not head: self.wfile.write(body)

            def handle_request(self, head):
                if owner.stopping.is_set():
                    self.close_connection = True
                    return self.send_body(503, b'Transfer stopped', head=head)
                path = urlsplit(self.path)
                query = parse_qs(path.query)
                client = self.client_address[0]
                owner.event('request', client=client, method=self.command, path=path.path,
                            material=query.get('materialId', [''])[0], subtitle=query.get('subtitle', [''])[0])
                try:
                    if path.path in ('/ping', '/leave'):
                        return self.send_body(200, head=head)
                    if path.path == '/materials':
                        return self.send_body(200, encode_envelope(json_text([m.metadata for m in owner.materials.values()])), head=head)
                    item = owner.materials.get(query.get('materialId', [''])[0])
                    if item is None:
                        return self.send_body(404, b'Material not found', head=head)
                    if not item.unchanged():
                        return self.send_body(409, '文件已经变化，请在电脑重新开始投送。'.encode(), head=head)
                    if path.path == '/download/check':
                        return self.send_body(200, json_text({'status': 'ready', 'reason': 'ready',
                            'message': 'Ready to transfer.', 'contentLength': item.length}).encode(), 'application/json; charset=utf-8', head=head)
                    if path.path == '/download/subtitles':
                        role = query.get('subtitle', ['main'])[0]
                        value = item.jp_text if role == 'main' else item.cn_text if role == 'second' else None
                        if value is None: return self.send_body(404, b'Subtitle not found', head=head)
                        self.send_body(200, encode_envelope(value), head=head)
                        if not head: owner.delivered(client, item, role)
                        return
                    if path.path == '/download/thumbnail':
                        if not item.thumbnail: return self.send_body(404, head=head)
                        length = len(item.thumbnail)
                        try:
                            start, end, partial = byte_range(self.headers.get('Range') if not head else None, length)
                        except ValueError:
                            return self.send_body(416, extra={'Content-Range': f'bytes */{length}'}, head=head)
                        headers = {'X-File-Checksum': base64.b64encode(hashlib.md5(item.thumbnail).digest()).decode(),
                                   'Accept-Ranges': 'bytes'}
                        if partial: headers['Content-Range'] = f'bytes {start}-{end}/{length}'
                        self.send_body(206 if partial else 200, item.thumbnail[start:end + 1], 'image/jpeg', headers, head)
                        if not head and start == 0 and end == length - 1:
                            owner.delivered(client, item, 'thumbnail')
                        return
                    if path.path != '/download':
                        return self.send_body(404, head=head)
                    try:
                        start, end, partial = byte_range(self.headers.get('Range') if not head else None, item.length)
                    except ValueError:
                        return self.send_body(416, extra={'Content-Range': f'bytes */{item.length}'}, head=head)
                    self.send_response(206 if partial else 200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Length', str(end - start + 1))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('X-File-Checksum', item.checksum)
                    if partial: self.send_header('Content-Range', f'bytes {start}-{end}/{item.length}')
                    self.end_headers()
                    if not head:
                        with item.video.open('rb') as stream:
                            stream.seek(start)
                            remaining = end - start + 1
                            while remaining:
                                if owner.stopping.is_set():
                                    self.close_connection = True
                                    return
                                block = stream.read(min(256 * 1024, remaining))
                                if not block: raise OSError('File changed during transfer')
                                self.wfile.write(block)
                                remaining -= len(block)
                        owner.delivered(client, item, 'video', (start, end))
                except (BrokenPipeError, ConnectionResetError):
                    owner.event('connection_closed', client=client)
                except Exception as error:
                    owner.event('error', client=client, message=str(error))
                    self.close_connection = True

        self.http = ThreadingHTTPServer((self.address, self.port), Handler)
        self.http.daemon_threads = True
        self.port = self.http.server_port
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        try:
            if advertise:
                from zeroconf import Zeroconf, ServiceInfo, IPVersion
                identity = 'miraa-pc-' + uuid.uuid5(uuid.NAMESPACE_DNS, socket.gethostname() + '/' + self.name).hex[:8]
                self.mdns = Zeroconf(interfaces=[self.address], ip_version=IPVersion.V4Only)
                self.info = ServiceInfo(SERVICE, f'{self.name} ({identity}).{SERVICE}',
                    addresses=[socket.inet_aton(self.address)], port=self.port,
                    properties={'userName': '', 'dn': self.name, 'id': identity, 'pf': 'windows',
                                'pv': '3', 'guest': 'allow', 'displayName': self.name},
                    server=identity + '.local.')
                self.mdns.register_service(self.info)
            self.event('listening', address=self.address, port=self.port, name=self.name, count=len(self.materials))
        except Exception:
            self.stop()
            raise
        return self

    def stop(self):
        self.stopping.set()
        if self.mdns:
            if self.info: self.mdns.unregister_service(self.info)
            self.mdns.close()
            self.mdns = None
        if self.http:
            self.http.shutdown()
            self.http.server_close()
            self.http = None
        self.event('stopped')


VIRTUAL_ADAPTER_RE = re.compile(
    r'virtual|vpn|vgate|蓝牙|wsl|docker|tunnel|\btun\b|wintun|meta|clash|\btap\b|tailscale|zerotier|hyper-v|vmware|virtualbox',
    re.I,
)
FAKE_IP_NETWORK = ipaddress.ip_network('198.18.0.0/15')


def _ip_priority(ip_str, label=''):
    address = ipaddress.ip_address(ip_str)
    if address.is_loopback or address.is_link_local or not address.is_private:
        return None
    if address in FAKE_IP_NETWORK or (label and VIRTUAL_ADAPTER_RE.search(label)):
        return 3
    if ip_str.startswith('192.168.') and label and re.search(r'Wi-Fi|WLAN|无线', label, re.I):
        return 0
    if ip_str.startswith('192.168.'):
        return 1
    return 2


def network_addresses():
    found = []
    try:
        import ifaddr
        for adapter in ifaddr.get_adapters():
            label = str(adapter.nice_name)
            for item in adapter.ips:
                if not isinstance(item.ip, str):
                    continue
                priority = _ip_priority(item.ip, label)
                if priority is None:
                    continue
                found.append((priority, label, item.ip))
        return [(label, ip) for _, label, ip in sorted(found)]
    except ImportError:
        try:
            _, _, ips = socket.gethostbyname_ex(socket.gethostname())
            for ip in ips:
                priority = _ip_priority(ip, '')
                if priority is None:
                    continue
                found.append((priority, '本机局域网', ip))
        except OSError:
            pass
        return [(label, ip) for _, label, ip in sorted(found)]
