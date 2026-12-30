import struct

import pytest

from conftest import ROOT
from recovery import MODELS, catalog, image


def test_published_list_is_one_stable_version_per_model():
    real = catalog.load(ROOT)
    assert sorted(r.model for r in real.releases) == sorted(MODELS)
    for r in real.releases:
        assert r.stable and set(r.sha256) == set(catalog.FILES)
        assert real.fetch(r).app.desc.elf_sha == r.elf
        assert r.version == max(k.version for k in real.known if k.model == r.model)


def test_every_known_version_is_valid(cat):
    assert len(cat.releases) > 40
    for r in cat.releases:
        f = cat.fetch(r)
        assert f.app.model == r.model and f.app.desc.elf_sha == r.elf
        assert cat.by_elf(f.app.desc.elf_sha) is r


@pytest.mark.parametrize('where', [0x40, 0x5000, -1])
def test_corruption_is_caught(fw, where):
    data = bytearray(fw('es-pro', '26w49a').app.data)
    data[where] ^= 1
    with pytest.raises(image.ImageError):
        image.load_app(bytes(data))


def test_truncated_and_junk(fw):
    data = fw('es-pro', '26w49a').app.data
    for bad in (b'', b'\xFF' * 4096, data[:1000], data[:-40], b'\xE9' + b'\0' * 100):
        with pytest.raises(image.ImageError):
            image.load_app(bad)


def test_bootloader_is_not_an_app(fw):
    with pytest.raises(image.ImageError):
        image.load_app(fw('es-pro', '26w49a').bootloader)


def test_partitions(fw):
    raw = fw('es-pro', '26w49a').partitions
    parts = image.parse_partitions(raw)
    assert [(p.label, p.offset) for p in image.ota_slots(parts)] == [('app0', 0x10000), ('app1', 0x1F0000)]
    for bad in (b'\xFF' * 0xC00, bytes([raw[0]]) + raw[1:20] + b'x' + raw[21:]):
        with pytest.raises(image.ImageError):
            image.parse_partitions(bad)


BLANK = b'\xFF' * 0x2000


def test_otadata_matches_espressif_boot_app0():
    boot_app0 = open('resources/boot_app0.bin', 'rb').read()
    assert image.active_slot(boot_app0, 2) == 0
    assert image.switch_slot(BLANK, 0, 2) == (0, boot_app0[:4] + b'\xFF' * 24 + boot_app0[28:32] + b'\xFF' * (4096 - 32))


def test_switching_alternates_and_never_touches_the_live_copy():
    ota = bytearray(BLANK)
    assert image.active_slot(bytes(ota), 2) is None
    for target in (0, 1, 0, 0, 1, 1, 0):
        before = image.active_slot(bytes(ota), 2)
        off, sector = image.switch_slot(bytes(ota), target, 2)
        torn = ota[:]  # 寫到一半斷電：這個 sector 已抹除、還沒寫
        torn[off:off + 4096] = b'\xFF' * 4096
        if before is not None:
            assert image.active_slot(bytes(torn), 2) is not None
            assert image.active_slot(bytes(torn), 2) == before or before == target
        ota[off:off + 4096] = sector
        assert image.active_slot(bytes(ota), 2) == target


def test_aborted_slot_is_ignored():
    off, sector = image.switch_slot(BLANK, 1, 2)
    ota = bytearray(BLANK)
    ota[off:off + 4096] = sector
    struct.pack_into('<I', ota, off + 24, image.OTA_ABORTED)
    assert image.active_slot(bytes(ota), 2) is None


def test_device_id():
    assert image.device_id(bytes.fromhex('b4bfe9f62ff0')) == '1F62FF0'
    assert image.device_id(bytes.fromhex('112233abcdef')) == '0ABCDEF'


def test_version_order():
    v = ['26w08l', '26w08b', '26w49a', '26w15a', '25w50a', '26w09']
    assert sorted(v, key=catalog.version_key) == ['25w50a', '26w08b', '26w08l', '26w09', '26w15a', '26w49a']


def test_manifest_hash_mismatch_is_refused(cat, tmp_path):
    from dataclasses import replace
    r = replace(cat.newest('es-pro'), sha256={'firmware': '0' * 64})
    with pytest.raises(image.ImageError, match='SHA-256'):
        cat.fetch(r)
