from __future__ import annotations

from pathlib import Path
import sqlite3
from datetime import datetime, timezone
import threading


class StateDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        # Multiple threads share this connection (scheduled sync, manual sync,
        # request handlers); wait for a busy writer instead of failing.
        self.conn.execute('PRAGMA busy_timeout=10000')
        self._lock = threading.RLock()
        self.conn.executescript('''
        CREATE TABLE IF NOT EXISTS albums (
          id TEXT PRIMARY KEY,
          category TEXT NOT NULL,
          title TEXT NOT NULL,
          episode_count INTEGER NOT NULL DEFAULT 0,
          ended INTEGER NOT NULL DEFAULT 0,
          directory TEXT NOT NULL DEFAULT '',
          last_checked_at TEXT,
          last_changed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS episodes (
          album_id TEXT NOT NULL,
          episode INTEGER NOT NULL,
          path TEXT NOT NULL,
          status TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          size_bytes INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(album_id, episode)
        );
        ''')
        self.conn.commit()
        self._migrate()
        self._migrate_text_ids()

    def _migrate(self) -> None:
        cols = {row[1] for row in self.conn.execute('PRAGMA table_info(albums)')}
        if 'directory' not in cols:
            self.conn.execute("ALTER TABLE albums ADD COLUMN directory TEXT NOT NULL DEFAULT ''")
            self.conn.commit()
        ep_cols = {row[1] for row in self.conn.execute('PRAGMA table_info(episodes)')}
        if 'size_bytes' not in ep_cols:
            self.conn.execute('ALTER TABLE episodes ADD COLUMN size_bytes INTEGER NOT NULL DEFAULT 0')
            self.conn.commit()

    def _migrate_text_ids(self) -> None:
        """旧库的 albums.id / album_id 是 INTEGER PRIMARY KEY（数字 ID）。
        新站换成 24 位十六进制字符串 ID，SQLite 的 INTEGER PRIMARY KEY 存不了
        非数字文本，所以整表重建一次，把旧 ID 按文本原样迁过去。"""
        cols = {row[1]: row[2] for row in self.conn.execute('PRAGMA table_info(albums)')}
        if str(cols.get('id', '')).upper() == 'TEXT':
            return
        self.conn.executescript('''
        ALTER TABLE albums RENAME TO albums_legacy;
        ALTER TABLE episodes RENAME TO episodes_legacy;
        CREATE TABLE albums (
          id TEXT PRIMARY KEY,
          category TEXT NOT NULL,
          title TEXT NOT NULL,
          episode_count INTEGER NOT NULL DEFAULT 0,
          ended INTEGER NOT NULL DEFAULT 0,
          directory TEXT NOT NULL DEFAULT '',
          last_checked_at TEXT,
          last_changed_at TEXT
        );
        CREATE TABLE episodes (
          album_id TEXT NOT NULL,
          episode INTEGER NOT NULL,
          path TEXT NOT NULL,
          status TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          size_bytes INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(album_id, episode)
        );
        INSERT INTO albums(id, category, title, episode_count, ended, directory,
                           last_checked_at, last_changed_at)
          SELECT CAST(id AS TEXT), category, title, episode_count, ended, directory,
                 last_checked_at, last_changed_at FROM albums_legacy;
        INSERT INTO episodes(album_id, episode, path, status, updated_at, size_bytes)
          SELECT CAST(album_id AS TEXT), episode, path, status, updated_at, size_bytes
          FROM episodes_legacy;
        DROP TABLE albums_legacy;
        DROP TABLE episodes_legacy;
        ''')
        self.conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def upsert_album(self, album_id, category: str, title: str,
                     episode_count: int, ended: bool, directory: str = '') -> None:
        album_id = str(album_id)
        now = self._now()
        with self._lock:
            self.conn.execute('''
              INSERT INTO albums(id,category,title,episode_count,ended,directory,last_checked_at,last_changed_at)
              VALUES(?,?,?,?,?,?,?,?)
              ON CONFLICT(id) DO UPDATE SET category=excluded.category,title=excluded.title,
                episode_count=excluded.episode_count,ended=excluded.ended,
                directory=CASE WHEN excluded.directory != '' THEN excluded.directory ELSE albums.directory END,
                last_checked_at=excluded.last_checked_at,
                last_changed_at=CASE WHEN albums.episode_count != excluded.episode_count OR albums.ended != excluded.ended
                  THEN excluded.last_changed_at ELSE albums.last_changed_at END
            ''', (album_id, category, title, episode_count, int(ended), directory, now, now))
            self.conn.commit()

    def mark_episode(self, album_id, episode: int, path: str, status: str,
                     size_bytes: int = 0) -> None:
        album_id = str(album_id)
        with self._lock:
            self.conn.execute('''
              INSERT INTO episodes(album_id,episode,path,status,updated_at,size_bytes) VALUES(?,?,?,?,?,?)
              ON CONFLICT(album_id,episode) DO UPDATE SET path=excluded.path,status=excluded.status,
                updated_at=excluded.updated_at,size_bytes=excluded.size_bytes
            ''', (album_id, episode, path, status, self._now(), max(0, int(size_bytes))))
            self.conn.commit()

    def clear_episodes(self, album_id) -> int:
        """清掉一张专辑的全部剧集记录（重建分类后按实际文件重新登记）。"""
        album_id = str(album_id)
        with self._lock:
            cur = self.conn.execute('DELETE FROM episodes WHERE album_id=?', (album_id,))
            self.conn.commit()
            return cur.rowcount

    def episode_done(self, album_id, episode: int) -> bool:
        with self._lock:
            row = self.conn.execute(
                'SELECT status,path FROM episodes WHERE album_id=? AND episode=?',
                (str(album_id), episode)).fetchone()
            return bool(row and row['status'] == 'done' and Path(row['path']).exists())

    def episode_row(self, album_id, episode: int) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(
                'SELECT * FROM episodes WHERE album_id=? AND episode=?',
                (str(album_id), episode)).fetchone()

    def episode_failed_at(self, album_id, episode: int) -> str | None:
        with self._lock:
            row = self.conn.execute(
                'SELECT status,updated_at FROM episodes WHERE album_id=? AND episode=?',
                (str(album_id), episode)).fetchone()
            return row['updated_at'] if row and row['status'] == 'failed' else None

    def album_row(self, album_id) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute('SELECT * FROM albums WHERE id=?',
                                     (str(album_id),)).fetchone()

    def rekey_album(self, old_id, new_id) -> bool:
        """把旧专辑（数字 ID）的整行记录与剧集记录改挂到新 ID（新站十六进制 ID），
        这样复用旧目录时 WebUI 不会同一部剧出现两行。"""
        old_id, new_id = str(old_id), str(new_id)
        if old_id == new_id:
            return False
        with self._lock:
            row = self.conn.execute('SELECT * FROM albums WHERE id=?', (old_id,)).fetchone()
            if not row or self.conn.execute('SELECT 1 FROM albums WHERE id=?', (new_id,)).fetchone():
                return False
            if self.conn.execute('SELECT 1 FROM episodes WHERE album_id=?', (new_id,)).fetchone():
                return False
            self.conn.execute('''
              INSERT INTO albums(id,category,title,episode_count,ended,directory,last_checked_at,last_changed_at)
              VALUES(?,?,?,?,?,?,?,?)
            ''', (new_id, row['category'], row['title'], row['episode_count'], row['ended'],
                  row['directory'], row['last_checked_at'], row['last_changed_at']))
            self.conn.execute('UPDATE episodes SET album_id=? WHERE album_id=?', (new_id, old_id))
            self.conn.execute('DELETE FROM albums WHERE id=?', (old_id,))
            self.conn.commit()
            return True

    def delete_album(self, album_id) -> bool:
        """删除一张专辑及其剧集记录（旧版按单条视频建的错误目录迁移后清理）。"""
        album_id = str(album_id)
        with self._lock:
            cur = self.conn.execute('DELETE FROM albums WHERE id=?', (album_id,))
            self.conn.execute('DELETE FROM episodes WHERE album_id=?', (album_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def album_is_complete(self, album_id, episode_count: int) -> bool:
        with self._lock:
            rows = self.conn.execute(
                'SELECT episode,path,status FROM episodes WHERE album_id=?',
                (str(album_id),)).fetchall()
            done = {row['episode']: row['path'] for row in rows if row['status'] == 'done'}
            if episode_count < 1 or len(done) < episode_count:
                return False
            return all(number in done and Path(done[number]).exists()
                       for number in range(1, episode_count + 1))

    def unfinished_albums(self) -> list[dict]:
        with self._lock:
            return [dict(x) for x in self.conn.execute(
                'SELECT * FROM albums WHERE ended=0 ORDER BY id')]

    # ---- WebUI query methods ----

    def all_albums(self, category: str | None = None,
                   status: str | None = None,
                   search: str | None = None) -> list[dict]:
        query = '''
          SELECT a.*,
            COALESCE(e.done_count, 0) AS done_count,
            COALESCE(e.failed_count, 0) AS failed_count
          FROM albums a
          LEFT JOIN (
            SELECT album_id,
              SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_count,
              SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_count
            FROM episodes GROUP BY album_id
          ) e ON a.id = e.album_id
          WHERE 1=1
        '''
        params: list = []
        if category:
            query += ' AND a.category = ?'
            params.append(category)
        if search:
            query += ' AND a.title LIKE ?'
            params.append(f'%{search}%')
        if status == 'done':
            query += (' AND a.ended = 1 AND COALESCE(e.done_count, 0) >= a.episode_count'
                      ' AND a.episode_count > 0')
        elif status == 'failed':
            query += ' AND COALESCE(e.failed_count, 0) > 0'
        elif status == 'downloading':
            query += ' AND (a.ended = 0 OR COALESCE(e.done_count, 0) < a.episode_count)'
        query += ' ORDER BY a.last_checked_at DESC'
        with self._lock:
            return [dict(row) for row in self.conn.execute(query, params)]

    def album_with_episodes(self, album_id) -> dict | None:
        album_id = str(album_id)
        with self._lock:
            album = self.album_row(album_id)
            if not album:
                return None
            result = dict(album)
            episodes = self.conn.execute(
                'SELECT episode, path, status, updated_at, size_bytes '
                'FROM episodes WHERE album_id=? ORDER BY episode',
                (album_id,)).fetchall()
            result['episodes'] = [dict(e) for e in episodes]
            done = sum(1 for e in episodes if e['status'] == 'done')
            failed = sum(1 for e in episodes if e['status'] == 'failed')
            result['done_count'] = done
            result['failed_count'] = failed
            return result

    def dashboard_stats(self) -> dict:
        with self._lock:
            albums = self.conn.execute('SELECT COUNT(*) AS c FROM albums').fetchone()['c']
            total = self.conn.execute(
                'SELECT COALESCE(SUM(episode_count), 0) AS c FROM albums').fetchone()['c']
            done = self.conn.execute(
                "SELECT COUNT(*) AS c FROM episodes WHERE status='done'").fetchone()['c']
            failed = self.conn.execute(
                "SELECT COUNT(*) AS c FROM episodes WHERE status='failed'").fetchone()['c']
            ended = self.conn.execute(
                'SELECT COUNT(*) AS c FROM albums WHERE ended=1').fetchone()['c']
            complete = self.conn.execute('''
                SELECT COUNT(*) AS c FROM albums a
                JOIN (SELECT album_id, SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS d
                      FROM episodes GROUP BY album_id) e ON e.album_id = a.id
                WHERE a.episode_count > 0 AND e.d >= a.episode_count
            ''').fetchone()['c']
            bytes_total = self.conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS c FROM episodes WHERE status='done'"
            ).fetchone()['c']
            categories = [row['category'] for row in self.conn.execute(
                'SELECT DISTINCT category FROM albums ORDER BY category')]
            return {
                'albums': albums,
                'total_episodes': total,
                'done_episodes': done,
                'failed_episodes': failed,
                'ended_albums': ended,
                'complete_albums': complete,
                'downloaded_bytes': bytes_total,
                'categories': categories,
            }

    def episode_stats(self, album_id) -> dict:
        """Per-album counters plus the most recent episode activity."""
        with self._lock:
            row = self.conn.execute('''
                SELECT
                  SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                  MAX(CASE WHEN status='done' THEN updated_at END) AS last_done_at,
                  COALESCE(SUM(CASE WHEN status='done' THEN size_bytes ELSE 0 END), 0) AS bytes
                FROM episodes WHERE album_id=?
            ''', (str(album_id),)).fetchone()
            return {
                'done': row['done'] or 0,
                'failed': row['failed'] or 0,
                'last_done_at': row['last_done_at'],
                'downloaded_bytes': row['bytes'] or 0,
            }

    def reset_failed(self, album_id=None) -> int:
        with self._lock:
            if album_id is not None:
                cur = self.conn.execute(
                    "DELETE FROM episodes WHERE album_id=? AND status='failed'",
                    (str(album_id),))
            else:
                cur = self.conn.execute(
                    "DELETE FROM episodes WHERE status='failed'")
            self.conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self.conn.close()
