"""Tests for Instagram music metadata, Shazam parsing, track storage, and bot music UX."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import InstaBot
from music import (
    download_music_mp3,
    extract_instagram_music,
    format_track_label,
    identify_music,
    is_generic_audio_title,
    parse_shazam_response,
    read_ig_music_meta,
    sanitize_filename,
    write_ig_music_meta,
)
from store import Store


class MusicParsingTests(unittest.TestCase):
    def test_extract_instagram_music_from_clips_and_photo_metadata(self):
        reel_payload = {
            'clips_metadata': {
                'music_info': {
                    'music_asset_info': {
                        'title': 'Blinding Lights',
                        'display_artist': 'The Weeknd',
                        'progressive_download_url': 'https://cdn.example/song.m4a',
                        'cover_artwork_uri': 'https://cdn.example/cover.jpg',
                    }
                }
            }
        }
        track = extract_instagram_music(reel_payload)
        self.assertEqual(track['title'], 'Blinding Lights')
        self.assertEqual(track['artist'], 'The Weeknd')
        self.assertEqual(track['source'], 'instagram')
        self.assertEqual(track['audio_url'], 'https://cdn.example/song.m4a')
        self.assertEqual(format_track_label(track), 'The Weeknd — Blinding Lights')

        photo_payload = {
            'music_metadata': {
                'music_info': {
                    'music_asset_info': {
                        'title': 'Yor-Yor',
                        'display_artist': 'Sevara Nazarkhan',
                    }
                }
            }
        }
        photo_track = extract_instagram_music(photo_payload)
        self.assertEqual(photo_track['title'], 'Yor-Yor')
        self.assertEqual(photo_track['artist'], 'Sevara Nazarkhan')

    def test_generic_original_audio_ignored(self):
        self.assertTrue(is_generic_audio_title('Original audio'))
        self.assertTrue(is_generic_audio_title('Аудио оригинала'))
        self.assertTrue(is_generic_audio_title('Original sound - user123'))
        self.assertFalse(is_generic_audio_title('Mockingbird'))

        payload = {
            'clips_metadata': {
                'music_info': {
                    'music_asset_info': {
                        'title': 'Original audio',
                        'display_artist': 'someone',
                    }
                }
            }
        }
        self.assertIsNone(extract_instagram_music(payload))

    def test_parse_shazam_response(self):
        payload = {
            'track': {
                'title': 'Believer',
                'subtitle': 'Imagine Dragons',
                'url': 'https://www.shazam.com/track/12345/believer',
                'images': {'coverarthq': 'https://img.example/hq.jpg'},
                'hub': {
                    'actions': [
                        {'type': 'applemusicplay'},
                        {'type': 'uri', 'uri': 'https://audio.example/preview.m4a'},
                    ]
                },
            }
        }
        track = parse_shazam_response(payload)
        self.assertEqual(track['title'], 'Believer')
        self.assertEqual(track['artist'], 'Imagine Dragons')
        self.assertEqual(track['source'], 'shazam')
        self.assertEqual(track['shazam_url'], 'https://www.shazam.com/track/12345/believer')
        self.assertEqual(track['cover_url'], 'https://img.example/hq.jpg')
        self.assertEqual(track['audio_url'], 'https://audio.example/preview.m4a')
        self.assertIsNone(parse_shazam_response({'matches': []}))

    def test_sanitize_filename_and_meta_roundtrip(self):
        self.assertEqual(sanitize_filename('A/B:C*D? "Song"'), 'ABCD Song')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            sample = {'title': 'Test', 'artist': 'Artist', 'source': 'instagram'}
            write_ig_music_meta(folder, sample)
            self.assertEqual(read_ig_music_meta(folder), sample)


class MusicFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_identify_music_prefers_ig_meta_without_shazam(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            video = folder / 'clip.mp4'
            video.write_bytes(b'x' * 2048)
            ig_meta = {'title': 'Nightcall', 'artist': 'Kavinsky', 'source': 'instagram'}
            with patch('music.recognize_audio_file', new_callable=AsyncMock) as mock_shazam:
                found = await identify_music([video], folder, ig_meta=ig_meta)
            mock_shazam.assert_not_awaited()
            self.assertEqual(found['title'], 'Nightcall')
            self.assertEqual(found['artist'], 'Kavinsky')

    async def test_identify_music_tries_second_slice_for_long_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            video = folder / 'reel.mp4'
            video.write_bytes(b'x' * 4096)
            seen_starts = []

            async def fake_extract(media_path, out_path, start_sec=0.0, duration_sec=12.0, cancelled=None):
                seen_starts.append(start_sec)
                out_path.write_bytes(b'mp3data' * 200)
                return out_path

            results = [None, {'title': 'Found Late', 'artist': 'DJ', 'source': 'shazam', 'shazam_url': '', 'cover_url': '', 'audio_url': ''}]
            with patch('music.shutil.which', return_value='/usr/bin/ffmpeg'), \
                 patch('music.probe_duration', new_callable=AsyncMock, return_value=40.0), \
                 patch('music.extract_audio_snippet', side_effect=fake_extract), \
                 patch('music.recognize_audio_file', new_callable=AsyncMock, side_effect=results):
                found = await identify_music([video], folder)

            self.assertEqual(len(seen_starts), 2)
            self.assertEqual(seen_starts[0], 2.0)
            self.assertGreaterEqual(seen_starts[1], 14.0)
            self.assertEqual(found['title'], 'Found Late')

    async def test_download_music_mp3_falls_back_from_yt_to_soundcloud(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            calls = []

            async def fake_search(expr, d, cancelled=None):
                calls.append(expr)
                if expr.startswith('scsearch1:'):
                    p = Path(d) / 'dl_track.mp3'
                    p.write_bytes(b'ID3' + b'\x00' * 2048)
                    return p
                return None

            with patch('music._yt_dlp_audio_search', side_effect=fake_search):
                mp3, err = await download_music_mp3({'artist': 'Daft Punk', 'title': 'Around the World'}, out_dir)

            self.assertEqual(err, '')
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0].startswith('ytsearch1:'))
            self.assertTrue(calls[1].startswith('scsearch1:'))
            self.assertEqual(mp3.name, 'Daft Punk - Around the World.mp3')


class BotMusicIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'q.sqlite')
        self.store.claim(11)
        self.service = InstaBot({'send_interval': 0.0}, self.store)
        self.app = SimpleNamespace(
            bot=SimpleNamespace(
                send_document=AsyncMock(),
                send_photo=AsyncMock(),
                send_media_group=AsyncMock(),
                send_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id='FILE_ID_123'))),
                send_message=AsyncMock(),
            )
        )
        self.data_patch = patch('bot.DATA', self.root)
        self.data_patch.start()

    async def asyncTearDown(self):
        self.data_patch.stop()
        self.store.db.close()
        self.temp.cleanup()

    async def test_single_reel_auto_sends_music_mp3_and_caches_file_id(self):
        self.store.enqueue(1, 11, ['https://www.instagram.com/reel/MUS1/'])
        job = self.store.take()
        track = {
            'title': 'Starboy',
            'artist': 'The Weeknd',
            'source': 'shazam',
            'shazam_url': 'https://www.shazam.com/track/1',
            'cover_url': '',
            'audio_url': '',
        }

        async def fake_download(url, folder, cancelled, browser=''):
            f = folder / 'clip.mp4'
            f.write_bytes(b'video' * 500)
            return [f], ''

        async def fake_mp3(tr, out_dir, cancelled=None):
            p = Path(out_dir) / 'The Weeknd - Starboy.mp3'
            p.write_bytes(b'ID3' + b'\x00' * 2048)
            return p, ''

        with patch('bot.download', side_effect=fake_download), \
             patch('bot.identify_music', new_callable=AsyncMock, return_value=track), \
             patch('bot.download_music_mp3', side_effect=fake_mp3), \
             patch('bot.download_cover_thumb', new_callable=AsyncMock, return_value=None):
            await self.service.process(self.app, job)

        self.app.bot.send_document.assert_awaited_once()
        doc_cap = self.app.bot.send_document.await_args.kwargs['caption']
        self.assertIn('🎵 The Weeknd — Starboy', doc_cap)
        self.app.bot.send_audio.assert_awaited_once()
        self.assertEqual(self.app.bot.send_audio.await_args.kwargs['title'], 'Starboy')
        self.assertEqual(self.app.bot.send_audio.await_args.kwargs['performer'], 'The Weeknd')
        saved = self.store.get_track(1)
        self.assertEqual(saved['audio_file_id'], 'FILE_ID_123')
        self.assertEqual(self.store.counts(), {'success': 1})

    async def test_button_mode_shows_inline_button_and_callback_downloads_mp3(self):
        self.store.set_music_mode('button')
        self.store.enqueue(2, 11, ['https://www.instagram.com/reel/MUS2/'])
        job = self.store.take()
        track = {
            'title': 'Numb',
            'artist': 'Linkin Park',
            'source': 'shazam',
            'shazam_url': 'https://www.shazam.com/track/2',
            'cover_url': '',
            'audio_url': '',
        }

        async def fake_download(url, folder, cancelled, browser=''):
            f = folder / 'clip.mp4'
            f.write_bytes(b'video' * 500)
            return [f], ''

        with patch('bot.download', side_effect=fake_download), \
             patch('bot.identify_music', new_callable=AsyncMock, return_value=track):
            await self.service.process(self.app, job)

        self.app.bot.send_audio.assert_not_awaited()
        markup = self.app.bot.send_document.await_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, 'music_dl:1')
        self.assertEqual(markup.inline_keyboard[0][1].callback_data, 'music_var:1')
        self.assertEqual(markup.inline_keyboard[0][2].url, 'https://www.shazam.com/track/2')

        # Now simulate tapping the inline button
        query = SimpleNamespace(data='music_dl:1', answer=AsyncMock())
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
        )
        context = SimpleNamespace(application=self.app)

        async def fake_mp3(tr, out_dir, cancelled=None):
            p = Path(out_dir) / 'Linkin Park - Numb.mp3'
            p.write_bytes(b'ID3' + b'\x00' * 2048)
            return p, ''

        with patch('bot.download_music_mp3', side_effect=fake_mp3), \
             patch('bot.download_cover_thumb', new_callable=AsyncMock, return_value=None):
            await self.service.music_callback(update, context)

        query.answer.assert_awaited_once()
        self.app.bot.send_audio.assert_awaited_once()

    async def test_music_mode_command_updates_setting(self):
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
        )
        context = SimpleNamespace(application=self.app, args=['off'])
        await self.service.music_cmd(update, context)
        self.assertEqual(self.store.music_mode, 'off')
        self.app.bot.send_message.assert_awaited_once()

    async def test_large_batch_in_auto_mode_uses_button_instead_of_auto_mp3(self):
        urls = [f'https://www.instagram.com/reel/BIG{i}/' for i in range(6)]
        self.store.enqueue(3, 11, urls)
        job = self.store.take()
        track = {
            'title': 'Faded',
            'artist': 'Alan Walker',
            'source': 'shazam',
            'shazam_url': 'https://www.shazam.com/track/3',
            'cover_url': '',
            'audio_url': '',
        }

        async def fake_download(url, folder, cancelled, browser=''):
            f = folder / 'clip.mp4'
            f.write_bytes(b'video' * 500)
            return [f], ''

        with patch('bot.download', side_effect=fake_download), \
             patch('bot.identify_music', new_callable=AsyncMock, return_value=track):
            await self.service.process(self.app, job)

        self.app.bot.send_audio.assert_not_awaited()
        markup = self.app.bot.send_document.await_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, 'music_dl:1')

    async def test_album_with_music_in_button_mode_sends_followup_music_button(self):
        self.store.set_music_mode('button')
        self.store.enqueue(4, 11, ['https://www.instagram.com/p/ALBUM1/'])
        job = self.store.take()
        track = {
            'title': 'Yor-Yor',
            'artist': 'Sevara',
            'source': 'instagram',
            'shazam_url': '',
            'cover_url': '',
            'audio_url': 'https://cdn.example/song.m4a',
        }

        async def fake_download(url, folder, cancelled, browser=''):
            out = []
            for i in range(1, 3):
                p = folder / f'ALBUM_{i:03d}.jpg'
                p.write_bytes(b'\xff\xd8\xff' + b'0' * 500)
                out.append(p)
            return out, ''

        with patch('bot.download', side_effect=fake_download), \
             patch('bot.identify_music', new_callable=AsyncMock, return_value=track):
            await self.service.process(self.app, job)

        self.app.bot.send_media_group.assert_awaited_once()
        media = self.app.bot.send_media_group.await_args.kwargs['media']
        self.assertIn('🎵 Sevara — Yor-Yor', media[0].caption)
        self.app.bot.send_message.assert_awaited_once()
        self.assertIn('Sevara — Yor-Yor', self.app.bot.send_message.await_args.kwargs['text'])

    async def test_cached_audio_file_id_skips_redownload(self):
        track_id = self.store.save_track(
            None,
            {'title': 'Cached', 'artist': 'Tester', 'source': 'shazam', 'shazam_url': '', 'cover_url': '', 'audio_url': ''},
        )
        self.store.set_track_file_id(track_id, 'CACHED_TG_AUDIO_ID')
        query = SimpleNamespace(data=f'music_dl:{track_id}', answer=AsyncMock())
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
        )
        context = SimpleNamespace(application=self.app)

        with patch('bot.download_music_mp3', new_callable=AsyncMock) as mock_dl:
            await self.service.music_callback(update, context)

        mock_dl.assert_not_awaited()
        self.app.bot.send_audio.assert_awaited_once()
        self.assertEqual(self.app.bot.send_audio.await_args.kwargs['audio'], 'CACHED_TG_AUDIO_ID')

    async def test_direct_voice_message_recognizes_and_sends_mp3(self):
        status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        self.app.bot.send_message = AsyncMock(return_value=status_msg)

        async def fake_dl_to_drive(custom_path):
            Path(custom_path).write_bytes(b'OggS' + b'\x00' * 2048)

        voice = SimpleNamespace(
            file_size=4096,
            get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=fake_dl_to_drive))),
        )
        update = SimpleNamespace(
            update_id=99,
            effective_user=SimpleNamespace(id=11),
            effective_chat=SimpleNamespace(id=11, type='private'),
            effective_message=SimpleNamespace(audio=None, voice=voice, video=None, video_note=None),
        )
        context = SimpleNamespace(application=self.app)
        track = {
            'title': 'Lovely',
            'artist': 'Billie Eilish',
            'source': 'shazam',
            'shazam_url': 'https://www.shazam.com/track/99',
            'cover_url': '',
            'audio_url': '',
        }

        async def fake_mp3(tr, out_dir, cancelled=None):
            p = Path(out_dir) / 'Billie Eilish - Lovely.mp3'
            p.write_bytes(b'ID3' + b'\x00' * 2048)
            return p, ''

        with patch('bot.identify_music', new_callable=AsyncMock, return_value=track), \
             patch('bot.download_music_mp3', side_effect=fake_mp3), \
             patch('bot.download_cover_thumb', new_callable=AsyncMock, return_value=None), \
             patch('bot.search_music_variants', new_callable=AsyncMock, return_value=[]):
            await self.service.direct_media(update, context)

        self.app.bot.send_audio.assert_awaited_once()
        status_msg.delete.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
