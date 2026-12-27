"""工具自我更新：到 GitHub Releases 找新版，下載後換掉自己。只有打包好的執行檔能用。

順序是 check() → download() → apply() → restart()。apply() 之前失敗都不會動到原本的執行檔。

執行檔裡的模組是用到才讀，執行中被換掉就會當掉。所以每個視窗用 hold() 登記，還有別的視窗開著就不換。
"""

import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import VERSION
from .catalog import CatalogError, cache_dir, http_get

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

REPO = 'ExpTechTW/exptech-device-recovery'
API = f'https://api.github.com/repos/{REPO}/releases/latest'
PAGE = f'https://github.com/{REPO}/releases/latest'
ASSETS = {'win32': 'exptech-device-recovery-windows.exe',
          'darwin': 'exptech-device-recovery-macos',
          'linux': 'exptech-device-recovery-linux'}
MAX_SIZE = 200 * 1024 * 1024
BUSY = '還有別的視窗開著這個工具，關掉再更新'
WINDOWS = 64  # 最多登記幾個視窗

_lock = None  # (檔案, 登記在第幾個位元組)


class UpdateError(Exception):
    """更新的問題，訊息直接給使用者看。"""


@dataclass(frozen=True)
class Update:
    version: str
    url: str
    sha256: str
    size: int


def program():
    """執行檔的路徑；從原始碼執行時是 None，不能自我更新"""
    return Path(sys.executable).resolve() if getattr(sys, 'frozen', False) else None


def version_key(version):
    m = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', version or '')
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


def lock_path():
    return cache_dir() / 'running.lock'


def _lock_byte(fd, i, on=True):
    """鎖住第 i 個位元組，被別的程式鎖著就回 False。程式結束時系統會自動放掉"""
    try:
        if os.name == 'nt':
            os.lseek(fd, i, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
        else:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN, 1, i)
        return True
    except OSError:
        return False


def hold():
    """登記這個視窗正在執行"""
    global _lock
    if not program() or _lock:
        return
    try:
        lock_path().parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return
    mine = next((i for i in range(WINDOWS) if _lock_byte(fd, i)), None)
    if mine is None:
        os.close(fd)
    else:
        _lock = fd, mine


def alone():
    """沒有別的視窗開著"""
    if not _lock:
        return True
    fd, mine = _lock
    for i in range(WINDOWS):
        if i != mine:
            if not _lock_byte(fd, i):
                return False
            _lock_byte(fd, i, on=False)
    return True


def check(timeout=20):
    """有比現在新的版本就回傳 Update，沒有就是 None"""
    try:
        release = json.loads(http_get(API, timeout=timeout))
        version = release['tag_name']
        if version_key(version) <= version_key(VERSION):
            return None
        asset = next((a for a in release['assets'] if a['name'] == ASSETS.get(sys.platform)), None)
        if not asset:
            raise UpdateError(f'{version} 沒有這個平台的檔案')
        kind, _, digest = (asset.get('digest') or '').partition(':')
        if kind != 'sha256' or not digest:
            raise UpdateError(f'{version} 沒有 SHA-256，無法確認檔案正確')
        return Update(version, asset['browser_download_url'], digest.lower(), asset['size'])
    except CatalogError as e:
        raise UpdateError(str(e)) from e
    except (ValueError, KeyError, TypeError) as e:
        raise UpdateError('看不懂 GitHub 回傳的版本資訊') from e


def download(new, progress=lambda done, total: None):
    """下載、驗證、試跑新版，放在執行檔旁邊等 apply()。回傳暫存檔的路徑"""
    exe = program()
    if not alone():
        raise UpdateError(BUSY)
    try:
        with tempfile.TemporaryFile(dir=exe.parent):  # 先確定寫得進去，不要白下載
            pass
    except OSError as e:
        raise UpdateError(f'沒有權限寫入 {exe.parent}') from e
    try:
        data = http_get(new.url, progress, limit=MAX_SIZE)
    except CatalogError as e:
        raise UpdateError(str(e)) from e
    if hashlib.sha256(data).hexdigest() != new.sha256:
        raise UpdateError('下載的檔案損毀，請再試一次')
    path = None
    try:
        fd, name = tempfile.mkstemp(prefix='.exptech-update-', suffix=exe.suffix, dir=exe.parent)
        path = Path(name)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        path.chmod(exe.stat().st_mode)
        _try_run(path, new.version)
    except BaseException as e:
        if path:
            discard(path)
        if isinstance(e, OSError):
            raise UpdateError(f'寫不進 {exe.parent}：{e.strerror}') from e
        raise
    return path


def _try_run(path, version):
    """真的跑一次。架構不對、系統太舊、被防毒軟體擋下來，都在換掉之前就知道"""
    try:
        out = subprocess.run([str(path), '--version'], env=_env(), stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f'新版在這台電腦上跑不起來：{e}') from e
    said = out.stdout.decode('utf-8', 'replace').strip()
    if out.returncode or version_key(said) != version_key(version):
        raise UpdateError('新版在這台電腦上跑不起來')


def apply(path):
    """換掉自己。換完要馬上 restart() 或結束，不能再 import 新東西"""
    exe = program()
    if not alone():  # 下載的這段時間可能又開了一個
        discard(path)
        raise UpdateError(BUSY)
    try:
        if os.name != 'nt':
            os.replace(path, exe)
            return
        old = exe.with_name(f'{exe.name}.{os.getpid()}.old')  # 執行中的 exe 不能覆寫，但可以改名
        _rename(exe, old)
        try:
            _rename(path, exe)
        except OSError:
            _rename(old, exe)
            raise
    except OSError as e:
        discard(path)
        raise UpdateError(f'換不掉 {exe}：{e.strerror}') from e


def _rename(src, dst):
    for left in range(9, -1, -1):  # 防毒軟體掃描時會短暫鎖住檔案
        try:
            return os.rename(src, dst)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.3)


def restart(args):
    """用新版重開，不會返回"""
    global _lock
    exe = str(program())
    if _lock:  # Windows 上這個行程會陪著新版到結束，不能一直佔著
        os.close(_lock[0])
        _lock = None
    if os.name == 'nt':  # Windows 的 exec 會先把主控台還給 shell，兩邊搶鍵盤
        sys.exit(subprocess.call([exe, *args], env=_env()))
    os.execve(exe, [exe, *args], _env())


def _env():
    """PyInstaller 會把自己的暫存資料夾留在環境變數，新版不能沿用"""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    original = env.pop('LD_LIBRARY_PATH_ORIG', None)
    env.pop('LD_LIBRARY_PATH', None)
    if original is not None:
        env['LD_LIBRARY_PATH'] = original
    return env


def discard(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def clean():
    """刪掉 Windows 上次更新留下的舊執行檔；還在用的刪不掉，下次再刪"""
    exe = program()
    if exe and os.name == 'nt':
        for path in glob.glob(f'{glob.escape(str(exe))}.*.old'):
            if re.fullmatch(r'\d+', path[len(str(exe)) + 1:-4]):
                discard(path)
