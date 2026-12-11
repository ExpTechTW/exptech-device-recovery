import struct
import zlib

from recovery import bootcheck

ROM = b'ets Jul 29 2019 12:21:46\r\n\r\nrst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\r\n'


def info(model=b'ES-Pro', version=b'26w49a', hw=b'3.0'):
    p = b'\x32\x03' + b'\1\2\3\4' + b''.join(bytes([len(x)]) + x for x in (model, version, hw)) + b'rest'
    p += struct.pack('<H', bootcheck._crc16(p))
    return b'\xE5\x3E' + bytes([len(p)]) + p


def legacy(payload=b'\x10data'):
    head = struct.pack('<HH', 7, len(payload)) + payload
    return b'\xE5\x5E' + head + struct.pack('<I', zlib.crc32(head))


def run(*chunks, model='es-pro', version='26w49a', timeout=True):
    p = bootcheck.Parser()
    for c in chunks:
        p.feed(c)
    return bootcheck.judge(p, model, version, timeout)


def test_good():
    r = run(ROM + legacy() + info())
    assert r.ok and r.version == '26w49a' and r.hw == '3.0'


def test_split_byte_by_byte():
    stream = ROM + b'junk\xE5\x3E\xE5' + legacy() + b'\xE5\x5E\x00' + info()
    assert run(*(stream[i:i + 1] for i in range(len(stream)))).ok


def test_wrong_model_or_version():
    assert run(info(model=b'ES-Net')).ok is False
    assert run(info(version=b'26w46a')).ok is False


def test_bootloop():
    crash = ROM + b"Guru Meditation Error: Core  0 panic'ed\r\n"
    assert run(crash, crash, timeout=False).ok is False
    assert run(ROM, ROM, ROM, timeout=False).ok is False


def test_one_reset_is_normal():
    assert run(ROM, timeout=False) is None
    assert run(ROM).ok is None  # 沒有當機也沒有資料：不確定
    assert run(*(ROM[i:i + 1] for i in range(len(ROM))), timeout=False) is None


def test_legacy_firmware_counts_as_running():
    assert run(ROM + legacy()).ok
    assert run(ROM + legacy()[:-1] + b'x').ok is None  # CRC 錯的不算


def test_download_mode():
    r = run(ROM.replace(b'boot:0x13', b'boot:0x3'))
    assert r.ok is None and 'RESET' in r.detail
