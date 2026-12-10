#!/usr/bin/env python3
"""HTTP server with image proxy endpoint for CORS-free export via html2canvas,
a /save endpoint that writes the editor state back to the HTML file
and a /video endpoint that builds an MP4 of a slide with clips (ffmpeg)."""

import base64
import http.server
import json
import os
import shutil
import struct
import subprocess
import tempfile
import urllib.request
import urllib.parse
import sys

MAX_SAVE_BYTES = 200 * 1024 * 1024  # data-URL картинки легко раздувают файл

# ===== POST /video: слайд с роликами в MP4 (спека specs/2026-11-13-video-export) =====
# Браузер шлёт PNG слайда без роликов и места роликов на холсте; ffmpeg накладывает ролики поверх PNG.
# Сервер только отдаёт байты MP4, в папку колоды ничего не пишет (временные файлы — в системной temp).
VIDEO_SIZES = {(1080, 1350), (1080, 1920), (1920, 1080)}
VIDEO_FPS = 30
VIDEO_TIMEOUT = 180
VIDEO_MIN_SEC, VIDEO_MAX_SEC = 1, 60
AUDIO_RATE = 48000
# v2 (спека specs/2026-12-10-video-audio): звук главного ролика (верхнего по слою) — браузер помечает его audio: true


class VideoError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def png_size(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        raise VideoError(400, 'png: ожидается PNG-картинка слайда')
    return struct.unpack('>II', data[16:24])


def resolve_clip(src, root):
    """Путь ролика относительно папки сервера: подпапки можно; выйти за папку, абсолютный путь, чужой хост — нет."""
    if not isinstance(src, str) or not src.strip():
        raise VideoError(400, 'slots: у ролика нет src')
    u = urllib.parse.urlsplit(src.strip())
    if u.scheme or u.netloc:
        raise VideoError(400, f'Ролик должен лежать в папке колоды, а не по адресу: {src}')
    rel = urllib.parse.unquote(u.path)
    if rel.startswith('/') or os.path.isabs(rel):
        raise VideoError(400, f'Абсолютный путь ролика не принимается: {src}')
    # «..» в любом месте пути — отказ, даже если после нормализации путь остаётся в папке (clips/%2e%2e/x)
    if '..' in rel.replace('\\', '/').split('/'):
        raise VideoError(400, f'«..» в пути ролика не принимается: {src}')
    norm = os.path.normpath(rel)
    root_real = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root_real, norm))
    if os.path.commonpath([root_real, path]) != root_real:
        raise VideoError(400, f'Ролик вне папки колоды: {src}')
    if not os.path.isfile(path):
        raise VideoError(400, f'Нет файла ролика: {src}')
    return path


