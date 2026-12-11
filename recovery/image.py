"""韌體檔、分割表、otadata 的解析與檢查。純資料處理，不碰序列埠。"""

import binascii
import hashlib
import struct
from dataclasses import dataclass

from . import MODELS

APP_MAGIC = 0xE9
DESC_MAGIC = 0xABCD5432
CHIP_ID_ESP32 = 0
SECTOR = 0x1000

BOOTLOADER_ADDR = 0x1000
PARTITIONS_ADDR = 0x8000
PARTITIONS_SIZE = 0xC00


class ImageError(Exception):
    """韌體檔不正確，不能燒。"""


# ---------------------------------------------------------------- 韌體映像


@dataclass(frozen=True)
class AppDesc:
    version: str
    project: str
    built: str
    idf: str
    elf_sha: str  # ELF 的 SHA-256（hex），每次建置都不同，用來認版本


def parse_desc(head):
    """從映像開頭（至少 0x120 bytes）讀 esp_app_desc_t；不是 App 映像就回 None"""
    if len(head) < 0x120 or head[0] != APP_MAGIC:
        return None
    d = head[0x20:0x120]
    if struct.unpack_from('<I', d, 0)[0] != DESC_MAGIC:
        return None

    def text(off, n):
        return d[off:off + n].split(b'\0')[0].decode('utf-8', 'replace')

    return AppDesc(version=text(16, 32), project=text(48, 32),
                   built=(text(96, 16) + ' ' + text(80, 16)).strip(),
                   idf=text(112, 32), elf_sha=d[144:176].hex())


