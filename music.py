"""Music recognition (Instagram metadata + Shazam) and MP3 download helpers."""
import asyncio
import json
import logging
import re
import shutil
import sys
import urllib.request
from pathlib import Path

MAX_AUDIO_UPLOAD = 49_000_000
MIN_MEDIA_BYTES = 1024
SHAZAM_TIMEOUT = 25.0
MP3_DOWNLOAD_TIMEOUT = 60.0

AUDIO_EXTS = {'.mp3', '.m4a', '.ogg', '.oga', '.opus', '.wav', '.flac', '.aac'}
VIDEO_EXTS = {'.mp4', '.mov', '.webm', '.mkv'}
RECOGNIZABLE_EXTS = AUDIO_EXTS | VIDEO_EXTS

_GENERIC_AUDIO_TITLES = {
    'original audio',
    'original sound',
    'оригинальное аудио',
    'аудио оригинала',
    'оригинальный звук',
    'asl audio',
    'asl ovoz',
    'son original',
    'audio original',
    'originalton',
    'audio originale',
    'som original',
    'orijinal ses',
}


def _clean_text(value):
    if not isinstance(value, str):
        return ''
    return ' '.join(value.strip().split())


def is_generic_audio_title(title):
    cleaned = _clean_text(title).lower()
    if not cleaned:
        return True
    if cleaned in _GENERIC_AUDIO_TITLES:
        return True
    if cleaned.startswith(('original audio', 'original sound', 'оригинальное аудио', 'аудио оригинала')):
        return True
    return False


def format_track_label(track):
    if not isinstance(track, dict):
        return ''
    artist = _clean_text(track.get('artist'))
    title = _clean_text(track.get('title'))
    if artist and title:
        return f'{artist} — {title}'
    return title or artist


def sanitize_filename(name, fallback='music'):
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '', _clean_text(name))
    cleaned = cleaned.strip('. ')
    if not cleaned:
        return fallback
    return cleaned[:100]


def format_duration_short(seconds):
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


def extract_instagram_music(product_info):
    """Extract official music track metadata from Instagram Polaris GraphQL payload."""
    if not isinstance(product_info, dict):
        return None

    candidate_infos = []
    for key in ('clips_metadata', 'music_metadata'):
        section = product_info.get(key)
        if isinstance(section, dict):
            music_info = section.get('music_info')
            if isinstance(music_info, dict):
                asset = music_info.get('music_asset_info')
                if isinstance(asset, dict):
                    candidate_infos.append(asset)
    direct = product_info.get('music_info')
    if isinstance(direct, dict) and isinstance(direct.get('music_asset_info'), dict):
        candidate_infos.append(direct['music_asset_info'])

    for asset in candidate_infos:
        title = _clean_text(asset.get('title'))
        artist = _clean_text(asset.get('display_artist') or asset.get('artist_name'))
        if title and not is_generic_audio_title(title):
            audio_url = _clean_text(
                asset.get('progressive_download_url') or asset.get('fast_start_progressive_download_url')
            )
            cover_url = _clean_text(
                asset.get('cover_artwork_uri') or asset.get('cover_artwork_thumbnail_uri')
            )
            return {
                'title': title,
                'artist': artist,
                'source': 'instagram',
                'shazam_url': '',
                'cover_url': cover_url,
                'audio_url': audio_url,
            }

    return None


def read_ig_music_meta(directory):
    meta_path = Path(directory) / '.music_meta.json'
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding='utf-8'))
        if isinstance(data, dict) and _clean_text(data.get('title')):
            return data
    except Exception:
        pass
    return None


