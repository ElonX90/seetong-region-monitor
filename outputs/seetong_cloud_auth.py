"""Bounded Aliyun Drive authorization started from the authenticated admin page."""

import os
import re
import subprocess
import threading
import time
from pathlib import Path

from seetong_backup_store import BackupStore


class CloudLogin:
    def __init__(self, data):
        self.data = data
        self.lock = threading.Lock()
        self.process = None
        self.state = {'message':'尚未发起授权','url':None,'active':False}

    def status(self):
        with self.lock:
            return dict(self.state)

    def start(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                return
            store = BackupStore(self.data)
            executable = store.value('executable')
            if not executable or not Path(executable).is_file():
                raise ValueError('尚未安装或启动网盘备份客户端')
            environment = dict(os.environ, ALIYUNPAN_CONFIG_DIR=str(store.folder/'account'))
            self.process = subprocess.Popen([executable,'login'],stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                                            env=environment,cwd=store.folder)
            self.state = dict(message='正在获取授权链接',url=None,active=True)
            store.set_value('paused',dict(kind='auth',message='等待完成阿里云盘重新授权',until=time.time()+600))
            threading.Thread(target=self.read,args=(self.process,store),daemon=True).start()

    def read(self, process, store):
        timer = threading.Timer(600,process.terminate)
        timer.daemon = True
        timer.start()
        received = ''
        success = False
        try:
            while chunk := process.stdout.read(1):
                received += chunk.decode('latin1')
                if chunk == b'\n':
                    line = received.encode('latin1').decode('utf-8',errors='replace')
                    match = re.search(r'https://openapi\.alipan\.com/oauth/authorize\?[^\s]+',line)
                    with self.lock:
                        if match:
                            self.state.update(url=match[0],message='打开授权链接，完成允许和扫码后点击“已完成授权”')
                    success = success or '登录成功' in line
                    received = ''
            process.wait()
            if success:
                store.set_value('paused',None)
                store.set_value('wake',time.time())
            with self.lock:
                self.state = dict(active=False,url=None,message='授权成功，备份将继续' if success else '授权未完成或已超时，请重新发起')
        finally:
            timer.cancel()
            process.stdout.close()
            process.stdin.close()

    def confirm(self):
        with self.lock:
            if not self.process or self.process.poll() is not None:
                raise ValueError('授权已结束，请重新发起')
            self.process.stdin.write(b'\n')
            self.process.stdin.flush()
