"""跟一台裝置的連線：認硬體、讀狀態、燒錄、開機驗證。不含任何介面。"""

import hashlib
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import platformdirs
import serial
import serial.tools.list_ports
from esptool import cmds
from esptool.logger import TemplateLogger
from esptool.logger import log as esptool_log
from esptool.util import FatalError

from . import bootcheck, hwprobe, image, model_name

# 線或轉接晶片撐不住就往下降。大量讀取要慢一點：CH340 在 460800 以上，裝置 → 電腦方向會掉資料
WRITE_BAUDS = (921600, 460800, 230400, 115200)
READ_BAUDS = (230400, 115200)
KNOWN_VID = {0x1A86: 'CH340', 0x10C4: 'CP210x', 0x0403: 'FTDI', 0x303A: 'Espressif', 0x067B: 'PL2303'}


class DeviceError(Exception):
    """訊息直接給使用者看。hint 是可以試的解法。"""

    def __init__(self, message, hint=''):
        super().__init__(message)
        self.hint = hint


# ---------------------------------------------------------------- 序列埠


@dataclass(frozen=True)
class Port:
    device: str
    name: str
    known: bool  # 是常見的 USB 轉序列晶片


def list_ports():
    """可能是裝置的序列埠，USB 轉序列晶片排前面"""
    ports = []
    for p in serial.tools.list_ports.comports():
        if p.vid is None:
            continue  # 藍牙、主機板內建的序列埠
        chip = KNOWN_VID.get(p.vid)
        ports.append(Port(p.device, chip or p.product or p.description or 'USB', chip is not None))
    return sorted(ports, key=lambda p: (not p.known, p.device))


# ---------------------------------------------------------------- esptool 的輸出接到這裡


class _Logger(TemplateLogger):
    """esptool 的 log 是全域單例，set_logger() 只換 class，所以狀態放在 class 變數"""

    sink = staticmethod(lambda text: None)
    bar = staticmethod(lambda done, total: None)

    def print(self, *args, **kwargs):
        text = ' '.join(str(a) for a in args).strip('\r\n. ')
        if text and kwargs.get('end', '\n') == '\n':
            type(self).sink(text)

    note = warning = error = lambda self, message: type(self).sink(message)

    def stage(self, finish=False):
        pass

    def progress_bar(self, cur_iter, total_iters, prefix='', suffix='', bar_length=30):
        type(self).bar(cur_iter, total_iters)

    def set_verbosity(self, verbosity):
        pass


esptool_log.set_logger(_Logger())


# ---------------------------------------------------------------- 資料


@dataclass
class Slot:
    index: int
    offset: int
    size: int
    desc: image.AppDesc | None = None
    release: object = None     # 對得上清單的版本
    active: bool = False

    @property
    def letter(self):
        return 'AB'[self.index] if self.index < 2 else str(self.index)

    @property
    def title(self):
        if self.release:
            return f'{model_name(self.release.model)} {self.release.version}'
        return '空的' if not self.desc else '不在清單上的版本'


@dataclass
class State:
    """裝置現在的樣子"""
    chip: str
    mac: bytes
    flash_size: int
    partitions: bytes            # 原始的分割表
    parts: list                  # 解析後；空 = 沒有可用的分割表
    otadata: bytes
    bootloader_ok: bool
    slots: list = field(default_factory=list)

    @property
    def id(self):
        return image.device_id(self.mac)

    @property
    def active(self):
        return next((s for s in self.slots if s.active), None)

    @property
    def installed_model(self):
        a = self.active
        return a.release.model if a and a.release else None


@dataclass
class Check:
    name: str
    detail: str
    level: str = 'ok'  # ok／warn／fail


@dataclass
class Step:
    name: str
    addr: int
    data: bytes


@dataclass
class Plan:
    firmware: object
    ab: bool                     # True：寫備用槽再切換；False：全部重寫（分割表不同或空白板）
    steps: list
    checks: list
    target: int = 0              # 要開機的槽
    previous: Slot | None = None # 出問題時切回去的槽

    @property
    def blocked(self):
        return any(c.level == 'fail' for c in self.checks)

    @property
    def warned(self):
        return any(c.level == 'warn' for c in self.checks)

    @property
    def total(self):
        return sum(len(s.data) for s in self.steps)


# ---------------------------------------------------------------- 連線


