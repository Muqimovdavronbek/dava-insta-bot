"""Instagram-only input parsing; never interprets uploaded text as commands."""
import re
from urllib.parse import urlsplit

MAX_INPUT = 1024 * 1024
MAX_LINKS = 1000
ALLOWED_HOSTS = ('instagram.com', 'www.instagram.com', 'm.instagram.com')
PATTERN = re.compile(r'(?<![\w./])(?:https?://)?(?:www\.|m\.)?instagram\.com/[^\s<>"\\\x00-\x1f]+', re.I)
POST = re.compile(r'^(?:/[A-Za-z0-9._]+)?/(p|reel|reels|tv)/([A-Za-z0-9_-]+)/?$')
SHARE = re.compile(r'^/share/(?:(p|reel|reels|tv|video)/)?([A-Za-z0-9_-]+)/?$')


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
