"""YouTube metadata/HD quality probing and bounded yt-dlp downloading; no shell."""
import asyncio
import json
import re
import shutil
import sys
from pathlib import Path

from music import sanitize_filename

MAX_YT_UPLOAD = 49_000_000
YT_PROBE_TIMEOUT = 35.0
YT_DOWNLOAD_TIMEOUT = 240.0

_PROGRESS_RE = re.compile(r'\[download\]\s+(\d+(?:\.\d+)?)%')
_STD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


def format_duration(seconds):
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        return ''
    if total <= 0:
        return ''
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f'{h}:{m:02d}:{s:02d}'
    return f'{m}:{s:02d}'


def format_size(num_bytes):
    try:
        size = int(num_bytes or 0)
    except (TypeError, ValueError):
        return ''
    if size <= 0:
        return ''
    if size >= 1_000_000:
        return f'{size / (1024 * 1024):.1f} MB'
    return f'{max(1, size // 1024)} KB'


def quality_label(height):
    h = int(height or 0)
    if h >= 2160:
        return f'{h}p 4K'
    if h >= 1440:
        return f'{h}p 2K'
    if h >= 1080:
        return f'{h}p Full HD'
    if h >= 720:
        return f'{h}p HD'
    if h > 0:
        return f'{h}p'
    return 'Video'


def _estimate_stream_bytes(fmt, duration):
    size = fmt.get('filesize') or fmt.get('filesize_approx')
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    tbr = fmt.get('tbr') or fmt.get('vbr') or fmt.get('abr')
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int(tbr * 1000 / 8 * duration)
    return 0


def _bucket_height(height):
    if not isinstance(height, int) or height < 100:
        return 0
    for std in _STD_HEIGHTS:
        if abs(height - std) <= 20:
            return std
    return height


def extract_youtube_formats(info):
    """Build a clean list of all available HD/SD video qualities + MP3 audio with estimated sizes."""
    formats = info.get('formats') or []
    duration = float(info.get('duration') or 0)

    # Best audio size estimate (prefer m4a / mp4a)
    audio_candidates = [
        f for f in formats
        if isinstance(f, dict) and f.get('acodec') not in (None, 'none') and f.get('vcodec') in (None, 'none')
    ]
    best_audio_bytes = 0
    if audio_candidates:
        m4a = [f for f in audio_candidates if f.get('ext') == 'm4a']
        pool = m4a or audio_candidates
        pool.sort(key=lambda f: (f.get('abr') or 0, _estimate_stream_bytes(f, duration)), reverse=True)
        best_audio_bytes = _estimate_stream_bytes(pool[0], duration)
    if best_audio_bytes <= 0 and duration > 0:
        best_audio_bytes = int(128 * 1000 / 8 * duration)

    by_height = {}
    for f in formats:
        if not isinstance(f, dict):
            continue
        if f.get('vcodec') in (None, 'none'):
            continue
        h = _bucket_height(f.get('height'))
        if h < 144:
            continue
        is_muxed = f.get('acodec') not in (None, 'none')
        v_bytes = _estimate_stream_bytes(f, duration)
        total_bytes = v_bytes if is_muxed else (v_bytes + best_audio_bytes if v_bytes > 0 else 0)
        ext = (f.get('ext') or '').lower()
        vcodec = (f.get('vcodec') or '').lower()
        is_mp4_h264 = (ext == 'mp4' and vcodec.startswith(('avc1', 'h264')))
        fits = (total_bytes == 0 or total_bytes <= MAX_YT_UPLOAD)

        score = (
            1 if fits else 0,
            1 if is_mp4_h264 else 0,
            1 if ext == 'mp4' else 0,
            1 if is_muxed else 0,
            -(total_bytes or 0),
        )
        prev = by_height.get(h)
        if prev is None or score > prev['score']:
            by_height[h] = {
                'key': str(h),
                'height': h,
                'label': quality_label(h),
                'size_bytes': total_bytes,
                'fits_telegram': fits,
                'score': score,
            }

    result = []
    for h in sorted(by_height.keys(), reverse=True):
        entry = by_height[h]
        result.append({
            'key': entry['key'],
            'height': entry['height'],
            'label': entry['label'],
            'size_bytes': entry['size_bytes'],
            'fits_telegram': entry['fits_telegram'],
        })

    # Estimated MP3 192k size
    mp3_bytes = int(192 * 1000 / 8 * duration) if duration > 0 else best_audio_bytes
    result.append({
        'key': 'audio',
        'height': 0,
        'label': 'MP3 Audio',
        'size_bytes': mp3_bytes,
        'fits_telegram': (mp3_bytes == 0 or mp3_bytes <= MAX_YT_UPLOAD),
    })
    return result


