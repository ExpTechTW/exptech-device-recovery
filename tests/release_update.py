"""發布後的檢查：打開上一版的執行檔，看它會不會自己更新成新版並重開。

python tests/release_update.py <上一版的執行檔> <新版本>      需要 pyte，Windows 還要 pywinpty
"""

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pyte

COLUMNS, ROWS = 100, 30
ATTEMPTS = 6  # 剛發布時可能還查到舊的；2.0.2 以前用 GitHub 的 API，還會撞到 CI 共用 IP 的次數限制


class Terminal:
    """在虛擬終端機裡執行，隨時可以看畫面上有什麼"""

    def __init__(self, program):
        self.screen = pyte.Screen(COLUMNS, ROWS)
        self.stream = pyte.Stream(self.screen)
        if os.name == 'nt':
            from winpty import PtyProcess
        else:
            from ptyprocess import PtyProcessUnicode as PtyProcess
        self.process = PtyProcess.spawn([str(program)], dimensions=(ROWS, COLUMNS),
                                        env=dict(os.environ, TERM='xterm-256color'))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while True:
                self.stream.feed(re.sub(r'\x1b\[[<>=][0-9;]*[a-zA-Z]', '', self.process.read(65536)))
        except (EOFError, OSError):
            pass

    def updated(self, version, seconds=90):
        """等到新版開好。一直停在等待裝置、沒有在更新，就不用再等"""
        start = busy = time.monotonic()
        while time.monotonic() < start + seconds and time.monotonic() < busy + 10:
            text = '\n'.join(self.screen.display).replace(' ', '')  # 中文字後面會多一格
            waiting = '等待裝置' in text and '正在更新' not in text
            if waiting and f'RECOVERY{version}' in text:
                return True
            if not waiting:
                busy = time.monotonic()
            time.sleep(0.1)
        return False


def main(program, version):
    program = Path(program).resolve()
    print('更新前', subprocess.check_output([program, '--version'], text=True).strip())
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(20)
        terminal = Terminal(program)
        done = terminal.updated(version)
        print('\n'.join(line.rstrip() for line in terminal.screen.display if line.strip()), flush=True)
        terminal.process.write('q')
        stop = time.monotonic() + 20
        while terminal.process.isalive() and time.monotonic() < stop:
            time.sleep(0.1)
        if terminal.process.isalive():
            terminal.process.terminate(force=True)
            sys.exit('按 Q 沒有離開')
        if done:
            break
    else:  # 介面查不到新版時不會說原因，用指令問
        reason = subprocess.run([program, 'update'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        sys.exit(f'介面沒有更新。update 指令說：{reason.stdout.decode("utf-8", "replace").strip()}')
    now = subprocess.check_output([program, '--version'], text=True).strip()
    print('更新後', now, '離開代碼', terminal.process.exitstatus)
    if now != version or terminal.process.exitstatus:
        sys.exit('沒有更新成功')
    left = [p.name for p in program.parent.iterdir() if p.name.startswith('.exptech-update-')]
    if left:
        sys.exit(f'留下暫存檔：{left}')


if __name__ == '__main__':
    main(*sys.argv[1:])