class Session:
    """用法：open() → probe() → read_state() → plan() → flash() → boot()，最後 close()"""

    def __init__(self, port, log=lambda text: None):
        self.port, self.log = port, log
        self.esp = None
        self._bauds = {'write': list(WRITE_BAUDS), 'read': list(READ_BAUDS)}
        self.hardware = None
        self.state = None

    # ---- 連線

    def open(self, attempts=5):
        _Logger.sink = self.log
        self.close()
        try:
            self.esp = cmds.detect_chip(self.port, 115200, 'default-reset', False, attempts)
        except serial.SerialException as e:
            raise _port_error(self.port, e) from e
        except (FatalError, OSError) as e:
            raise DeviceError('裝置沒有回應',
                              '按住板子上的 BOOT 鍵再試一次；或換一條可以傳資料的 USB 線') from e
        if self.esp.CHIP_NAME != 'ESP32':
            raise DeviceError(f'這是 {self.esp.CHIP_NAME}，不是地震儀用的 ESP32')
        if self.esp.secure_download_mode or self.esp.get_flash_encryption_enabled() \
                or self.esp.get_secure_boot_enabled():
            raise DeviceError('這顆晶片開了加密或安全開機，不能用這個工具燒錄')

    def close(self, reset=False):
        """reset：讓裝置回到正常運作（不然會停在下載模式）"""
        if not self.esp:
            return
        try:
            if reset:
                self.esp.hard_reset()
            self.esp._port.close()
        except (OSError, serial.SerialException, FatalError):
            pass
        self.esp = None

    def probe(self):
        """認型號。要在 read_state() 之前呼叫"""
        try:
            self.hardware = hwprobe.probe(self.esp)
        except (FatalError, OSError, serial.SerialException) as e:
            raise _lost(e) from e
        return self.hardware

    def _ready(self, kind):
        """載入 stub，並換到讀或寫該用的速度"""
        if not self.esp.IS_STUB:
            self.esp = cmds.run_stub(self.esp)
            cmds.attach_flash(self.esp)
        if self.esp._port.baudrate != self._bauds[kind][0]:
            self.esp.change_baud(self._bauds[kind][0])

    def _retry(self, kind, action):
        """做一件事（kind：'read'／'write'）；連線出錯就降速重連再試，共三次"""
        for attempt in range(3):
            try:
                self._ready(kind)
                return action()
            except (FatalError, OSError, serial.SerialException) as e:
                if attempt == 2 or (os.name == 'posix' and not os.path.exists(self.port)):
                    raise _lost(e) from e
                if len(self._bauds[kind]) > 1:
                    self._bauds[kind].pop(0)
                self.log(f'連線不穩（{str(e).splitlines()[0]}），改用 {self._bauds[kind][0]} baud 重試')
                self.open()

    # ---- 讀狀態

    def read_state(self, catalog=None):
        st = self._retry('read', lambda: self._read_state(catalog))
        self.state = st
        return st

    def _read_state(self, catalog):
        size = cmds.detect_flash_size(self.esp) or ''
        raw = self.esp.read_flash(image.PARTITIONS_ADDR, image.PARTITIONS_SIZE)
        try:
            parts = image.parse_partitions(raw)
        except image.ImageError:
            parts = []
        ota = next((p for p in parts if (p.type, p.subtype) == (1, 0)), None)
        st = State(chip=self.esp.get_chip_description(), mac=bytes(self.esp.read_mac()),
                   flash_size=int(size[:-2]) << 20 if size.endswith('MB') else 0,
                   partitions=raw, parts=parts,
                   otadata=self.esp.read_flash(ota.offset, 0x2000) if ota else b'\xFF' * 0x2000,
                   bootloader_ok=self._bootloader_ok())
        for p in image.ota_slots(parts):
            desc = image.parse_desc(self.esp.read_flash(p.offset, 0x120))
            st.slots.append(Slot(p.ota_index, p.offset, p.size, desc,
                                 catalog.by_elf(desc.elf_sha) if catalog and desc else None))
        if st.slots:
            active = image.active_slot(st.otadata, len(st.slots))
            if active is None:  # 沒有 otadata 時 bootloader 開第一個有東西的槽
                active = next((s.index for s in st.slots if s.desc), None)
            for s in st.slots:
                s.active = s.index == active and s.desc is not None
        return st

    def _bootloader_ok(self):
        data = self.esp.read_flash(image.BOOTLOADER_ADDR, image.PARTITIONS_ADDR - image.BOOTLOADER_ADDR)
        try:
            image.verify_image(data, 'bootloader')
            return True
        except image.ImageError:
            return False

    # ---- 計畫

    def plan(self, firmware, model=None):
        """model：使用者指定的型號（硬體認不出來時）。不寫任何東西，只算出要寫什麼、能不能寫"""
        st, hw = self.state, self.hardware
        want = model or (hw.model if hw else None)
        checks, app = [], firmware.app

        if firmware.model is None:
            checks.append(Check('型號', '這個韌體認不出是哪個型號', 'fail'))
        elif want is None:
            checks.append(Check('型號', '認不出裝置的型號，請先指定', 'fail'))
        elif want != firmware.model:
            checks.append(Check('型號', f'裝置是 {model_name(want)}，韌體是 {model_name(firmware.model)}', 'fail'))
        elif not hw or hw.model != want:
            checks.append(Check('型號', f'{model_name(want)}（手動指定，不是偵測的）', 'warn'))
        elif st.installed_model and st.installed_model != want:
            checks.append(Check('型號', f'硬體是 {model_name(want)}，但目前裝的是 {model_name(st.installed_model)}；'
                                        '之前燒錯，或 OLED 故障', 'warn'))
        elif not hw.sure:
            checks.append(Check('型號', f'應該是 {model_name(want)}，但判斷依據不齊', 'warn'))
        else:
            checks.append(Check('型號', f'裝置與韌體都是 {model_name(want)}'))

        checks.append(Check('韌體檔案', f'完整，SHA-256 {hashlib.sha256(app.data).hexdigest()[:12]}…'))

        ab = len(st.slots) >= 2 and st.bootloader_ok and (
            firmware.partitions is None or firmware.partitions[:image.PARTITIONS_SIZE].rstrip(b'\xFF')
            == st.partitions.rstrip(b'\xFF'))
        if ab:
            active = st.active
            target = next(s for s in st.slots if not active or s.index != active.index)
            # 沒有能開的系統時沒有東西要保護，直接用 A 槽
            if not active:
                target = st.slots[0]
            off, sector = image.switch_slot(st.otadata, target.index, len(st.slots))
            ota = next(p for p in st.parts if (p.type, p.subtype) == (1, 0))
            steps = [Step(f'系統 {target.letter}', target.offset, app.data),
                     Step('切換開機', ota.offset + off, sector)]
            capacity, index = target.size, target.index
            checks.append(Check('寫入方式', f'寫到備用的 {target.letter} 槽，完成才切換；中途斷電仍可用現在的系統'
                                if active else f'寫到 {target.letter} 槽'))
        elif firmware.partitions is None:
            return Plan(firmware, False, [], checks + [
                Check('寫入方式', '裝置沒有可用的分割表，單一檔案不夠用，請改選清單上的版本', 'fail')])
        else:
            parts = image.parse_partitions(firmware.partitions)
            slot = image.ota_slots(parts)[0]
            ota = next(p for p in parts if (p.type, p.subtype) == (1, 0))
            _, sector = image.switch_slot(b'\xFF' * 0x2000, 0, 2)
            steps = [Step('系統 A', slot.offset, app.data),
                     Step('切換開機', ota.offset, sector + b'\xFF' * 0x1000),
                     Step('分割表', image.PARTITIONS_ADDR, firmware.partitions),
                     Step('開機程式', image.BOOTLOADER_ADDR, firmware.bootloader)]
            capacity, index = slot.size, 0
            checks.append(Check('寫入方式', '整套重寫（裝置是空的，或分割表不同）；中途請不要斷電',
                                'warn' if st.active else 'ok'))

        used = app.size * 100 // capacity
        checks.append(Check('空間', f'{app.size / 1e6:.2f} MB，佔 {used}%', 'ok' if app.size <= capacity else 'fail'))
        if st.flash_size and any(s.addr + len(s.data) > st.flash_size for s in steps):
            checks.append(Check('Flash', f'只有 {st.flash_size >> 20} MB，放不下', 'fail'))

        cur, rel = st.active.release if st.active else None, firmware.release
        if cur and rel:
            if cur.version == rel.version and cur.model == rel.model:
                checks.append(Check('版本', f'與目前相同（{rel.version}），會重燒一次'))
            elif rel.key < cur.key:
                checks.append(Check('版本', f'降版：{cur.version} → {rel.version}', 'warn'))
            else:
                checks.append(Check('版本', f'{cur.version} → {rel.version}'))
        else:
            checks.append(Check('版本', f'{st.active.title if st.active else "空的"} → {firmware.version}'))
        checks.append(Check('裝置設定', 'Wi-Fi、金鑰、校正值都保留'))
        return Plan(firmware, ab, steps, checks, index, st.active if ab else None)

    # ---- 寫入

    def flash(self, plan, report=lambda step, state, fraction=0.0: None):
        """執行計畫。report(第幾步, 'write'／'verify'／'done'／'same', 進度 0–1)"""
        if plan.blocked or not plan.steps:
            raise DeviceError('檢查沒有通過，不能燒錄')
        for i, step in enumerate(plan.steps):
            self._write(i, step, report)

    def _write(self, i, step, report):
        digest = hashlib.md5(step.data).hexdigest()

        def write():
            if self.esp.flash_md5sum(step.addr, len(step.data)) == digest:
                report(i, 'same', 1.0)
                return
            _Logger.bar = lambda done, total: report(i, 'write', done / total if total else 0)
            report(i, 'write', 0.0)
            cmds.write_flash(self.esp, [(step.addr, step.data)])
            report(i, 'verify', 1.0)
            if self.esp.flash_md5sum(step.addr, len(step.data)) != digest:
                raise FatalError('寫進去的內容與檔案不同')
            report(i, 'done', 1.0)

        try:
            self._retry('write', write)
        finally:
            _Logger.bar = lambda done, total: None

    def switch(self, slot):
        """只切換開機的槽，不寫系統"""
        ota = next(p for p in self.state.parts if (p.type, p.subtype) == (1, 0))
        now = self._retry('read', lambda: self.esp.read_flash(ota.offset, 0x2000))
        off, sector = image.switch_slot(now, slot.index, len(self.state.slots))
        self._write(0, Step('切換開機', ota.offset + off, sector), lambda *a: None)

    # ---- 開機驗證

    def boot(self, expect_model=None, expect_version=None, seconds=30, tick=lambda text: None):
        """重開裝置並確認它真的跑起來。回傳 bootcheck.Result"""
        try:
            port = self.esp._port
            port.baudrate = 115200
            self.esp.hard_reset()
            port.reset_input_buffer()
            return bootcheck.watch(port, expect_model, expect_version, seconds, tick)
        except (OSError, serial.SerialException) as e:
            raise _lost(e) from e
        finally:
            self.close()

    def roll_back(self, slot):
        """新系統開不起來時切回原本的槽（Slot，可以是 None）。回傳是否有切"""
        if slot is None:
            return False
        self.open()
        self.switch(slot)
        return True

    # ---- 設定（NVS）

    @property
    def _nvs(self):
        nvs = next((p for p in self.state.parts if (p.type, p.subtype) == (1, 2)), None)
        if not nvs:
            raise DeviceError('裝置沒有設定區')
        return nvs

    def backup_settings(self, folder=None):
        """把設定區存成檔案，回傳路徑。裡面有 Wi-Fi 密碼與金鑰，只給本人讀"""
        nvs = self._nvs
        data = self._retry('read', lambda: self.esp.read_flash(nvs.offset, nvs.size))
        folder = Path(folder) if folder else backup_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'{self.state.id}-{datetime.now():%Y%m%d-%H%M%S}.nvs'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        return path

    def backups(self, folder=None):
        """這台裝置的備份，新的在前"""
        return sorted((folder or backup_dir()).glob(f'{self.state.id}-*.nvs'), reverse=True)

    def restore_settings(self, path, report=lambda *a: None):
        nvs, data = self._nvs, Path(path).read_bytes()
        if not Path(path).name.startswith(self.state.id + '-'):
            raise DeviceError('這是別台裝置的備份')
        if len(data) != nvs.size:
            raise DeviceError('備份檔的大小不對')
        self._write(0, Step('設定', nvs.offset, data), report)

    def erase_settings(self):
        """先備份再清除，回傳備份路徑"""
        nvs, saved = self._nvs, self.backup_settings()
        self._retry('write', lambda: cmds.erase_region(self.esp, nvs.offset, nvs.size))
        return saved

    def erase_all(self):
        """整顆清除。有設定區就先備份"""
        saved = None
        if any((p.type, p.subtype) == (1, 2) for p in self.state.parts):
            saved = self.backup_settings()
        self._retry('write', lambda: cmds.erase_flash(self.esp))
        return saved


def backup_dir():
    return Path(platformdirs.user_documents_dir()) / 'ExpTech Recovery'


def _lost(e):
    if isinstance(e, DeviceError):
        return e
    return DeviceError(f'和裝置的連線中斷（{str(e).splitlines()[0] if str(e) else type(e).__name__}）',
                       '檢查 USB 線有沒有鬆脫，換一個 USB 孔再試')


def _port_error(port, e):
    text = str(e).lower()
    if 'permission' in text or 'access is denied' in text or 'busy' in text or 'resource temporarily' in text:
        hint = '關掉其他正在用這個序列埠的程式（例如 QuakeWatch-Pro、序列埠監看）'
        if os.name == 'posix' and 'permission' in text:
            hint += '；Linux 請把使用者加入 dialout 群組'
        return DeviceError(f'{port} 打不開', hint)
    return DeviceError(f'{port} 打不開', '拔掉 USB 線重新接上')
