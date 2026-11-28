"""Persistent cloud backup jobs shared by the recorder, uploader and web UI."""

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

JOB_NAME = re.compile(r'(\d{19})-ch([123])-event')
DEFAULT_SETTINGS = {'pending_gb': 1, 'min_free_gb': 2}
FINISHED = ('uploaded', 'verified')


class BackupStore:
    def __init__(self, data):
        self.data = Path(data)
        self.folder = self.data / 'cloud-backup'
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.folder / 'uploads.sqlite'
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS uploads (name TEXT PRIMARY KEY, remote TEXT, completed REAL);
                CREATE TABLE IF NOT EXISTS jobs (
                    name TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'waiting',
                    remote TEXT DEFAULT '', error TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
                    remux_failures INTEGER DEFAULT 0, next_retry REAL DEFAULT 0,
                    completed REAL, updated REAL DEFAULT 0, local_deleted INTEGER DEFAULT 0,
                    metadata TEXT DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS files (
                    job TEXT, name TEXT, size INTEGER, sha1 TEXT, state TEXT DEFAULT 'waiting',
                    PRIMARY KEY(job, name));
                CREATE TABLE IF NOT EXISTS values_store (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS losses (
                    name TEXT PRIMARY KEY, reason TEXT, time REAL);
                CREATE TABLE IF NOT EXISTS notices (
                    kind TEXT PRIMARY KEY, active INTEGER, since REAL, sent REAL DEFAULT 0,
                    detail TEXT DEFAULT '');
            ''')
            db.execute('''INSERT OR IGNORE INTO jobs(name,state,remote,completed,updated)
                          SELECT name,'uploaded',remote,completed,completed FROM uploads''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def value(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM values_store WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_value(self, key, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO values_store VALUES (?,?)', (key, json.dumps(value)))

    def settings(self):
        return {**DEFAULT_SETTINGS, **self.value('settings', {})}

    def configure(self, settings):
        for key in DEFAULT_SETTINGS:
            value = settings.get(key)
            if type(value) not in (float, int) or not .01 <= value <= 10000:
                raise ValueError('缓存容量和磁盘安全余量必须在 0.01～10000 GB 之间')
        self.set_value('settings', {key: settings[key] for key in DEFAULT_SETTINGS})
        self.set_value('wake', time.time())

    def job(self, name):
        with self.connect() as db:
            row = db.execute('SELECT * FROM jobs WHERE name=?', (name,)).fetchone()
        return dict(row) if row else None

    def register(self, name, metadata=None):
        if not JOB_NAME.fullmatch(name):
            raise ValueError('无效事件编号')
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO jobs(name,updated) VALUES (?,?)', (name, time.time()))
            if metadata is not None:
                db.execute('UPDATE jobs SET metadata=? WHERE name=?', (json.dumps(metadata), name))

    def update(self, name, **changes):
        allowed = {'state','remote','error','attempts','remux_failures','next_retry','completed','local_deleted'}
        if not changes.keys() <= allowed:
            raise ValueError('无效备份字段')
        changes['updated'] = time.time()
        columns = ','.join(f'{key}=?' for key in changes)
        with self.connect() as db:
            db.execute(f'UPDATE jobs SET {columns} WHERE name=?', (*changes.values(), name))

    def files(self, name):
        with self.connect() as db:
            return [dict(row) for row in db.execute('SELECT * FROM files WHERE job=? ORDER BY name', (name,))]

    def reserve_remote(self, name, folder, collision_folder):
        """Pin each event to its first upload directory across retries."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT remote FROM jobs WHERE name=?", (name,)).fetchone()[0]
            if current:
                return current
            if db.execute("SELECT 1 FROM jobs WHERE remote=? AND name!=?", (folder, name)).fetchone():
                folder = collision_folder
            db.execute("UPDATE jobs SET remote=?, updated=? WHERE name=?", (folder, time.time(), name))
            return folder

    def file(self, job, name, size, sha1):
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO files(job,name,size,sha1) VALUES (?,?,?,?)', (job,name,size,sha1))

    def file_state(self, job, name, state):
        with self.connect() as db:
            db.execute('UPDATE files SET state=? WHERE job=? AND name=?', (state,job,name))

    def retry(self, name):
        job = self.job(name)
        if job is None or job['state'] in FINISHED:
            raise ValueError('该事件无需重试')
        self.update(name, state='waiting', attempts=0, remux_failures=0, next_retry=0, error='')
        self.set_value('paused', None)
        self.set_value('priority_job', name)
        self.set_value('wake', time.time())

    def loss(self, name, reason):
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO losses VALUES (?,?,?)', (name,reason,time.time()))

    def deletion_priority(self, path):
        name = self.event_name(path)
        if name is None:
            return 0
        job = self.job(name)
        if job and job['state'] in FINISHED:
            return 0
        # A hard link in the durable queue preserves the data after local cleanup.
        if (self.folder / 'pending' / name / path.name).is_file():
            return 1
        return 2

    @staticmethod
    def event_name(path):
        match = JOB_NAME.fullmatch(path.stem)
        if match:
            return path.stem
        match = re.search(r'-(\d{19})\.jpg$', path.name)
        channel = re.search(r'-ch([123])-', path.name)
        return f'{match[1]}-ch{channel[1]}-event' if match and channel else None

    def deleted(self, path, lost=False):
        name = self.event_name(path)
        if name:
            self.register(name)
            if path.suffix == '.ts':
                self.update(name, local_deleted=1)
            if lost:
                self.loss(path.name, '磁盘安全余量不足，清理未备份文件')
                self.update(name, state='lost', error='部分本地文件在完成备份前被清理')

    def snapshot(self):
        with self.connect() as db:
            jobs = [dict(row) for row in db.execute('SELECT * FROM jobs ORDER BY name DESC')]
            files = [dict(row) for row in db.execute('SELECT * FROM files')]
            losses = [dict(row) for row in db.execute('SELECT * FROM losses ORDER BY time DESC LIMIT 100')]
            loss_count = db.execute('SELECT COUNT(*) FROM losses').fetchone()[0]
        grouped = {}
        for item in files:
            grouped.setdefault(item['job'], []).append(item)
        for job in jobs:
            job['metadata'] = json.loads(job['metadata'])
            job['files'] = grouped.get(job['name'], [])
        return dict(jobs=jobs, losses=losses, loss_count=loss_count, settings=self.settings(),
                    paused=self.value('paused'), runtime=self.value('runtime', {}))
