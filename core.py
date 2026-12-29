"""Instagram and YouTube input parsing; never interprets uploaded text as commands."""
import re
from urllib.parse import parse_qs, urlsplit

MAX_INPUT = 1024 * 1024
MAX_LINKS = 1000
ALLOWED_HOSTS = ('instagram.com', 'www.instagram.com', 'm.instagram.com')
YOUTUBE_HOSTS = (
    'youtube.com',
    'www.youtube.com',
    'm.youtube.com',
    'music.youtube.com',
    'youtu.be',
    'www.youtu.be',
)
PATTERN = re.compile(r'(?<![\w./])(?:https?://)?(?:www\.|m\.)?instagram\.com/[^\s<>"\\\x00-\x1f]+', re.I)
YOUTUBE_PATTERN = re.compile(
    r'(?<![\w./])(?:https?://)?(?:(?:www\.|m\.|music\.)?youtube\.com|youtu\.be)/[^\s<>"\\\x00-\x1f]+',
    re.I,
)
URL_LIKE_PATTERN = re.compile(r'(?:https?://|\bwww\.)\S+', re.I)
POST = re.compile(r'^(?:/[A-Za-z0-9._]+)?/(p|reel|reels|tv)/([A-Za-z0-9_-]+)/?$')
SHARE = re.compile(r'^/share/(?:(p|reel|reels|tv|video)/)?([A-Za-z0-9_-]+)/?$')
YT_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


def normalize_post_url(raw):
    """Normalize a single Instagram post/reel/share URL, or return (None, None)."""
    raw = raw.strip().rstrip(".,;!)]}’'")
    if not raw.lower().startswith(('http://', 'https://')):
        raw = 'https://' + raw
    parsed = urlsplit(raw)
    if parsed.hostname not in ALLOWED_HOSTS:
        return None, None
    share = SHARE.fullmatch(parsed.path)
    if share:
        subkind, code = share.groups()
        if subkind:
            return f'https://www.instagram.com/share/{subkind}/{code}', f'share:{code}'
        return f'https://www.instagram.com/share/{code}', f'share:{code}'
    post = POST.fullmatch(parsed.path)
    if post:
        kind, code = post.groups()
        kind = 'reel' if kind == 'reels' else kind
        return f'https://www.instagram.com/{kind}/{code}/', code
    return None, None


def normalize_youtube_url(raw):
    """Normalize a single YouTube video/shorts URL, or return (None, None)."""
    raw = raw.strip().rstrip(".,;!)]}’'")
    if not raw.lower().startswith(('http://', 'https://')):
        raw = 'https://' + raw
    parsed = urlsplit(raw)
    host = (parsed.hostname or '').lower()
    if host not in YOUTUBE_HOSTS:
        return None, None

    parts = [p for p in parsed.path.split('/') if p]
    video_id = ''
    is_shorts = False
    if host in ('youtu.be', 'www.youtu.be'):
        if parts and YT_ID_RE.fullmatch(parts[0]):
            video_id = parts[0]
    else:
        if parts and parts[0] == 'watch':
            vals = parse_qs(parsed.query).get('v') or []
            if vals and YT_ID_RE.fullmatch(vals[0]):
                video_id = vals[0]
        elif len(parts) >= 2 and parts[0] in ('shorts', 'embed', 'live', 'v'):
            if YT_ID_RE.fullmatch(parts[1]):
                video_id = parts[1]
                is_shorts = parts[0] == 'shorts'

    if not video_id:
        return None, None
    if is_shorts:
        return f'https://www.youtube.com/shorts/{video_id}', video_id
    return f'https://www.youtube.com/watch?v={video_id}', video_id


def parse_youtube_links(text):
    links, seen = [], set()
    for match in YOUTUBE_PATTERN.finditer(text):
        normalized, vid = normalize_youtube_url(match.group())
        if normalized and vid not in seen:
            seen.add(vid)
            links.append(normalized)
    return links


def looks_like_url(text):
    cleaned = (text or '').strip()
    if not cleaned:
        return False
    return bool(URL_LIKE_PATTERN.search(cleaned) or PATTERN.search(cleaned) or YOUTUBE_PATTERN.search(cleaned))


def parse_links(text):
    links, seen, ignored = [], set(), 0
    for match in PATTERN.finditer(text):
        normalized, dedupe_key = normalize_post_url(match.group())
        if not normalized:
            ignored += 1
            continue
        # A shortcode refers to the same media across p/reel/tv URL forms.
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            links.append(normalized)
    if len(links) > MAX_LINKS:
        raise ValueError(f'Bir faylda ko‘pi bilan {MAX_LINKS} ta post bo‘lsin. Ro‘yxatni bo‘lib yuboring.')
    return links, ignored


def decode_text(raw):
    if len(raw) > MAX_INPUT:
        raise ValueError('TXT fayl 1 MB dan kichik bo‘lishi kerak.')
    try:
        return raw.decode('utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
    except UnicodeError:
        raise ValueError('TXT faylni UTF-8 formatida saqlang.') from None
