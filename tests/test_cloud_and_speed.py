"""Tests for cloud env config, health server, cookies support, and 3x concurrent prefetch."""
import asyncio
import base64
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import InstaBot, load_runtime_config, start_health_server, sync_env_cookies
from core import parse_links
from downloader import (
    _ext_from_response,
    _extract_media_items,
    _find_polaris_media,
    _gallery_dl_args,
    _normalize_images,
    _shortcode_to_pk,
    resolve_share_url,
)
from store import Store


class PhotoAlbumDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_webp_converted_to_jpeg(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            webp = folder / 'ABC_001.webp'
            Image.new('RGBA', (32, 32), (255, 0, 0, 255)).save(webp, format='WEBP')
            _normalize_images(folder)
            self.assertFalse(webp.exists())
            jpg = folder / 'ABC_001.jpg'
            self.assertTrue(jpg.is_file())
            self.assertTrue(jpg.read_bytes().startswith(b'\xff\xd8\xff'))

    async def test_carousel_images_sent_together_as_one_media_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'q.sqlite')
            store.enqueue(1, 10, ['https://www.instagram.com/p/CAROUSEL/'])
            job = store.take()
            service = InstaBot({'send_interval': 0.0}, store)
            app = SimpleNamespace(bot=SimpleNamespace(
                send_media_group=AsyncMock(),
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
                send_message=AsyncMock(),
            ))

            async def fake_download(url, folder, cancelled, browser=''):
                out = []
                for i in range(1, 4):
                    p = folder / f'CAROUSEL_{i:03d}.jpg'
                    p.write_bytes(f'img-{i}'.encode())
                    out.append(p)
                return out, ''

            with patch('bot.DATA', root), patch('bot.download', side_effect=fake_download):
                await service.process(app, job)

            app.bot.send_media_group.assert_awaited_once()
            app.bot.send_photo.assert_not_awaited()
            app.bot.send_document.assert_not_awaited()
            media = app.bot.send_media_group.await_args.kwargs['media']
            self.assertEqual(len(media), 3)
            self.assertEqual(media[0].caption, '📥 #1–#3\nhttps://www.instagram.com/p/CAROUSEL/')
            self.assertIsNone(media[1].caption)
            self.assertEqual(store.counts(), {'success': 1})
            store.db.close()

    async def test_single_image_sent_as_photo_not_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'q.sqlite')
            store.enqueue(1, 10, ['https://www.instagram.com/p/SINGLE/'])
            job = store.take()
            service = InstaBot({'send_interval': 0.0}, store)
            app = SimpleNamespace(bot=SimpleNamespace(
                send_media_group=AsyncMock(),
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
                send_message=AsyncMock(),
            ))

            async def fake_download(url, folder, cancelled, browser=''):
                p = folder / 'SINGLE_001.jpg'
                p.write_bytes(b'\xff\xd8\xff\xe0single')
                return [p], ''

            with patch('bot.DATA', root), patch('bot.download', side_effect=fake_download):
                await service.process(app, job)

            app.bot.send_photo.assert_awaited_once()
            app.bot.send_media_group.assert_not_awaited()
            app.bot.send_document.assert_not_awaited()
            self.assertEqual(app.bot.send_photo.await_args.kwargs['caption'], '📥 #1\nhttps://www.instagram.com/p/SINGLE/')
            self.assertEqual(store.counts(), {'success': 1})
            store.db.close()

    async def test_eleven_images_split_into_album_of_ten_and_one_photo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'q.sqlite')
            store.enqueue(1, 10, ['https://www.instagram.com/p/ELEVEN/'])
            job = store.take()
            service = InstaBot({'send_interval': 0.0}, store)
            app = SimpleNamespace(bot=SimpleNamespace(
                send_media_group=AsyncMock(),
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
                send_message=AsyncMock(),
            ))

            async def fake_download(url, folder, cancelled, browser=''):
                out = []
                for i in range(1, 12):
                    p = folder / f'ELEVEN_{i:03d}.jpg'
                    p.write_bytes(f'img-{i}'.encode())
                    out.append(p)
                return out, ''

            with patch('bot.DATA', root), patch('bot.download', side_effect=fake_download):
                await service.process(app, job)

            app.bot.send_media_group.assert_awaited_once()
            self.assertEqual(len(app.bot.send_media_group.await_args.kwargs['media']), 10)
            app.bot.send_photo.assert_awaited_once()
            self.assertEqual(app.bot.send_photo.await_args.kwargs['caption'], '📥 #11\nhttps://www.instagram.com/p/ELEVEN/')
            self.assertEqual(store.counts(), {'success': 1})
            store.db.close()


