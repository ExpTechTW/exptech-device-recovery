"""燒完之後看序列埠，確認裝置真的開得起來、跑的是對的韌體。

韌體的 USB 幀（ES-Net 的 docs/BinaryProtocol.md）：
    舊格式 [E5 5E][seq:u16][len:u16][payload][crc32]，預設就一直送
    v3     [E5 3E][len:varint][payload][crc16 在 payload 裡]，主機送訂閱幀後才送；0x32 INFO 有型號與版本
"""

import re
import struct
import time
import zlib
from dataclasses import dataclass

from . import MODELS

CRASH = (b'Guru Meditation', b'abort() was called', b'Backtrace:', b'invalid header',
         b'No bootable app', b'flash read err', b'Stack smashing', b'Stack canary')
_RESET = re.compile(rb'rst:0x[0-9a-f]+ \([^)]*\),boot:0x([0-9a-f]+)\W')


@dataclass
class Result:
    ok: bool | None      # True 正常、False 開不起來、None 沒有明確證據
    detail: str
    model: str = ''
    version: str = ''
    hw: str = ''


def _crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1 ^ 0x1021) & 0xFFFF if crc & 0x8000 else crc << 1 & 0xFFFF
    return crc


def subscribe_frame(seq=1):
    """請裝置改送 v3（順便對時）"""
    body = struct.pack('<BBQ', 0x56, 0x03, int(time.time() * 1000))
    head = struct.pack('<HH', seq, len(body)) + body
    return b'\xE5\x5E' + head + struct.pack('<I', zlib.crc32(head))


class Parser:
    """吃序列埠的位元組，記下看到的重開次數、當機訊息、資料幀、INFO"""

    def __init__(self):
        self.buf = self.tail = b''
        self.resets = 0
        self.crash = ''
        self.frames = 0
        self.info = None  # (型號, 版本, 硬體)
        self.download_mode = False

    def feed(self, data):
        self.buf += data
        self._text(data)
        while self._frame():
            pass

    def _text(self, data):
        # 文字可能跨兩次讀取，保留尾巴；算過的重開訊息要切掉，不然會重複算
        self.tail += data
        end = 0
        for m in _RESET.finditer(self.tail):
            self.resets += 1
            self.download_mode = int(m[1], 16) & 0x10 == 0
            end = m.end()
        for word in CRASH:
            if word in self.tail:
                self.crash = word.decode()
        self.tail = self.tail[max(end, len(self.tail) - 80):]

    def _frame(self):
        """從 buf 取出一幀；取得到回 True"""
        old, new = self.buf.find(b'\xE5\x5E'), self.buf.find(b'\xE5\x3E')
        starts = [i for i in (old, new) if i >= 0]
        if not starts:
            self.buf = self.buf[-1:]
            return False
        at = min(starts)
        self.buf = self.buf[at:]
        if at == old:
            if len(self.buf) < 6:
                return False
            n = struct.unpack_from('<H', self.buf, 4)[0]
            if n > 480:
                return self._skip(2)
            if len(self.buf) < n + 10:
                return False
            if zlib.crc32(self.buf[2:6 + n]) == struct.unpack_from('<I', self.buf, 6 + n)[0]:
                self.frames += 1
                return self._skip(n + 10)
            return self._skip(2)
        n = shift = 0
        off = 2
        while True:
            if off >= len(self.buf):
                return False
            b = self.buf[off]
            n |= (b & 0x7F) << shift
            off, shift = off + 1, shift + 7
            if not b & 0x80 or shift > 14:
                break
        if not 3 <= n <= 600:
            return self._skip(2)
        if len(self.buf) < off + n:
            return False
        p = self.buf[off:off + n]
        if _crc16(p[:-2]) != struct.unpack_from('<H', p, n - 2)[0]:
            return self._skip(2)
        self.frames += 1
        if p[0] == 0x32:
            self._info(p)
        return self._skip(off + n)

    def _skip(self, n):
        self.buf = self.buf[n:]
        return True

    def _info(self, p):
        off, out = 6, []  # [type][格式版本][boot_id:u32] 之後是三個長度開頭的字串
        for _ in range(3):
            n = p[off]
            out.append(p[off + 1:off + 1 + n].decode('utf-8', 'replace'))
            off += 1 + n
        self.info = tuple(out)


def judge(p, expect_model, expect_version, timeout):
    """看 Parser 收到的東西下結論；還不能決定就回 None"""
    if p.info:
        model, version, hw = p.info
        want = MODELS.get(expect_model, '')
        if want and model.lower() != want.lower():
            return Result(False, f'開機後回報的型號是 {model}，不是 {want}', model, version, hw)
        if expect_version and version != expect_version:
            return Result(False, f'開機後回報的版本是 {version}，不是 {expect_version}', model, version, hw)
        return Result(True, f'{model} {version} 正常運作', model, version, hw)
    if p.resets >= 3 or (p.resets >= 2 and p.crash):
        return Result(False, f'不斷重開（{p.crash or f"{p.resets} 次"}）')
    if not timeout:
        return None
    if p.download_mode:
        return Result(None, '裝置停在下載模式，請按一下 RESET')
    if p.crash:
        return Result(False, f'開機後當機（{p.crash}）')
    if p.frames:
        return Result(True, '有正常送出資料（舊版韌體不回報版本）')
    return Result(None, '沒有當機或重開，但也沒收到資料；較舊的韌體是這樣')


def watch(port, expect_model, expect_version, seconds, tick=lambda text: None):
    p, t0, t_sub = Parser(), time.monotonic(), 0.0
    port.timeout = 0.2
    while True:
        now = time.monotonic() - t0
        if now - t_sub >= 2:  # 裝置 15 秒沒收到訂閱會切回舊格式，也不知道它什麼時候開好
            t_sub = now
            port.write(subscribe_frame())
        p.feed(port.read(4096))
        result = judge(p, expect_model, expect_version, now >= seconds)
        if result:
            return result
        tick('收到資料，等版本回報' if p.frames else '等待開機')
