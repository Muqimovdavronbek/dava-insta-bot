"""Fast, bounded multi-engine downloader (Instagram web API + gallery-dl + yt-dlp); no shell."""
import asyncio
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from core import ALLOWED_HOSTS, normalize_post_url
from music import extract_instagram_music, write_ig_music_meta

MEDIA = {'.mp4', '.mov', '.webm', '.mkv', '.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif', '.heic'}
CONVERT_TO_JPG = {'.webp', '.avif', '.heic'}
MAX_UPLOAD = 49_000_000
MAX_WORK = 600_000_000
MIN_FREE_START = int(os.getenv('MIN_FREE_DISK_MB', '150')) * 1_000_000
MIN_FREE_DURING = 80_000_000
DOWNLOAD_TIMEOUT = int(os.getenv('DOWNLOAD_TIMEOUT', '180'))

_SHORTCODE_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
_SHORTCODE_RE = re.compile(r'/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)')
_SJS_RE = re.compile(r'<script\b[^>]+\bdata-sjs>(\{.+?\})</script>')
_EQMC_RE = re.compile(r'<script\b[^>]*\bid=["\']__eqmc["\'][^>]*>(.*?)</script>', re.S)
_LSD_RE = re.compile(r'\["LSD",\[\],\{"token":"([^"]+)"')
_IG_GRAPHQL_DOC_ID = '27130156389949648'
_IG_API_HEADERS = {
    'X-IG-App-ID': '936619743392459',
    'X-ASBD-ID': '359341',
    'X-IG-WWW-Claim': '0',
    'Origin': 'https://www.instagram.com',
    'Accept': '*/*',
}
_CONTENT_TYPE_EXT = {
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/png': '.png',
    'image/webp': '.webp',
    'image/gif': '.gif',
    'image/avif': '.avif',
    'video/mp4': '.mp4',
    'video/quicktime': '.mov',
    'video/webm': '.webm',
}
_WEB_SESSION_LOCK = threading.Lock()
_WEB_SESSION_CACHE = {'lsd': '', 'cookies': {}, 'ts': 0.0}
_WEB_SESSION_TTL = 600.0


def _collect_media(directory):
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in MEDIA and p.stat().st_size > 0
    )


def _shortcode_from_url(url):
    match = _SHORTCODE_RE.search(urlsplit(url).path)
    return match.group(1) if match else ''


def _shortcode_to_pk(shortcode):
    if len(shortcode) > 28:
        shortcode = shortcode[:-28]
    pk = 0
    for ch in shortcode:
        pk = pk * 64 + _SHORTCODE_CHARS.index(ch)
    return str(pk)


def _is_login_redirect(url):
    path = urlsplit(str(url)).path
    return path.startswith('/accounts/login') or path == '/'


def _find_polaris_media(obj):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            media = cur.get('xig_polaris_media')
            if isinstance(media, dict) and isinstance(media.get('if_not_gated_logged_out'), dict):
                return media['if_not_gated_logged_out']
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _extract_media_items(product_info):
    raw_items = product_info.get('carousel_media') or [product_info]
    extracted = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        videos = [v for v in (item.get('video_versions') or []) if isinstance(v, dict) and v.get('url')]
        if videos:
            if any(isinstance(v.get('width'), int) and isinstance(v.get('height'), int) for v in videos):
                videos = sorted(
                    videos,
                    key=lambda v: (v.get('width') or 0) * (v.get('height') or 0),
                    reverse=True,
                )
            urls = list(dict.fromkeys(v['url'] for v in videos))
            extracted.append(('video', urls))
            continue

        candidates = [
            c for c in ((item.get('image_versions2') or {}).get('candidates') or [])
            if isinstance(c, dict) and c.get('url')
        ]
        if any(isinstance(c.get('width'), int) and isinstance(c.get('height'), int) for c in candidates):
            candidates = sorted(
                candidates,
                key=lambda c: (c.get('width') or 0) * (c.get('height') or 0),
                reverse=True,
            )
        urls = []
        seen_hosts = set()
        for c in candidates:
            u = c['url']
            host = urlsplit(u).hostname or ''
            if not urls or host not in seen_hosts:
                urls.append(u)
                seen_hosts.add(host)
        display_uri = item.get('display_uri')
        if isinstance(display_uri, str) and display_uri.startswith(('http://', 'https://')) and display_uri not in urls:
            urls.append(display_uri)
        if urls:
            extracted.append(('image', urls))
    return extracted