def verify_image(data, what='映像'):
    """檢查 ESP32 映像的格式、晶片、checksum 與附加的 SHA-256，回傳映像長度；不對就丟 ImageError"""
    if len(data) < 32 or data[0] != APP_MAGIC:
        raise ImageError(f'{what}：不是 ESP32 映像')
    segments, chip, hashed = data[1], struct.unpack_from('<H', data, 12)[0], data[23]
    if chip != CHIP_ID_ESP32:
        raise ImageError(f'{what}：不是給 ESP32 的（chip id {chip}）')
    if not 1 <= segments <= 16:
        raise ImageError(f'{what}：區段數不合理（{segments}）')
    off, xor = 24, 0xEF
    for _ in range(segments):
        if off + 8 > len(data):
            raise ImageError(f'{what}：檔案不完整')
        size = struct.unpack_from('<I', data, off + 4)[0]
        off += 8
        if off + size > len(data):
            raise ImageError(f'{what}：檔案不完整')
        seg = data[off:off + size]
        # 整段 XOR：補成 8 的倍數後用大整數折疊，比逐 byte 快兩個數量級
        pad = seg + b'\0' * (-len(seg) % 4)
        acc = 0
        for (word,) in struct.iter_unpack('<I', pad):
            acc ^= word
        xor ^= (acc & 0xFF) ^ (acc >> 8 & 0xFF) ^ (acc >> 16 & 0xFF) ^ (acc >> 24)
        off += size
    end = (off // 16 + 1) * 16  # checksum 在 16 bytes 對齊的最後一個 byte
    if end > len(data):
        raise ImageError(f'{what}：檔案不完整')
    if data[end - 1] != xor:
        raise ImageError(f'{what}：checksum 不對，檔案損毀')
    if hashed:
        if end + 32 > len(data):
            raise ImageError(f'{what}：檔案不完整')
        if hashlib.sha256(data[:end]).digest() != data[end:end + 32]:
            raise ImageError(f'{what}：SHA-256 不對，檔案損毀')
        end += 32
    return end


def find_model(data):
    """從 App 映像的內容認型號。App 描述裡的專案名稱（ES-Net）是資料夾名，要跳過"""
    body = data[0x120:]
    hits = [m for m, name in MODELS.items() if name.encode() in body]
    return hits[0] if len(hits) == 1 else None


@dataclass(frozen=True)
class AppImage:
    data: bytes
    desc: AppDesc
    model: str | None

    @property
    def size(self):
        return len(self.data)


def load_app(data):
    verify_image(data, 'App 韌體')
    desc = parse_desc(data[:0x120])
    if not desc:
        raise ImageError('App 韌體：找不到版本描述，可能是 bootloader 或其他映像')
    return AppImage(data=data, desc=desc, model=find_model(data))


# ---------------------------------------------------------------- 分割表


@dataclass(frozen=True)
class Partition:
    label: str
    type: int
    subtype: int
    offset: int
    size: int

    @property
    def is_app(self):
        return self.type == 0

    @property
    def ota_index(self):
        """ota_0 → 0、ota_1 → 1；不是 OTA 槽回 None"""
        return self.subtype - 0x10 if self.type == 0 and 0x10 <= self.subtype < 0x20 else None


def parse_partitions(data):
    """解析分割表；沒有或 MD5 不對就丟 ImageError"""
    parts = []
    for off in range(0, min(len(data), PARTITIONS_SIZE), 32):
        e = data[off:off + 32]
        if e[:2] == b'\xAA\x50':
            typ, sub, addr, size = struct.unpack('<BBII', e[2:12])
            parts.append(Partition(e[12:28].split(b'\0')[0].decode('ascii', 'replace'),
                                   typ, sub, addr, size))
        elif e[:2] == b'\xEB\xEB':
            if e[16:32] != hashlib.md5(data[:off]).digest():
                raise ImageError('分割表：MD5 不對')
            break
        else:
            break
    if not parts:
        raise ImageError('分割表：空白')
    return parts


def ota_slots(parts):
    """OTA 槽，依 ota_0、ota_1 排序"""
    return sorted((p for p in parts if p.ota_index is not None), key=lambda p: p.ota_index)


# ---------------------------------------------------------------- otadata（決定開哪一個槽）

OTA_INVALID, OTA_ABORTED = 3, 4


def _ota_crc(seq):
    return binascii.crc32(struct.pack('<I', seq), 0xFFFFFFFF) & 0xFFFFFFFF


def _ota_entry(raw):
    """回傳有效的 seq，無效回 None（規則與 bootloader 的 bootloader_common_ota_select_valid 相同）"""
    seq, state, crc = struct.unpack_from('<I', raw, 0)[0], *struct.unpack_from('<II', raw, 24)
    if seq in (0, 0xFFFFFFFF) or state in (OTA_INVALID, OTA_ABORTED) or crc != _ota_crc(seq):
        return None
    return seq


def active_slot(otadata, count):
    """目前開機的槽（0 起算）；otadata 空白或損毀時回 None（bootloader 會從 0 開始找）"""
    seqs = [_ota_entry(otadata[i * SECTOR:]) for i in (0, 1)]
    best = max((s for s in seqs if s is not None), default=None)
    return None if best is None else (best - 1) % count


def switch_slot(otadata, target, count):
    """要切到 target 槽時，回傳（otadata 內的位移, 要寫的一個 sector）。

    寫在目前生效的那一份以外的 sector：寫到一半斷電，另一份還在，板子照舊開機。
    """
    seqs = [_ota_entry(otadata[i * SECTOR:]) for i in (0, 1)]
    best = max((s for s in seqs if s is not None), default=0)
    seq = best + 1
    while (seq - 1) % count != target:
        seq += 1
    sector = 1 if best and seqs[0] == best else 0
    entry = struct.pack('<I', seq) + b'\xFF' * 24 + struct.pack('<I', _ota_crc(seq))
    return sector * SECTOR, entry + b'\xFF' * (SECTOR - len(entry))


# ---------------------------------------------------------------- 裝置 ID

# 與韌體 SystemUtils::getOuiCode() 相同
_KNOWN_OUI = {bytes.fromhex(x) for x in (
    '007007 68FE71 D4E9F4 20E7C8 C0CDD6 34865D 1CC3AB 704BCA D8132A 3076F5 '
    '489D31 E08CFE 04B247 B4BFE9 48AFF3 8C94DF 680947 383E51 209BA9 CC7E1F').split()}


def device_id(mac):
    """韌體用的裝置 ID，例如 1F62FF0"""
    mac = bytes(mac)
    return ('1' if mac[:3] in _KNOWN_OUI else '0') + mac[3:].hex().upper()
