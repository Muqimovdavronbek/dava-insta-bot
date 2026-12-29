"""Tests for YouTube HD quality selection, music variants search, and download history."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import InstaBot
from core import looks_like_url, normalize_youtube_url, parse_youtube_links
from music import _parse_variant_entries, download_music_mp3
from store import Store
from youtube import extract_youtube_formats, format_duration, format_size, quality_label


class YouTubeCoreTests(unittest.TestCase):
    def test_parse_youtube_links_variants_and_dedupe(self):
        text = (
            'https://youtu.be/dQw4w9WgXcQ?si=abc\n'
            'https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12s\n'
            'https://youtube.com/shorts/abcdefghijk?feature=share\n'
            'https://m.youtube.com/watch?v=1234567890A\n'
            'https://music.youtube.com/watch?v=ZZZZZZZZZZZ\n'
        )
        links = parse_youtube_links(text)
        self.assertEqual(
            links,
            [
                'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
                'https://www.youtube.com/shorts/abcdefghijk',
                'https://www.youtube.com/watch?v=1234567890A',
                'https://www.youtube.com/watch?v=ZZZZZZZZZZZ',
            ],
        )
        self.assertEqual(normalize_youtube_url('https://youtube.com/@channel'), (None, None))
        self.assertTrue(looks_like_url('https://example.com/abc'))
        self.assertFalse(looks_like_url('Miyagi Minor'))

    def test_extract_youtube_formats_labels_hd_levels_and_sizes(self):
        info = {
            'duration': 180,
            'formats': [
                {'ext': 'm4a', 'acodec': 'mp4a.40.2', 'vcodec': 'none', 'abr': 128, 'filesize': 3_000_000},
                {'ext': 'mp4', 'vcodec': 'avc1.640028', 'acodec': 'none', 'height': 1080, 'filesize': 35_000_000},
                {'ext': 'webm', 'vcodec': 'vp9', 'acodec': 'none', 'height': 2160, 'filesize': 120_000_000},
                {'ext': 'mp4', 'vcodec': 'avc1.4d401f', 'acodec': 'none', 'height': 720, 'filesize': 15_000_000},
                {'ext': 'mp4', 'vcodec': 'avc1.42001e', 'acodec': 'mp4a.40.2', 'height': 360, 'filesize': 8_000_000},
            ],
        }
        fmts = extract_youtube_formats(info)
        keys = [f['key'] for f in fmts]
        self.assertEqual(keys, ['2160', '1080', '720', '360', 'audio'])
        self.assertEqual(fmts[0]['label'], '2160p 4K')
        self.assertFalse(fmts[0]['fits_telegram'])
        self.assertEqual(fmts[1]['label'], '1080p Full HD')
        self.assertTrue(fmts[1]['fits_telegram'])
        self.assertEqual(fmts[1]['size_bytes'], 38_000_000)
        self.assertEqual(fmts[2]['label'], '720p HD')
        self.assertEqual(fmts[4]['label'], 'MP3 Audio')
        self.assertEqual(quality_label(1440), '1440p 2K')
        self.assertEqual(format_duration(125), '2:05')
        self.assertEqual(format_size(15 * 1024 * 1024), '15.0 MB')


class MusicVariantParsingTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_variant_entries_filters_live_and_builds_urls(self):
        entries = [
            {'id': 'aaa11111111', 'title': 'Song Official', 'channel': 'Artist', 'duration': 210},
            {'id': 'bbb22222222', 'title': 'Live Radio', 'channel': 'Radio', 'duration': 0, 'live_status': 'is_live'},
            {'id': 'ccc33333333', 'title': 'Song Remix', 'uploader': 'DJ', 'duration': 195},
        ]
        parsed = _parse_variant_entries(entries, 'youtube', limit=5)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]['page_url'], 'https://www.youtube.com/watch?v=aaa11111111')
        self.assertEqual(parsed[1]['title'], 'Song Remix')

    async def test_download_music_mp3_uses_exact_page_url_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            seen = []

            async def fake_search(expr, d, cancelled=None):
                seen.append(expr)
                p = Path(d) / 'dl_track.mp3'
                p.write_bytes(b'ID3' + b'\x00' * 2048)
                return p

            track = {
                'title': 'Minor (Slowed)',
                'artist': 'Miyagi',
                'page_url': 'https://www.youtube.com/watch?v=EXACT123456',
            }
            with patch('music._yt_dlp_audio_search', side_effect=fake_search):
                mp3, err = await download_music_mp3(track, out_dir)

            self.assertEqual(err, '')
            self.assertEqual(seen, ['https://www.youtube.com/watch?v=EXACT123456'])
            self.assertTrue(mp3.is_file())


class BotYouTubeAndVariantsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'q.sqlite')
        self.store.claim(11)
        self.service = InstaBot({'send_interval': 0.0}, self.store)
        self.status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        self.app = SimpleNamespace(
            bot=SimpleNamespace(
                send_document=AsyncMock(),
                send_photo=AsyncMock(),
                send_media_group=AsyncMock(),
                send_video=AsyncMock(),
                send_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id='AUD_1'))),
                send_message=AsyncMock(return_value=self.status_msg),
            )
        )
        self.data_patch = patch('bot.DATA', self.root)
        self.data_patch.start()

    async def asyncTearDown(self):
        self.data_patch.stop()
        self.store.db.close()
        self.temp.cleanup()

    async def test_plain_text_song_name_shows_music_variants(self):
        variants = [
            {'title': 'Miyagi - Minor (Original)', 'artist': 'Miyagi', 'duration': 175, 'page_url': 'https://www.youtube.com/watch?v=11111111111', 'source': 'youtube', 'cover_url': '', 'shazam_url': '', 'audio_url': ''},
            {'title': 'Miyagi - Minor (Slowed)', 'artist': 'Remix', 'duration': 210, 'page_url': 'https://www.youtube.com/watch?v=22222222222', 'source': 'youtube', 'cover_url': '', 'shazam_url': '', 'audio_url': ''},
        ]
        update = SimpleNamespace(
            update_id=10,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
            effective_message=SimpleNamespace(text='Miyagi Minor'),
        )
        context = SimpleNamespace(application=self.app)
        with patch('bot.search_music_variants', new_callable=AsyncMock, return_value=variants):
            await self.service.text(update, context)

        self.status_msg.edit_text.assert_awaited_once()
        kwargs = self.status_msg.edit_text.await_args.kwargs
        self.assertIn('1. Miyagi - Minor (Original) • 2:55', kwargs['text'])
        self.assertIn('2. Miyagi - Minor (Slowed) • 3:30', kwargs['text'])
        markup = kwargs['reply_markup']
        self.assertEqual([b.callback_data for b in markup.inline_keyboard[0]], ['music_dl:1', 'music_dl:2'])

    async def test_youtube_link_shows_hd_qualities_and_downloads_selected_hd(self):
        yt_info = {
            'video_id': 'dQw4w9WgXcQ',
            'url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            'title': 'Test HD Clip',
            'channel': 'TestCh',
            'duration': 60,
            'thumbnail': '',
            'formats': [
                {'key': '1080', 'height': 1080, 'label': '1080p Full HD', 'size_bytes': 22_000_000, 'fits_telegram': True},
                {'key': '720', 'height': 720, 'label': '720p HD', 'size_bytes': 11_000_000, 'fits_telegram': True},
                {'key': 'audio', 'height': 0, 'label': 'MP3 Audio', 'size_bytes': 1_500_000, 'fits_telegram': True},
            ],
        }
        update = SimpleNamespace(
            update_id=20,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
            effective_message=SimpleNamespace(text='https://youtu.be/dQw4w9WgXcQ'),
        )
        context = SimpleNamespace(application=self.app)
        with patch('bot.fetch_youtube_info', new_callable=AsyncMock, return_value=(yt_info, '')):
            await self.service.text(update, context)

        card_kwargs = self.status_msg.edit_text.await_args.kwargs
        self.assertIn('1080p Full HD', card_kwargs['text'])
        self.assertIn('720p HD', card_kwargs['text'])
        all_cbs = [btn.callback_data for row in card_kwargs['reply_markup'].inline_keyboard for btn in row]
        self.assertEqual(all_cbs, ['yt_dl:1:1080', 'yt_dl:1:720', 'yt_dl:1:audio'])

        # Now click 1080p Full HD download button
        query = SimpleNamespace(data='yt_dl:1:1080', answer=AsyncMock())
        cb_update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
        )

        async def fake_yt_dl(url, quality_key, out_dir, title='video', on_progress=None, cancelled=None):
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            if on_progress:
                await on_progress(50.0)
            out = Path(out_dir) / 'Test HD Clip.mp4'
            out.write_bytes(b'\x00\x00\x00\x18ftypmp42' + b'0' * 4096)
            return out, ''

        with patch('bot.download_youtube_format', side_effect=fake_yt_dl), \
             patch('bot.download_cover_thumb', new_callable=AsyncMock, return_value=None):
            await self.service.youtube_callback(cb_update, context)

        self.app.bot.send_video.assert_awaited_once()
        vid_cap = self.app.bot.send_video.await_args.kwargs['caption']
        self.assertIn('1080p Full HD', vid_cap)

        # Verify download is visible in /downloads history
        rows, total = self.store.list_downloads()
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]['kind'], 'youtube')
        self.assertEqual(rows[0]['quality'], '1080p Full HD')
        self.assertEqual(rows[0]['state'], 'success')

        text, _markup = self.service._render_downloads_page(0)
        self.assertIn('Test HD Clip', text)
        self.assertIn('1080p Full HD', text)

    async def test_direct_video_recognizes_and_shows_music_variants(self):
        async def fake_dl_to_drive(custom_path):
            Path(custom_path).write_bytes(b'ftyp' + b'\x00' * 2048)

        video = SimpleNamespace(
            file_size=4096,
            file_name='clip.mp4',
            get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=fake_dl_to_drive))),
        )
        update = SimpleNamespace(
            update_id=30,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
            effective_message=SimpleNamespace(audio=None, voice=None, video=video, video_note=None),
        )
        context = SimpleNamespace(application=self.app)
        track = {'title': 'Believer', 'artist': 'Imagine Dragons', 'source': 'shazam', 'shazam_url': 'https://shazam.com/1', 'cover_url': '', 'audio_url': ''}
        variants = [
            {'title': 'Imagine Dragons - Believer (Official)', 'artist': 'Imagine Dragons', 'duration': 204, 'page_url': 'https://www.youtube.com/watch?v=aaaa1111111', 'source': 'youtube', 'cover_url': '', 'shazam_url': '', 'audio_url': ''},
            {'title': 'Imagine Dragons - Believer (Remix)', 'artist': 'DJ', 'duration': 190, 'page_url': 'https://www.youtube.com/watch?v=bbbb2222222', 'source': 'youtube', 'cover_url': '', 'shazam_url': '', 'audio_url': ''},
        ]

        async def fake_mp3(tr, out_dir, cancelled=None):
            p = Path(out_dir) / 'Imagine Dragons - Believer.mp3'
            p.write_bytes(b'ID3' + b'\x00' * 2048)
            return p, ''

        with patch('bot.identify_music', new_callable=AsyncMock, return_value=track), \
             patch('bot.download_music_mp3', side_effect=fake_mp3), \
             patch('bot.download_cover_thumb', new_callable=AsyncMock, return_value=None), \
             patch('bot.search_music_variants', new_callable=AsyncMock, return_value=variants):
            await self.service.direct_media(update, context)

        self.app.bot.send_audio.assert_awaited_once()
        # Final edit on status_msg displays the selectable variants list!
        last_edit = self.status_msg.edit_text.await_args_list[-1].kwargs
        self.assertIn('Boshqa variantlar (2 ta)', last_edit['text'])
        self.assertIn('Believer (Remix)', last_edit['text'])


if __name__ == '__main__':
    unittest.main()