class InstagramWebPhotoTests(unittest.IsolatedAsyncioTestCase):
    def test_shortcode_to_pk_and_long_shortcode(self):
        self.assertEqual(_shortcode_to_pk('DePYFENilcR'), '4003524494991447825')
        self.assertEqual(_shortcode_to_pk('DePYFENilcR' + 'A' * 28), '4003524494991447825')

    def test_extract_single_photo_and_fallback_host(self):
        product = {
            'media_type': 1,
            'display_uri': 'https://scontent.cdninstagram.com/fallback.jpg',
            'image_versions2': {
                'candidates': [
                    {'url': 'https://instagram.ftas2-2.fna.fbcdn.net/full.webp'},
                    {'url': 'https://instagram.ftas2-2.fna.fbcdn.net/small.webp'},
                ]
            },
        }
        items = _extract_media_items(product)
        self.assertEqual(
            items,
            [(
                'image',
                [
                    'https://instagram.ftas2-2.fna.fbcdn.net/full.webp',
                    'https://scontent.cdninstagram.com/fallback.jpg',
                ],
            )],
        )

    def test_extract_mixed_carousel_preserves_order_and_picks_best_res(self):
        product = {
            'carousel_media': [
                {
                    'media_type': 1,
                    'image_versions2': {
                        'candidates': [
                            {'url': 'https://cdn.example/small.jpg', 'width': 480, 'height': 480},
                            {'url': 'https://cdn.example/large.jpg', 'width': 1080, 'height': 1350},
                        ]
                    },
                },
                {
                    'media_type': 2,
                    'video_versions': [
                        {'url': 'https://cdn.example/vid_sd.mp4', 'width': 480, 'height': 854},
                        {'url': 'https://cdn.example/vid_hd.mp4', 'width': 1080, 'height': 1920},
                    ],
                },
            ]
        }
        items = _extract_media_items(product)
        self.assertEqual(items[0], ('image', ['https://cdn.example/large.jpg']))
        self.assertEqual(items[1], ('video', ['https://cdn.example/vid_hd.mp4', 'https://cdn.example/vid_sd.mp4']))

    def test_ext_from_response_prefers_content_type_and_handles_dst_jpg(self):
        self.assertEqual(_ext_from_response('image/jpeg; charset=utf-8', 'https://x/a.webp', 'image'), '.jpg')
        self.assertEqual(_ext_from_response('image/webp', 'https://x/a.webp', 'image'), '.webp')
        self.assertEqual(_ext_from_response('', 'https://x/a.webp?stp=dst-jpg_e35', 'image'), '.jpg')
        self.assertEqual(_ext_from_response('video/mp4', 'https://x/v', 'video'), '.mp4')

    def test_find_polaris_media_in_nested_sjs(self):
        nested = {'require': [['RelayPrefetchedStreamCache', [{'__bbox': {'result': {'data': {
            'xig_polaris_media': {'if_not_gated_logged_out': {'pk': '12345', 'media_type': 1}}
        }}}}]]]}
        self.assertEqual(_find_polaris_media(nested), {'pk': '12345', 'media_type': 1})

    def test_gallery_dl_filename_uses_instagram_fields(self):
        args = _gallery_dl_args('https://www.instagram.com/p/ABC/', Path('/tmp/x'))
        self.assertIn('{post_shortcode|post_id|media_id}_{num:03}.{extension}', args)

    async def test_download_uses_ig_web_for_public_photo_post(self):
        import downloader

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            async def fake_web(url, directory, cancelled):
                out = directory / 'ABC_001.jpg'
                out.write_bytes(b'\xff\xd8\xff\xe0jpg')
                return [out], ''

            with patch('downloader._download_instagram_web', side_effect=fake_web) as mock_web, \
                 patch('downloader._run_tool', new_callable=AsyncMock) as mock_tool:
                files, reason = await downloader.download('https://www.instagram.com/p/ABC/', folder, asyncio.Event())

            mock_web.assert_awaited_once()
            mock_tool.assert_not_awaited()
            self.assertEqual([p.name for p in files], ['ABC_001.jpg'])
            self.assertEqual(reason, '')


class ShareLinkTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_share_and_username_prefixed_links(self):
        text = (
            'https://www.instagram.com/share/G9KLkF-v3\n'
            'https://www.instagram.com/share/reel/XYZ_123/?igsh=abc\n'
            'https://www.instagram.com/davadev/reel/DhQMPAyo3aJ/?utm_source=ig\n'
            'https://www.instagram.com/onlyprofile/'
        )
        links, ignored = parse_links(text)
        self.assertEqual(
            links,
            [
                'https://www.instagram.com/share/G9KLkF-v3',
                'https://www.instagram.com/share/reel/XYZ_123',
                'https://www.instagram.com/reel/DhQMPAyo3aJ/',
            ],
        )
        self.assertEqual(ignored, 1)

    async def test_resolve_share_url_follows_redirect(self):
        with patch('downloader._resolve_share_sync', return_value='https://www.instagram.com/reel/DhQMPAyo3aJ/'):
            resolved = await resolve_share_url('https://www.instagram.com/share/G9KLkF-v3')
        self.assertEqual(resolved, 'https://www.instagram.com/reel/DhQMPAyo3aJ/')


class CloudConfigTests(unittest.TestCase):
    def test_load_runtime_config_from_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                'BOT_TOKEN': '123456:TEST_TOKEN_ABCDEF',
                'OWNER_ID': '5543393705',
                'PREFETCH_CONCURRENCY': '4',
                'SEND_INTERVAL': '0.25',
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = load_runtime_config(Path(tmp))
                self.assertEqual(cfg['token'], '123456:TEST_TOKEN_ABCDEF')
                self.assertEqual(cfg['owner_id'], 5543393705)
                self.assertEqual(cfg['prefetch'], 4)
                self.assertAlmostEqual(cfg['send_interval'], 0.25)

    def test_sync_env_cookies_writes_secure_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = b'# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc\n'
            b64 = base64.b64encode(raw).decode('ascii')
            with patch.dict(os.environ, {'INSTAGRAM_COOKIES_B64': b64}, clear=False):
                sync_env_cookies(Path(tmp))
            cookies = Path(tmp) / 'cookies.txt'
            self.assertTrue(cookies.is_file())
            self.assertEqual(cookies.read_bytes(), raw)
            self.assertEqual(cookies.stat().st_mode & 0o777, 0o600)


class CloudRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_server_returns_200_ok(self):
        server = await start_health_server(port=0, host='127.0.0.1')
        try:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            writer.write(b'GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n')
            await writer.drain()
            raw = await reader.read(1024)
            writer.close()
            await writer.wait_closed()
            self.assertIn(b'HTTP/1.1 200 OK', raw)
            self.assertTrue(raw.endswith(b'OK\n'))
        finally:
            server.close()
            await server.wait_closed()

    async def test_three_way_concurrent_prefetch_preserves_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'q.sqlite')
            store.enqueue(1, 10, [
                'https://www.instagram.com/p/ONE/',
                'https://www.instagram.com/p/TWO/',
                'https://www.instagram.com/p/THREE/',
            ])
            service = InstaBot({'prefetch': 3, 'send_interval': 0.0}, store)
            app = SimpleNamespace(bot=SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock()))
            started = set()
            all_three_running = asyncio.Event()
            delivered = []
            done = asyncio.Event()

            async def fake_download(url, folder, cancelled, browser=''):
                started.add(url)
                if len(started) == 3:
                    all_three_running.set()
                await asyncio.wait_for(all_three_running.wait(), 2)
                f = folder / 'clip.mp4'
                f.write_bytes(url.encode())
                return [f], ''

            async def fake_send(**kwargs):
                delivered.append(kwargs['caption'])
                if len(delivered) == 3:
                    service.stop.set()
                    done.set()

            app.bot.send_document.side_effect = fake_send
            with patch('bot.DATA', root), patch('bot.download', side_effect=fake_download):
                worker = asyncio.create_task(service.worker(app))
                await asyncio.wait_for(done.wait(), 3)
                await asyncio.wait_for(worker, 2)

            self.assertEqual(
                [line.splitlines()[0] for line in delivered],
                ['📥 #1', '📥 #2', '📥 #3'],
            )
            self.assertIn('ONE', delivered[0])
            self.assertIn('TWO', delivered[1])
            self.assertIn('THREE', delivered[2])
            store.db.close()


if __name__ == '__main__':
    unittest.main()
