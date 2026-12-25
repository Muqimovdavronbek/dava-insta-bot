"""Fast, bounded dual-engine downloader (gallery-dl + yt-dlp fallback); no shell."""
import asyncio
import http.client
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from core import ALLOWED_HOSTS, normalize_post_url

MEDIA = {'.mp4', '.mov', '.webm', '.mkv', '.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
MAX_UPLOAD = 49_000_000
MAX_WORK = 600_000_000
MIN_FREE_START = int(os.getenv('MIN_FREE_DISK_MB', '150')) * 1_000_000
MIN_FREE_DURING = 80_000_000
DOWNLOAD_TIMEOUT = int(os.getenv('DOWNLOAD_TIMEOUT', '180'))


def _collect_media(directory):
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in MEDIA and p.stat().st_size > 0
    )


async def _run_tool(args, directory, cancelled, log_path):
    reason = ''
    with log_path.open('wb') as output:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=output, stderr=asyncio.subprocess.STDOUT
        )
        waiter = asyncio.create_task(process.wait())
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + DOWNLOAD_TIMEOUT
            while loop.time() < deadline:
                if waiter.done():
                    break
                if cancelled.is_set():
                    reason = 'To‘xtatildi.'
                    break
                if sum(p.stat().st_size for p in directory.rglob('*') if p.is_file()) > MAX_WORK:
                    reason = 'Bir post uchun vaqtinchalik disk limiti oshdi.'
                    break
                if shutil.disk_usage(directory).free < MIN_FREE_DURING:
                    reason = 'Diskda bo‘sh joy tugayapti.'
                    break
                await asyncio.wait({waiter}, timeout=0.15)
            else:
                reason = 'Postni yuklash belgilangan vaqtdan oshdi.'
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(asyncio.shield(waiter), 5)
                except asyncio.TimeoutError:
                    process.kill()
                    await waiter
            else:
                await waiter
    return process.returncode, reason


def _classify_log(log_path, returncode, files):
    with log_path.open('rb') as handle:
        handle.seek(max(0, log_path.stat().st_size - 16000))
        tail = handle.read().decode('utf-8', errors='replace').lower()
    if '429' in tail or 'rate limit' in tail:
        return 'Instagram so‘rovlarni vaqtincha chekladi. Keyinroq qayta urinib ko‘ring.'
    if 'login' in tail or 'authentication' in tail or 'cookies' in tail or '401' in tail or 'not available' in tail:
        return 'Instagram kirishni talab qildi. Cookies (cookies.txt) ulang yoki keyinroq urinib ko‘ring.'
    if 'filesize' in tail or 'file size' in tail or 'larger than' in tail:
        return 'Ayrim fayllar Telegram uchun belgilangan 49 MB limitidan katta.'
    if returncode != 0:
        return 'Instagram postni bermadi: yopiq/o‘chirilgan post yoki yuklash xatosi.'
    if not files:
        return 'Media topilmadi. Post yopiq, o‘chirilgan yoki Instagram kirishni talab qilmoqda.'
    return ''


def _gallery_dl_args(url, directory, browser='', cookies_file=None):
    args = [
        sys.executable, '-m', 'gallery_dl', '--config-ignore', '--no-input',
        '--no-colors', '--no-postprocessors', '--restrict-filenames', 'ascii',
        '--directory', str(directory), '--filename', '{id}_{num:03}.{extension}',
        '--filesize-max', str(MAX_UPLOAD), '--retries', '2', '--http-timeout', '20',
    ]
    if cookies_file and Path(cookies_file).is_file():
        args += ['--cookies', str(cookies_file)]
    elif browser == 'firefox':
        args += ['--cookies-from-browser', 'firefox/instagram.com']
    args += [url]
    return args