def write_ig_music_meta(directory, track):
    if not isinstance(track, dict) or not _clean_text(track.get('title')):
        return
    try:
        meta_path = Path(directory) / '.music_meta.json'
        meta_path.write_text(json.dumps(track, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


def parse_shazam_response(payload):
    """Normalize a shazamio recognize() response dict into our track dict or None."""
    if not isinstance(payload, dict):
        return None
    track = payload.get('track')
    if not isinstance(track, dict):
        return None
    title = _clean_text(track.get('title'))
    artist = _clean_text(track.get('subtitle'))
    if not title:
        return None

    shazam_url = _clean_text(track.get('url'))
    images = track.get('images') if isinstance(track.get('images'), dict) else {}
    cover_url = _clean_text(images.get('coverarthq') or images.get('coverart') or images.get('background'))

    audio_url = ''
    hub = track.get('hub') if isinstance(track.get('hub'), dict) else {}
    for action in (hub.get('actions') or []):
        if isinstance(action, dict) and action.get('type') == 'uri' and isinstance(action.get('uri'), str):
            audio_url = _clean_text(action['uri'])
            break

    return {
        'title': title,
        'artist': artist,
        'source': 'shazam',
        'shazam_url': shazam_url,
        'cover_url': cover_url,
        'audio_url': audio_url,
    }


async def _run_exec(args, timeout, cancelled=None):
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    waiter = asyncio.create_task(process.communicate())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if waiter.done():
                stdout, stderr = waiter.result()
                return process.returncode, stdout, stderr
            if cancelled is not None and cancelled.is_set():
                break
            await asyncio.wait({waiter}, timeout=0.15)
        process.terminate()
        try:
            await asyncio.wait_for(asyncio.shield(waiter), 3.0)
        except asyncio.TimeoutError:
            process.kill()
            await asyncio.gather(waiter, return_exceptions=True)
        return -1, b'', b'timeout_or_cancelled'
    except asyncio.CancelledError:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(asyncio.shield(waiter), 2.0)
            except asyncio.TimeoutError:
                process.kill()
                await asyncio.gather(waiter, return_exceptions=True)
        raise


async def probe_duration(path):
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        return None
    try:
        rc, stdout, _ = await _run_exec(
            [
                ffprobe, '-v', 'error',
                '-show_entries', 'format=duration',
                '-of', 'default=noprint_wrappers=1:nokey=1',
                str(path),
            ],
            timeout=8.0,
        )
        if rc == 0:
            val = float(stdout.decode('utf-8', errors='ignore').strip())
            if val > 0:
                return val
    except Exception:
        pass
    return None


async def extract_audio_snippet(media_path, out_path, start_sec=0.0, duration_sec=12.0, cancelled=None):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return None
    args = [ffmpeg, '-y', '-loglevel', 'error']
    if start_sec > 0:
        args += ['-ss', f'{start_sec:.2f}']
    args += [
        '-i', str(media_path),
        '-t', f'{duration_sec:.2f}',
        '-vn', '-ac', '1', '-ar', '44100', '-b:a', '128k',
        str(out_path),
    ]
    try:
        rc, _, _ = await _run_exec(args, timeout=20.0, cancelled=cancelled)
        if rc == 0 and out_path.is_file() and out_path.stat().st_size > 512:
            return out_path
    except Exception:
        pass
    out_path.unlink(missing_ok=True)
    return None


async def recognize_audio_file(audio_path):
    try:
        from shazamio import Shazam
    except ImportError:
        return None

    async def _call():
        shazam = Shazam()
        if hasattr(shazam, '__aenter__'):
            async with shazam as client:
                return await client.recognize(str(audio_path))
        return await shazam.recognize(str(audio_path))

    try:
        payload = await asyncio.wait_for(_call(), timeout=SHAZAM_TIMEOUT)
        return parse_shazam_response(payload)
    except Exception as exc:
        logging.warning('Shazam recognize error class: %s', type(exc).__name__)
        return None


async def identify_music(media_files, work_dir, ig_meta=None, cancelled=None):
    """Identify the song from Instagram metadata or via Shazam audio fingerprinting."""
    if isinstance(ig_meta, dict) and _clean_text(ig_meta.get('title')) and not is_generic_audio_title(ig_meta.get('title')):
        return {
            'title': _clean_text(ig_meta.get('title')),
            'artist': _clean_text(ig_meta.get('artist')),
            'source': ig_meta.get('source') or 'instagram',
            'shazam_url': _clean_text(ig_meta.get('shazam_url')),
            'cover_url': _clean_text(ig_meta.get('cover_url')),
            'audio_url': _clean_text(ig_meta.get('audio_url')),
        }

    work_dir = Path(work_dir)
    target = None
    for path in media_files:
        p = Path(path)
        if p.is_file() and p.suffix.lower() in RECOGNIZABLE_EXTS and p.stat().st_size >= MIN_MEDIA_BYTES:
            target = p
            break
    if target is None:
        return None

    if cancelled is not None and cancelled.is_set():
        return None

    # If ffmpeg is unavailable and the input is already a small audio file, pass directly to Shazam.
    if shutil.which('ffmpeg') is None:
        if target.suffix.lower() in AUDIO_EXTS and target.stat().st_size <= 8_000_000:
            return await recognize_audio_file(target)
        return None

    duration = await probe_duration(target)
    offsets = [2.0 if (duration and duration >= 15.0) else 0.0]
    if duration and duration >= 24.0:
        second_offset = max(14.0, duration * 0.45)
        if second_offset + 6.0 < duration:
            offsets.append(second_offset)

    for idx, start_sec in enumerate(offsets, start=1):
        if cancelled is not None and cancelled.is_set():
            return None
        clip_path = work_dir / f'.shazam_clip_{idx}.mp3'
        try:
            extracted = await extract_audio_snippet(target, clip_path, start_sec=start_sec, duration_sec=12.0, cancelled=cancelled)
            if not extracted:
                continue
            track = await recognize_audio_file(extracted)
            if track:
                return track
        finally:
            clip_path.unlink(missing_ok=True)
    return None


def _collect_mp3(directory):
    files = sorted(
        p for p in Path(directory).iterdir()
        if p.is_file() and p.suffix.lower() in {'.mp3', '.m4a', '.opus', '.ogg'} and p.stat().st_size > 1024
    )
    return files[0] if files else None


async def _yt_dlp_audio_search(search_expr, out_dir, cancelled=None):
    out_tpl = str(Path(out_dir) / 'dl_track.%(ext)s')
    has_ffmpeg = shutil.which('ffmpeg') is not None
    args = [
        sys.executable, '-m', 'yt_dlp',
        '--ignore-config', '--no-color', '--no-warnings', '--no-playlist', '--no-part',
        '--socket-timeout', '20', '--retries', '2',
        '--max-filesize', str(MAX_AUDIO_UPLOAD),
        '--match-filter', 'duration < 600',
        '-o', out_tpl,
    ]
    if has_ffmpeg:
        args += [
            '--extract-audio', '--audio-format', 'mp3', '--audio-quality', '192K',
            '--format', 'bestaudio/best',
        ]
    else:
        args += ['--format', 'bestaudio[ext=m4a]/bestaudio/best']
    args.append(search_expr)

    rc, _, _ = await _run_exec(args, timeout=MP3_DOWNLOAD_TIMEOUT, cancelled=cancelled)
    found = _collect_mp3(out_dir)
    if found and found.stat().st_size <= MAX_AUDIO_UPLOAD:
        return found
    if found:
        found.unlink(missing_ok=True)
    return None


def _download_direct_bytes_sync(url, dest_path, max_bytes):
    try:
        from curl_cffi import requests as cffi_requests

        with cffi_requests.Session(impersonate='chrome') as session:
            resp = session.get(url, stream=True, timeout=20)
            try:
                if resp.status_code != 200:
                    return False
                written = 0
                with dest_path.open('wb') as out:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            return False
                        out.write(chunk)
                return written > 512
            finally:
                resp.close()
    except Exception:
        pass

    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            written = 0
            with dest_path.open('wb') as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        return False
                    out.write(chunk)
        return written > 512
    except Exception:
        return False


async def _download_fallback_audio(audio_url, out_dir, cancelled=None):
    if not audio_url or not audio_url.startswith(('http://', 'https://')):
        return None
    raw_path = Path(out_dir) / 'raw_audio.bin'
    ok = await asyncio.to_thread(_download_direct_bytes_sync, audio_url, raw_path, MAX_AUDIO_UPLOAD)
    if not ok:
        raw_path.unlink(missing_ok=True)
        return None
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        mp3_path = Path(out_dir) / 'dl_track.mp3'
        rc, _, _ = await _run_exec(
            [ffmpeg, '-y', '-loglevel', 'error', '-i', str(raw_path), '-vn', '-b:a', '192k', str(mp3_path)],
            timeout=30.0,
            cancelled=cancelled,
        )
        raw_path.unlink(missing_ok=True)
        if rc == 0 and mp3_path.is_file() and mp3_path.stat().st_size > 1024:
            return mp3_path
        mp3_path.unlink(missing_ok=True)
        return None
    fallback = Path(out_dir) / 'dl_track.m4a'
    raw_path.replace(fallback)
    return fallback


async def extract_full_audio_mp3(media_path, out_dir, name='audio', cancelled=None):
    """Extract the full audio track of a video/audio file as MP3."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{sanitize_filename(name, fallback="audio")}.mp3'
    rc, _, _ = await _run_exec(
        [ffmpeg, '-y', '-loglevel', 'error', '-i', str(media_path), '-vn', '-b:a', '192k', str(out_path)],
        timeout=45.0,
        cancelled=cancelled,
    )
    if rc == 0 and out_path.is_file() and out_path.stat().st_size > 1024 and out_path.stat().st_size <= MAX_AUDIO_UPLOAD:
        return out_path
    out_path.unlink(missing_ok=True)
    return None


def _parse_variant_entries(raw_entries, source_name, limit):
    variants = []
    seen_urls = set()
    long_fallback = []
    for entry in (raw_entries or []):
        if not isinstance(entry, dict):
            continue
        title = _clean_text(entry.get('title'))
        if not title:
            continue
        url = _clean_text(entry.get('webpage_url') or entry.get('url'))
        entry_id = _clean_text(str(entry.get('id') or ''))
        if not url and source_name == 'youtube' and entry_id:
            url = f'https://www.youtube.com/watch?v={entry_id}'
        if url and not url.startswith(('http://', 'https://')) and source_name == 'youtube':
            url = f'https://www.youtube.com/watch?v={url}'
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        duration = 0
        try:
            duration = int(round(float(entry.get('duration') or 0)))
        except (TypeError, ValueError):
            duration = 0
        if entry.get('live_status') == 'is_live':
            continue

        artist = _clean_text(entry.get('artist') or entry.get('channel') or entry.get('uploader') or '')
        cover_url = _clean_text(entry.get('thumbnail') or '')
        if not cover_url and isinstance(entry.get('thumbnails'), list) and entry['thumbnails']:
            last_thumb = entry['thumbnails'][-1]
            if isinstance(last_thumb, dict):
                cover_url = _clean_text(last_thumb.get('url') or '')

        item = {
            'title': title,
            'artist': artist,
            'duration': duration,
            'source': source_name,
            'shazam_url': '',
            'cover_url': cover_url,
            'audio_url': '',
            'page_url': url,
        }
        if duration > 900:
            long_fallback.append(item)
        else:
            variants.append(item)
        if len(variants) >= limit:
            break

    if not variants and long_fallback:
        return long_fallback[:limit]
    return variants[:limit]


async def search_music_variants(query, limit=8, cancelled=None):
    """Search multiple matching song variants (YouTube primary, SoundCloud fallback)."""
    cleaned = _clean_text(query)
    if not cleaned:
        return []
    fetch_count = max(limit + 2, 10)
    for prefix, source_name in ((f'ytsearch{fetch_count}:', 'youtube'), (f'scsearch{fetch_count}:', 'soundcloud')):
        if cancelled is not None and cancelled.is_set():
            return []
        args = [
            sys.executable, '-m', 'yt_dlp',
            '--ignore-config', '--no-color', '--no-warnings',
            '--flat-playlist', '--dump-single-json',
            '--socket-timeout', '20',
            f'{prefix}{cleaned}',
        ]
        rc, stdout, _ = await _run_exec(args, timeout=30.0, cancelled=cancelled)
        if rc != 0 or not stdout:
            continue
        try:
            data = json.loads(stdout.decode('utf-8', errors='replace'))
        except Exception:
            continue
        entries = data.get('entries') if isinstance(data, dict) else None
        variants = _parse_variant_entries(entries, source_name, limit)
        if variants:
            return variants
    return []


async def download_music_mp3(track, out_dir, cancelled=None):
    """Download the full track as MP3 (exact variant page_url -> YouTube -> SoundCloud -> audio_url)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    title = _clean_text(track.get('title'))
    artist = _clean_text(track.get('artist'))
    page_url = _clean_text(track.get('page_url'))
    query = f'{artist} - {title}' if (artist and title and artist.lower() not in title.lower()) else (title or artist)
    if not query and not page_url:
        return None, 'Qo‘shiq nomi topilmadi.'

    found = None
    search_targets = []
    if page_url and page_url.startswith(('http://', 'https://')):
        search_targets.append(page_url)
    if query:
        search_targets.extend([f'ytsearch1:{query} audio', f'scsearch1:{query}'])

    for expr in search_targets:
        if cancelled is not None and cancelled.is_set():
            return None, 'To‘xtatildi.'
        found = await _yt_dlp_audio_search(expr, out_dir, cancelled=cancelled)
        if found:
            break

    if not found and track.get('audio_url'):
        if cancelled is not None and cancelled.is_set():
            return None, 'To‘xtatildi.'
        found = await _download_fallback_audio(track['audio_url'], out_dir, cancelled=cancelled)

    if not found:
        return None, 'Musiqa faylini yuklab bo‘lmadi.'

    safe_name = sanitize_filename(query or title or 'music', fallback='music')
    final_path = out_dir / f'{safe_name}{found.suffix.lower()}'
    if final_path != found:
        found.replace(final_path)
    return final_path, ''


async def download_cover_thumb(cover_url, out_dir):
    """Download and resize cover art to a Telegram-compatible JPEG thumbnail (<= 320px)."""
    if not cover_url or not cover_url.startswith(('http://', 'https://')):
        return None
    raw_path = Path(out_dir) / '.cover_raw'
    thumb_path = Path(out_dir) / '.cover_thumb.jpg'
    try:
        ok = await asyncio.to_thread(_download_direct_bytes_sync, cover_url, raw_path, 5_000_000)
        if not ok:
            return None
        from PIL import Image

        def _resize():
            with Image.open(raw_path) as img:
                rgb = img.convert('RGB')
                rgb.thumbnail((320, 320))
                rgb.save(thumb_path, format='JPEG', quality=85, optimize=True)
            return thumb_path if thumb_path.is_file() and thumb_path.stat().st_size <= 200_000 else None

        return await asyncio.to_thread(_resize)
    except Exception:
        return None
    finally:
        raw_path.unlink(missing_ok=True)
