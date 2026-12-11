"""模擬的裝置：4 MB 的 flash 放在記憶體，取代 esptool 的指令。燒錄邏輯本身跑的是真的程式。"""

import hashlib
import time
from types import SimpleNamespace

from esptool.util import FatalError

from recovery import bootcheck, device, hwprobe, image

MAC = bytes.fromhex('b4bfe9f62ff0')


class Board:
    """一塊板子：flash 內容、硬體、要注入的故障"""

    def __init__(self, hardware=None):
        self.flash = bytearray(b'\xFF' * (4 << 20))
        self.hardware = hardware or pro()
        self.writes = []        # [(位址, 長度)]
        self.fail_writes = 0    # 接下來幾次寫入會斷線
        self.power_cut = None   # 寫到第幾個 byte 時斷電
        self.boots = True       # 開機驗證的結果：True／False／None
        self.delay = 0.0
        self.resets = 0

    def load(self, firmware, slot=0):
        """放一套完整的系統"""
        offset = image.ota_slots(image.parse_partitions(firmware.partitions))[slot].offset
        for addr, data in ((0x1000, firmware.bootloader), (0x8000, firmware.partitions), (offset, firmware.app.data)):
            self.flash[addr:addr + len(data)] = data
        return self

    def boot_slot(self):
        """照 bootloader 的規則，這塊板子會開哪一槽；開不起來回 None"""
        parts = image.parse_partitions(bytes(self.flash[0x8000:0x8C00]))
        slots = image.ota_slots(parts)
        ota = next(p for p in parts if (p.type, p.subtype) == (1, 0))
        first = image.active_slot(bytes(self.flash[ota.offset:ota.offset + 0x2000]), len(slots)) or 0
        for k in range(len(slots)):
            s = slots[(first + k) % len(slots)]
            try:
                image.verify_image(bytes(self.flash[s.offset:s.offset + s.size]))
                return s.ota_index
            except image.ImageError:
                continue
        return None


def pro(**kw):
    return hwprobe.decide(2228, 2367, 1975, True, None, 0x6B)


def net():
    return hwprobe.decide(2228, 2367, 1975, False, None, 0x6B)


class Esp:
    CHIP_NAME, IS_STUB, secure_download_mode = 'ESP32', False, False

    def __init__(self, board):
        self.board = board
        self._port = SimpleNamespace(baudrate=115200, close=lambda: None, reset_input_buffer=lambda: None)

    get_flash_encryption_enabled = get_secure_boot_enabled = lambda self: False

    def get_chip_description(self):
        return 'ESP32-D0WD-V3 (revision v3.1)'

    def read_mac(self):
        return tuple(MAC)

    def change_baud(self, baud):
        self._port.baudrate = baud

    def hard_reset(self):
        self.board.resets += 1

    def read_flash(self, addr, n):
        time.sleep(self.board.delay)
        return bytes(self.board.flash[addr:addr + n])

    def flash_md5sum(self, addr, n):
        return hashlib.md5(self.board.flash[addr:addr + n]).hexdigest()


def install(monkeypatch, board):
    """把 esptool 換成這塊板子，回傳可以餵給 Session 的埠清單函式"""

    def write_flash(esp, pairs):
        for addr, data in pairs:
            if board.fail_writes:
                board.fail_writes -= 1
                raise FatalError('Serial data stream stopped')
            board.writes.append((addr, len(data)))
            if board.power_cut is not None:
                data = data[:board.power_cut]
                board.flash[addr:addr + len(data)] = data
                raise KeyboardInterrupt
            for k in range(0, 101, 4):
                device._Logger.bar(k, 100)
                time.sleep(board.delay)
            board.flash[addr:addr + len(data)] = data

    def erase(esp, addr=0, size=4 << 20):
        board.flash[addr:addr + size] = b'\xFF' * size

    def stub(esp):
        esp.IS_STUB = True
        return esp

    monkeypatch.setattr(device, 'cmds', SimpleNamespace(
        detect_chip=lambda *a: Esp(board), run_stub=stub, attach_flash=lambda esp: None,
        detect_flash_size=lambda esp: '4MB', write_flash=write_flash, erase_region=erase, erase_flash=erase))

    def probe(esp):
        time.sleep(board.delay * 4)
        return board.hardware

    monkeypatch.setattr(hwprobe, 'probe', probe)

    def watch(port, model, version, seconds, tick=lambda t: None):
        tick('等待開機')
        time.sleep(board.delay * 10)
        ok = board.boots.pop(0) if isinstance(board.boots, list) else board.boots
        return bootcheck.Result(ok, {True: f'{model} {version} 正常運作', False: '不斷重開（Guru Meditation）',
                                     None: '沒有當機或重開，但也沒收到資料；較舊的韌體是這樣'}[ok])

    monkeypatch.setattr(bootcheck, 'watch', watch)
    return lambda: [device.Port('/dev/cu.usbserial-10', 'CH340', True)]