def parse_video_request(body, root):
    try:
        data = json.loads(body)
    except Exception:
        raise VideoError(400, 'Тело запроса — не JSON')
    png = data.get('png') or ''
    if not isinstance(png, str) or ',' not in png:
        raise VideoError(400, 'png: нужен data URL картинки слайда')
    try:
        png_bytes = base64.b64decode(png.split(',', 1)[1])
    except Exception:
        raise VideoError(400, 'png: не удалось декодировать base64')
    w, h = png_size(png_bytes)
    if (w, h) not in VIDEO_SIZES:
        raise VideoError(400, f'Размер слайда {w}×{h} не поддерживается: только 1080×1350, 1080×1920, 1920×1080')
    try:
        duration = float(data.get('duration'))
    except (TypeError, ValueError):
        raise VideoError(400, 'duration: нужна длина в секундах')
    if not VIDEO_MIN_SEC <= duration <= VIDEO_MAX_SEC:
        raise VideoError(400, f'duration: длина {duration:g} с вне диапазона {VIDEO_MIN_SEC}–{VIDEO_MAX_SEC} с')
    duration = max(1, round(duration * VIDEO_FPS)) / VIDEO_FPS   # целое число кадров
    sound = data.get('sound') is True
    slots = []
    for s in data.get('slots') or []:
        try:
            x, y, sw, sh = (int(round(float(s[k]))) for k in ('x', 'y', 'w', 'h'))
            r = max(0, int(round(float(s.get('radius') or 0))))
        except (TypeError, ValueError, KeyError, AttributeError):
            raise VideoError(400, 'slots: у ролика нужны числа x, y, w, h')
        if sw < 2 or sh < 2:
            raise VideoError(400, 'slots: ролик нулевого размера')
        slots.append(dict(path=resolve_clip(s.get('src'), root), x=x, y=y, w=sw, h=sh,
                          r=min(r, sw // 2, sh // 2), audio=s.get('audio') is True))
    if not slots:
        raise VideoError(400, 'slots: на слайде нет роликов')
    marked = [i for i, s in enumerate(slots) if s['audio']]
    if len(marked) > 1:
        raise VideoError(400, 'slots: звук может быть только у одного ролика (audio: true)')
    audio_idx = marked[0] if (sound and marked) else None
    return png_bytes, duration, slots, audio_idx


def _ffprobe():
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        raise VideoError(500, 'ffprobe не найден: он ставится вместе с ffmpeg (brew install ffmpeg)')
    return ffprobe


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def probe_clip(path):
    """ffprobe: {'dur': длина видеодорожки, 'audio': есть ли звук, 'vstart'/'astart': начало дорожек, с}.
    Длина — именно видеодорожки: у файла (format.duration) она бывает больше, если звук длиннее картинки."""
    ffprobe = _ffprobe()
    p = subprocess.run([ffprobe, '-v', 'error', '-show_entries',
                        'stream=index,codec_type,duration,nb_frames,avg_frame_rate,r_frame_rate,start_time',
                        '-of', 'json', path], capture_output=True, timeout=30)
    if p.returncode != 0:
        raise VideoError(500, 'ffprobe не прочитал ролик: ' + p.stderr.decode(errors='replace')[-300:])
    streams = json.loads(p.stdout or b'{}').get('streams') or []
    v = next((st for st in streams if st.get('codec_type') == 'video'), None)
    a = next((st for st in streams if st.get('codec_type') == 'audio'), None)
    info = dict(dur=None, audio=a is not None, vstart=_num((v or {}).get('start_time')) or 0.0,
                astart=_num((a or {}).get('start_time')) or 0.0)
    if v:
        info['dur'] = _num(v.get('duration'))
        if not info['dur']:
            info['dur'] = _video_end(ffprobe, path, info['vstart'])
    return info


def _video_end(ffprobe, path, vstart):
    """Длина видеодорожки по последнему кадру (у WebM/MKV в заголовке потока её нет)."""
    p = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                        'frame=best_effort_timestamp_time,pkt_duration_time,duration_time', '-of', 'json', path],
                       capture_output=True, timeout=VIDEO_TIMEOUT)
    frames = json.loads(p.stdout or b'{}').get('frames') or [] if p.returncode == 0 else []
    if not frames:
        return None
    last = frames[-1]
    t = _num(last.get('best_effort_timestamp_time'))
    d = _num(last.get('duration_time')) or _num(last.get('pkt_duration_time')) or 1 / VIDEO_FPS
    return None if t is None else max(0.0, t + d - vstart)


def normalize_sound_clip(ffmpeg, path, tmp):
    """Главный ролик со звуком → MOV ровно из F кадров 30 к/с и F/30 с PCM 48 кГц (звук короче — тишина, длиннее — срез).
    У обеих дорожек одна длина, поэтому при -stream_loop картинка и звук повторяются с одним периодом (критерий 4).
    Сдвиг звука относительно картинки в исходнике (start_time) сохраняется. None — у ролика нет звуковой дорожки."""
    info = probe_clip(path)
    if not info['audio']:
        return None
    if not info['dur'] or info['dur'] <= 0:
        raise VideoError(500, 'Не удалось узнать длину видеодорожки ролика со звуком')
    frames = max(1, round(info['dur'] * VIDEO_FPS))
    period = f'{frames / VIDEO_FPS:.6f}'
    vstart = info['vstart']
    out = os.path.join(tmp, 'sound-clip.mov')
    args = [ffmpeg, '-v', 'error', '-y', '-i', path, '-map', '0:v:0', '-map', '0:a:0',
            # чётные стороны — для yuv420p; масштаб под окно слайда всё равно делает основной проход
            '-vf', f'setpts=PTS-STARTPTS,fps={VIDEO_FPS},trim=end_frame={frames},setpts=N/{VIDEO_FPS}/TB,'
                   'scale=trunc(iw/2)*2:trunc(ih/2)*2',
            # время звука отсчитывается от начала картинки: звук позже картинки — тишина в начале (first_pts=0),
            # раньше — лишнее срезается atrim=start=0
            '-af', f'asetpts=PTS-{vstart:.6f}/TB,atrim=start=0,aresample={AUDIO_RATE}:async=1:first_pts=0,'
                   f'apad,atrim=end={period},asetpts=N/SR/TB',
            '-ac', '2', '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '12', '-pix_fmt', 'yuv420p',
            '-c:a', 'pcm_s16le', out]
    p = subprocess.run(args, capture_output=True, timeout=VIDEO_TIMEOUT)
    if p.returncode != 0 or not os.path.exists(out):
        raise VideoError(500, 'ffmpeg не подготовил звук ролика: ' + p.stderr.decode(errors='replace')[-600:])
    return out


def round_mask(w, h, r):
    """Маска скругления для geq: 255 внутри скруглённого прямоугольника, 0 в углах."""
    return (f"if(gt(abs(X-{w}/2),{w}/2-{r})*gt(abs(Y-{h}/2),{h}/2-{r}),"
            f"if(lte(hypot(abs(X-{w}/2)-({w}/2-{r}),abs(Y-{h}/2)-({h}/2-{r})),{r}),255,0),255)")



def build_video(png_bytes, duration, slots, audio_idx=None):
    """MP4 слайда; audio_idx — номер слота, чей звук идёт в файл (None — без звука). Возвращает (байты, есть ли звук)."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise VideoError(500, 'ffmpeg не найден: установите его (brew install ffmpeg) и перезапустите server.py')
    with tempfile.TemporaryDirectory(prefix='stories-video-') as tmp:
        bg, out = os.path.join(tmp, 'slide.png'), os.path.join(tmp, 'out.mp4')
        with open(bg, 'wb') as f:
            f.write(png_bytes)
        t = f'{duration:.6f}'
        sound_src = normalize_sound_clip(ffmpeg, slots[audio_idx]['path'], tmp) if audio_idx is not None else None
        args = [ffmpeg, '-v', 'error', '-y', '-loop', '1', '-framerate', str(VIDEO_FPS), '-t', t, '-i', bg]
        for i, s in enumerate(slots):  # короткий ролик идёт по кругу (вместе со звуком, если он главный)
            src = sound_src if (sound_src and i == audio_idx) else s['path']
            args += ['-stream_loop', '-1', '-t', t, '-i', src]
        chain, last = [], '0:v'
        for i, s in enumerate(slots, 1):
            w, h, r = s['w'], s['h'], s['r']
            # rgba, а не yuva420p: у yuv-форматов размеры чётные, и ролик высотой 817 стал бы 816 — маска не совпадёт
            v = (f"[{i}:v]fps={VIDEO_FPS},scale={w}:{h}:force_original_aspect_ratio=increase,"
                 f"crop={w}:{h},setsar=1,format=rgba")
            if r:
                # маска считается на одном кадре и повторяется, а не на каждом кадре ролика
                chain.append(f"color=c=white:s={w}x{h}:d=1,format=gray,geq=lum='{round_mask(w, h, r)}',"
                             f"loop=loop=-1:size=1,setpts=N/{VIDEO_FPS}/TB[m{i}]")
                chain.append(v + f"[c{i}]")
                chain.append(f"[c{i}][m{i}]alphamerge=shortest=1[v{i}]")
            else:
                chain.append(v + f"[v{i}]")
            chain.append(f"[{last}][v{i}]overlay={s['x']}:{s['y']}:eof_action=pass[o{i}]")
            last = f"o{i}"
        chain.append(f"[{last}]format=yuv420p[out]")
        maps = ['-map', '[out]']
        if sound_src:
            chain.append(f"[{audio_idx + 1}:a:0]atrim=end={t},asetpts=N/SR/TB[aout]")
            maps += ['-map', '[aout]']
            audio = ['-c:a', 'aac', '-b:a', '160k', '-ar', str(AUDIO_RATE)]
        else:
            audio = ['-an']
        args += ['-filter_complex', ';'.join(chain)] + maps + ['-t', t, '-r', str(VIDEO_FPS),
                 '-c:v', 'libx264', '-profile:v', 'main', '-level', '4.0', '-pix_fmt', 'yuv420p', '-crf', '18',
                 '-preset', 'veryfast', '-movflags', '+faststart', '-tag:v', 'avc1'] + audio + [out]
        try:
            p = subprocess.run(args, capture_output=True, timeout=VIDEO_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise VideoError(500, f'ffmpeg не уложился в {VIDEO_TIMEOUT} с')
        if p.returncode != 0 or not os.path.exists(out):
            raise VideoError(500, 'ffmpeg упал: ' + p.stderr.decode(errors='replace')[-600:])
        with open(out, 'rb') as f:
            return f.read(), bool(sound_src)


class ProxyHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        # Версия .html-файла (st_mtime_ns) для проверки при сохранении: редактор передаёт её в /save?base=
        # (спека undo-tabs, E1). Только GET/HEAD существующего .html из папки сервера.
        if self.command in ('GET', 'HEAD'):
            path = urllib.parse.urlparse(self.path).path
            if path.endswith('.html'):
                try:
                    st = os.stat(self.translate_path(path))
                    self.send_header('X-File-Mtime', str(st.st_mtime_ns))
                except OSError:
                    pass
        super().end_headers()

    def do_GET(self):
        if self.path.startswith('/proxy?url='):
            self.handle_proxy()
        else:
            super().do_GET()

    def do_POST(self):
        if self.path.startswith('/save'):
            self.handle_save()
        elif self.path.startswith('/video'):
            self.handle_video()
        else:
            self.send_error(404)

    def handle_save(self):
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        name = params.get('name', [None])[0]
        base = params.get('base', [None])[0]
        force = params.get('force', [''])[0] == '1'
        # basename отсекает path traversal: сохраняем только в папку, откуда раздаём
        name = os.path.basename(name or '')
        if not name.endswith('.html'):
            self.send_error(400, 'Only .html files can be saved')
            return
        length = int(self.headers.get('Content-Length') or 0)
        if not 0 < length <= MAX_SAVE_BYTES:
            self.send_error(400, f'Bad Content-Length: {length}')
            return
        body = self.rfile.read(length)
        target = os.path.join(os.getcwd(), name)
        # Файл изменили после того, как редактор его открыл (другая вкладка, пересборка) — не перезаписывать молча:
        # 409, редактор спросит автора и повторит с force=1 (спека undo-tabs, E3)
        if base and not force:
            if not os.path.exists(target):
                self.send_text(409, 'Файл исчез с диска после открытия')
                return
            if str(os.stat(target).st_mtime_ns) != base:
                self.send_text(409, 'Файл изменён после открытия')
                return
        try:
            if os.path.exists(target):
                backup = name[:-len('.html')] + '.backup.html'
                shutil.copy2(target, os.path.join(os.getcwd(), backup))
            fd, tmp = tempfile.mkstemp(dir=os.getcwd(), suffix='.tmp')
            with os.fdopen(fd, 'wb') as f:
                f.write(body)
            os.replace(tmp, target)  # атомарная замена
        except Exception as e:
            self.send_error(500, f'Save failed: {e}')
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', '2')
        self.send_header('X-File-Mtime', str(os.stat(target).st_mtime_ns))
        self.end_headers()
        self.wfile.write(b'ok')

    def send_text(self, code, text):
        # send_error пишет причину в строку статуса латиницей и падает на кириллице, поэтому текст — в теле
        data = text.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_video(self):
        query = urllib.parse.urlparse(self.path).query
        name = os.path.basename(urllib.parse.parse_qs(query).get('name', ['slide.mp4'])[0] or 'slide.mp4')
        if not name.endswith('.mp4'):
            name += '.mp4'
        length = int(self.headers.get('Content-Length') or 0)
        if not 0 < length <= MAX_SAVE_BYTES:
            self.send_text(400, f'Bad Content-Length: {length}')
            return
        body = self.rfile.read(length)
        try:
            mp4, has_audio = build_video(*parse_video_request(body, os.getcwd()))
        except VideoError as e:
            self.send_text(e.code, str(e))
            return
        except Exception as e:
            self.send_text(500, f'Сборка MP4 упала: {e}')
            return
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp4')
        self.send_header('X-Video-Audio', '1' if has_audio else '0')
        self.send_header('Content-Length', str(len(mp4)))
        self.send_header('Content-Disposition',
                         "attachment; filename=\"slide.mp4\"; filename*=UTF-8''" + urllib.parse.quote(name))
        self.end_headers()
        self.wfile.write(mp4)

    def handle_proxy(self):
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        url = params.get('url', [None])[0]
        if not url:
            self.send_error(400, 'Missing url parameter')
            return
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'
            })
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
                content_type = resp.headers.get('Content-Type', 'application/octet-stream')
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', len(data))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self.send_error(502, f'Proxy error: {e}')

    def log_message(self, format, *args):
        print(f'[server] {args[0]}')


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    with http.server.ThreadingHTTPServer(('', port), ProxyHandler) as httpd:
        print(f'Serving on http://localhost:{port}')
        httpd.serve_forever()
