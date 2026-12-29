"""Durable, single-owner job queue and download history. Accessed only on the asyncio main thread."""
import json
import sqlite3


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE,
          chat INTEGER NOT NULL, notified INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, batch INTEGER NOT NULL,
          url TEXT NOT NULL, state TEXT DEFAULT 'pending', note TEXT DEFAULT '',
          UNIQUE(batch, url));
        CREATE TABLE IF NOT EXISTS deliveries(job INTEGER, digest TEXT, PRIMARY KEY(job,digest));
        CREATE TABLE IF NOT EXISTS media_numbers(job INTEGER, digest TEXT, number INTEGER NOT NULL,
          PRIMARY KEY(job,digest));
        CREATE TABLE IF NOT EXISTS tracks(id INTEGER PRIMARY KEY, job INTEGER,
          title TEXT NOT NULL, artist TEXT NOT NULL, source TEXT DEFAULT '',
          shazam_url TEXT DEFAULT '', cover_url TEXT DEFAULT '',
          audio_url TEXT DEFAULT '', audio_file_id TEXT DEFAULT '',
          duration INTEGER DEFAULT 0, page_url TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS yt_items(id INTEGER PRIMARY KEY,
          url TEXT NOT NULL, video_id TEXT DEFAULT '', title TEXT NOT NULL,
          channel TEXT DEFAULT '', duration INTEGER DEFAULT 0,
          thumbnail TEXT DEFAULT '', formats_json TEXT DEFAULT '[]',
          created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS downloads(id INTEGER PRIMARY KEY,
          kind TEXT NOT NULL, title TEXT NOT NULL, url TEXT DEFAULT '',
          quality TEXT DEFAULT '', size_bytes INTEGER DEFAULT 0,
          state TEXT NOT NULL, note TEXT DEFAULT '',
          created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        ''')
        # Safely migrate existing tracks tables without losing saved items.
        track_cols = {row['name'] for row in self.db.execute('PRAGMA table_info(tracks)').fetchall()}
        if 'duration' not in track_cols:
            self.db.execute('ALTER TABLE tracks ADD COLUMN duration INTEGER DEFAULT 0')
        if 'page_url' not in track_cols:
            self.db.execute("ALTER TABLE tracks ADD COLUMN page_url TEXT DEFAULT ''")
        self.db.execute("UPDATE jobs SET state='pending' WHERE state='running'")
        self.db.execute("UPDATE downloads SET state='failed', note='Qayta ishga tushganda uzilgan' WHERE state='downloading'")
        self.db.commit()
        # Upgrade existing queues without resetting numbering after files were sent.
        old = self.db.execute('SELECT d.job,d.digest FROM deliveries d LEFT JOIN media_numbers n '
                              'ON n.job=d.job AND n.digest=d.digest WHERE n.job IS NULL '
                              'ORDER BY d.job,d.rowid').fetchall()
        for item in old:
            self.media_number(item['job'], item['digest'])

    @property
    def owner(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='owner'").fetchone()
        return int(row[0]) if row else None

    def claim(self, user):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES('owner', ?)", (str(user),))
        return self.owner == user

    def enqueue(self, update_id, chat, urls):
        old = self.db.execute('SELECT id FROM batches WHERE update_id=?', (update_id,)).fetchone()
        if old:
            return old[0], 0
        pending = self.db.execute("SELECT count(*) FROM jobs WHERE state IN ('pending','running')").fetchone()[0]
        if pending + len(urls) > 2000:
            raise ValueError('Navbat to‘lib qoldi. Hozirgi yuklashlar tugashini kuting.')
        with self.db:
            batch = self.db.execute('INSERT INTO batches(update_id,chat) VALUES(?,?)', (update_id, chat)).lastrowid
            self.db.executemany('INSERT INTO jobs(batch,url) VALUES(?,?)', [(batch, u) for u in urls])
        return batch, len(urls)

    def take(self):
        row = self.db.execute("SELECT jobs.*, batches.chat FROM jobs JOIN batches ON batches.id=jobs.batch WHERE state='pending' ORDER BY jobs.id LIMIT 1").fetchone()
        if row:
            self.set_state(row['id'], 'running')
        return row

    def set_state(self, job, state, note=''):
        with self.db:
            self.db.execute('UPDATE jobs SET state=?,note=? WHERE id=?', (state, note, job))

    def cancel(self):
        with self.db:
            result = self.db.execute("UPDATE jobs SET state='cancelled',note='Foydalanuvchi to‘xtatdi' WHERE state IN ('pending','running')")
        return result.rowcount

    def counts(self):
        return dict(self.db.execute('SELECT state,count(*) FROM jobs GROUP BY state').fetchall())

    def failures(self):
        rows = self.db.execute("SELECT j.url FROM jobs j WHERE j.state IN ('failed','partial') AND j.id=(SELECT MAX(k.id) FROM jobs k WHERE k.url=j.url) ORDER BY j.id DESC LIMIT 1000").fetchall()
        return [r[0] for r in rows]

    def delivered(self, job, digest):
        return self.db.execute('SELECT 1 FROM deliveries WHERE job=? AND digest=?', (job,digest)).fetchone() is not None

    def mark_delivered(self, job, digest):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?)', (job,digest))

    def media_number(self, job, digest):
        """Reserve a stable, per-batch number before sending, including after restart."""
        with self.db:
            existing = self.db.execute('SELECT number FROM media_numbers WHERE job=? AND digest=?',
                                       (job, digest)).fetchone()
            if existing:
                return existing[0]
            batch = self.db.execute('SELECT batch FROM jobs WHERE id=?', (job,)).fetchone()[0]
            number = self.db.execute('SELECT COALESCE(MAX(n.number),0)+1 FROM media_numbers n '
                                     'JOIN jobs j ON j.id=n.job WHERE j.batch=?', (batch,)).fetchone()[0]
            self.db.execute('INSERT INTO media_numbers VALUES(?,?,?)', (job, digest, number))
            return number

    def requeue_running(self, job):
        with self.db:
            self.db.execute("UPDATE jobs SET state='pending' WHERE id=? AND state='running'", (job,))

    def finished(self):
        return self.db.execute("SELECT * FROM batches WHERE notified=0 AND NOT EXISTS(SELECT 1 FROM jobs WHERE batch=batches.id AND state IN ('pending','running')) ORDER BY id").fetchall()

    def report(self, batch):
        return self.db.execute('SELECT url,state,note FROM jobs WHERE batch=? ORDER BY id', (batch,)).fetchall()

    def notified(self, batch):
        with self.db:
            self.db.execute('UPDATE batches SET notified=1 WHERE id=?', (batch,))

    def batch_size(self, batch):
        row = self.db.execute('SELECT count(*) FROM jobs WHERE batch=?', (batch,)).fetchone()
        return int(row[0]) if row else 0

    @property
    def music_mode(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='music_mode'").fetchone()
        val = row[0] if row else 'auto'
        return val if val in ('auto', 'all', 'button', 'off') else 'auto'

    def set_music_mode(self, mode):
        if mode not in ('auto', 'all', 'button', 'off'):
            raise ValueError('Noto‘g‘ri rejim')
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('music_mode', ?)", (mode,))

    def save_track(self, job_id, track):
        with self.db:
            cur = self.db.execute(
                'INSERT INTO tracks(job,title,artist,source,shazam_url,cover_url,audio_url,duration,page_url) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    job_id,
                    track.get('title', ''),
                    track.get('artist', ''),
                    track.get('source', ''),
                    track.get('shazam_url', ''),
                    track.get('cover_url', ''),
                    track.get('audio_url', ''),
                    int(track.get('duration') or 0),
                    track.get('page_url', ''),
                ),
            )
            return cur.lastrowid

    def get_track(self, track_id):
        row = self.db.execute('SELECT * FROM tracks WHERE id=?', (track_id,)).fetchone()
        return dict(row) if row else None

    def set_track_file_id(self, track_id, file_id):
        if not file_id:
            return
        with self.db:
            self.db.execute('UPDATE tracks SET audio_file_id=? WHERE id=?', (file_id, track_id))

    def save_yt_item(self, info):
        with self.db:
            cur = self.db.execute(
                'INSERT INTO yt_items(url,video_id,title,channel,duration,thumbnail,formats_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (
                    info.get('url', ''),
                    info.get('video_id', ''),
                    info.get('title', ''),
                    info.get('channel', ''),
                    int(info.get('duration') or 0),
                    info.get('thumbnail', ''),
                    json.dumps(info.get('formats') or [], ensure_ascii=False),
                ),
            )
            return cur.lastrowid

    def get_yt_item(self, item_id):
        row = self.db.execute('SELECT * FROM yt_items WHERE id=?', (item_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data['formats'] = json.loads(data.get('formats_json') or '[]')
        except Exception:
            data['formats'] = []
        return data

    def log_download(self, kind, title, url='', quality='', size_bytes=0, state='downloading', note=''):
        with self.db:
            cur = self.db.execute(
                'INSERT INTO downloads(kind,title,url,quality,size_bytes,state,note) VALUES(?,?,?,?,?,?,?)',
                (kind, title[:200], url, quality, int(size_bytes or 0), state, note[:200]),
            )
            return cur.lastrowid

    def update_download(self, dl_id, state, quality=None, size_bytes=None, note=''):
        if not dl_id:
            return
        fields = ['state=?', 'note=?']
        params = [state, note[:200]]
        if quality is not None:
            fields.append('quality=?')
            params.append(quality)
        if size_bytes is not None:
            fields.append('size_bytes=?')
            params.append(int(size_bytes or 0))
        params.append(dl_id)
        with self.db:
            self.db.execute(f"UPDATE downloads SET {', '.join(fields)} WHERE id=?", params)

    def active_downloads(self):
        rows = self.db.execute(
            "SELECT * FROM downloads WHERE state='downloading' ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_downloads(self, limit=10, offset=0):
        total = self.db.execute('SELECT count(*) FROM downloads').fetchone()[0]
        rows = self.db.execute(
            'SELECT * FROM downloads ORDER BY id DESC LIMIT ? OFFSET ?',
            (int(limit), int(offset)),
        ).fetchall()
        return [dict(r) for r in rows], int(total)