def _yt_dlp_args(url, directory, browser='', cookies_file=None):
    out_tpl = str(directory / '%(id)s_%(autonumber)03d.%(ext)s')
    args = [
        sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-color',
        '--no-warnings', '--restrict-filenames', '--no-part',
        '--concurrent-fragments', '4', '--retries', '2', '--socket-timeout', '20',
        '--max-filesize', str(MAX_UPLOAD),
        '--format', f'bestvideo[ext=mp4][filesize<={MAX_UPLOAD}]+bestaudio[ext=m4a]/best[ext=mp4][filesize<={MAX_UPLOAD}]/best[filesize<={MAX_UPLOAD}]/best',
        '--merge-output-format', 'mp4',
        '-o', out_tpl,
    ]
    if cookies_file and Path(cookies_file).is_file():
        args += ['--cookies', str(cookies_file)]
    elif browser == 'firefox':
        args += ['--cookies-from-browser', 'firefox']
    args += [url]
    return args


def _resolve_share_sync(url, max_hops=4):
    current = url
    headers = {
        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
        'Accept': 'text/html,application/xhtml+xml',
    }
    for _ in range(max_hops):
        parsed = urlsplit(current)
        if parsed.hostname not in ALLOWED_HOSTS:
            break
        path = parsed.path + (f'?{parsed.query}' if parsed.query else '')
        conn = http.client.HTTPSConnection(parsed.hostname, timeout=12)
        try:
            conn.request('GET', path, headers=headers)
            resp = conn.getresponse()
            loc = resp.getheader('Location')
            resp.close()
        finally:
            conn.close()
        if not loc or resp.status not in (301, 302, 303, 307, 308):
            break
        nxt = urljoin(current, loc)
        normalized, _ = normalize_post_url(nxt)
        if normalized and '/share/' not in normalized:
            return normalized
        current = nxt
    return url


async def resolve_share_url(url):
    if '/share/' not in url.lower():
        return url
    try:
        return await asyncio.to_thread(_resolve_share_sync, url)
    except Exception:
        return url


async def download(url, directory, cancelled, browser='', cookies_file=None):
    directory = Path(directory)
    if shutil.disk_usage(directory).free < MIN_FREE_START:
        return [], 'Diskda yetarli bo‘sh joy yo‘q.'

    url = await resolve_share_url(url)

    # Reels are single videos: try yt-dlp first (faster & merges audio cleanly),
    # then fallback to gallery-dl. Regular /p/ posts (carousels/photos) use gallery-dl first,
    # then fallback to yt-dlp if gallery-dl returns no media.
    is_reel = '/reel/' in url.lower() or '/tv/' in url.lower()
    use_yt_first = is_reel and shutil.which('ffmpeg') is not None and not str(sys.executable).endswith('shim.py')

    primary = ('yt_dlp', _yt_dlp_args) if use_yt_first else ('gallery_dl', _gallery_dl_args)
    secondary = ('gallery_dl', _gallery_dl_args) if use_yt_first else ('yt_dlp', _yt_dlp_args)

    log = directory / 'download.log'
    rc, reason = await _run_tool(primary[1](url, directory, browser, cookies_file), directory, cancelled, log)
    files = _collect_media(directory)
    if not reason:
        reason = _classify_log(log, rc, files)

    # Fallback engine if primary produced no files and wasn't cancelled/disk-limited/oversized
    should_fallback = (
        not files
        and not cancelled.is_set()
        and not str(sys.executable).endswith('shim.py')
        and '49 MB' not in reason
        and 'Diskda' not in reason
        and 'limiti' not in reason
    )
    if should_fallback:
        fallback_log = directory / 'fallback.log'
        rc2, reason2 = await _run_tool(secondary[1](url, directory, browser, cookies_file), directory, cancelled, fallback_log)
        files2 = _collect_media(directory)
        if files2:
            return files2, '' if rc2 == 0 and not reason2 else (reason2 or _classify_log(fallback_log, rc2, files2))
        if reason2 and not reason:
            reason = reason2

    return files, reason