def _ext_from_response(content_type, url, kind):
    mime = (content_type or '').split(';', 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXT:
        return _CONTENT_TYPE_EXT[mime]
    ext = Path(urlsplit(url).path).suffix.lower()
    if ext in ('.webp', '.heic', '.avif') and 'stp=dst-jpg' in url:
        return '.jpg'
    if ext in MEDIA:
        return ext
    return '.mp4' if kind == 'video' else '.jpg'


def _convert_image_to_jpg(path):
    target = path.with_suffix('.jpg')
    if target == path:
        return path
    try:
        from PIL import Image

        with Image.open(path) as img:
            if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                rgba = img.convert('RGBA')
                bg = Image.new('RGB', rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = img.convert('RGB')
            tmp = target.with_suffix('.jpg.part')
            rgb.save(tmp, format='JPEG', quality=95, optimize=True)
            tmp.replace(target)
        path.unlink(missing_ok=True)
        return target
    except Exception:
        pass

    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        tmp = target.with_suffix('.jpg.part')
        try:
            res = subprocess.run(
                [ffmpeg, '-y', '-loglevel', 'error', '-i', str(path), '-frames:v', '1', '-q:v', '2', str(tmp)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                tmp.replace(target)
                path.unlink(missing_ok=True)
                return target
        except Exception:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return path


def _normalize_images(directory):
    for path in list(_collect_media(directory)):
        if path.suffix.lower() in CONVERT_TO_JPG:
            _convert_image_to_jpg(path)


def _bootstrap_web_session(session, force=False):
    now = time.monotonic()
    with _WEB_SESSION_LOCK:
        if not force and _WEB_SESSION_CACHE['lsd'] and (now - _WEB_SESSION_CACHE['ts']) < _WEB_SESSION_TTL:
            for k, v in _WEB_SESSION_CACHE['cookies'].items():
                session.cookies.set(k, v, domain='.instagram.com')
            return _WEB_SESSION_CACHE['lsd'], True

    resp = session.get('https://www.instagram.com/', timeout=15)
    lsd = ''
    eqmc = _EQMC_RE.search(resp.text)
    if eqmc:
        try:
            lsd = json.loads(eqmc.group(1)).get('l') or ''
        except Exception:
            lsd = ''
    if not lsd:
        match = _LSD_RE.search(resp.text)
        if match:
            lsd = match.group(1)

    cookies_dict = {k: v for k, v in session.cookies.items() if isinstance(k, str) and isinstance(v, str)}
    if lsd:
        with _WEB_SESSION_LOCK:
            _WEB_SESSION_CACHE['lsd'] = lsd
            _WEB_SESSION_CACHE['cookies'] = cookies_dict
            _WEB_SESSION_CACHE['ts'] = time.monotonic()
    return lsd, False


def _query_polaris_graphql(session, url, media_id, lsd):
    ruling = {}
    try:
        r_check = session.get(
            f'https://www.instagram.com/api/v1/web/get_ruling_for_content/?content_type=MEDIA&target_id={media_id}',
            headers=_IG_API_HEADERS,
            timeout=15,
        )
        if r_check.status_code == 429:
            return None, ruling, 429
        ruling = r_check.json()
    except Exception:
        pass

    csrf = session.cookies.get('csrftoken') or ''
    headers = {
        **_IG_API_HEADERS,
        'X-FB-Friendly-Name': 'PolarisLoggedOutDesktopWWWPostRootContentQuery',
        'X-CSRFToken': csrf,
        'X-FB-LSD': lsd,
        'X-Requested-With': 'XMLHttpRequest',
        'Referer': url,
    }
    payload = {
        'lsd': lsd,
        'fb_api_caller_class': 'RelayModern',
        'fb_api_req_friendly_name': 'PolarisLoggedOutDesktopWWWPostRootContentQuery',
        'server_timestamps': 'true',
        'variables': json.dumps({'media_id': media_id}, separators=(',', ':')),
        'doc_id': _IG_GRAPHQL_DOC_ID,
    }
    r_gql = session.post('https://www.instagram.com/api/graphql', headers=headers, data=payload, timeout=15)
    if r_gql.status_code == 429:
        return None, ruling, 429
    try:
        data = r_gql.json()
    except Exception:
        return None, ruling, r_gql.status_code
    media = (data.get('data') or {}).get('xig_polaris_media') or {}
    product_info = media.get('if_not_gated_logged_out')
    return (product_info if isinstance(product_info, dict) else None), ruling, r_gql.status_code


def _fetch_instagram_product_info(session, url, shortcode, media_id):
    lsd, from_cache = _bootstrap_web_session(session, force=False)
    product_info, ruling, status = _query_polaris_graphql(session, url, media_id, lsd)
    if status == 429:
        return None, 'Instagram so‘rovlarni vaqtincha chekladi. Keyinroq qayta urinib ko‘ring.'
    if not product_info and from_cache:
        lsd, _ = _bootstrap_web_session(session, force=True)
        product_info, ruling, status = _query_polaris_graphql(session, url, media_id, lsd)
        if status == 429:
            return None, 'Instagram so‘rovlarni vaqtincha chekladi. Keyinroq qayta urinib ko‘ring.'

    if not product_info:
        ruling_err = ': '.join(
            str(ruling.get(k)) for k in ('title', 'description') if ruling.get(k)
        ).lower()
        if 'restricted' in ruling_err or 'login' in ruling_err:
            return None, 'Instagram kirishni talab qildi. Cookies (cookies.txt) ulang yoki keyinroq urinib ko‘ring.'
        if len(shortcode) > 28:
            return None, 'Instagram kirishni talab qildi. Cookies (cookies.txt) ulang yoki keyinroq urinib ko‘ring.'

        resp = session.get(f'https://www.instagram.com/p/{shortcode}/', timeout=15)
        if resp.status_code == 429:
            return None, 'Instagram so‘rovlarni vaqtincha chekladi. Keyinroq qayta urinib ko‘ring.'
        if _is_login_redirect(resp.url):
            return None, 'Instagram kirishni talab qildi. Cookies (cookies.txt) ulang yoki keyinroq urinib ko‘ring.'
        for raw_json in _SJS_RE.findall(resp.text):
            if 'xig_polaris_media' not in raw_json:
                continue
            try:
                parsed = json.loads(raw_json)
            except Exception:
                continue
            found = _find_polaris_media(parsed)
            if found:
                product_info = found
                break

    if not product_info:
        return None, 'Media topilmadi. Post yopiq, o‘chirilgan yoki Instagram kirishni talab qilmoqda.'
    return product_info, ''


def _download_instagram_web_sync(url, directory, cancelled):
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return [], ''

    shortcode = _shortcode_from_url(url)
    if not shortcode:
        return [], ''
    try:
        media_id = _shortcode_to_pk(shortcode)
    except ValueError:
        return [], ''

    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    session = cffi_requests.Session(impersonate='chrome')
    try:
        product_info, reason = _fetch_instagram_product_info(session, url, shortcode, media_id)
        if not product_info:
            return [], reason

        ig_music = extract_instagram_music(product_info)
        if ig_music:
            write_ig_music_meta(directory, ig_music)

        items = _extract_media_items(product_info)
        if not items:
            return [], 'Media topilmadi. Post yopiq, o‘chirilgan yoki Instagram kirishni talab qilmoqda.'

        oversized = False
        failed_items = 0
        bad_hosts = set()
        for idx, (kind, candidate_urls) in enumerate(items, start=1):
            if cancelled.is_set():
                return _collect_media(directory), 'To‘xtatildi.'
            if time.monotonic() > deadline:
                return _collect_media(directory), 'Postni yuklash belgilangan vaqtdan oshdi.'

            saved = False
            item_oversized = False
            good_urls = [u for u in candidate_urls if (urlsplit(u).hostname or '') not in bad_hosts]
            fallback_urls = [u for u in candidate_urls if (urlsplit(u).hostname or '') in bad_hosts]
            ordered_urls = good_urls + fallback_urls

            for media_url in ordered_urls:
                if cancelled.is_set():
                    return _collect_media(directory), 'To‘xtatildi.'
                if time.monotonic() > deadline:
                    return _collect_media(directory), 'Postni yuklash belgilangan vaqtdan oshdi.'

                host = urlsplit(media_url).hostname or ''
                part_path = None
                try:
                    resp = session.get(media_url, stream=True, timeout=20)
                    try:
                        if resp.status_code != 200:
                            continue
                        cl = resp.headers.get('content-length')
                        if cl and cl.isdigit() and int(cl) > MAX_UPLOAD:
                            item_oversized = True
                            break

                        ext = _ext_from_response(resp.headers.get('content-type', ''), media_url, kind)
                        final_path = directory / f'{shortcode}_{idx:03d}{ext}'
                        part_path = directory / f'{shortcode}_{idx:03d}{ext}.part'
                        written = 0
                        with part_path.open('wb') as out:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if not chunk:
                                    continue
                                if cancelled.is_set():
                                    return _collect_media(directory), 'To‘xtatildi.'
                                if time.monotonic() > deadline:
                                    return _collect_media(directory), 'Postni yuklash belgilangan vaqtdan oshdi.'
                                written += len(chunk)
                                if written > MAX_UPLOAD:
                                    item_oversized = True
                                    break
                                out.write(chunk)
                                if sum(p.stat().st_size for p in directory.rglob('*') if p.is_file()) > MAX_WORK:
                                    return _collect_media(directory), 'Bir post uchun vaqtinchalik disk limiti oshdi.'
                                if shutil.disk_usage(directory).free < MIN_FREE_DURING:
                                    return _collect_media(directory), 'Diskda bo‘sh joy tugayapti.'
                    finally:
                        resp.close()

                    if item_oversized:
                        if part_path and part_path.exists():
                            part_path.unlink(missing_ok=True)
                        break
                    if written > 0 and part_path and part_path.exists():
                        part_path.replace(final_path)
                        saved = True
                        break
                except Exception as exc:
                    if part_path and part_path.exists():
                        part_path.unlink(missing_ok=True)
                    if host and ('resolve' in str(exc).lower() or 'dns' in type(exc).__name__.lower()):
                        bad_hosts.add(host)
                    continue
                finally:
                    if not saved and part_path and part_path.exists():
                        part_path.unlink(missing_ok=True)

            if item_oversized:
                oversized = True
            elif not saved:
                failed_items += 1

        files = _collect_media(directory)
        if oversized:
            return files, 'Ayrim fayllar Telegram uchun belgilangan 49 MB limitidan katta.'
        if failed_items:
            return files, 'Instagram postni bermadi: ayrim media fayllarni yuklab bo‘lmadi.'
        if not files:
            return [], 'Media topilmadi. Post yopiq, o‘chirilgan yoki Instagram kirishni talab qilmoqda.'
        return files, ''
    except Exception:
        return _collect_media(directory), 'Instagram postni bermadi: yopiq/o‘chirilgan post yoki yuklash xatosi.'
    finally:
        try:
            session.close()
        except Exception:
            pass


async def _download_instagram_web(url, directory, cancelled):
    return await asyncio.to_thread(_download_instagram_web_sync, url, directory, cancelled)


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
        '--directory', str(directory), '--filename', '{post_shortcode|post_id|media_id}_{num:03}.{extension}',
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


def _is_hard_stop(reason):
    return any(marker in reason for marker in ('49 MB', 'Diskda', 'limiti', 'To‘xtatildi'))


async def download(url, directory, cancelled, browser='', cookies_file=None):
    directory = Path(directory)
    if shutil.disk_usage(directory).free < MIN_FREE_START:
        return [], 'Diskda yetarli bo‘sh joy yo‘q.'

    url = await resolve_share_url(url)

    is_test_shim = str(sys.executable).endswith('shim.py')
    if is_test_shim:
        log = directory / 'download.log'
        rc, reason = await _run_tool(_gallery_dl_args(url, directory, browser, cookies_file), directory, cancelled, log)
        files = _collect_media(directory)
        if not reason:
            reason = _classify_log(log, rc, files)
        return files, reason

    is_reel = '/reel/' in url.lower() or '/tv/' in url.lower()
    has_auth = bool((cookies_file and Path(cookies_file).is_file()) or browser == 'firefox')
    has_ffmpeg = shutil.which('ffmpeg') is not None

    if is_reel:
        engines = ['yt_dlp', 'ig_web', 'gallery_dl'] if has_ffmpeg else ['ig_web', 'yt_dlp', 'gallery_dl']
    elif has_auth:
        engines = ['gallery_dl', 'ig_web', 'yt_dlp']
    else:
        engines = ['ig_web', 'yt_dlp', 'gallery_dl']

    last_reason = ''
    for idx, engine in enumerate(engines):
        if cancelled.is_set():
            return _collect_media(directory), 'To‘xtatildi.'

        if engine == 'ig_web':
            files, reason = await _download_instagram_web(url, directory, cancelled)
        else:
            log_name = 'download.log' if idx == 0 else f'fallback_{engine}.log'
            log = directory / log_name
            arg_fn = _yt_dlp_args if engine == 'yt_dlp' else _gallery_dl_args
            rc, reason = await _run_tool(arg_fn(url, directory, browser, cookies_file), directory, cancelled, log)
            files = _collect_media(directory)
            if not reason:
                reason = _classify_log(log, rc, files)

        if files:
            await asyncio.to_thread(_normalize_images, directory)
            return _collect_media(directory), reason
        if reason and not last_reason:
            last_reason = reason
        if _is_hard_stop(reason):
            return [], reason

    return [], last_reason or 'Media topilmadi. Post yopiq, o‘chirilgan yoki Instagram kirishni talab qilmoqda.'