async def fetch_youtube_info(url):
    """Fetch YouTube video info and all available download qualities."""
    args = [
        sys.executable, '-m', 'yt_dlp',
        '--ignore-config', '--no-color', '--no-warnings', '--no-playlist',
        '--dump-single-json', '--socket-timeout', '20', '--retries', '2',
        url,
    ]
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=YT_PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
        return None, 'YouTube ma’lumotini olish juda uzoq cho‘zildi. Qayta urinib ko‘ring.'

    if process.returncode != 0 or not stdout:
        err_text = (stderr or b'').decode('utf-8', errors='replace').lower()
        if 'private' in err_text or 'unavailable' in err_text:
            return None, 'YouTube video topilmadi, yopiq yoki o‘chirilgan.'
        if 'sign in' in err_text or 'confirm your age' in err_text or 'bot' in err_text:
            return None, 'YouTube kirish/tasdiqlash talab qildi. Boshqa link yoki keyinroq urinib ko‘ring.'
        return None, 'YouTube video ma’lumotini olib bo‘lmadi.'

    try:
        raw = json.loads(stdout.decode('utf-8', errors='replace'))
    except Exception:
        return None, 'YouTube javobini o‘qib bo‘lmadi.'

    if not isinstance(raw, dict):
        return None, 'YouTube video topilmadi.'

    title = ' '.join((raw.get('title') or 'YouTube Video').split())
    channel = ' '.join((raw.get('channel') or raw.get('uploader') or '').split())
    duration = int(raw.get('duration') or 0)
    thumbnail = raw.get('thumbnail') or ''
    webpage_url = raw.get('webpage_url') or url
    formats = extract_youtube_formats(raw)

    return {
        'video_id': str(raw.get('id') or ''),
        'url': webpage_url,
        'title': title,
        'channel': channel,
        'duration': duration,
        'thumbnail': thumbnail,
        'formats': formats,
    }, ''


def _collect_yt_output(out_dir, is_audio):
    exts = {'.mp3', '.m4a', '.opus', '.ogg'} if is_audio else {'.mp4', '.mkv', '.webm', '.mov'}
    files = sorted(
        p for p in Path(out_dir).iterdir()
        if p.is_file() and p.suffix.lower() in exts and p.stat().st_size > 1024
    )
    return files[0] if files else None


async def download_youtube_format(url, quality_key, out_dir, title='video', on_progress=None, cancelled=None):
    """Download a chosen YouTube quality ('1080', '720', ..., or 'audio') with progress updates."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    is_audio = (str(quality_key) == 'audio')
    out_tpl = str(out_dir / 'yt_out.%(ext)s')
    has_ffmpeg = shutil.which('ffmpeg') is not None

    args = [
        sys.executable, '-m', 'yt_dlp',
        '--ignore-config', '--no-color', '--no-warnings', '--no-playlist',
        '--no-part', '--newline', '--progress',
        '--concurrent-fragments', '4', '--retries', '2', '--socket-timeout', '20',
        '-o', out_tpl,
    ]
    if is_audio:
        if has_ffmpeg:
            args += [
                '--extract-audio', '--audio-format', 'mp3', '--audio-quality', '192K',
                '--format', 'bestaudio/best',
            ]
        else:
            args += ['--format', 'bestaudio[ext=m4a]/bestaudio/best']
    else:
        h = int(quality_key)
        if has_ffmpeg:
            fmt = (
                f'bestvideo[height={h}][ext=mp4]+bestaudio[ext=m4a]/'
                f'bestvideo[height={h}]+bestaudio/'
                f'best[height={h}][ext=mp4]/'
                f'bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/'
                f'best[height<={h}]/best'
            )
            args += ['--format', fmt, '--merge-output-format', 'mp4']
        else:
            fmt = f'best[height={h}][ext=mp4]/best[height<={h}][ext=mp4]/best[height<={h}]/best'
            args += ['--format', fmt]

    args.append(url)

    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    last_lines = []
    last_pct = -1.0
    timed_out = False
    was_cancelled = False

    async def _read_stream():
        nonlocal last_pct
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode('utf-8', errors='replace').strip()
            if not text:
                continue
            last_lines.append(text)
            if len(last_lines) > 40:
                del last_lines[:20]
            if on_progress is not None:
                m = _PROGRESS_RE.search(text)
                if m:
                    pct = float(m.group(1))
                    if pct - last_pct >= 5.0 or pct >= 99.5:
                        last_pct = pct
                        try:
                            await on_progress(pct)
                        except Exception:
                            pass

    reader_task = asyncio.create_task(_read_stream())
    wait_task = asyncio.create_task(process.wait())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + YT_DOWNLOAD_TIMEOUT
        while loop.time() < deadline:
            if wait_task.done():
                break
            if cancelled is not None and cancelled.is_set():
                was_cancelled = True
                break
            await asyncio.wait({wait_task}, timeout=0.2)
        else:
            timed_out = True
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(asyncio.shield(wait_task), 4.0)
            except asyncio.TimeoutError:
                process.kill()
                await asyncio.gather(wait_task, return_exceptions=True)
        await asyncio.gather(reader_task, return_exceptions=True)

    if was_cancelled:
        return None, 'Yuklash to‘xtatildi.'
    if timed_out:
        return None, 'YouTube yuklash belgilangan vaqtdan oshdi.'

    found = _collect_yt_output(out_dir, is_audio=is_audio)
    if not found:
        tail = '\n'.join(last_lines).lower()
        if 'sign in' in tail or 'bot' in tail:
            return None, 'YouTube bu videoni yuklashni chekladi. Keyinroq urinib ko‘ring.'
        return None, 'YouTube faylini yuklab bo‘lmadi.'

    size = found.stat().st_size
    if size > MAX_YT_UPLOAD:
        found.unlink(missing_ok=True)
        return (
            None,
            f'Tanlangan sifat hajmi {format_size(size)} — Telegram bot limiti 50 MB. '
            'Pastroq HD/sifatni tanlang (masalan 720p HD yoki 480p).',
        )

    safe_name = sanitize_filename(title, fallback='youtube')
    suffix = found.suffix.lower()
    final_path = out_dir / f'{safe_name}{suffix}'
    if final_path != found:
        found.replace(final_path)
    return final_path, ''
