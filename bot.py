#!/usr/bin/env python3
"""Dava Insta Bot: private Telegram inbox for fast, ordered Instagram TXT batches."""
import asyncio
import base64
from collections import deque
from contextlib import ExitStack
import fcntl
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo, Update
from telegram.error import RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from core import MAX_INPUT, decode_text, looks_like_url, parse_links, parse_youtube_links
from downloader import MAX_UPLOAD, download
from music import (
    download_cover_thumb,
    download_music_mp3,
    extract_full_audio_mp3,
    format_duration_short,
    format_track_label,
    identify_music,
    read_ig_music_meta,
    search_music_variants,
)
from store import Store
from youtube import (
    download_youtube_format,
    fetch_youtube_info,
    format_duration as yt_format_duration,
    format_size,
    quality_label,
)

IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.avif'}
MAX_PHOTO_UPLOAD = 10_000_000
MAX_DIRECT_DOWNLOAD = 20_000_000
AUTO_MUSIC_BATCH_LIMIT = 5
DOWNLOADS_PAGE_SIZE = 10
MUSIC_MODE_LABELS = {
    'auto': 'avto (5 tagacha postda MP3 bilan, ko‘pida tugma bilan)',
    'all': 'hammasida avtomatik MP3',
    'button': 'faqat nom + yuklash tugmasi',
    'off': 'o‘chirilgan',
}

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv('DATA_DIR', str(ROOT / 'data')))
HELP = (
    'Dava Insta Bot 📥⚡🎬🎵\n\n'
    '📸 Instagram post/Reels linki yoki .txt fayl yuboring.\n'
    '🎬 YouTube link yuboring — barcha HD/SD sifatlar (144p–4K + MP3) hajmi bilan chiqadi.\n'
    '🎵 Musiqa topish:\n'
    '  • Qo‘shiq nomini shunchaki yozing — variantlar ro‘yxati chiqadi\n'
    '  • Audio, ovozli xabar yoki video yuboring — Shazam orqali topib, MP3 va variantlarini chiqaradi\n\n'
    '/downloads — barcha yuklanmalar tarixi va faol yuklashlar\n'
    '/music — musiqa topish rejimi yoki qidiruv (/music Nom)\n'
    '/status — navbat va yuklanmalar holati\n'
    '/cancel — barcha joriy va kutilayotgan ishlarni to‘xtatish\n'
    '/retry — oldingi xatoli Instagram postlarni qayta urinish\n'
    '/cookies — Instagram cookies holatini ko‘rish (yoki cookies.txt yuborish)\n'
    '/help — yordam'
)


