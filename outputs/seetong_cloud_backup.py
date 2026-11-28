"""Durable, independently retried Aliyun Drive event backups."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from seetong_backup_store import BackupStore, FINISHED, JOB_NAME
from seetong_recording import SHOT_NAME


BEIJING = timezone(timedelta(hours=8))


def remote_filename(path, event_time, channel):
    if path.suffix == ".mp4":
        return f"{event_time}_{channel}.mp4"
    match = SHOT_NAME.fullmatch(path.name)
    if match:
        date, clock, microseconds = match[1].split("-")
        shot_time = f"{date[:4]}-{date[4:6]}-{date[6:]}_{clock[:2]}-{clock[2:4]}-{clock[4:]}"
        return f"{shot_time}_{channel}_{microseconds}.jpg"
    return path.name


class BackupError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def digest(path):
    result = hashlib.sha1()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


class CloudBackup:
    def __init__(self, data, executable, remote='/Seetong监控', limit=None):
        self.data = Path(data)
        self.store = BackupStore(self.data)
        self.folder = self.store.folder
        self.pending = self.folder / 'pending'
        self.pending.mkdir(mode=0o700, exist_ok=True)
        self.executable = str(executable)
        self.store.set_value('executable', self.executable)
        self.remote = remote.rstrip('/')
        if limit is not None:
            self.store.configure({**self.store.settings(), 'pending_gb':limit/1_000_000_000})
        self.env = dict(os.environ, ALIYUNPAN_CONFIG_DIR=str(self.folder/'account'))
        Path(self.env['ALIYUNPAN_CONFIG_DIR']).mkdir(mode=0o700, exist_ok=True)
        self.saturated = self.low_disk = False
        self.transfer_error = self.store.value('transfer_error', False)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='waiting' WHERE state IN ('uploading','verifying','preparing')")

    def status(self, message, **extra):
        with self.store.connect() as db:
            uploaded = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('uploaded','verified')").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM jobs WHERE state NOT IN ('uploaded','verified','lost')").fetchone()[0]
        value = dict(message=message, updated=time.time(), remote=self.remote, uploaded=uploaded, pending=pending, **extra)
        self.store.set_value('runtime', value)
        temporary = self.folder/'status.tmp'
        temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
        temporary.replace(self.folder/'status.json')

    def command(self, arguments, timeout=180):
        try:
            result = subprocess.run([self.executable,*arguments],env=self.env,stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout)
        except subprocess.TimeoutExpired:
            raise BackupError('network','网盘请求超时，稍后重试') from None
        text = result.stdout.decode('utf-8',errors='replace')
        normalized = text.lower()
        if any(word in normalized for word in ('未登录','请先登录','登录已过期','登录失效',
                                               'invalid_grant','tokenexpired','refreshtokeninvalid')):
            raise BackupError('auth','阿里云盘授权失效，需要重新登录')
        if any(word in normalized for word in ('空间不足','容量不足','容量已满','drivefull','quotaexceeded','capacityexceeded')):
            raise BackupError('capacity','阿里云盘空间不足，请清理或扩容')
        if result.returncode:
            raise BackupError('network','网盘命令失败，稍后重试')
        return text

    def remove_staged(self, folder):
        for path in folder.iterdir():
            if path.is_file() or path.is_symlink():
                path.unlink()
        folder.rmdir()

    def disk_safety(self):
        minimum = int(self.store.settings()['min_free_gb']*1_000_000_000)
        self.low_disk = shutil.disk_usage(self.data).free < minimum
        if not self.low_disk:
            return
        for folder in sorted(self.pending.iterdir()):
            if not folder.is_dir() or not JOB_NAME.fullmatch(folder.name):
                continue
            self.store.register(folder.name)
            if self.store.job(folder.name)['state'] in FINISHED:
                self.remove_staged(folder)
                if shutil.disk_usage(self.data).free >= minimum:
                    break
                continue
            missing = [path for path in folder.iterdir() if path.suffix in ('.ts','.jpg')
                       and not (self.data/('recordings' if path.suffix=='.ts' else 'snapshots')/path.name).exists()]
            if missing:
                for path in missing:
                    self.store.loss(path.name,'磁盘安全余量不足，清理最旧待上传文件')
                self.store.update(folder.name,state='lost',error='磁盘不足，待上传副本已清理')
            else:
                self.store.update(folder.name,state='waiting',error='磁盘不足，暂停入队')
            self.remove_staged(folder)
            if shutil.disk_usage(self.data).free >= minimum:
                break

    def discover(self):
        self.saturated = False
        for temporary in self.pending.glob('*.tmp'):
            name = temporary.name[:-4]
            if temporary.is_dir() and JOB_NAME.fullmatch(name):
                if (temporary/(name+'.ts')).is_file() and not (self.pending/name).exists():
                    temporary.rename(self.pending/name)
                else:
                    self.remove_staged(temporary)
        used = sum(path.stat().st_size for path in self.pending.rglob('*') if path.is_file())
        limit = int(self.store.settings()['pending_gb']*1_000_000_000)
        for video in sorted((self.data/'recordings').glob('*-event.ts')):
            if video.is_symlink() or not JOB_NAME.fullmatch(video.stem):
                continue
            name = video.stem
            previous = self.store.job(name)
            if previous and previous['state'] in (*FINISHED,'lost'):
                continue
            event_id = name.split('-')[0]
            shots = [path for path in (self.data/'snapshots').glob(f'*-{event_id}.jpg') if not path.is_symlink()]
            try:
                self.store.register(name,dict(size=video.stat().st_size,shots=[path.name for path in shots]))
                if (self.pending/name).exists():
                    for shot in shots:
                        target = self.pending/name/shot.name
                        if not target.exists():
                            if used+shot.stat().st_size > limit:
                                self.saturated = True
                                break
                            os.link(shot,target)
                            used += shot.stat().st_size
                    continue
                if previous and previous['state']=='error':
                    continue
                sources = [video,*shots]
                size = sum(path.stat().st_size for path in sources)
                if self.low_disk or used+size*3+1_000_000 > limit:
                    self.saturated = True
                    self.store.update(name,state='waiting',error='等待上传缓存或磁盘空间')
                    continue
                temporary = self.pending/(name+'.tmp')
                temporary.mkdir(exist_ok=True)
                for path in sources:
                    target = temporary/path.name
                    if not target.exists():
                        os.link(path,target)
                temporary.rename(self.pending/name)
                self.store.update(name,error='')
                used += size
            except FileNotFoundError:
                self.store.loss(name,'发现事件时，本地文件已被容量清理')
                self.store.update(name,state='lost',local_deleted=1,error='备份前本地文件被清理')
        for folder in self.pending.iterdir():
            if folder.is_dir() and JOB_NAME.fullmatch(folder.name):
                self.store.register(folder.name)

    def prepare(self, folder):
        video = folder/(folder.name+'.ts')
        mp4 = video.with_suffix('.mp4')
        if mp4.exists():
            return mp4
        self.store.update(folder.name,state='preparing')
        temporary = video.with_suffix('.mp4.tmp')
        try:
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(video),
                            '-map','0:v:0','-an','-c:v','copy','-movflags','+faststart','-f','mp4',str(temporary)],
                           stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=180)
            temporary.replace(mp4)
        except subprocess.SubprocessError:
            temporary.unlink(missing_ok=True)
            raise BackupError('corrupt','视频封装失败，原文件保留') from None
        return mp4

    def upload(self, folder):
        name = folder.name
        job = self.store.job(name)
        if job['state'] in FINISHED:
            self.remove_staged(folder)
            return
        mp4 = self.prepare(folder)
        timestamp, channel, _ = name.split("-")
        occurred = datetime.fromtimestamp(int(timestamp) // 1_000_000_000, BEIJING)
        date = occurred.strftime("%Y-%m-%d")
        event_time = occurred.strftime("%Y-%m-%d_%H-%M-%S")
        directory = f"{self.remote}/{date}/{channel}/{event_time}"
        remote = job["remote"] or self.store.reserve_remote(name, directory, f"{directory}_{timestamp[-9:]}")
        legacy_name = remote.rsplit("/", 1)[-1] == timestamp
        expected_shots = job['metadata']
        expected_shots = json.loads(expected_shots).get('shots', [])
        missing_shots = [name for name in expected_shots if not (folder/name).is_file()]
        for missing in missing_shots:
            self.store.loss(missing, '待上传事件缺少原始截图，已保留可用视频和其他截图')
        for path in [mp4,*sorted(folder.glob('*.jpg'))]:
            self.store.file(name,path.name,path.stat().st_size,digest(path))
        for item in self.store.files(name):
            if item['state']=='verified':
                continue
            path = folder/item['name']
            upload_name = path.name if legacy_name else remote_filename(path, event_time, channel)
            if item['state']=='waiting':
                self.store.update(name,state='uploading')
                self.status('正在上传事件文件',current=name)
                with tempfile.TemporaryDirectory(prefix="upload-", dir=self.folder) as temporary:
                    upload_path = Path(temporary) / upload_name
                    os.link(path, upload_path)
                    self.command(['upload','-ow','-p','1','--np','--retry','2','--timeout','60',
                                  str(upload_path),remote],timeout=1800)
                if upload_name not in self.command(['ls',remote]):
                    raise BackupError('network','未确认网盘文件存在，将重试')
                self.store.file_state(name,path.name,'uploaded')
            self.store.update(name,state='verifying')
            self.status('正在回读校验网盘文件',current=name)
            with tempfile.TemporaryDirectory(prefix='verify-',dir=self.folder) as temporary:
                self.command(['download','--saveto',temporary,'--np','--retry','1',remote+'/'+upload_name],timeout=1800)
                downloaded = list(Path(temporary).rglob(upload_name))
                if len(downloaded)!=1:
                    raise BackupError('network','网盘回读未完成，将重试')
                if downloaded[0].stat().st_size!=item['size'] or digest(downloaded[0])!=item['sha1']:
                    self.store.file_state(name,path.name,'waiting')
                    raise BackupError('network','网盘内容校验不一致，将重新上传')
            self.store.file_state(name,path.name,'verified')
        self.store.update(name,state='verified',completed=time.time(),
                          error='部分原始截图缺失，请查看损失记录' if missing_shots else '',next_retry=0)
        self.remove_staged(folder)
        self.transfer_error = False
        self.store.set_value('transfer_error', False)
        self.status('事件已备份并通过内容校验')

    def failed(self, name, error):
        job = self.store.job(name)
        attempts = job['attempts']+1
        remux = job['remux_failures']+int(error.kind=='corrupt')
        state = 'error' if remux>=3 else 'retry'
        delay = min(60*2**min(attempts-1,3),300)
        self.store.update(name,state=state,attempts=attempts,remux_failures=remux,
                          error=str(error),next_retry=time.time()+delay)
        if error.kind in ('auth','capacity'):
            self.store.set_value('paused',dict(kind=error.kind,message=str(error),until=time.time()+300))
        elif error.kind=='network':
            self.transfer_error = True
            self.store.set_value('transfer_error', True)

    def notify(self, kind, active, detail, delay=0):
        now = time.time()
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM notices WHERE kind=?',(kind,)).fetchone()
            if row is None:
                db.execute('INSERT INTO notices VALUES (?,?,?,0,?)',(kind,int(active),now,detail))
                row = dict(active=int(active),since=now,sent=0)
            elif active and not row['active']:
                db.execute('UPDATE notices SET active=1,since=?,sent=0,detail=? WHERE kind=?',(now,detail,kind))
                row = dict(active=1,since=now,sent=0)
            changed = row.get('detail', '') != detail if isinstance(row, dict) else row['detail'] != detail
            should_send = active and now-row['since']>=delay and (
                not row['sent'] or (changed and now-row['sent']>=3600))
            recovered = not active and row['active'] and bool(row['sent'])
            if not active:
                db.execute('UPDATE notices SET active=0 WHERE kind=?',(kind,))
        if not should_send and not recovered:
            return
        try:
            from seetong_alerts import load_recipients, send, PushError
            recipients = load_recipients((self.data/'wxpusher.json').read_text(encoding='utf-8'))
            if not recipients:
                return
            with self.store.connect() as db:
                db.execute('UPDATE notices SET sent=?,detail=? WHERE kind=?',(now,detail,kind))
            for recipient in recipients:
                try:
                    content = detail
                    if recovered:
                        content = {'auth':'网盘授权已恢复','capacity':'网盘容量问题已恢复',
                                   'network':'网盘上传已恢复','corrupt':'异常事件已处理',
                                   'cache':'待上传缓存已恢复','disk':'磁盘安全余量已恢复'}.get(kind,'备份已恢复')
                    send(recipient.token,'Seetong 网盘备份恢复' if recovered else 'Seetong 网盘备份异常',content)
                except PushError:
                    pass
        except (OSError,ValueError,TypeError):
            return

    def notices(self):
        paused = self.store.value('paused') or {}
        with self.store.connect() as db:
            bad = db.execute("SELECT COUNT(*) FROM jobs WHERE state='error'").fetchone()[0]
            losses = db.execute('SELECT COUNT(*) FROM losses').fetchone()[0]
        self.notify('auth',paused.get('kind')=='auth','阿里云盘授权失效，需要重新登录')
        self.notify('capacity',paused.get('kind')=='capacity','阿里云盘空间不足，请清理或扩容')
        self.notify('network',self.transfer_error,'网盘上传持续失败，请检查网络',delay=300)
        self.notify('corrupt',bool(bad),f'{bad} 条事件需要人工处理，其他事件继续备份')
        self.notify('cache',self.saturated,'待上传缓存不足，新事件等待入队')
        self.notify('disk',self.low_disk,'服务器磁盘安全余量不足，请及时处理')
        self.notify('loss',bool(losses),f'累计 {losses} 个文件或事件发生未备份清理或录像不完整，请查看异常记录')

    def cycle(self):
        started = time.time()
        self.disk_safety()
        self.discover()
        paused = self.store.value('paused')
        if paused and time.time()<paused['until']:
            self.status(paused['message'])
            self.notices()
            return
        priority = self.store.value('priority_job')
        for folder in sorted(self.pending.iterdir(), key=lambda path:(path.name != priority,path.name)):
            if not folder.is_dir() or not JOB_NAME.fullmatch(folder.name):
                continue
            job = self.store.job(folder.name)
            if job['state'] in ('error','lost') or time.time()<job['next_retry']:
                continue
            if self.low_disk:
                break
            try:
                self.upload(folder)
                self.store.set_value('paused',None)
            except BackupError as error:
                self.failed(folder.name,error)
                if error.kind in ('auth','capacity'):
                    break
            except (OSError,subprocess.SubprocessError):
                self.failed(folder.name,BackupError('local','无法读取或暂存文件，请检查磁盘和权限'))
            self.notices()
            if self.store.value('wake',0) > started:
                break
        self.notices()
        paused = self.store.value('paused')
        self.status(paused['message'] if paused else '等待新事件或下一次重试')

    def run(self):
        while True:
            started = time.time()
            try:
                self.cycle()
            except (OSError,RuntimeError,subprocess.SubprocessError):
                self.status('备份扫描异常，30 秒后重试')
            for _ in range(30):
                if self.store.value('wake',0) > started:
                    break
                time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir',type=Path,required=True)
    parser.add_argument('--aliyunpan',type=Path,required=True)
    parser.add_argument('--remote',default='/Seetong监控')
    parser.add_argument('--pending-gb',type=float)
    args = parser.parse_args()
    if not args.remote.startswith('/'):
        parser.error('网盘目录必须是绝对路径')
    limit = None if args.pending_gb is None else int(args.pending_gb*1_000_000_000)
    CloudBackup(args.data_dir.resolve(),args.aliyunpan.resolve(),args.remote,limit).run()


if __name__=='__main__':
    main()
