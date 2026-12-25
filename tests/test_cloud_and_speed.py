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
from downloader import resolve_share_url
from store import Store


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