def digest_file(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


async def _handle_health_client(reader, writer):
    try:
        await asyncio.wait_for(reader.read(1024), timeout=5.0)
        body = b'OK\n'
        response = (
            b'HTTP/1.1 200 OK\r\n'
            b'Content-Type: text/plain; charset=utf-8\r\n'
            + f'Content-Length: {len(body)}\r\n'.encode('ascii')
            + b'Connection: close\r\n\r\n'
            + body
        )
        writer.write(response)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def start_health_server(port, host='0.0.0.0'):
    return await asyncio.start_server(_handle_health_client, host=host, port=port)


def load_runtime_config(data_dir):
    env_token = os.getenv('BOT_TOKEN', '').strip()
    config_path = data_dir / 'config.json'
    if env_token:
        owner_raw = os.getenv('OWNER_ID', '').strip()
        owner_id = int(owner_raw) if owner_raw.isdigit() else None
        prefetch = max(1, min(5, int(os.getenv('PREFETCH_CONCURRENCY', '3'))))
        send_interval = max(0.05, float(os.getenv('SEND_INTERVAL', '0.35')))
        return {
            'token': env_token,
            'pair_code': os.getenv('PAIR_CODE', secrets.token_hex(8)),
            'owner_id': owner_id,
            'browser': os.getenv('INSTAGRAM_BROWSER', '').strip(),
            'prefetch': prefetch,
            'send_interval': send_interval,
        }
    if not config_path.exists():
        raise SystemExit('BOT_TOKEN muhit o‘zgaruvchisini kiriting yoki bash install.sh buyrug‘ini ishlating.')
    cfg = json.loads(config_path.read_text())
    cfg.setdefault('prefetch', max(1, min(5, int(os.getenv('PREFETCH_CONCURRENCY', '3')))))
    cfg.setdefault('send_interval', max(0.05, float(os.getenv('SEND_INTERVAL', '0.35'))))
    return cfg


def sync_env_cookies(data_dir):
    b64 = os.getenv('INSTAGRAM_COOKIES_B64', '').strip()
    if not b64:
        return
    target = data_dir / 'cookies.txt'
    raw = base64.b64decode(b64)
    target.write_bytes(raw)
    target.chmod(0o600)


class InstaBot:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.cancelled = asyncio.Event()
        self.stop = asyncio.Event()
        self.task = None
        self.active = None
        self.health_server = None
        self.send_lock = asyncio.Lock()
        self.last_send = 0.0
        self.wake = asyncio.Event()
        self.prefetch_limit = max(1, min(5, int(config.get('prefetch', 3))))
        self.send_interval = max(0.0, float(config.get('send_interval', 0.35)))
        self._music_inflight = set()
        self._yt_inflight = set()

    def work_root(self):
        env_work = os.getenv('WORK_DIR', '').strip()
        return Path(env_work) if env_work else (DATA / 'work')

    def cookies_path(self):
        p = DATA / 'cookies.txt'
        return p if p.is_file() and p.stat().st_size > 0 else None

    async def send(self, action):
        async with self.send_lock:
            loop = asyncio.get_running_loop()
            wait = self.send_interval - (loop.time() - self.last_send)
            if wait > 0:
                await asyncio.sleep(wait)
            for attempt in range(4):
                try:
                    self.last_send = loop.time()
                    return await action()
                except RetryAfter as exc:
                    if attempt == 3:
                        raise
                    delay = exc.retry_after
                    await asyncio.sleep((delay.total_seconds() if hasattr(delay, 'total_seconds') else delay) + 1)

    async def message(self, app, chat, text):
        return await self.send(lambda: app.bot.send_message(chat_id=chat, text=text))

    def authorized(self, update):
        return bool(
            update.effective_user
            and update.effective_chat
            and update.effective_chat.type == 'private'
            and update.effective_user.id == self.store.owner
        )

    async def start(self, update, context):
        if not update.effective_chat or update.effective_chat.type != 'private':
            return
        if self.store.owner is None:
            code = context.args[0] if context.args else ''
            if not secrets.compare_digest(code, self.config.get('pair_code', '')):
                await self.message(
                    context.application,
                    update.effective_chat.id,
                    'Bu shaxsiy bot. Terminalda ko‘rsatilgan /start KOD buyrug‘ini yuboring.',
                )
                return
            self.store.claim(update.effective_user.id)
        if self.authorized(update):
            await self.message(context.application, update.effective_chat.id, HELP)

    async def help(self, update, context):
        if self.authorized(update):
            await self.message(context.application, update.effective_chat.id, HELP)

    async def cookies_cmd(self, update, context):
        if not self.authorized(update):
            return
        cpath = self.cookies_path()
        if cpath:
            size_kb = cpath.stat().st_size / 1024
            text = (
                f'🍪 Instagram cookies ulangan ({size_kb:.1f} KB).\n'
                'Yangilash uchun yangi cookies.txt faylini botga yuboring.'
            )
        else:
            text = (
                '🍪 Instagram cookies hali ulanmagan (faqat ommaviy postlar yuklanadi).\n'
                'Agar Instagram login so‘rasa, brauzerdan eksport qilingan cookies.txt faylini shu botga yuboring.'
            )
        await self.message(context.application, update.effective_chat.id, text)

    async def status(self, update, context):
        if self.authorized(update):
            counts = self.store.counts()
            lines = ['📊 Umumiy tarix va navbat:']
            for state, label in [
                ('pending', 'Kutmoqda'),
                ('running', 'Yuklanmoqda'),
                ('success', 'Tayyor'),
                ('partial', 'Qisman'),
                ('failed', 'Xato'),
                ('cancelled', 'To‘xtatilgan'),
            ]:
                lines.append(f'{label}: {counts.get(state, 0)}')
            lines.append(f'⚡ Parallel yuklash: {self.prefetch_limit}x')
            lines.append(f"🎵 Musiqa: {MUSIC_MODE_LABELS.get(self.store.music_mode, self.store.music_mode)}")
            lines.append(f"🍪 Cookies: {'ulangan' if self.cookies_path() else 'yo‘q'}")
            active_dls = self.store.active_downloads()
            if active_dls:
                lines.append(f'\n⏳ Hozir yuklanmoqda ({len(active_dls)} ta):')
                for item in active_dls[:5]:
                    q = f" [{item['quality']}]" if item.get('quality') else ''
                    lines.append(f"• {item['title'][:50]}{q}")
            _, total_dls = self.store.list_downloads(limit=1, offset=0)
            lines.append(f'📋 Jami yuklanmalar: {total_dls} ta (/downloads)')
            if self.active:
                lines.append('\nJoriy Instagram post: ' + self.active['url'])
            markup = InlineKeyboardMarkup([[InlineKeyboardButton('📋 Barcha yuklanmalar', callback_data='dl_page:0')]])
            await self.send(
                lambda: context.application.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text='\n'.join(lines),
                    reply_markup=markup,
                )
            )

    def _render_downloads_page(self, offset=0):
        offset = max(0, int(offset))
        rows, total = self.store.list_downloads(limit=DOWNLOADS_PAGE_SIZE, offset=offset)
        active = self.store.active_downloads()
        lines = [f'📋 Barcha yuklanmalar (jami: {total} ta)']
        if active:
            lines.append(f'\n⏳ Faol yuklanmalar ({len(active)} ta):')
            for item in active[:5]:
                q = f" • {item['quality']}" if item.get('quality') else ''
                lines.append(f"• {item['title'][:50]}{q}")

        if not rows:
            lines.append('\nHozircha yuklanmalar tarixi bo‘sh.')
        else:
            lines.append('')
            kind_icons = {'youtube': '🎬', 'instagram': '📸', 'music': '🎵'}
            state_icons = {'success': '✅', 'downloading': '⏳', 'failed': '❌', 'partial': '⚠️'}
            for idx, row in enumerate(rows, start=offset + 1):
                k_icon = kind_icons.get(row.get('kind'), '📥')
                s_icon = state_icons.get(row.get('state'), '•')
                title = (row.get('title') or row.get('url') or 'Media')[:48]
                meta = []
                if row.get('quality'):
                    meta.append(row['quality'])
                sz = format_size(row.get('size_bytes'))
                if sz:
                    meta.append(sz)
                meta_str = f" ({' • '.join(meta)})" if meta else ''
                lines.append(f'{idx}. {s_icon} {k_icon} {title}{meta_str}')

        nav = []
        if offset > 0:
            prev_off = max(0, offset - DOWNLOADS_PAGE_SIZE)
            nav.append(InlineKeyboardButton('⬅️ Oldingi', callback_data=f'dl_page:{prev_off}'))
        nav.append(InlineKeyboardButton('🔄 Yangilash', callback_data=f'dl_page:{offset}'))
        if offset + DOWNLOADS_PAGE_SIZE < total:
            next_off = offset + DOWNLOADS_PAGE_SIZE
            nav.append(InlineKeyboardButton('Keyingi ➡️', callback_data=f'dl_page:{next_off}'))
        markup = InlineKeyboardMarkup([nav]) if nav else None
        return '\n'.join(lines), markup

    async def downloads_cmd(self, update, context):
        if not self.authorized(update):
            return
        text, markup = self._render_downloads_page(offset=0)
        await self.send(
            lambda: context.application.bot.send_message(
                chat_id=update.effective_chat.id,
                text=text,
                reply_markup=markup,
            )
        )

    async def downloads_callback(self, update, context):
        query = update.callback_query
        if not query or not self.authorized(update):
            if query:
                try:
                    await query.answer()
                except TelegramError:
                    pass
            return
        try:
            offset = int((query.data or '').split(':', 1)[1])
        except (IndexError, ValueError):
            offset = 0
        text, markup = self._render_downloads_page(offset=offset)
        await query.answer()
        try:
            await self.send(lambda: query.edit_message_text(text=text, reply_markup=markup))
        except TelegramError:
            pass

    async def music_cmd(self, update, context):
        if not self.authorized(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        if not args:
            mode = self.store.music_mode
            text = (
                f'🎵 Musiqa topish rejimi: {mode} ({MUSIC_MODE_LABELS.get(mode, mode)})\n\n'
                'Rejimni o‘zgartirish:\n'
                '/music auto — 5 tagacha postda MP3 ham yuboradi, ko‘pida tugma chiqaradi (tavsiya)\n'
                '/music all — hamma postlarda avtomatik MP3 yuboradi\n'
                '/music button — faqat nomini yozib, yuklash tugmasini chiqaradi\n'
                '/music off — musiqa topishni o‘chiradi\n\n'
                'Qo‘shiq qidirish: shunchaki nomini yozing yoki /music Artist - Nomi\n'
                'Yoki istalgan audio / ovozli xabar / videoni botga yuboring.'
            )
            await self.message(context.application, chat_id, text)
            return

        first = args[0].strip().lower()
        if len(args) == 1 and first in MUSIC_MODE_LABELS:
            self.store.set_music_mode(first)
            await self.message(
                context.application,
                chat_id,
                f'🎵 Musiqa rejimi o‘zgartirildi: {first} ({MUSIC_MODE_LABELS[first]}).',
            )
            return

        query = ' '.join(args).strip()
        await self.search_and_show_variants(context.application, chat_id, query)

    def _build_variants_message(self, header, variants_with_ids, shazam_url=''):
        lines = [header, '']
        num_buttons = []
        for idx, (track_id, item) in enumerate(variants_with_ids, start=1):
            raw_title = (item.get('title') or '').strip()
            raw_artist = (item.get('artist') or '').strip()
            if raw_title and (
                ' - ' in raw_title
                or ' — ' in raw_title
                or (raw_artist and raw_artist.lower() in raw_title.lower())
            ):
                label = raw_title
            else:
                label = format_track_label(item)
            dur = format_duration_short(item.get('duration'))
            dur_str = f' • {dur}' if dur else ''
            lines.append(f'{idx}. {label[:65]}{dur_str}')
            num_buttons.append(InlineKeyboardButton(str(idx), callback_data=f'music_dl:{track_id}'))

        rows = [num_buttons[i:i + 4] for i in range(0, len(num_buttons), 4)]
        if shazam_url and shazam_url.startswith(('http://', 'https://')):
            rows.append([InlineKeyboardButton('🔗 Shazam', url=shazam_url)])
        return '\n'.join(lines), InlineKeyboardMarkup(rows)

    async def search_and_show_variants(self, app, chat_id, query, header_prefix='', shazam_url='', status_msg=None):
        if status_msg is None:
            status_msg = await self.message(app, chat_id, f'🔎 Musiqa variantlari qidirilmoqda: {query}...')
        variants = await search_music_variants(query, limit=8)
        if not variants:
            try:
                await self.send(lambda: status_msg.edit_text(f'❌ "{query}" bo‘yicha musiqa variantlari topilmadi.'))
            except TelegramError:
                await self.message(app, chat_id, f'❌ "{query}" bo‘yicha musiqa variantlari topilmadi.')
            return False

        saved = [(self.store.save_track(None, v), v) for v in variants]
        header = header_prefix or f'🎵 "{query}" — variantlarni tanlang ({len(saved)} ta):'
        text, markup = self._build_variants_message(header, saved, shazam_url=shazam_url)
        try:
            await self.send(lambda: status_msg.edit_text(text=text, reply_markup=markup))
        except TelegramError:
            await self.send(lambda: app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup))
        return True

    def _build_youtube_card(self, item_id, info):
        title = info.get('title') or 'YouTube Video'
        channel = info.get('channel') or ''
        dur = yt_format_duration(info.get('duration'))
        formats = info.get('formats') or []

        lines = [f'🎬 {title}']
        meta = []
        if channel:
            meta.append(f'👤 {channel}')
        if dur:
            meta.append(f'⏱ {dur}')
        if meta:
            lines.append(' • '.join(meta))

        video_fmts = [f for f in formats if f.get('key') != 'audio']
        audio_fmts = [f for f in formats if f.get('key') == 'audio']

        lines.append('\n📺 Mavjud yuklash sifatlari (HD darajalari):')
        for f in video_fmts:
            sz = format_size(f.get('size_bytes'))
            warn = ' ⚠️ >50 MB' if not f.get('fits_telegram', True) else ''
            sz_part = f' • ~{sz}' if sz else ''
            lines.append(f"• {f['label']}{sz_part}{warn}")
        if audio_fmts:
            sz = format_size(audio_fmts[0].get('size_bytes'))
            sz_part = f' • ~{sz}' if sz else ''
            lines.append(f'• 🎵 MP3 Audio (192k){sz_part}')
        lines.append('\nYuklash uchun kerakli sifatni tanlang:')

        btn_rows = []
        vid_buttons = []
        for f in video_fmts:
            sz = format_size(f.get('size_bytes'))
            prefix = '⚠️ ' if not f.get('fits_telegram', True) else '🎬 '
            btn_text = f"{prefix}{f['label']}" + (f' ({sz})' if sz else '')
            vid_buttons.append(InlineKeyboardButton(btn_text[:48], callback_data=f"yt_dl:{item_id}:{f['key']}"))
        for i in range(0, len(vid_buttons), 2):
            btn_rows.append(vid_buttons[i:i + 2])

        bottom = []
        if audio_fmts:
            sz = format_size(audio_fmts[0].get('size_bytes'))
            audio_text = '🎵 MP3 Audio' + (f' ({sz})' if sz else '')
            bottom.append(InlineKeyboardButton(audio_text, callback_data=f'yt_dl:{item_id}:audio'))
        btn_rows.append(bottom) if bottom else None
        return '\n'.join(lines), InlineKeyboardMarkup(btn_rows)

    async def handle_youtube_link(self, app, chat_id, url):
        status_msg = await self.message(app, chat_id, '🔎 YouTube video va HD sifatlari tekshirilmoqda...')
        info, err = await fetch_youtube_info(url)
        if not info:
            try:
                await self.send(lambda: status_msg.edit_text(f'❌ {err}'))
            except TelegramError:
                await self.message(app, chat_id, f'❌ {err}')
            return
        item_id = self.store.save_yt_item(info)
        text, markup = self._build_youtube_card(item_id, info)
        try:
            await self.send(lambda: status_msg.edit_text(text=text, reply_markup=markup))
        except TelegramError:
            await self.send(lambda: app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup))

    async def youtube_callback(self, update, context):
        query = update.callback_query
        if not query or not self.authorized(update):
            if query:
                try:
                    await query.answer()
                except TelegramError:
                    pass
            return
        parts = (query.data or '').split(':')
        if len(parts) != 3:
            await query.answer('Noto‘g‘ri so‘rov.', show_alert=True)
            return
        try:
            item_id = int(parts[1])
        except ValueError:
            await query.answer('Noto‘g‘ri so‘rov.', show_alert=True)
            return
        quality_key = parts[2]
        item = self.store.get_yt_item(item_id)
        if not item:
            await query.answer('Video ma’lumoti topilmadi, linkni qayta yuboring.', show_alert=True)
            return

        inflight_key = (item_id, quality_key)
        if inflight_key in self._yt_inflight:
            await query.answer('Bu sifat allaqachon yuklanmoqda...')
            return

        q_label = 'MP3 Audio' if quality_key == 'audio' else quality_label(int(quality_key))
        self._yt_inflight.add(inflight_key)
        chat_id = update.effective_chat.id
        title = item.get('title') or 'YouTube Video'
        url = item.get('url') or ''
        dl_id = self.store.log_download('youtube', title, url=url, quality=q_label, state='downloading')
        work_dir = self.work_root() / f'yt_{item_id}_{quality_key}_{dl_id}'
        status_msg = None
        try:
            await query.answer(f'⏳ {q_label} yuklanmoqda...')
            status_msg = await self.message(
                context.application,
                chat_id,
                f'⏳ Yuklanmoqda: {title[:70]}\n📺 Sifat: {q_label}\n📊 0%',
            )

            loop = asyncio.get_running_loop()
            last_edit = [0.0]

            async def on_progress(pct):
                now = loop.time()
                if now - last_edit[0] < 2.5 and pct < 99.5:
                    return
                last_edit[0] = now
                bar_filled = min(10, int(pct // 10))
                bar = '█' * bar_filled + '░' * (10 - bar_filled)
                try:
                    await self.send(
                        lambda: status_msg.edit_text(
                            f'⏳ Yuklanmoqda: {title[:70]}\n📺 Sifat: {q_label}\n📊 [{bar}] {pct:.0f}%'
                        )
                    )
                except TelegramError:
                    pass

            file_path, err = await download_youtube_format(
                url,
                quality_key,
                work_dir,
                title=title,
                on_progress=on_progress,
            )
            if not file_path or not file_path.is_file():
                self.store.update_download(dl_id, 'failed', note=err or 'Yuklab bo‘lmadi')
                try:
                    await self.send(lambda: status_msg.edit_text(f'❌ {err or "Yuklab bo‘lmadi."}'))
                except TelegramError:
                    await self.message(context.application, chat_id, f'❌ {err or "Yuklab bo‘lmadi."}')
                return

            file_size = file_path.stat().st_size
            try:
                await self.send(
                    lambda: status_msg.edit_text(
                        f'⬆️ Telegramga yuborilmoqda: {title[:70]}\n📺 Sifat: {q_label} • {format_size(file_size)}'
                    )
                )
            except TelegramError:
                pass

            thumb_path = await download_cover_thumb(item.get('thumbnail') or '', work_dir)
            if quality_key == 'audio':
                async def upload_yt_audio():
                    with ExitStack() as stack:
                        stream = stack.enter_context(file_path.open('rb'))
                        kwargs = {
                            'chat_id': chat_id,
                            'audio': stream,
                            'filename': file_path.name,
                            'title': title[:64],
                            'caption': f'🎵 {title}\n📺 YouTube • {q_label} • {format_size(file_size)}\n{url}',
                            'connect_timeout': 30,
                            'write_timeout': 180,
                            'read_timeout': 180,
                        }
                        if item.get('channel'):
                            kwargs['performer'] = item['channel'][:64]
                        if item.get('duration'):
                            kwargs['duration'] = int(item['duration'])
                        if thumb_path and thumb_path.is_file():
                            kwargs['thumbnail'] = stack.enter_context(thumb_path.open('rb'))
                        return await context.application.bot.send_audio(**kwargs)

                await self.send(upload_yt_audio)
            else:
                caption = f'🎬 {title}\n📺 Sifat: {q_label} • {format_size(file_size)}\n{url}'
                sent_video = False
                if hasattr(context.application.bot, 'send_video'):
                    try:
                        async def upload_yt_video():
                            with ExitStack() as stack:
                                stream = stack.enter_context(file_path.open('rb'))
                                kwargs = {
                                    'chat_id': chat_id,
                                    'video': stream,
                                    'filename': file_path.name,
                                    'caption': caption,
                                    'supports_streaming': True,
                                    'connect_timeout': 30,
                                    'write_timeout': 180,
                                    'read_timeout': 180,
                                }
                                if item.get('duration'):
                                    kwargs['duration'] = int(item['duration'])
                                if thumb_path and thumb_path.is_file():
                                    kwargs['thumbnail'] = stack.enter_context(thumb_path.open('rb'))
                                return await context.application.bot.send_video(**kwargs)

                        await self.send(upload_yt_video)
                        sent_video = True
                    except TelegramError:
                        sent_video = False
                if not sent_video:
                    async def upload_yt_doc():
                        with file_path.open('rb') as stream:
                            return await context.application.bot.send_document(
                                chat_id=chat_id,
                                document=stream,
                                filename=file_path.name,
                                caption=caption,
                                connect_timeout=30,
                                write_timeout=180,
                                read_timeout=180,
                            )

                    await self.send(upload_yt_doc)

            self.store.update_download(dl_id, 'success', size_bytes=file_size)
            try:
                await status_msg.delete()
            except TelegramError:
                pass
        except Exception as exc:
            logging.warning('YouTube download error class: %s', type(exc).__name__)
            self.store.update_download(dl_id, 'failed', note=type(exc).__name__)
            if status_msg is not None:
                try:
                    await self.send(lambda: status_msg.edit_text('❌ YouTube videosini yuklashda xato yuz berdi.'))
                except TelegramError:
                    pass
        finally:
            self._yt_inflight.discard(inflight_key)
            shutil.rmtree(work_dir, ignore_errors=True)

    async def cancel(self, update, context):
        if self.authorized(update):
            self.cancelled.set()
            n = self.store.cancel()
            self.wake.set()
            await self.message(
                context.application,
                update.effective_chat.id,
                f'{n} ta ish to‘xtatildi. Boshlangan Telegram yuborishi tugashi mumkin.',
            )

    async def submit(self, update, context, text):
        links, ignored = parse_links(text)
        if not links:
            await self.message(
                context.application,
                update.effective_chat.id,
                'Post/Reels linki topilmadi. /p/…, /reel/… yoki /share/… linklarini yuboring; profil linklari ishlanmaydi.',
            )
            return
        batch, count = self.store.enqueue(update.update_id, update.effective_chat.id, links)
        self.wake.set()
        await self.message(
            context.application,
            update.effective_chat.id,
            f'📥 #{batch}: {count} ta takrorlanmagan post navbatga olindi.\n'
            f'Qabul qilinmagan profil/boshqa Instagram linklari: {ignored}.\n'
            '/status — holat, /cancel — to‘xtatish.',
        )

    async def text(self, update, context):
        if not self.authorized(update):
            return
        raw_text = (update.effective_message.text or '').strip()
        if not raw_text:
            return
        chat_id = update.effective_chat.id
        try:
            ig_links, _ig_ignored = parse_links(raw_text)
        except ValueError as exc:
            await self.message(context.application, chat_id, str(exc))
            return
        yt_links = parse_youtube_links(raw_text)

        if ig_links:
            await self.submit(update, context, raw_text)
        if yt_links:
            for yt_url in yt_links[:5]:
                await self.handle_youtube_link(context.application, chat_id, yt_url)
            if len(yt_links) > 5:
                await self.message(
                    context.application,
                    chat_id,
                    f'Bir xabarda ko‘pi bilan 5 ta YouTube video ko‘rsatiladi ({len(yt_links) - 5} tasi keyinga qoldirildi).',
                )
        if ig_links or yt_links:
            return

        if looks_like_url(raw_text):
            await self.message(
                context.application,
                chat_id,
                'Post/Reels yoki YouTube video linki topilmadi. Instagram (/p/…, /reel/…, /share/…) yoki YouTube linkini yuboring.\n'
                'Qo‘shiq qidirish uchun shunchaki qo‘shiq nomini yozing!',
            )
            return

        await self.search_and_show_variants(context.application, chat_id, raw_text)

    async def document(self, update, context):
        if not self.authorized(update):
            return
        doc = update.effective_message.document
        fname = (doc.file_name or '').lower()
        if not fname.endswith('.txt'):
            await self.message(context.application, update.effective_chat.id, 'Faqat .txt fayl yuboring.')
            return
        if doc.file_size is None or doc.file_size > MAX_INPUT:
            await self.message(context.application, update.effective_chat.id, 'TXT fayl 1 MB dan kichik bo‘lsin.')
            return
        try:
            file = await doc.get_file()
            raw = await file.download_as_bytearray()
            decoded = decode_text(raw)
            if 'cookies' in fname or decoded.lstrip().startswith('# Netscape HTTP Cookie File'):
                target = DATA / 'cookies.txt'
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(bytes(raw))
                target.chmod(0o600)
                await self.message(
                    context.application,
                    update.effective_chat.id,
                    '🍪 Instagram cookies.txt saqlandi! Endi yopiq/cheklangan postlar ham yuklanadi.',
                )
                return
            yt_links = parse_youtube_links(decoded)
            ig_links, _ = parse_links(decoded)
            if ig_links:
                await self.submit(update, context, decoded)
            if yt_links:
                for yt_url in yt_links[:5]:
                    await self.handle_youtube_link(context.application, update.effective_chat.id, yt_url)
            if not ig_links and not yt_links:
                await self.submit(update, context, decoded)
        except ValueError as exc:
            await self.message(context.application, update.effective_chat.id, str(exc))

    async def retry(self, update, context):
        if self.authorized(update):
            urls = self.store.failures()
            if urls:
                await self.submit(update, context, '\n'.join(urls))
            else:
                await self.message(context.application, update.effective_chat.id, 'Qayta urinish uchun xatoli post yo‘q.')

    async def prepare(self, job):
        folder = self.work_root() / str(job['id'])
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        cpath = self.cookies_path()
        if cpath is not None:
            files, note = await download(job['url'], folder, self.cancelled, self.config.get('browser', ''), cookies_file=cpath)
        else:
            files, note = await download(job['url'], folder, self.cancelled, self.config.get('browser', ''))

        music_info = None
        if files and not self.cancelled.is_set() and self.store.music_mode != 'off':
            ig_meta = read_ig_music_meta(folder)
            music_info = await identify_music(files, folder, ig_meta=ig_meta, cancelled=self.cancelled)
        return files, note, music_info

    def _build_caption(self, prefix, url, track=None):
        label = format_track_label(track)
        if label:
            return f'{prefix}\n🎵 {label}\n{url}'
        return f'{prefix}\n{url}'

    def _music_keyboard(self, track_id=None, track=None, include_download=True, include_variants=False):
        buttons = []
        if include_download and track_id:
            buttons.append(InlineKeyboardButton('🎵 Musiqani yuklash', callback_data=f'music_dl:{track_id}'))
        if include_variants and track_id:
            buttons.append(InlineKeyboardButton('🎶 Variantlar', callback_data=f'music_var:{track_id}'))
        shazam_url = (track or {}).get('shazam_url') or ''
        if shazam_url.startswith(('http://', 'https://')):
            buttons.append(InlineKeyboardButton('🔗 Shazam', url=shazam_url))
        return InlineKeyboardMarkup([buttons]) if buttons else None

    async def _send_track_audio(self, app, chat_id, track_id, track, work_dir, cancelled=None):
        if not hasattr(app.bot, 'send_audio'):
            return False
        label = format_track_label(track)
        title = track.get('title') or label or 'Musiqa'
        performer = track.get('artist') or None
        markup = self._music_keyboard(
            track_id=track_id,
            track=track,
            include_download=False,
            include_variants=bool(track_id and not track.get('page_url')),
        )

        cached_id = track.get('audio_file_id') or ''
        if cached_id:
            try:
                async def send_cached():
                    kwargs = {
                        'chat_id': chat_id,
                        'audio': cached_id,
                        'caption': f'🎵 {label}' if label else None,
                    }
                    if markup is not None:
                        kwargs['reply_markup'] = markup
                    return await app.bot.send_audio(**kwargs)

                await self.send(send_cached)
                return True
            except TelegramError:
                pass

        dl_id = self.store.log_download(
            'music',
            label or title,
            url=track.get('page_url') or track.get('shazam_url') or '',
            quality='MP3 192k',
            state='downloading',
        )
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            mp3_path, err = await download_music_mp3(track, work_dir, cancelled=cancelled)
            if not mp3_path or not mp3_path.is_file():
                self.store.update_download(dl_id, 'failed', note=err or 'Yuklab bo‘lmadi')
                return False
            file_size = mp3_path.stat().st_size
            thumb_path = await download_cover_thumb(track.get('cover_url') or '', work_dir)

            async def upload_audio():
                with ExitStack() as stack:
                    audio_stream = stack.enter_context(mp3_path.open('rb'))
                    kwargs = {
                        'chat_id': chat_id,
                        'audio': audio_stream,
                        'filename': mp3_path.name,
                        'title': title[:64],
                        'caption': f'🎵 {label}' if label else None,
                        'connect_timeout': 30,
                        'write_timeout': 180,
                        'read_timeout': 180,
                    }
                    if performer:
                        kwargs['performer'] = performer[:64]
                    if track.get('duration'):
                        kwargs['duration'] = int(track['duration'])
                    if thumb_path and thumb_path.is_file():
                        kwargs['thumbnail'] = stack.enter_context(thumb_path.open('rb'))
                    if markup is not None:
                        kwargs['reply_markup'] = markup
                    return await app.bot.send_audio(**kwargs)

            msg = await self.send(upload_audio)
            if track_id and msg and getattr(msg, 'audio', None) and getattr(msg.audio, 'file_id', None):
                self.store.set_track_file_id(track_id, msg.audio.file_id)
            self.store.update_download(dl_id, 'success', size_bytes=file_size)
            return True
        except TelegramError as exc:
            self.store.update_download(dl_id, 'failed', note=type(exc).__name__)
            return False
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    async def music_variants_callback(self, update, context):
        query = update.callback_query
        if not query or not self.authorized(update):
            if query:
                try:
                    await query.answer()
                except TelegramError:
                    pass
            return
        try:
            track_id = int((query.data or '').split(':', 1)[1])
        except (IndexError, ValueError):
            await query.answer('Noto‘g‘ri so‘rov.', show_alert=True)
            return
        track = self.store.get_track(track_id)
        if not track:
            await query.answer('Musiqa ma’lumoti topilmadi.', show_alert=True)
            return
        label = format_track_label(track)
        await query.answer('🔎 Variantlar qidirilmoqda...')
        await self.search_and_show_variants(
            context.application,
            update.effective_chat.id,
            label,
            header_prefix=f'🎶 "{label}" — variantlarni tanlang:',
            shazam_url=track.get('shazam_url') or '',
        )

    async def music_callback(self, update, context):
        query = update.callback_query
        if not query or not self.authorized(update):
            if query:
                try:
                    await query.answer()
                except TelegramError:
                    pass
            return
        data = query.data or ''
        try:
            track_id = int(data.split(':', 1)[1])
        except (IndexError, ValueError):
            await query.answer('Noto‘g‘ri so‘rov.', show_alert=True)
            return

        track = self.store.get_track(track_id)
        if not track:
            await query.answer('Musiqa ma’lumoti topilmadi.', show_alert=True)
            return

        if track_id in self._music_inflight:
            await query.answer('Musiqa allaqachon yuklanmoqda...')
            return

        self._music_inflight.add(track_id)
        try:
            await query.answer('🎵 Musiqa yuklanmoqda...')
            work_dir = self.work_root() / f'music_cb_{track_id}'
            ok = await self._send_track_audio(context.application, update.effective_chat.id, track_id, track, work_dir)
            if not ok:
                label = format_track_label(track)
                await self.message(
                    context.application,
                    update.effective_chat.id,
                    f'❌ "{label}" musiqasini yuklab bo‘lmadi. Keyinroq qayta urinib ko‘ring.',
                )
        finally:
            self._music_inflight.discard(track_id)

    async def direct_media(self, update, context):
        if not self.authorized(update):
            return
        msg = update.effective_message
        chat_id = update.effective_chat.id
        media_obj = msg.audio or msg.voice or msg.video or msg.video_note
        if not media_obj:
            return
        if media_obj.file_size and media_obj.file_size > MAX_DIRECT_DOWNLOAD:
            await self.message(
                context.application,
                chat_id,
                'Musiqa aniqlash uchun fayl 20 MB dan kichik bo‘lishi kerak.',
            )
            return

        status_msg = await self.message(context.application, chat_id, '🎧 Musiqa aniqlanmoqda...')
        work_dir = self.work_root() / f'shazam_{update.update_id}'
        work_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            tg_file = await media_obj.get_file()
            ext = '.ogg' if msg.voice else ('.mp3' if msg.audio else '.mp4')
            if getattr(media_obj, 'file_name', None):
                guessed = Path(media_obj.file_name).suffix.lower()
                if guessed:
                    ext = guessed
            in_path = work_dir / f'input{ext}'
            await tg_file.download_to_drive(custom_path=str(in_path))

            track = await identify_music([in_path], work_dir)
            if not track:
                if (msg.video or msg.video_note) and hasattr(context.application.bot, 'send_audio'):
                    extracted = await extract_full_audio_mp3(in_path, work_dir / 'raw_mp3', name='video_audio')
                    if extracted and extracted.is_file():
                        async def upload_raw():
                            with extracted.open('rb') as stream:
                                return await context.application.bot.send_audio(
                                    chat_id=chat_id,
                                    audio=stream,
                                    filename=extracted.name,
                                    title='Video audio',
                                    caption=(
                                        '🎧 Shazam bu qo‘shiqni aniqlay olmadi, lekin videoning ovozini MP3 qilib chiqardim.\n'
                                        'Qo‘shiq nomini yozsangiz, variantlarini ham topib beraman!'
                                    ),
                                    connect_timeout=30,
                                    write_timeout=180,
                                    read_timeout=180,
                                )

                        await self.send(upload_raw)
                        try:
                            await status_msg.delete()
                        except TelegramError:
                            pass
                        return
                await self.send(
                    lambda: status_msg.edit_text(
                        '❌ Musiqa aniqlanmadi. Tiniqroq qism yuboring yoki qo‘shiq nomini matn qilib yozing.'
                    )
                )
                return

            track_id = self.store.save_track(None, track)
            label = format_track_label(track)
            await self.send(lambda: status_msg.edit_text(f'🎵 Topildi: {label}\n⬇️ MP3 va variantlar tayyorlanmoqda...'))
            ok, variants = await asyncio.gather(
                self._send_track_audio(context.application, chat_id, track_id, track, work_dir / 'mp3'),
                search_music_variants(label, limit=8),
            )
            if variants:
                saved = [(self.store.save_track(None, v), v) for v in variants]
                var_text, var_markup = self._build_variants_message(
                    f'🎵 Topildi: {label}\n🎶 Boshqa variantlar ({len(saved)} ta):',
                    saved,
                    shazam_url=track.get('shazam_url') or '',
                )
                try:
                    await self.send(lambda: status_msg.edit_text(text=var_text, reply_markup=var_markup))
                except TelegramError:
                    await self.send(
                        lambda: context.application.bot.send_message(
                            chat_id=chat_id, text=var_text, reply_markup=var_markup
                        )
                    )
            elif ok:
                try:
                    await status_msg.delete()
                except TelegramError:
                    pass
            else:
                markup = self._music_keyboard(
                    track_id=track_id, track=track, include_download=True, include_variants=True
                )
                await self.send(
                    lambda: status_msg.edit_text(
                        f'🎵 Topildi: {label}\nMP3 yuklashda xato bo‘ldi, tugma orqali qayta urinib ko‘ring.',
                        reply_markup=markup,
                    )
                )
        except Exception as exc:
            logging.warning('Direct music recognition error class: %s', type(exc).__name__)
            try:
                await self.send(lambda: status_msg.edit_text('❌ Musiqa aniqlashda xato yuz berdi.'))
            except TelegramError:
                pass
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    async def _send_document_item(self, app, job, item, track=None, reply_markup=None):
        path, number = item['path'], item['number']
        caption = self._build_caption(f'📥 #{number}', job['url'], track)

        async def upload(p=path, n=number, cap=caption, markup=reply_markup):
            with p.open('rb') as stream:
                kwargs = {
                    'chat_id': job['chat'],
                    'document': stream,
                    'filename': f'{n:03d}_{p.name}',
                    'caption': cap,
                    'connect_timeout': 30,
                    'write_timeout': 180,
                    'read_timeout': 180,
                }
                if markup is not None:
                    kwargs['reply_markup'] = markup
                return await app.bot.send_document(**kwargs)

        await self.send(upload)

    async def _send_photo_item(self, app, job, item, track=None, reply_markup=None):
        path, number = item['path'], item['number']
        if path.stat().st_size > MAX_PHOTO_UPLOAD:
            await self._send_document_item(app, job, item, track=track, reply_markup=reply_markup)
            return
        caption = self._build_caption(f'📥 #{number}', job['url'], track)
        try:
            async def upload(p=path, cap=caption, markup=reply_markup):
                with p.open('rb') as stream:
                    kwargs = {
                        'chat_id': job['chat'],
                        'photo': stream,
                        'caption': cap,
                        'connect_timeout': 30,
                        'write_timeout': 180,
                        'read_timeout': 180,
                    }
                    if markup is not None:
                        kwargs['reply_markup'] = markup
                    return await app.bot.send_photo(**kwargs)

            await self.send(upload)
        except TelegramError:
            await self._send_document_item(app, job, item, track=track, reply_markup=reply_markup)

    async def _send_album_chunk(self, app, job, chunk, track=None):
        if len(chunk) < 2 or any(item['is_image'] and item['path'].stat().st_size > MAX_PHOTO_UPLOAD for item in chunk):
            return False
        first_num, last_num = chunk[0]['number'], chunk[-1]['number']
        group_caption = self._build_caption(f'📥 #{first_num}–#{last_num}', job['url'], track)

        async def upload(items=chunk, cap=group_caption):
            with ExitStack() as stack:
                media = []
                for idx, item in enumerate(items):
                    stream = stack.enter_context(item['path'].open('rb'))
                    item_cap = cap if idx == 0 else None
                    if item['is_image']:
                        media.append(InputMediaPhoto(media=stream, caption=item_cap))
                    else:
                        media.append(InputMediaVideo(media=stream, caption=item_cap, supports_streaming=True))
                return await app.bot.send_media_group(
                    chat_id=job['chat'],
                    media=media,
                    connect_timeout=30,
                    write_timeout=180,
                    read_timeout=180,
                )

        try:
            await self.send(upload)
            return True
        except TelegramError:
            return False

    async def process(self, app, job, prepared=None):
        folder = self.work_root() / str(job['id'])
        try:
            raw_prepared = await self.prepare(job) if prepared is None else prepared
            if len(raw_prepared) == 3:
                files, note, music_info = raw_prepared
            else:
                files, note = raw_prepared
                music_info = None

            track_id = self.store.save_track(job['id'], music_info) if music_info else None
            music_mode = self.store.music_mode
            auto_send_mp3 = bool(
                music_info
                and (
                    music_mode == 'all'
                    or (music_mode == 'auto' and self.store.batch_size(job['batch']) <= AUTO_MUSIC_BATCH_LIMIT)
                )
            )
            media_markup = (
                self._music_keyboard(
                    track_id=track_id,
                    track=music_info,
                    include_download=not auto_send_mp3,
                    include_variants=not auto_send_mp3,
                )
                if music_info
                else None
            )

            sent, failed = 0, 0
            total_bytes = 0
            used_album = False
            pending_items = []
            for path in files:
                if self.cancelled.is_set():
                    break
                fsize = path.stat().st_size
                if fsize > MAX_UPLOAD:
                    failed += 1
                    note = '49 MB dan katta fayl yuborilmadi.'
                    continue
                digest = await asyncio.to_thread(digest_file, path)
                if self.store.delivered(job['id'], digest):
                    sent += 1
                    continue
                number = self.store.media_number(job['id'], digest)
                total_bytes += fsize
                pending_items.append({
                    'path': path,
                    'digest': digest,
                    'number': number,
                    'is_image': path.suffix.lower() in IMAGE_EXTS,
                })

            has_images = any(item['is_image'] for item in pending_items)
            if not has_images:
                for idx, item in enumerate(pending_items):
                    if self.cancelled.is_set():
                        break
                    try:
                        await self._send_document_item(
                            app,
                            job,
                            item,
                            track=music_info if idx == 0 else None,
                            reply_markup=media_markup if idx == 0 else None,
                        )
                        self.store.mark_delivered(job['id'], item['digest'])
                        sent += 1
                    except TelegramError:
                        failed += 1
                        note = 'Telegramga yuborishda xato; ayrim fayllar yetib bormagan bo‘lishi mumkin.'
            else:
                for offset in range(0, len(pending_items), 10):
                    if self.cancelled.is_set():
                        break
                    chunk = pending_items[offset:offset + 10]
                    is_first_chunk = offset == 0
                    if len(chunk) >= 2 and await self._send_album_chunk(
                        app, job, chunk, track=music_info if is_first_chunk else None
                    ):
                        used_album = True
                        for item in chunk:
                            self.store.mark_delivered(job['id'], item['digest'])
                            sent += 1
                        continue
                    for idx, item in enumerate(chunk):
                        if self.cancelled.is_set():
                            break
                        attach_music = is_first_chunk and idx == 0
                        try:
                            if item['is_image']:
                                await self._send_photo_item(
                                    app,
                                    job,
                                    item,
                                    track=music_info if attach_music else None,
                                    reply_markup=media_markup if attach_music else None,
                                )
                            else:
                                await self._send_document_item(
                                    app,
                                    job,
                                    item,
                                    track=music_info if attach_music else None,
                                    reply_markup=media_markup if attach_music else None,
                                )
                            self.store.mark_delivered(job['id'], item['digest'])
                            sent += 1
                        except TelegramError:
                            failed += 1
                            note = 'Telegramga yuborishda xato; ayrim fayllar yetib bormagan bo‘lishi mumkin.'

            if music_info and sent > 0 and not self.cancelled.is_set():
                label = format_track_label(music_info)
                if auto_send_mp3:
                    ok = await self._send_track_audio(
                        app, job['chat'], track_id, music_info, folder / 'music_dl', cancelled=self.cancelled
                    )
                    if not ok:
                        fallback_markup = self._music_keyboard(
                            track_id=track_id, track=music_info, include_download=True
                        )
                        try:
                            await self.send(
                                lambda: app.bot.send_message(
                                    chat_id=job['chat'],
                                    text=f'🎵 {label}',
                                    reply_markup=fallback_markup,
                                )
                            )
                        except TelegramError:
                            pass
                elif used_album:
                    album_markup = self._music_keyboard(
                        track_id=track_id, track=music_info, include_download=True
                    )
                    if album_markup is not None:
                        try:
                            await self.send(
                                lambda: app.bot.send_message(
                                    chat_id=job['chat'],
                                    text=f'🎵 {label}',
                                    reply_markup=album_markup,
                                )
                            )
                        except TelegramError:
                            pass

            if self.cancelled.is_set():
                self.store.set_state(job['id'], 'cancelled', 'Foydalanuvchi to‘xtatdi')
            elif sent and not failed and not note:
                self.store.set_state(job['id'], 'success')
                self.store.log_download(
                    'instagram',
                    job['url'],
                    url=job['url'],
                    quality=f'Asl sifat ({sent} ta)',
                    size_bytes=total_bytes,
                    state='success',
                )
            else:
                final_state = 'partial' if sent else 'failed'
                self.store.set_state(job['id'], final_state, note or 'Media yuborilmadi.')
                self.store.log_download(
                    'instagram',
                    job['url'],
                    url=job['url'],
                    quality='Asl sifat',
                    size_bytes=total_bytes,
                    state=final_state,
                    note=note or 'Media yuborilmadi.',
                )
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    async def reports(self, app):
        for batch in self.store.finished():
            rows = self.store.report(batch['id'])
            good = sum(r['state'] == 'success' for r in rows)
            partial = sum(r['state'] == 'partial' for r in rows)
            bad = sum(r['state'] == 'failed' for r in rows)
            cancelled = sum(r['state'] == 'cancelled' for r in rows)
            await self.message(
                app,
                batch['chat'],
                f"✅ #{batch['id']} navbat yakunlandi.\n"
                f'Postlar: {len(rows)}\nTayyor: {good}\nQisman: {partial}\n'
                f'Xato: {bad}\nTo‘xtatilgan: {cancelled}\n'
                'Xatoli postlar uchun /retry yuborishingiz mumkin.',
            )
            problems = [r for r in rows if r['state'] != 'success']
            if problems:
                report = '\n\n'.join(f"{r['url']}\n{r['state']}: {r['note']}" for r in problems)
                async def upload_report():
                    return await app.bot.send_document(
                        chat_id=batch['chat'],
                        document=io.BytesIO(report.encode('utf-8')),
                        filename=f"xatolar_{batch['id']}.txt",
                    )
                await self.send(upload_report)
            self.store.notified(batch['id'])

    async def discard_prefetch(self, items):
        if not items:
            return
        for job, task in list(items):
            task.cancel()
        await asyncio.gather(*(task for _, task in items), return_exceptions=True)
        for job, _ in list(items):
            self.store.requeue_running(job['id'])
            shutil.rmtree(self.work_root() / str(job['id']), ignore_errors=True)
        items.clear()

    def _fill_prefetch(self, prefetched):
        while len(prefetched) < self.prefetch_limit and not self.cancelled.is_set() and not self.stop.is_set():
            next_job = self.store.take()
            if not next_job:
                break
            prefetched.append((next_job, asyncio.create_task(self.prepare(next_job))))

    async def worker(self, app):
        # Multiple posts download concurrently ahead of delivery while strictly preserving
        # original input order and sequential numbering.
        prefetched = deque()
        try:
            while not self.stop.is_set():
                job = None
                task = None
                try:
                    self.wake.clear()
                    if self.cancelled.is_set():
                        await self.discard_prefetch(prefetched)
                        self.cancelled.clear()
                    await self.reports(app)
                    self._fill_prefetch(prefetched)
                    if not prefetched:
                        await self.wake.wait()
                        continue
                    job, task = prefetched.popleft()
                    self.active = job
                    prepared = await task
                    if self.cancelled.is_set():
                        self.store.set_state(job['id'], 'cancelled', 'Foydalanuvchi to‘xtatdi')
                        continue
                    self._fill_prefetch(prefetched)
                    await self.process(app, job, prepared=prepared)
                except asyncio.CancelledError:
                    if job:
                        self.store.requeue_running(job['id'])
                    raise
                except Exception as exc:
                    logging.warning('Worker error class: %s', type(exc).__name__)
                    if job:
                        if self.cancelled.is_set():
                            self.store.set_state(job['id'], 'cancelled', 'Foydalanuvchi to‘xtatdi')
                        else:
                            self.store.set_state(
                                job['id'],
                                'failed',
                                'Ichki yoki tarmoq xatosi. /retry bilan qayta urinib ko‘ring.',
                            )
                    await asyncio.sleep(1.5)
                finally:
                    if job:
                        shutil.rmtree(self.work_root() / str(job['id']), ignore_errors=True)
                    self.active = None
        finally:
            await self.discard_prefetch(prefetched)

    async def init(self, app):
        await app.bot.delete_webhook(drop_pending_updates=False)
        port_raw = os.getenv('PORT', '').strip()
        if port_raw.isdigit():
            self.health_server = await start_health_server(int(port_raw))
            print(f'Health check server listening on 0.0.0.0:{port_raw}', flush=True)
        self.task = asyncio.create_task(self.worker(app))
        print(f'Bot ishga tushdi: https://t.me/{app.bot.username}', flush=True)
        if self.store.owner is None:
            print('Telegramda botga buni yuboring: /start ' + self.config.get('pair_code', ''), flush=True)

    async def shutdown(self, app):
        self.stop.set()
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.health_server is not None:
            self.health_server.close()
            await self.health_server.wait_closed()

    async def error(self, update, context):
        logging.warning('Telegram handler error class: %s', type(context.error).__name__)
        if isinstance(update, Update) and self.authorized(update):
            try:
                await self.message(
                    context.application,
                    update.effective_chat.id,
                    'Tarmoq yoki Telegram xatosi. /status bilan navbatni tekshiring.',
                )
            except TelegramError:
                pass


def main():
    os.umask(0o077)
    DATA.mkdir(parents=True, mode=0o700, exist_ok=True)
    sync_env_cookies(DATA)
    lock = (DATA / 'bot.lock').open('w')
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('Bot allaqachon ishlayapti. Ikkinchi nusxani ishga tushirmang.')
    config = load_runtime_config(DATA)
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s: %(message)s')
    logging.getLogger('httpx').disabled = True
    logging.getLogger('httpcore').disabled = True
    store = Store(DATA / 'queue.sqlite')
    if config.get('owner_id') and store.owner is None:
        store.claim(config['owner_id'])
    service = InstaBot(config, store)
    app = (
        Application.builder()
        .token(config['token'])
        .connection_pool_size(16)
        .pool_timeout(30)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(180)
        .post_init(service.init)
        .post_stop(service.shutdown)
        .build()
    )
    for name, action in [
        ('start', service.start),
        ('help', service.help),
        ('status', service.status),
        ('downloads', service.downloads_cmd),
        ('cancel', service.cancel),
        ('retry', service.retry),
        ('cookies', service.cookies_cmd),
        ('music', service.music_cmd),
    ]:
        app.add_handler(CommandHandler(name, action))
    app.add_handler(CallbackQueryHandler(service.music_callback, pattern=r'^music_dl:\d+$'))
    app.add_handler(CallbackQueryHandler(service.music_variants_callback, pattern=r'^music_var:\d+$'))
    app.add_handler(CallbackQueryHandler(service.youtube_callback, pattern=r'^yt_dl:\d+:(?:\d+|audio)$'))
    app.add_handler(CallbackQueryHandler(service.downloads_callback, pattern=r'^dl_page:\d+$'))
    app.add_handler(MessageHandler(filters.Document.ALL, service.document))
    app.add_handler(
        MessageHandler(filters.AUDIO | filters.VOICE | filters.VIDEO | filters.VIDEO_NOTE, service.direct_media)
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, service.text))
    app.add_error_handler(service.error)
    try:
        app.run_polling(
            allowed_updates=['message', 'callback_query'],
            drop_pending_updates=False,
            bootstrap_retries=3,
        )
    except Exception as exc:
        print(f'Bot to‘xtadi ({type(exc).__name__}). Internetni va BotFather tokenini tekshiring.')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
